import threading
from collections import Counter

from digital_twin.canonical import digest
from digital_twin.collector import Source, uint
from digital_twin.replay import normalize


def load_signature(body, telemetry, error):
    if error or not telemetry:
        return None
    try:
        ports = {(str(p['dpid']), p['number']) for p in body['inventory']['ports']}
        samples = {}
        for d, rows in telemetry['port'].items():
            for row in rows:
                if not str(row['port_no']).isdecimal():
                    continue
                key = d, uint(row['port_no'])
                if key not in ports:
                    continue
                if key in samples:
                    return None
                samples[key] = [
                    uint(row[k], 2**64 - 2) for k in ('rx_bytes', 'tx_bytes', 'rx_packets', 'tx_packets')
                ]
        if ports and samples.keys() == ports:
            return digest(sorted(samples.items()))
    except (ValueError, KeyError, AttributeError, TypeError):
        pass
    return None


def dependencies(body):
    state = normalize(body)
    result = {'rule:' + digest([d, f]) for d, rows in state['flow'].items() for f in rows}
    return result, {
        f'{kind}:{d}:{v[kind + "_id"]}': digest(v)
        for name, kind in [('meterconfig', 'meter'), ('groupdesc', 'group')]
        for d, rows in state[name].items()
        for v in rows
    }


class ChangeMonitor:
    def __init__(self, svc):
        self.svc = svc
        self.wakeup = threading.Event()
        self.counters = Counter()
        self.lock = threading.Lock()
        self.thread = None
        self.previous = {}

    def publish(self, body):
        net = body['inventory']['network_id']
        try:
            rules, resources = dependencies(body)
        except (ValueError, TypeError, KeyError):
            self.previous.pop(net, None)
            return
        old, prior = self.previous.get(net, (set(), {}))
        self.previous[net] = rules, resources
        dirty = (old - rules) | {k for k in prior if resources.get(k) != prior[k]}
        count = self.svc.graph.invalidate(dirty)
        with self.lock:
            self.counters['changed_snapshots'] += 1
            self.counters['invalidated_classes'] += count

    def signal(self, name):
        if self.svc.settings.events:
            with self.lock:
                self.counters[name] += 1
            self.wakeup.set()

    def stats(self):
        with self.lock:
            return dict(self.counters)

    def start(self):
        if self.svc.settings.events and isinstance(self.svc.source, Source):
            self.thread = threading.Thread(target=self.listen, daemon=True)
            self.thread.start()

    def listen(self):
        version = '0'
        while not self.svc.stop.is_set():
            try:
                current = self.svc.source.get('/link-events/' + version)['version']
                if current != version:
                    self.signal('link_events')
                    version = current
                self.svc.stop.wait(0.25)
            except Exception:
                with self.lock:
                    self.counters['listener_retries'] += 1
                self.svc.stop.wait(5)

    def wait(self, seconds):
        self.wakeup.wait(seconds)
        self.wakeup.clear()

    def close(self):
        self.wakeup.set()
