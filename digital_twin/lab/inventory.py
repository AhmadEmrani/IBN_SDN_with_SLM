"""Live inventory exported by the running Mininet process (read-only).

No shell interpolation or arbitrary commands through HTTP. The network namespace
and session epoch identify this live instance, not a topology template.
"""
import contextlib
import fcntl
import tempfile
import json
import os
from pathlib import Path
import re
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import build_opener, ProxyHandler, Request
from uuid import uuid4

SESSION=Path('/tmp/llnet-twin-inventory-session.json')
MAX_BODY=16*1024*1024


def cmd(*args):
    return subprocess.check_output(args, text=True, stderr=subprocess.PIPE, timeout=5).strip()


def proc_start(pid):
    return Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()[19]


def in_node(node,*args):
    return cmd('nsenter','-t',str(node.pid),'-n',*args)


def intf_state(intf):
    row=json.loads(in_node(intf.node,'ip','-j','address','show','dev',intf.name))[0]
    return row, 'UP' in row['flags']


def tc_state(intf):
    # Ubuntu 22.04 iproute2 does not reliably emit JSON for HTB classes.
    # Non-statistical text is portable; remove only known volatile counters.
    def read(kind):
        raw=in_node(intf.node,'tc',kind,'show','dev',intf.name)
        out=[]
        for line in raw.splitlines():
            text=' '.join(line.split())
            if not text:continue
            text=re.sub(r'\b(?:refcnt|direct_packets_stat) \d+\s*','',text).strip()
            # Linux auto-allocates leaf qdisc handles; these are not replay semantics.
            if kind=='qdisc' and ' parent ' in text and re.match(r'qdisc (?:fq_codel|pfifo|bfifo|pfifo_fast) [89a-f][0-9a-f]{3}: ',text):
                text=re.sub(r'^(qdisc \S+) [0-9a-f]+: ',r'\1 auto: ',text)
            fields=text.split()
            if len(fields)<2 or fields[0]!=kind:raise ValueError('unrecognized_tc_output')
            out.append({'kind':fields[1],'text':text})
        return sorted(out,key=lambda r:r['text'])
    filters=in_node(intf.node,'tc','filter','show','dev',intf.name)
    return {'qdiscs':read('qdisc'),'classes':read('class'),'filters':' '.join(filters.split())}


def rate_from_tc(state):
    rows=state['classes']; kinds={x['kind'] for x in state['qdiscs']}
    if state.get('filters'):return None,False
    if not rows and kinds <= {'noqueue','pfifo_fast','fq_codel','mq'}:
        return None,True
    if len(rows)==1 and rows[0]['kind']=='htb' and kinds <= {'htb','pfifo','bfifo','fq_codel','pfifo_fast','noqueue'}:
        r=rows[0].get('options',{}).get('rate')
        if type(r) in (float,int) and 0<r<=125_000_000:return r*8/1_000_000,True
        m=re.search(r'\brate ([0-9.]+)([KMG]?)bit\b',rows[0].get('text',''),re.I)
        c=re.search(r'\bceil ([0-9.]+)([KMG]?)bit\b',rows[0].get('text',''),re.I)
        if m and c:
            def mbps(a):return float(a[1])*{'':1e-6,'K':.001,'M':1,'G':1000}[a[2].upper()]
            r=mbps(m);ceil=mbps(c)
            if r==ceil and 0<r<=1000:return r,True
    return None,False


def observe(net, network_id, epoch):
    switches=[];ports=[];hosts=[];links=[]; sw_map={}; host_map={}
    for s in net.switches:
        dpid=int(cmd('ovs-vsctl','get','Bridge',s.name,'datapath_id').strip('"'),16)
        fail=cmd('ovs-vsctl','get-fail-mode',s.name)
        protocols=re.findall(r'OpenFlow\d+',cmd('ovs-vsctl','get','Bridge',s.name,'protocols'))
        switches.append({'dpid':dpid,'name':getattr(s,'twin_name',s.name),'bridge':s.name,'fail_mode':fail,'protocols':protocols})
        sw_map[s]=dpid
    for h in net.hosts:
        interfaces=[i for i in h.intfList() if i.name!='lo']
        if len(interfaces)!=1: raise ValueError('only_single_interface_hosts_supported')
        i=interfaces[0]; row,up=intf_state(i)
        ips=[f"{a['local']}/{a['prefixlen']}" for a in row.get('addr_info',[]) if a['family']=='inet']
        if len(ips)!=1: raise ValueError('only_one_ipv4_address_per_host_supported')
        neighbors={}
        for n in json.loads(in_node(h,'ip','-j','neigh','show','dev',i.name)):
            if 'PERMANENT' in n.get('state',[]) and 'lladdr' in n:neighbors[n['dst']]=n['lladdr']
        routes=[{k:v for k,v in r.items() if k!='dev'} for r in json.loads(in_node(h,'ip','-4','-j','route','show'))]
        routes.sort(key=lambda r:json.dumps(r,sort_keys=True))
        hosts.append({'routes':routes,'name':h.name,'ip':ips[0],'mac':row['address'],'interface':i.name,'up':up,'neighbors':neighbors})
        host_map[h]=h.name
    def endpoint(i):
        if i.node in host_map:return {'kind':'host','host':host_map[i.node]}
        if i.node not in sw_map:raise ValueError('unknown_link_node')
        dpid=sw_map[i.node]
        number=int(cmd('ovs-vsctl','get','Interface',i.name,'ofport'))
        if number!=i.node.ports[i] or number<=0:raise ValueError('openflow_port_mapping_mismatch')
        row,up=intf_state(i)
        ports.append({'dpid':dpid,'number':number,'name':i.name,'up':up,'mac':row['address']})
        return {'kind':'port','dpid':dpid,'port':number}
    for l in net.links:
        a,b=endpoint(l.intf1),endpoint(l.intf2)
        ta,tb=tc_state(l.intf1),tc_state(l.intf2)
        ra,sa=rate_from_tc(ta);rb,sb=rate_from_tc(tb)
        # Simple symmetric links only; retain evidence even when not replayable.
        links.append({'a':a,'b':b,'bandwidth_mbps':ra if ra==rb else None,'tc_a':ta,'tc_b':tb,
                      'reconstruction_supported':sa and sb and ra==rb})
    return {'schema_version':'1.0','network_id':network_id,'epoch':epoch,'namespace':os.readlink('/proc/self/ns/net'),
            'switches':switches,'hosts':hosts,'ports':ports,'links':links}


