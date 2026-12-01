#!/usr/bin/env python3
"""Select one lab topology; default remains the legacy single-switch network."""
import argparse
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--topology', choices=('single-switch', 'diamond', 'tree', 'mesh'), default='single-switch')
    args = parser.parse_args()
    bridges = subprocess.check_output(['ovs-vsctl', 'list-br'], text=True).strip()
    if bridges:
        parser.error('OVS bridges already exist; exit the current Mininet CLI before switching topology')
    if args.topology == 'single-switch':
        from labs.topologies.single_switch import create_topology
        create_topology()
    elif args.topology in ('tree', 'mesh'):
        from digital_twin.lab.generic_topologies import run
        run(args.topology)
    else:
        from labs.topologies.diamond import run
        from mininet.log import setLogLevel
        setLogLevel('info')
        run()


if __name__ == '__main__':
    main()
