"""Extra acceptance fixtures only. Generic Twin core never imports this module."""
from collections import deque
from mininet.net import Mininet
from mininet.node import RemoteController,OVSKernelSwitch
from mininet.link import TCLink
from mininet.cli import CLI
from digital_twin.lab.inventory import inventory_server,cmd
from digital_twin.lab.quiet_start import start_disconnected,connect_switches,quiesce_switch_ports,set_port_state
import time


def run(kind):
    if kind not in ('tree','mesh'):raise ValueError('unknown_fixture')
    net=Mininet(controller=RemoteController,switch=OVSKernelSwitch,link=TCLink,build=False)
    # Arbitrary DPIDs and non-Diamond names/port numbers.
    names=['x1','x2','x3','x4','x5'];dpids=[201,305,412,599,623]
    pairs=[(0,1),(0,2),(1,3),(2,4)] if kind=='tree' else [(0,1),(1,2),(2,3),(3,4),(4,0),(0,2),(1,4)]
    sw={};hosts={};edges={i:{} for i in range(len(names))};attachments={};port={i:1 for i in range(len(names))}
    try:
        net.addController('c0',controller=RemoteController,ip='172.20.0.10',port=6653)
        for i,n in enumerate(names):sw[i]=net.addSwitch(n,dpid=f'{dpids[i]:016x}',protocols='OpenFlow13',failMode='secure')
        for a,b in pairs:
            pa,pb=port[a],port[b];port[a]+=1;port[b]+=1;edges[a][b]=pa;edges[b][a]=pb
            net.addLink(sw[a],sw[b],port1=pa,port2=pb,bw=50)
        for j,i in enumerate((0,2,3,4)):
            name=f'n{j+1}';ip=f'10.77.0.{j+1}';mac=f'02:00:00:77:00:{j+1:02x}';h=net.addHost(name,ip=ip+'/24',mac=mac);hosts[name]=h
            p=port[i];port[i]+=1;net.addLink(h,sw[i],port1=0,port2=p,bw=50);attachments[name]=(i,p,ip,mac)
        start_disconnected(net)
        quiet_ports=quiesce_switch_ports(net)
        connect_switches(sw.values(),'172.20.0.10')
        deadline=time.monotonic()+25
        while not all(s.connected() for s in sw.values()):
            if time.monotonic()>deadline:raise RuntimeError('controller_timeout')
            time.sleep(.3)
        # Static destination-based shortest paths, no flooding on cyclic graph.
        def next_hop(a,b):
            q=deque([(a,None)]);seen={a}
            while q:
                u,first=q.popleft()
                if u==b:return first
                for v in sorted(edges[u]):
                    if v not in seen:seen.add(v);q.append((v,v if first is None else first))
            raise ValueError('no_path')
        for i,s in sw.items():
            # This static IPv4 fixture uses permanent ARP and known unicast.
            # Do not let unknown/broadcast/multicast frames reach the learning
            # controller's priority-0 flood rule on a cyclic graph.
            cmd('ovs-ofctl','-O','OpenFlow13','add-flow',s.name,
                'cookie=0x7701,table=0,priority=50,actions=drop')
            for _,(edge,p,ip,mac) in attachments.items():
                out=p if edge==i else edges[i][next_hop(i,edge)]
                cmd('ovs-ofctl','-O','OpenFlow13','add-flow',s.name,f'cookie=0x7701,priority=100,dl_dst={mac},actions=output:{out}')
        for name,h in hosts.items():
            for peer,(_,_,ip,mac) in attachments.items():
                if peer!=name:h.setARP(ip,mac)
        for i in quiet_ports:set_port_state(i,True)
        if net.pingAll(timeout='2')!=0:raise RuntimeError('fixture_baseline_failed')
        with inventory_server(net,kind):CLI(net)
    finally:net.stop()
