"""Allowlisted OF1.3 replay, exact slot changes only. Unknown semantics fail closed."""
import re
from ipaddress import IPv4Network
from copy import deepcopy
from digital_twin.canonical import canonical,ordered
from digital_twin.collector import uint

ALIASES={'dl_type':'eth_type','dl_src':'eth_src','dl_dst':'eth_dst','nw_src':'ipv4_src','nw_dst':'ipv4_dst','nw_proto':'ip_proto'}
MAC=r'[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}'
SPECIAL={'CONTROLLER':0xfffffffd,'FLOOD':0xfffffffb,'ALL':0xfffffffc,'IN_PORT':0xfffffff8,'LOCAL':0xfffffffe}


def normalize_match(raw):
    out={}
    for k,v in raw.items():
        k=ALIASES.get(k,k)
        if k in out:raise ValueError('duplicate_match_alias')
        if k in ('ipv4_src','ipv4_dst'):v=str(IPv4Network(v,strict=False))
        elif k in ('eth_src','eth_dst'):
            if not isinstance(v,str) or not re.fullmatch(MAC,v):raise ValueError('unsupported_mac_match')
            v=v.lower()
        elif k in ('eth_type','ip_proto','in_port','tcp_src','tcp_dst','udp_src','udp_dst','tp_src','tp_dst'):v=uint(v,0xffffffff)
        else:raise ValueError('unsupported_match:'+k)
        out[k]=v
    for k in ('src','dst'):
        if 'tp_'+k in out:
            prefix={6:'tcp',17:'udp'}.get(out.get('ip_proto'))
            if prefix is None or prefix+'_'+k in out:raise ValueError('ambiguous_transport_match')
            out[prefix+'_'+k]=out.pop('tp_'+k)
    if any(k.startswith(('ipv4_','tcp_','udp_')) or k=='ip_proto' for k in out) and out.get('eth_type')!=2048:raise ValueError('missing_ipv4_prerequisite')
    for k,v in out.items():
        if k.startswith(('tcp_','udp_')) and (out.get('ip_proto')!=(6 if k.startswith('tcp') else 17) or not 0<=v<=65535):raise ValueError('invalid_transport_match')
    return out


def action(raw):
    fields={'OUTPUT':'port','GOTO_TABLE':'table_id','METER':'meter_id','GROUP':'group_id'}
    if isinstance(raw,str):
        k,sep,v=raw.partition(':')
        if not sep or k not in fields:raise ValueError('unsupported_action:'+raw[:80])
    elif isinstance(raw,dict) and raw.get('type') in fields:
        k=raw['type'];v=raw[fields[k]]
        if set(raw)-{'type',fields[k]}:raise ValueError('unsupported_action_fields')
    else:raise ValueError('unsupported_action')
    if k=='OUTPUT' and isinstance(v,str) and v in SPECIAL:v=SPECIAL[v]
    v=uint(v,0xffffffff)
    if k=='OUTPUT' and v>=0xffffff00 and v not in SPECIAL.values():raise ValueError('unsupported_reserved_output')
    return {'type':k,fields[k]:v}


def norm_flow(r):
    if r.get('instructions') is not None:raise ValueError('unsupported_instruction_representation')
    if uint(r.get('idle_timeout',0)) or uint(r.get('hard_timeout',0)) or uint(r.get('flags',0)):raise ValueError('timed_or_flagged_flow_not_supported')
    f={'cookie':uint(r['cookie']),'table_id':uint(r['table_id'],254),'priority':uint(r['priority'],65535),
        'match':normalize_match(r['match']),'actions':[action(x) for x in r['actions']]}
    if any(a['type']=='OUTPUT' and a['port']==SPECIAL['CONTROLLER'] for a in f['actions']) and not (f['cookie']==0 and f['table_id']==0 and f['priority']==0 and not f['match'] and len(f['actions'])==1):raise ValueError('unsupported_controller_action')
    if sum(a['type']=='METER' for a in f['actions'])>1 or sum(a['type']=='GOTO_TABLE' for a in f['actions'])>1:raise ValueError('invalid_instructions')
    for i,a in enumerate(f['actions']):
        if a['type']=='GOTO_TABLE' and (a['table_id']<=f['table_id'] or a['table_id']>254 or i!=len(f['actions'])-1):raise ValueError('invalid_goto_table')
        if a['type']=='METER' and i!=0:raise ValueError('invalid_meter_instruction_order')
    return f


