from collections import OrderedDict, defaultdict
from copy import deepcopy
from threading import RLock

from digital_twin.canonical import digest
from digital_twin.validation.rule_index import RuleIndex


class ForwardingGraph:
    # Each entry stores one packet class and all reachable branch edges.
    def __init__(self, limit=2048):
        self.limit = limit
        self.lock = RLock()
        self.entries = OrderedDict()
        self.reverse = defaultdict(set)
        self.indexes = OrderedDict()
        self.weight = 0

    def index(self, state, inv, hosts):
        key = digest([inv, state['flow']])
        with self.lock:
            if key not in self.indexes:
                if len(self.indexes) >= 4:
                    self.indexes.popitem(last=False)
                self.indexes[key] = RuleIndex(state, hosts)
            self.indexes.move_to_end(key)
            return self.indexes[key]

    def _remove(self, key):
        row = self.entries.pop(key)
        self.weight -= row['weight']
        for dep in row['dependencies']:
            self.reverse[dep].discard(key)
            if not self.reverse[dep]:
                del self.reverse[dep]

    def invalidate(self, dependencies):
        with self.lock:
            keys = set()
            for dep in dependencies:
                keys.update(self.reverse.get(dep, ()))
            for key in keys:
                self._remove(key)
            return len(keys)

    def stats(self):
        with self.lock:
            return dict(
                classes=len(self.entries),
                dependencies=len(self.reverse),
                indexes=len(self.indexes),
                nodes=self.weight,
            )

    def lookup(self, key):
        with self.lock:
            row = self.entries.get(key)
            if row:
                self.entries.move_to_end(key)
                return deepcopy(row)

    def remember(self, key, traces, dependencies, edges, report):
        weight = sum(len(r['path']) + 1 for r in traces) + len(edges) + len(dependencies)
        if weight > 32768 or any(r['status'] == 'unknown' for r in traces):
            return
        with self.lock:
            if key in self.entries:
                self._remove(key)
            while self.entries and (len(self.entries) >= self.limit or self.weight + weight > 32768):
                self._remove(next(iter(self.entries)))
            self.entries[key] = dict(
                traces=deepcopy(traces),
                dependencies=dependencies,
                edges=sorted(edges),
                report=report,
                weight=weight,
            )
            self.weight += weight
            for dep in dependencies:
                self.reverse[dep].add(key)


class GraphSession:
    def __init__(self, store, report, namespace):
        self.store = store
        self.report = report
        self.namespace = namespace
        self.hits = self.misses = 0
        self.sources = set()
        self.dependencies = set()
        self.edges = set()
        self.local = {}
        self.classes = {}
        self.local_weight = 0

    def trace(self, model, packet, compute):
        local_key = (model, packet)
        if local_key in self.local:
            row = self.local[local_key]
            self.record(row)
            return row['traces']
        candidates = model.index.compatible(*packet)
        tables = defaultdict(list)
        resources = {}
        for dpid, flow, _ in candidates:
            for action in flow['actions']:
                if action['type'] in ('GROUP', 'METER'):
                    kind = action['type']
                    ident = (kind, dpid, action[kind.lower() + '_id'])
                    resources[ident] = model.resources[ident]
            tables[dpid, flow['table_id']].append(flow)
        # Recompute the full matching set, including newly inserted winners and shadowed rules.
        key = digest(
            [
                self.namespace,
                model.topology,
                packet,
                sorted(k for _, _, k in candidates),
                sorted(resources.items()),
            ]
        )
        row = self.store.lookup(key) if self.store else None
        if row:
            self.hits += 1
            if row['report'] != self.report:
                self.sources.add(row['report'])
        else:
            self.misses += 1
            edges = set()
            traces = compute(tables, edges)
            deps = {f'rule:{k}' for _, _, k in candidates}
            deps.update(f'{kind.lower()}:{dpid}:{rid}' for kind, dpid, rid in resources)
            for r in traces:
                for step in r['path']:
                    deps.add(':'.join(map(str, step)))
            row = dict(traces=traces, dependencies=deps, edges=edges)
            if self.store:
                self.store.remember(key, traces, deps, edges, self.report)
        if len(self.classes) < 64:
            self.classes[key] = dict(
                packet=packet,
                edges=sorted(row['edges'])[:32],
                edge_count=len(row['edges']),
                outcomes=sorted({x['status'] for x in row['traces']}),
                dependency_hash=digest(sorted(row['dependencies'])),
                source_report=row.get('report', self.report),
            )
        weight = (
            len(row['dependencies']) + len(row['edges']) + sum(1 + len(t['path']) for t in row['traces'])
        )
        if self.local_weight + weight <= 32768:
            self.local[local_key] = row
            self.local_weight += weight
        self.record(row)
        return row['traces']

    def record(self, row):
        self.dependencies.update(row['dependencies'])
        self.edges.update(row['edges'])

    def summary(self):
        return dict(
            class_examples=list(self.classes.values()),
            reused_classes=self.hits,
            computed_classes=self.misses,
            source_reports=sorted(self.sources),
            edge_count=len(self.edges),
            edges=sorted(self.edges)[:32],
            dependency_count=len(self.dependencies),
        )
