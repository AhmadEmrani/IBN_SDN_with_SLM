"""Isolated Diamond lab, selected via topology.py."""
import json
import os
from pathlib import Path
from secrets import randbits
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'backend'))
from app.capabilities.lab_topology import (BASE_PREFIX, BRIDGES, DPIDS, HOSTS, LINKS,
                                          PORTS, LINK_RATE_KBPS, baseline)
from digital_twin.lab.inventory import inventory_server
from mininet.cli import CLI
from mininet.link import TCLink
from mininet.log import setLogLevel
from mininet.net import Mininet
from mininet.node import RemoteController, OVSKernelSwitch

SESSION = Path('/tmp/llnet-stage6-session.json')


def command(*args):
    return subprocess.check_output(args, text=True, stderr=subprocess.STDOUT).strip()


def ovs_rule(rule):
    match = ','.join(f'{k}={v}' if k != 'eth_dst' else f'dl_dst={v}' for k, v in rule['match'].items())
    action = rule['actions'][0]
    text = f'cookie=0x{rule["cookie"]:x},table={rule["table_id"]},priority={rule["priority"]}'
    if match:
        text += ',' + match
    if action['type'] == 'GOTO_TABLE':
        return text + ',actions=goto_table:1'
    return text + f',actions=output:{action["port"]}'


def start_time(pid):
    return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]


def run():
    if command('ovs-vsctl', 'list-br') or SESSION.exists():
        raise RuntimeError('existing OVS bridges/session; exit other Mininet CLI first; do not clear blindly')
    net = Mininet(controller=RemoteController, switch=OVSKernelSwitch, link=TCLink, build=False)
    epoch = (BASE_PREFIX << 48) | randbits(48)
    try:
        net.addController('c0', controller=RemoteController, ip='172.20.0.10', port=6653)
        switches = {name: net.addSwitch(BRIDGES[name], dpid=f'{dpid:016x}', protocols='OpenFlow13', failMode='secure')
                    for name, dpid in DPIDS.items()}
        hosts = {name: net.addHost(name, ip=ip + '/24', mac=mac) for name, (_, _, ip, mac) in HOSTS.items()}
        for a, pa, b, pb in LINKS:
            net.addLink(switches[a], switches[b], port1=pa, port2=pb, bw=LINK_RATE_KBPS / 1000)
        for name, (edge, port, _, _) in HOSTS.items():
            net.addLink(hosts[name], switches[edge], port1=0, port2=port, bw=LINK_RATE_KBPS / 1000)
        net.build()
        net.start()
        deadline = time.monotonic() + 25
        while not all(sw.connected() for sw in switches.values()):
            if time.monotonic() >= deadline:
                raise RuntimeError('Ryu did not connect all switches')
            time.sleep(.5)
        for name, ports in PORTS.items():
            for port in ports:
                actual = command('ovs-vsctl', 'get', 'Interface', f'{BRIDGES[name]}-eth{port}', 'ofport')
                if int(actual) != port:
                    raise RuntimeError(f'wrong OpenFlow port: {name}:{port} => {actual}')
        for rule in baseline(epoch):
            bridge = next(BRIDGES[name] for name, dpid in DPIDS.items() if dpid == rule['dpid'])
            command('ovs-ofctl', '-O', 'OpenFlow13', 'add-flow', bridge, ovs_rule(rule))
        for name, h in hosts.items():
            for peer, (_, _, ip, mac) in HOSTS.items():
                if peer != name:
                    h.setARP(ip, mac)
        if net.pingAll() != 0:
            raise RuntimeError('baseline ping failed; inspect topology before continuing')
        session = {'epoch': epoch, 'owner': os.getpid(), 'start': start_time(os.getpid()),
                   'hosts': {name: {'pid': h.pid, 'start': start_time(h.pid)} for name, h in hosts.items()}}
        # Exclusive creation guards against accidentally replacing a live session.
        with SESSION.open('x') as f:
            json.dump(session, f)
        print(f'Diamond topology READY epoch={epoch}. Leave this CLI open for smoke tests.', flush=True)
        for name, switch in switches.items():
            switch.twin_name = name
        with inventory_server(net, "diamond"):
            CLI(net)
    finally:
        if SESSION.exists():
            try:
                if json.loads(SESSION.read_text()).get('owner') == os.getpid():
                    SESSION.unlink()
            except (ValueError, OSError):
                pass
        net.stop()


if __name__ == '__main__':
    setLogLevel('info')
    run()
