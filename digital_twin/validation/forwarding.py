"""Finite packet-class analysis of the normalized, read-back OF1.3 subset.

No claim about controller decisions, ARP, TCP state or loss. SELECT is a
conservative branch over-approximation; a possible path violation blocks.
"""
from itertools import product
from ipaddress import IPv4Interface, IPv4Network
from digital_twin.canonical import canonical

MAX_CLASSES=256
MAX_VISITS=4096

def endpoint(e):
    return ('host',e['host']) if e['kind']=='host' else ('port',e['dpid'],e['port'])

def link_key(a,b):return ('link',*sorted((endpoint(a),endpoint(b))))

class Forwarding:
    def __init__(self,state,inv):
        self.state=state;self.inv=inv
        self.hosts={h['name']:h for h in inv['hosts']}
        self.ports={(p['dpid'],p['number']):p['up'] for p in inv['ports']}
        self.peers={}
        for l in inv['links']:
            a,b=endpoint(l['a']),endpoint(l['b']);key=link_key(l['a'],l['b'])
            self.peers[a]=(b,key);self.peers[b]=(a,key)

    def classes(self,t):
        dirs=[(t.source,t.destination,t.source_ports,t.destination_ports)]
        if t.direction=='bidirectional':dirs.append((t.destination,t.source,t.destination_ports,t.source_ports))
        rules=[f['match'] for fs in self.state['flow'].values() for f in fs]
        # Each equality-matched transport field is its own class; all remaining values share one representative.
        def partition(field,explicit):
            if explicit is not None:return explicit
            matched={r[field] for r in rules if field in r}
            rest=next((x for x in range(49152,65536) if x not in matched),None)
            if rest is None:rest=next((x for x in range(65536) if x not in matched),None)
            return sorted(matched)+([] if rest is None else [rest])
        protos={'tcp':[6],'udp':[17],'icmp':[1]}
        if t.protocol=='any':
            known={1,6,17}|{r['ip_proto'] for r in rules if 'ip_proto'in r};known={p for p in known if 0<=p<=255}
            other=next((p for p in range(256) if p not in known),None)
            protocols=sorted(known)+([] if other is None else [other])
        else:protocols=protos[t.protocol]
        rows=[]
        for src,dst,sp,dp in dirs:
            if src not in self.hosts or dst not in self.hosts:raise ValueError('unknown_host')
            for proto in protocols:
                prefix={6:'tcp',17:'udp'}.get(proto)
                pairs=product(partition(prefix+'_src',sp),partition(prefix+'_dst',dp)) if prefix else [(None,None)]
                for a,b in pairs:
                    rows.append((src,dst,proto,a,b))
                    if len(rows)>MAX_CLASSES:raise ValueError('packet_class_budget_exceeded')
        return rows

    def trace(self,src,dst,proto,sp,dp):
        a,b=self.hosts[src],self.hosts[dst]
        packet={'eth_type':2048,'ip_proto':proto,'eth_src':a['mac'].lower(),'eth_dst':b['mac'].lower(),'ipv4_src':str(IPv4Interface(a['ip']).ip),'ipv4_dst':str(IPv4Interface(b['ip']).ip)}
        prefix={6:'tcp',17:'udp'}.get(proto)
        if prefix:packet.update({prefix+'_src':sp,prefix+'_dst':dp})
        outcomes=[];visits=0
        def finish(status,path,reason,groups):outcomes.append({'status':status,'path':path,'reason':reason,'groups':groups})
        def hop(d,port,path,seen,groups,table=0):
            nonlocal visits
            visits+=1
            if visits>MAX_VISITS:raise ValueError('trace_budget_exceeded')
            key=(d,port,table)
            if key in seen:finish('unknown',path,'forwarding_loop',groups);return
            if not self.ports.get((d,port)):finish('dropped',path,'ingress_down',groups);return
            seen=seen|{key};p={**packet,'in_port':port}
            def matches(r):
                return all(k in p and (IPv4Interface(p[k]).ip in IPv4Network(v) if k.startswith('ipv4_') else p[k]==v) for k,v in r['match'].items())
            rules=[r for r in self.state['flow'][str(d)] if r['table_id']==table and matches(r)]
            if not rules:finish('dropped',path,'table_miss_drop',groups);return
            priority=max(r['priority'] for r in rules);rules=[r for r in rules if r['priority']==priority]
            if len(rules)!=1:finish('unknown',path,'ambiguous_equal_priority',groups);return
            acts=rules[0]['actions'];forward=False
            def output(out,gs):
                if out>=0xffffff00:finish('unknown',path,'dynamic_or_reserved_output',gs);return
                if out==port:finish('dropped',path,'same_ingress_output',gs);return
                ep=('port',d,out);p2=path+[ep]
                if not self.ports.get((d,out)):finish('dropped',p2,'egress_down',gs);return
                if ep not in self.peers:finish('unknown',p2,'missing_link',gs);return
                peer,link=self.peers[ep];p2=p2+[link,peer]
                if peer[0]=='host':finish('delivered' if peer[1]==dst and b['up'] else 'dropped',p2,'destination' if peer[1]==dst else 'other_host',gs)
                else:hop(peer[1],peer[2],p2+[('switch',peer[1])],seen,gs)
            for act in acts:
                kind=act['type']
                if kind=='METER':
                    path=path+[('meter',d,act['meter_id'])] # forwarded packet path, not delivery under load
                    continue
                forward=True
                if kind=='OUTPUT':output(act['port'],groups)
                elif kind=='GOTO_TABLE':hop(d,port,path,seen,groups,act['table_id'])
                elif kind=='GROUP':
                    g=next(g for g in self.state['groupdesc'][str(d)] if g['group_id']==act['group_id'])
                    gs=groups+[(d,g['group_id'])]
                    for bucket in g['buckets']:
                        if g['type']=='SELECT' and bucket['weight']==0:
                            finish('unknown',path,'zero_weight_selection_semantics',gs);continue
                        if not bucket['actions']:finish('dropped',path,'empty_bucket',gs)
                        for action in bucket['actions']:output(action['port'],gs)
                    if g['type']=='SELECT' and not any(b['weight'] for b in g['buckets']):finish('unknown',path,'zero_weights',gs)
            if not forward:finish('dropped',path,'explicit_drop',groups)
        ep=('host',src)
        if not a['up']:finish('dropped',[ep],'source_down',[])
        elif ep not in self.peers:finish('unknown',[ep],'missing_attachment',[])
        else:
            peer,link=self.peers[ep]
            if peer[0]!='port':finish('unknown',[ep],'invalid_attachment',[])
            else:hop(peer[1],peer[2],[ep,link,peer,('switch',peer[1])],set(),[])
        return outcomes

    def analyze(self,t):
        classes=self.classes(t);out=[]
        for row in classes:
            traces=self.trace(*row)
            if len(out)+len(traces)>MAX_VISITS:raise ValueError('analysis_evidence_budget_exceeded')
            out.extend({'packet':row,**r} for r in traces)
        return out
