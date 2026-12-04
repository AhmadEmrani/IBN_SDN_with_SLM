import unittest
from types import SimpleNamespace
from unittest.mock import patch
from digital_twin.lab.quiet_start import start_disconnected, connect_switches


class QuietStartTests(unittest.TestCase):
    def test_detach_during_start_then_restore(self):
        controllers = [object()]
        net = SimpleNamespace(controllers=controllers, switches=[SimpleNamespace(name='a')])
        net.build = lambda: None
        net.start = lambda: self.assertEqual(net.controllers, [])
        with patch('digital_twin.lab.quiet_start.cmd', return_value='') as c:
            start_disconnected(net)
            c.assert_called_once_with('ovs-vsctl', 'get-controller', 'a')
        self.assertIs(net.controllers, controllers)

    def test_start_failure_restores_controller_list(self):
        controllers = [object()]
        def fail():
            raise RuntimeError('start failed')
        net = SimpleNamespace(controllers=controllers, switches=[], build=lambda:None, start=fail)
        with self.assertRaisesRegex(RuntimeError,'start failed'):
            start_disconnected(net)
        self.assertIs(net.controllers, controllers)

    def test_refuse_unexpected_controller(self):
        net = SimpleNamespace(controllers=[], switches=[SimpleNamespace(name='a')],build=lambda:None,start=lambda:None)
        with patch('digital_twin.lab.quiet_start.cmd', return_value='tcp:other:6653'):
            with self.assertRaisesRegex(RuntimeError,'unexpected_controller'):
                start_disconnected(net)

    def test_attach_only_explicit_switches(self):
        with patch('digital_twin.lab.quiet_start.cmd') as c:
            connect_switches([SimpleNamespace(name='a'), SimpleNamespace(name='b')], '192.0.2.1')
        self.assertEqual([x.args for x in c.call_args_list],[('ovs-vsctl','set-controller',n,'tcp:192.0.2.1:6653') for n in ('a','b')])

    def test_quiesce_only_switch_data_ports(self):
        a, b, host = object(), object(), object()
        p1 = SimpleNamespace(node=a, name='a-eth1')
        p2 = SimpleNamespace(node=b, name='b-eth1')
        p3 = SimpleNamespace(node=b, name='b-eth2')
        h1 = SimpleNamespace(node=host, name='h-eth0')
        net = SimpleNamespace(switches=[a,b],links=[
            SimpleNamespace(intf1=p1,intf2=p2),
            SimpleNamespace(intf1=p3,intf2=h1)])
        from digital_twin.lab.quiet_start import quiesce_switch_ports
        with patch('digital_twin.lab.quiet_start.in_node') as c:
            self.assertEqual(quiesce_switch_ports(net),[p1,p2,p3])
            self.assertEqual([x.args for x in c.call_args_list], [
                (p.node,'ip','link','set','dev',p.name,'down') for p in (p1,p2,p3)])

    def test_restore_explicit_port_state(self):
        from digital_twin.lab.quiet_start import set_port_state
        p = SimpleNamespace(node=object(),name='sw-eth1')
        with patch('digital_twin.lab.quiet_start.in_node') as c:
            set_port_state(p, True)
            set_port_state(p, False)
            self.assertEqual([x.args for x in c.call_args_list], [
                (p.node,'ip','link','set','dev',p.name,state) for state in ('up','down')])
