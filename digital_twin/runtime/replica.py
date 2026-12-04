"""Single isolated, on-demand Mininet replica. No primary URL or credentials.

Only local OVS commands on bridges created by this run. Read-back uses the
isolated controller. Structural mismatches abort, no PASS from partial replay.
"""
import os
import socket
from ipaddress import IPv4Interface
import time
from copy import deepcopy
from digital_twin.canonical import digest,ordered
from digital_twin.collector import get_json,rows_for,STATS,config_row
from digital_twin.topology import Topology
from digital_twin.replay import normalize,plan_result,flow_text,meter_text,group_text
from digital_twin.lab.inventory import observe,cmd,in_node
from digital_twin.lab.probe import probe
from digital_twin.validation.measurements import measure_workload
from digital_twin.lab.quiet_start import start_disconnected,connect_switches,quiesce_switch_ports,set_port_state
from digital_twin.experiment_contract import ExperimentRequest

CONTROLLER='twin-ryu-controller'
RYU='http://twin-ryu-controller:8080'


def replica_config(inv):
    actual=sorted(int(d) for d in get_json(RYU,'/stats/switches'))
    wanted=sorted(s['dpid'] for s in inv['switches'])
    if actual!=wanted:raise ValueError('replica_controller_inventory_mismatch')
    return {k:{str(d):ordered([config_row(k,r) for r in rows_for(get_json(RYU,f'/stats/{k}/{d}'),d)]) for d in wanted} for k in STATS}


def comparison_inventory(inv):
    # Labels/bridge/interface names are local. DPID, port numbers, host identity,
    # L2/L3 addresses, status, TC and connectivity must match.
    out=deepcopy(inv)
    for k in ('network_id','epoch','namespace'):out.pop(k,None)
    for s in out['switches']:s.pop('name');s.pop('bridge')
    for p in out['ports']:p.pop('name')
    for h in out['hosts']:h.pop('interface')
    return out


def comparison_ports(body):
    # Only physical ports; local bridge port address/name is replica-specific.
    return {d:ordered([{k:r[k] for k in ('port_no','config','state','hw_addr') if k in r} for r in rows if str(r['port_no']).isdigit() and int(r['port_no'])<0xffffff00]) for d,rows in body['portdesc'].items()}


def apply(bridges,op,kind,d,spec):
    br=bridges[int(d)]
    if kind=='flow':
        cmd('ovs-ofctl','-O','OpenFlow13',*(['--strict','del-flows',br,flow_text(spec,True)] if op=='delete' else ['add-flow',br,flow_text(spec)]))
    elif kind=='meterconfig':
        cmd('ovs-ofctl','-O','OpenFlow13','add-meter' if op=='add' else 'del-meters',br,meter_text(spec) if op=='add' else f"meter={spec['meter_id']}")
    elif kind=='groupdesc':
        cmd('ovs-ofctl','-O','OpenFlow13','add-group' if op=='add' else 'del-groups',br,group_text(spec) if op=='add' else f"group_id={spec['group_id']}")
    else:raise ValueError('unknown_replay_kind')


def wait_state(inv,expected):
    last=None;streak=0
    for _ in range(12):
        try:
            raw=replica_config(inv);actual=normalize({'inventory':inv,**raw})
            if actual==expected:
                streak+=1
                if streak==2:return raw
            else:streak=0;last='configuration differs'
        except Exception as exc:streak=0;last=str(exc)[:200]
        time.sleep(.4)
    raise RuntimeError('replica_readback_mismatch:'+str(last))