def norm_meter(r):
    flags=r['flags'];flags=[flags] if isinstance(flags,str) else flags
    if not isinstance(flags,list) or set(flags)-{'KBPS','PKTPS','STATS','BURST'} or ('KBPS' in flags)==('PKTPS' in flags):raise ValueError('unsupported_meter_flags')
    bands=[]
    for b in r['bands']:
        if b['type']!='DROP':raise ValueError('unsupported_meter_band')
        rate=uint(b['rate'],0xffffffff);burst=uint(b.get('burst_size',0),0xffffffff)
        if rate==0 or (burst and 'BURST' not in flags):raise ValueError('invalid_meter_band')
        bands.append({'type':'DROP','rate':rate,'burst_size':burst})
    if not bands:raise ValueError('empty_meter')
    mid=uint(r['meter_id'],0xffff0000)
    if not mid:raise ValueError('invalid_meter_id')
    return {'meter_id':mid,'flags':sorted(set(flags)),'bands':bands}


def norm_group(r):
    if r['type'] not in ('SELECT','ALL','INDIRECT'):raise ValueError('unsupported_group_type')
    buckets=[]
    for b in r['buckets']:
        w=uint(b.get('weight',0),65535);wp=uint(b.get('watch_port',0xffffffff),0xffffffff);wg=uint(b.get('watch_group',0xffffffff),0xffffffff)
        if wp!=0xffffffff or wg!=0xffffffff:raise ValueError('unsupported_watch_dependency')
        actions=[action(a) for a in b['actions']]
        if any(a['type']!='OUTPUT' for a in actions):raise ValueError('unsupported_bucket_action')
        buckets.append({'weight':w,'watch_port':wp,'watch_group':wg,'actions':actions})
    if not buckets or r['type']=='INDIRECT' and len(buckets)!=1:raise ValueError('invalid_group_buckets')
    return {'group_id':uint(r['group_id'],0xffffff00-1),'type':r['type'],'buckets':buckets}

NORMALIZERS={'flow':norm_flow,'meterconfig':norm_meter,'groupdesc':norm_group}


def slot(kind,r):
    if kind=='flow':return (r['table_id'],r['priority'],canonical(r['match']))
    return r['meter_id' if kind=='meterconfig' else 'group_id']


def normalize(body):
    out={k:{} for k in NORMALIZERS}
    expected={str(s['dpid']) for s in body['inventory']['switches']}
    for k,norm in NORMALIZERS.items():
        if set(body[k])!=expected:raise ValueError('incomplete_switch_state')
        for d,rows in body[k].items():
            vals=[norm(r) for r in rows]
            if len({slot(k,v) for v in vals})!=len(vals):raise ValueError('duplicate_resource_slot')
            out[k][d]=ordered(vals)
    integrity(out,body['inventory'])
    return out


def integrity(state,inv):
    for d,rows in state['flow'].items():
        ports={p['number'] for p in inv['ports'] if str(p['dpid'])==d}
        meters={r['meter_id'] for r in state['meterconfig'][d]}; groups={r['group_id'] for r in state['groupdesc'][d]}
        def actions(values):
            for a in values:
                if a['type']=='OUTPUT' and a['port'] not in ports and a['port'] not in SPECIAL.values():raise ValueError('output_port_not_found')
                if a['type']=='METER' and a['meter_id'] not in meters:raise ValueError('missing_meter_reference')
                if a['type']=='GROUP' and a['group_id'] not in groups:raise ValueError('missing_group_reference')
        for f in rows:
            if 'in_port' in f['match'] and f['match']['in_port'] not in ports:raise ValueError('missing_ingress_port')
            actions(f['actions'])
        for g in state['groupdesc'][d]:
            for b in g['buckets']:actions(b['actions'])


