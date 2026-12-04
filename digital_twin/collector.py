"""Bounded read-only adapter. No primary mutation, Policy DB, or lab constants."""
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.request import Request, build_opener, ProxyHandler
from digital_twin.canonical import digest, ordered

MAX_BODY = 16 * 1024 * 1024
MAX_SWITCHES = 64
MAX_ROWS = 20000
STATS = ('flow', 'meterconfig', 'groupdesc', 'portdesc')
COUNTERS = ('port', 'meter', 'group')


def now():
    return datetime.now(timezone.utc)


def get_json(base, path, timeout=10):
    with build_opener(ProxyHandler({})).open(Request(base.rstrip('/') + path, method='GET'), timeout=timeout) as response:
        raw = response.read(MAX_BODY + 1)
    if len(raw) > MAX_BODY:
        raise ValueError('observation_too_large')
    return json.loads(raw)


def uint(value, maximum=2**64-1):
    if isinstance(value, bool) or not (isinstance(value, int) or isinstance(value, str) and value.isdecimal()):
        raise ValueError('invalid_integer')
    v = int(value)
    if not 0 <= v <= maximum:
        raise ValueError('integer_out_of_range')
    return v


def rows_for(value, dpid):
    if not isinstance(value, dict) or not isinstance(value.get(str(dpid)), list):
        raise ValueError(f'missing_stats:{dpid}')
    rows = value[str(dpid)]
    if len(rows) > MAX_ROWS or any(not isinstance(row, dict) for row in rows):
        raise ValueError('invalid_stats_rows')
    return rows


def flow(row):
    """Retain configuration including unsupported matches/actions; omit counters."""
    fields = ('cookie', 'table_id', 'priority', 'match', 'actions')
    if not all(k in row for k in fields) or not isinstance(row['match'], dict) or not isinstance(row['actions'], list):
        raise ValueError('invalid_flow')
    out = {k: row[k] for k in fields}
    for k in ('cookie','table_id','priority','idle_timeout','hard_timeout','flags'):
        out[k] = uint(row.get(k, 0))
    if 'instructions' in row:
        out['instructions'] = row['instructions']
    return out


def config_row(kind, row):
    if kind == 'flow':
        return flow(row)
    if kind == 'meterconfig':
        if not all(k in row for k in ('meter_id','flags','bands')):
            raise ValueError('invalid_meter')
        return {k: row[k] for k in ('meter_id','flags','bands')}
    if kind == 'groupdesc':
        if not all(k in row for k in ('group_id','type','buckets')):
            raise ValueError('invalid_group')
        return {k: row[k] for k in ('group_id','type','buckets')}
    if kind == 'portdesc':
        if 'port_no' not in row:
            raise ValueError('invalid_port')
        # Name/MAC/features are observed; port names may differ in replica.
        return {k: row[k] for k in ('port_no','name','hw_addr','config','state','curr','advertised','supported','peer','curr_speed','max_speed') if k in row}
    raise ValueError('unknown_stats_kind')


def validate_inventory(inv):
    from digital_twin.topology import Topology
    return Topology.model_validate(inv).model_dump(mode='json')


class Source:
    def __init__(self, base=None, getter=get_json):
        self.base = base or os.getenv('TWIN_PRIMARY_URL','http://mininet-net:8077')
        self.getter = getter

    def get(self, path):
        return self.getter(self.base, path)

    def config(self, inv):
        dpids = sorted(s['dpid'] for s in inv['switches'])
        actual = self.get('/stats/switches')
        if not isinstance(actual, list) or sorted(uint(d) for d in actual) != dpids:
            raise ValueError('controller_inventory_mismatch')
        def fetch(job):
            kind, dpid = job
            rows = rows_for(self.get(f'/stats/{kind}/{dpid}'), dpid)
            return kind, str(dpid), ordered([config_row(kind, r) for r in rows])
        out = {k:{} for k in STATS}
        with ThreadPoolExecutor(max_workers=8) as pool:
            for kind, dpid, rows in pool.map(fetch, [(k,d) for d in dpids for k in STATS]):
                out[kind][dpid] = rows
        for sw in inv['switches']:
            dpid = str(sw['dpid'])
            actual_ports = {uint(p['port_no']) for p in out['portdesc'][dpid] if p['port_no'] not in ('LOCAL', 'CONTROLLER') and str(p['port_no']).isdigit() and int(p['port_no']) < 0xffffff00}
            expected = {p['number'] for p in inv['ports'] if p['dpid']==sw['dpid']}
            if actual_ports != expected:
                raise ValueError('controller_port_inventory_mismatch')
        return out

    def telemetry(self, inv):
        def fetch(job):
            k,d = job
            return k,str(d),rows_for(self.get(f'/stats/{k}/{d}'),d)
        out = {k:{} for k in COUNTERS}
        with ThreadPoolExecutor(max_workers=8) as pool:
            for k,d,rs in pool.map(fetch,[(k,s['dpid']) for s in inv['switches'] for k in COUNTERS]):
                # Bounded samples, separate from config hashing.
                out[k][d]=rs
        return out

    def collect(self):
        start=now()
        a=validate_inventory(self.get('/inventory'))
        cfg_a=self.config(a)
        telemetry=None; telemetry_error=None
        try:
            telemetry=self.telemetry(a)
        except Exception as exc:
            telemetry_error=type(exc).__name__+': '+str(exc)[:300]
        b=validate_inventory(self.get('/inventory'))
        cfg_b=self.config(b)
        c=validate_inventory(self.get('/inventory'))
        if digest(a)!=digest(b) or digest(b)!=digest(c) or digest(cfg_a)!=digest(cfg_b):
            raise ValueError('unstable_observation_retry')
        end=now()
        if (end-start).total_seconds()>float(os.getenv('TWIN_MAX_CAPTURE_SECONDS','30')):
            raise ValueError('capture_window_exceeded')
        return {'inventory':c, **cfg_b}, telemetry, telemetry_error, start, end