def execute(body,request):
    if os.getenv('LLNET_TWIN_RUNTIME')!='isolated':raise RuntimeError('runtime_not_isolated')
    inv=Topology.model_validate(body['inventory']).model_dump(mode='json')
    req=ExperimentRequest.model_validate(request)
    if req.network_id!=inv['network_id']:raise ValueError('network_mismatch')
    if inv['namespace']==os.readlink('/proc/self/ns/net'):raise RuntimeError('primary_namespace_detected')
    if cmd('ovs-vsctl','list-br'):raise RuntimeError('replica_not_empty_refuse_cleanup')
    if any(s['protocols']!=['OpenFlow13'] or s['fail_mode']!='secure' for s in inv['switches']):raise ValueError('unsupported_switch_configuration')
    if any(not l['reconstruction_supported'] for l in inv['links']):raise ValueError('unsupported_link_tc_profile')
    for h in inv['hosts']:
        if any(r.get('dst')!=str(IPv4Interface(h['ip']).network) or r.get('gateway') or r.get('protocol')!='kernel' for r in h['routes']):raise ValueError('unsupported_host_routing_configuration')
    base=normalize(body);final,changes=plan_result(base,inv,[c.model_dump(mode='json') for c in req.changes])
    from mininet.net import Mininet
    from mininet.node import RemoteController,OVSKernelSwitch
    from mininet.link import TCLink,Link
    net=Mininet(controller=RemoteController,switch=OVSKernelSwitch,build=False,autoSetMacs=False)
    bridges={s['dpid']:f'tw{i+1}' for i,s in enumerate(inv['switches'])}
    sw={};hs={};ports={};host_intfs={};made=False
    try:
        controller_ip=socket.gethostbyname(CONTROLLER)
        net.addController('tc0',controller=RemoteController,ip=controller_ip,port=6653)
        for s in inv['switches']:
            sw[s['dpid']]=net.addSwitch(bridges[s['dpid']],dpid=f"{s['dpid']:016x}",protocols='OpenFlow13',failMode='secure')
        # Mininet node name must be safe; use internal names and retain logical map.
        names={}
        for i,h in enumerate(inv['hosts']):
            names[h['name']]=f'th{i+1}'
            hs[h['name']]=net.addHost(names[h['name']],ip=h['ip'],mac=h['mac'])
        def ep(e):return (hs[e['host']],0) if e['kind']=='host' else (sw[e['dpid']],e['port'])
        for l in inv['links']:
            a,ap=ep(l['a']);b,bp=ep(l['b']);bw=l['bandwidth_mbps']
            li=net.addLink(a,b,port1=ap,port2=bp,cls=TCLink if bw is not None else Link,**({'bw':bw} if bw is not None else {}))
            for e,i in [(l['a'],li.intf1),(l['b'],li.intf2)]:
                if e['kind']=='host':host_intfs[e['host']]=i
                else:ports[e['dpid'],e['port']]=i
        start_disconnected(net);made=True
        # First-controller attachment flushes OpenFlow tables in OVS.
        # Keep actual data-plane interfaces down until replay is complete.
        quiesce_switch_ports(net)
        connect_switches(sw.values(),controller_ip)
        deadline=time.monotonic()+25
        while not all(s.connected() for s in sw.values()):
            if time.monotonic()>deadline:raise RuntimeError('replica_controller_connect_timeout')
            time.sleep(.3)
        for p in inv['ports']:
            i=ports[p['dpid'],p['number']]
            if int(cmd('ovs-vsctl','get','Interface',i.name,'ofport'))!=p['number']:raise RuntimeError('replica_ofport_mismatch')
            in_node(i.node,'ip','link','set','dev',i.name,'address',p['mac'])
        for h in inv['hosts']:
            node=hs[h['name']];i=host_intfs[h['name']]
            for ip,mac in h['neighbors'].items():in_node(node,'ip','neigh','replace',ip,'lladdr',mac,'nud','permanent','dev',i.name)
            if not h['up']:in_node(node,'ip','link','set','dev',i.name,'down')
        # Clear only the newly created isolated bridges; never accept existing bridges.
        for br in bridges.values():
            cmd('ovs-ofctl','-O','OpenFlow13','del-flows',br)
            cmd('ovs-ofctl','-O','OpenFlow13','del-groups',br)
            cmd('ovs-ofctl','-O','OpenFlow13','del-meters',br,'meter=all')
        for kind in ('meterconfig','groupdesc'):
            for d,rs in base[kind].items():
                for r in rs:apply(bridges,'add',kind,d,r)
        # Restore all non-controller rules across the entire graph first.
        # Only then restore the controller miss, so incomplete forwarding
        # tables cannot induce a transient flooding loop during replay.
        def controller_miss(rule):
            return rule['table_id']==0 and rule['priority']==0 and not rule['match'] and bool(rule['actions'])
        for miss in (False,True):
            for d,rs in base['flow'].items():
                for r in rs:
                    if controller_miss(r)==miss:apply(bridges,'add','flow',d,r)
        for p in inv['ports']:
            set_port_state(ports[p['dpid'],p['number']],p['up'])
        # Read actual topology from replica, translate internal host names only.
        raw_inv=observe(net,inv['network_id'],inv['epoch'])
        inverse={v:k for k,v in names.items()}
        for h in raw_inv['hosts']:h['name']=inverse[h['name']]
        for l in raw_inv['links']:
            for e in (l['a'],l['b']):
                if e['kind']=='host':e['host']=inverse[e['host']]
        observed=Topology.model_validate(raw_inv).model_dump(mode='json')
        actual_raw=wait_state(observed,base)
        observed_compare=comparison_inventory(observed);expected_compare=comparison_inventory(inv)
        if observed_compare!=expected_compare:
            different=[k for k in expected_compare if observed_compare.get(k)!=expected_compare[k]]
            raise RuntimeError('replica_topology_or_tc_fidelity_mismatch:'+','.join(different))
        if comparison_ports(actual_raw)!=comparison_ports(body):raise RuntimeError('replica_port_configuration_mismatch')
        ph={h['name']:{'pid':hs[h['name']].pid,'ip':h['ip']} for h in inv['hosts']}
        def probes():
            out=[]
            for p in req.probes:
                try:out.append({'probe':p.model_dump(mode='json'),'result':probe(ph,p.source,p.destination,p.kind,p.port,p.offered_mbps,p.duration_seconds)})
                except Exception as exc:out.append({'probe':p.model_dump(mode='json'),'error':type(exc).__name__+': '+str(exc)[:200]})
            return out
        before=probes()
        measurements_before=[measure_workload(ph,w,RYU,observed) for w in req.workloads]
        # If a learning controller modified the replay during probes, do not silently continue.
        wait_state(observed,base)
        applied=[];verified_steps=0
        for index,(op,kind,d,spec) in enumerate(changes):
            apply(bridges,op,kind,d,spec)
            applied.append(req.changes[index].model_dump(mode='json'))
            expected_step,_=plan_result(base,inv,applied)
            wait_state(observed,expected_step);verified_steps+=1
        wait_state(observed,final)
        after=probes() if changes else before
        measurements_after=[measure_workload(ph,w,RYU,observed) for w in req.workloads] if changes else measurements_before
        wait_state(observed,final)
        return {'status':'completed' if not any('error' in r for r in before+after) else 'inconclusive',
                'structural_fidelity':True,'configuration_fidelity':True,'baseline_hash':digest(base),'hypothetical_hash':digest(final),
                'change_count':len(changes),'verified_steps':verified_steps,'before':before,'after':after,'replica_namespace':observed['namespace'],
                'measurements_before':measurements_before,'measurements_after':measurements_after,
                'scope':'observed_configuration_and_bounded_probes_only','safety_decision':'not_evaluated_stage7'}
    finally:
        net.stop()
        if cmd('ovs-vsctl','list-br'):raise RuntimeError('replica_cleanup_failed')