def plan_result(base,inv,changes):
    """Strict old/new identity, no broad deletes or replacing unowned slots."""
    if not isinstance(changes,list) or len(changes)>256:raise ValueError('invalid_change_plan')
    state=deepcopy(base);normalized=[]
    for c in changes:
        if set(c)!={'operation','resource','dpid','spec'} or c['operation'] not in ('add','delete'):raise ValueError('invalid_change')
        kind={'flow':'flow','meter':'meterconfig','group':'groupdesc'}.get(c['resource']);d=str(uint(c['dpid']))
        if kind is None or d not in state[kind]:raise ValueError('unsupported_change_target')
        # No unknown keys (notably timeout, arbitrary actions, or ID substitution).
        allowed={'flow':{'cookie','table_id','priority','match','actions','idle_timeout','hard_timeout','flags'},'meterconfig':{'meter_id','flags','bands'},'groupdesc':{'group_id','type','buckets'}}[kind]
        if set(c['spec'])-allowed:raise ValueError('unknown_change_fields')
        spec=NORMALIZERS[kind](c['spec']);rows=state[kind][d];existing=next((r for r in rows if slot(kind,r)==slot(kind,spec)),None)
        if c['operation']=='add':
            if existing is not None:raise ValueError('change_slot_conflict')
            rows.append(spec)
        elif existing!=spec:raise ValueError('strict_delete_mismatch')
        else:rows.remove(existing)
        # Validate each intermediate state: resource add before flow; delete flow before resource.
        integrity(state,inv)
        normalized.append((c['operation'],kind,d,spec))
    return {k:{d:ordered(rs) for d,rs in ds.items()} for k,ds in state.items()},normalized


def actions_text(actions):
    names={'OUTPUT':'port','METER':'meter_id','GROUP':'group_id','GOTO_TABLE':'table_id'}
    out=[]
    for a in actions:
        k=a['type'];v=a[names[k]]
        if k=='OUTPUT':
            if v==SPECIAL['CONTROLLER']:out.append('CONTROLLER:65535')
            elif v in SPECIAL.values():out.append(next(n for n,i in SPECIAL.items() if i==v))
            else:out.append(f'output:{v}')
        else:out.append(k.lower()+':'+str(v))
    return ','.join(out) or 'drop'


def flow_text(r,delete=False):
    parts=[f"cookie=0x{r['cookie']:x}"+('/0xffffffffffffffff' if delete else ''),f"table={r['table_id']}",f"priority={r['priority']}"]
    names={'eth_src':'dl_src','eth_dst':'dl_dst','eth_type':'dl_type','ip_proto':'nw_proto','ipv4_src':'nw_src','ipv4_dst':'nw_dst','tcp_src':'tp_src','tcp_dst':'tp_dst','udp_src':'tp_src','udp_dst':'tp_dst'}
    for k,v in sorted(r['match'].items(),key=lambda kv: (0 if kv[0]=='eth_type' else 1 if kv[0]=='ip_proto' else 2,kv[0])):
        parts.append(f'{names.get(k,k)}={hex(v) if k=="eth_type" else v}')
    if not delete:parts.append('actions='+actions_text(r['actions']))
    return ','.join(parts)


def meter_text(r):
    flags=','.join('pktps' if x=='PKTPS' else x.lower() for x in r['flags'])
    bands=','.join('type=drop,rate='+str(b['rate'])+(',burst_size='+str(b['burst_size']) if 'BURST' in r['flags'] else '') for b in r['bands'])
    return f"meter={r['meter_id']},{flags},bands={bands}"


def group_text(r):
    return f"group_id={r['group_id']},type={r['type'].lower()}"+''.join(f",bucket=weight:{b['weight']},actions={actions_text(b['actions'])}" for b in r['buckets'])