def session_owner_alive(record):
    """Legacy records have PID + Linux process start ticks; PID alone is unsafe."""
    if not isinstance(record, dict) or type(record.get('owner')) is not int or record['owner'] <= 0 or not isinstance(record.get('start'), str) or not record['start'].isdigit():
        raise RuntimeError('invalid_inventory_session; inspect manually')
    try:
        return proc_start(record['owner']) == record['start']
    except (FileNotFoundError, ProcessLookupError):
        return False


@contextlib.contextmanager
def session_lease(session, path=None):
    """Serialize publishers, recover dead legacy owners, publish atomically.

    Never unlink the lock inode: all contenders must lock the same inode.
    Malformed legacy records and permission failures fail closed.
    """
    path = SESSION if path is None else Path(path)
    lock_path = path.with_suffix(path.suffix + '.lock')
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    published = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('inventory_session_already_active') from None
        if path.is_symlink():
            raise RuntimeError('invalid_inventory_session_symlink')
        if path.exists():
            try:
                previous = json.loads(path.read_text())
            except (ValueError, UnicodeError) as exc:
                raise RuntimeError('invalid_inventory_session; inspect manually') from exc
            if session_owner_alive(previous):
                raise RuntimeError('inventory_session_already_active')
        temp_fd, temp_name = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)
        try:
            with os.fdopen(temp_fd, 'w') as stream:
                json.dump(session, stream)
            os.replace(temp_name, path)
            published = True
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
        yield
    finally:
        try:
            if published:
                try:
                    if json.loads(path.read_text()) == session:
                        path.unlink()
                except (OSError, ValueError):
                    pass
        finally:
            os.close(fd)


@contextlib.contextmanager
def inventory_server(net,network_id):
    from digital_twin.lab.link_events import link_events
    epoch=uuid4().hex
    owner=os.getpid()
    session={'network_id':network_id,'epoch':epoch,'owner':owner,'start':proc_start(owner),
             'hosts':{h.name:{'pid':h.pid,'start':proc_start(h.pid)} for h in net.hosts}}
    lock=threading.Lock()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_GET(self):
            try:
                if self.path=='/inventory':
                    with lock: body=json.dumps(observe(net,network_id,epoch)).encode()
                elif re.fullmatch(r'/link-events/(?:0|[a-f0-9]{32}-[0-9]{1,20})',self.path):
                    body=json.dumps(events.read(self.path.rsplit('/',1)[1])).encode()
                elif re.fullmatch(r'/stats/(switches|(?:flow|meterconfig|groupdesc|portdesc|port|meter|group)/[0-9]{1,20})',self.path):
                    with build_opener(ProxyHandler({})).open(Request('http://ryu-controller:8080'+self.path,method='GET'),timeout=8) as r:
                        body=r.read(MAX_BODY+1)
                else:
                    self.send_error(404);return
                if len(body)>MAX_BODY:raise ValueError('response_too_large')
                self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
            except Exception as exc:
                self.send_error(503,type(exc).__name__+': '+str(exc)[:160].replace('\n',' '))
    with session_lease(session),link_events(epoch) as events:
        server=ThreadingHTTPServer(('0.0.0.0',8077),Handler)
        server.daemon_threads=True
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        try:
            thread.start()
            print(f'[OK] Read-only live inventory: {network_id}, epoch={epoch}',flush=True)
            yield
        finally:
            if thread.is_alive():server.shutdown();thread.join(3)
            server.server_close()
