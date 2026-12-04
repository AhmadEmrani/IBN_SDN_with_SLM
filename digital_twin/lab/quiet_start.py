"""Start isolated lab bridges without exposing an unconfigured cyclic graph.

Only used during fixture/replica creation, never by the live collector.
"""
from digital_twin.lab.inventory import cmd, in_node


def start_disconnected(net):
    """Mininet starts switches with the supplied controller list; keep it empty."""
    net.build()
    controllers = net.controllers
    net.controllers = []
    try:
        net.start()
    finally:
        net.controllers = controllers
    for sw in net.switches:
        if cmd('ovs-vsctl', 'get-controller', sw.name):
            raise RuntimeError('unexpected_controller_before_replay:' + sw.name)


def connect_switches(switches, ip, port=6653):
    """Attach only the switches belonging to this newly created lab."""
    for sw in switches:
        cmd('ovs-vsctl', 'set-controller', sw.name, f'tcp:{ip}:{port}')



def quiesce_switch_ports(net):
    """Block data-plane traffic during controller attachment and replay.

    OVS flushes flows when the first primary controller is configured, so a
    pre-attachment drop flow cannot provide this protection.
    """
    switches = set(net.switches)
    ports = [i for link in net.links for i in (link.intf1, link.intf2)
             if i.node in switches]
    for i in ports:
        set_port_state(i, False)
    return ports


def set_port_state(intf, up):
    in_node(intf.node, 'ip', 'link', 'set', 'dev', intf.name,
            'up' if up else 'down')
