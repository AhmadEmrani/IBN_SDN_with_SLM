"""Topology graph for SQL/API/Frontend. Physical connectivity is not flow reachability."""
from collections import defaultdict,deque

def graph(topology):
    nodes=[{'id':r['id'],'kind':kind,'name':r['name']} for key,kind in [('switches','switch'),('hosts','host')] for r in topology[key]]
    ports={r['id']:r['switch_id'] for r in topology['ports']}
    edges=[];adj=defaultdict(set)
    for link in topology['links']:
        a=ports.get(link['a_id'],link['a_id']);b=ports.get(link['b_id'],link['b_id'])
        edges.append({'id':link['id'],'source':a,'target':b,'source_entity_id':link['a_id'],'target_entity_id':link['b_id'],'up':link['up'],'bandwidth_mbps':link['bandwidth_mbps']})
        if link['up']:adj[a].add(b);adj[b].add(a)
    seen=set();components=[]
    for n in nodes:
        nid=n['id']
        if nid in seen:continue
        q=deque([nid]);seen.add(nid);group=[]
        while q:
            v=q.popleft();group.append(v)
            for peer in sorted(adj[v]-seen):seen.add(peer);q.append(peer)
        components.append(sorted(group))
    return {'network_id':topology['network_id'],'snapshot_id':topology['snapshot_id'],'status':topology['status'],'nodes':nodes,'edges':edges,'physical_connected_components':components,'note':'physical graph only, not policy reachability'}
