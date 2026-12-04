"""Isolated active workloads, with real receiver and port/group/meter evidence.

Only invoked by the replica worker. No shell, primary endpoints or arbitrary
programs supplied by callers. Subprocesses always bounded and cleaned up.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from ipaddress import IPv4Interface
import json
import math
import subprocess
import tempfile
import threading
import time
from digital_twin.collector import get_json,rows_for,uint
from digital_twin.lab.probe import probe

ECHO_SERVER = '''import socket,sys
ip,port,kind=sys.argv[1:]; s=socket.socket(socket.AF_INET,socket.SOCK_STREAM if kind=='tcp_echo' else socket.SOCK_DGRAM)
s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind((ip,int(port)));s.settimeout(8)
if kind=='tcp_echo':s.listen(1)
print('READY',flush=True)
if kind=='tcp_echo':
 c,a=s.accept();c.settimeout(2);c.sendall(c.recv(64));c.close()
else:
 data,a=s.recvfrom(64);s.sendto(data,a)
s.close()
'''
ECHO_CLIENT = '''import socket,sys
ip,port,kind,src,sp=sys.argv[1:];s=socket.socket(socket.AF_INET,socket.SOCK_STREAM if kind=='tcp_echo' else socket.SOCK_DGRAM)
s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.settimeout(2)
if sp:s.bind((src,int(sp)))
s.connect((ip,int(port)));s.sendall(b'llnet-validation');assert s.recv(64)==b'llnet-validation';s.close()
'''
FANOUT_SERVER = '''import socket,sys,time,json
ip,port,duration=sys.argv[1:];s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.bind((ip,int(port)));s.settimeout(.2)
print('READY',flush=True);end=time.monotonic()+float(duration)+5;total=0;counts={}
while time.monotonic()<end:
 try:data,a=s.recvfrom(65536)
 except socket.timeout:continue
 if data==b'LLNET_END':
  end=min(end,time.monotonic()+.5);continue
 if data[:6]!=b'LLNET:':continue
 key=str(a[0])+':'+str(a[1]);counts[key]=counts.get(key,0)+len(data);total+=len(data)
print(json.dumps({'bytes':total,'streams':counts}),flush=True)
'''
FANOUT_CLIENT = '''import socket,sys,time,json
src,dst,port,first,count,rate,duration=sys.argv[1:];port,first,count=int(port),int(first),int(count);rate=float(rate);duration=float(duration)
socks=[]
for i in range(count):
 s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.bind((src,first+i));s.connect((dst,port));socks.append(s)
payload=b'LLNET:'+b'x'*1194;interval=len(payload)*8/(rate*1e6);start=time.monotonic();end=start+duration;n=0;next_at=start
while time.monotonic()<end:
 now=time.monotonic()
 if next_at>now:time.sleep(min(next_at-now,.01));continue
 socks[n%count].send(payload);n+=1;next_at=max(next_at+interval,now-.005)
print(json.dumps({'sent_bytes':n*len(payload),'sent_streams':min(n,count),'seconds':time.monotonic()-start}),flush=True)
time.sleep(.1);socks[0].send(b'LLNET_END')
for s in socks:s.close()
'''

def ns(host,*args):return ['nsenter','-t',str(host['pid']),'-n',*args]
def ip(host):return str(IPv4Interface(host['ip']).ip)

@contextmanager
def listener(args, ready=True):
    with tempfile.TemporaryFile(mode='w+t') as f:
        p=subprocess.Popen(args,stdout=f,stderr=subprocess.STDOUT,text=True)
        try:
            if ready:
                end=time.monotonic()+3
                while time.monotonic()<end:
                    f.seek(0)
                    if 'READY' in f.read():break
                    if p.poll() is not None:raise RuntimeError('listener_failed')
                    time.sleep(.05)
                else:raise RuntimeError('listener_not_ready')
            else:
                time.sleep(.5)
                if p.poll() is not None:raise RuntimeError('iperf_listener_failed')
            yield p,f
        finally:
            if p.poll() is None:p.terminate()
            try:p.wait(timeout=2)
            except subprocess.TimeoutExpired:p.kill();p.wait()


def run(args,timeout):return subprocess.run(args,capture_output=True,text=True,timeout=timeout)

def iperf_mbps(data, sender=False):
    if 'error' in data:raise ValueError('iperf_receiver_error')
    received=data.get('end',{}).get('sum_sent' if sender else 'sum_received')
    samples=[received] if received is not None else [x['sum'] for x in data.get('intervals',[]) if not x['sum'].get('omitted',False)]
    if not samples or any(s.get('sender') is not sender or type(s.get('bytes')) is not int or s['bytes']<0 or type(s.get('seconds')) not in (int,float) or not math.isfinite(s['seconds']) or s['seconds']<=0 for s in samples):raise ValueError('receiver_measurement_invalid')
    return 8*sum(s['bytes'] for s in samples)/sum(s['seconds'] for s in samples)/1e6

def receiver_mbps(data):return iperf_mbps(data,False)


def measure_stream(hosts,s,barrier):
    a,b=hosts[s.source],hosts[s.destination];kind=s.kind;port=str(s.port);sp=str(s.source_port or '')
    def start():barrier.wait(timeout=5);return time.monotonic()
    if kind=='ping':
        t=start();result=probe(hosts,s.source,s.destination,'ping');ended=time.monotonic()
    elif kind.endswith('_echo'):
        with listener(ns(b,'python3','-c',ECHO_SERVER,ip(b),port,kind)) as (p,f):
            t=start();r=run(ns(a,'python3','-c',ECHO_CLIENT,ip(b),port,kind,ip(a),sp),5);ended=time.monotonic()
            if r.returncode==0:result={'reachable':True}
            elif 'TimeoutError' in r.stderr and p.poll() is None:result={'reachable':False,'reason':'timeout_with_live_listener'}
            else:raise RuntimeError('echo_probe_inconclusive:'+r.stderr[-200:])
    elif kind=='udp_fanout':
        with listener(ns(b,'python3','-c',FANOUT_SERVER,ip(b),port,str(s.duration_seconds))) as (p,f):
            t=start();r=run(ns(a,'python3','-c',FANOUT_CLIENT,ip(a),ip(b),port,sp,str(s.fanout),str(s.offered_mbps),str(s.duration_seconds)),s.duration_seconds+4);ended=time.monotonic()
            if r.returncode:raise RuntimeError('fanout_sender_failed:'+r.stderr[-200:])
            sent=json.loads(r.stdout)
            if p.wait(timeout=8):raise RuntimeError('fanout_receiver_failed')
            f.seek(0);got=json.loads(f.read().splitlines()[-1]);secs=sent['seconds']
            if not 0<secs<=s.duration_seconds+2 or got['bytes']<0 or got['bytes']>sent['sent_bytes']:raise ValueError('invalid_fanout_receiver')
            result={**sent,'receiver_mbps':8*got['bytes']/secs/1e6,'received_streams':len(got['streams']),'received_bytes':got['bytes']}
    else:
        with listener(ns(b,'iperf3','-s','-1','-B',ip(b),'-p',port,'-J'),ready=False) as (p,f):
            args=['iperf3','-c',ip(b),'-B',ip(a),'-p',port,'-b',f'{s.offered_mbps}M','-t',str(s.duration_seconds),'-J']
            if kind=='udp_rate':args.append('-u')
            if sp:args+=['--cport',sp]
            t=start();r=run(ns(a,*args),s.duration_seconds+12);ended=time.monotonic()
            if r.returncode:raise RuntimeError('iperf_client_failed:'+r.stderr[-200:])
            client_data=json.loads(r.stdout)
            if 'error'in client_data:raise RuntimeError('iperf_client_failed')
            if p.wait(timeout=8):raise RuntimeError('iperf_server_failed')
            f.seek(0);result={'receiver_mbps':receiver_mbps(json.load(f)),'offered_mbps':s.offered_mbps}
            try:result['sender_mbps']=iperf_mbps(client_data,True)
            except (ValueError,TypeError,KeyError):result['sender_mbps']=None
    return {'stream':s.model_dump(mode='json'),'result':result,'started':t,'ended':ended}


def counters(ryu,inv):
    result={'port':{},'group':{},'meter':{}}
    for s in inv['switches']:
        d=s['dpid'];physical={p['number'] for p in inv['ports'] if p['dpid']==d}
        for kind in result:
            sample=rows_for(get_json(ryu,f'/stats/{kind}/{d}'),d);at=time.monotonic()
            for row in sample:
                if kind=='port':
                    raw=row['port_no']
                    if str(raw) in ('LOCAL','4294967294'):continue
                    idx=uint(raw,0xffffffff)
                    if idx not in physical:continue
                    data={k:uint(row[k]) for k in ('rx_bytes','tx_bytes','rx_packets','tx_packets')}
                elif kind=='group':
                    idx=uint(row['group_id'],0xffffffff)
                    data={'buckets':[uint(b['packet_count']) for b in row['bucket_stats']]}
                else:
                    idx=uint(row['meter_id'],0xffffffff)
                    data={'drops':sum(uint(b['packet_band_count']) for b in row['band_stats'])}
                key=f'{d}:{idx}'
                if key in result[kind]:raise ValueError('duplicate_counter')
                result[kind][key]={**data,'at':at}
    return result


def differences(before,after):
    result={k:{} for k in before}
    for k in before:
        for key,a in before[k].items():
            b=after.get(k,{}).get(key)
            if b is None or set(a)!=set(b):continue
            if not 0<b['at']-a['at']:continue
            delta={'sample_seconds':b['at']-a['at']}
            for field,x in a.items():
                if field=='at':continue
                y=b[field]
                if isinstance(x,list):
                    if len(x)!=len(y) or any(v<u or u==2**64-1 or v==2**64-1 for u,v in zip(x,y)):break
                    delta[field]=[v-u for u,v in zip(x,y)]
                elif y<x or x==2**64-1 or y==2**64-1:break
                else:delta[field]=y-x
            else:result[k][key]=delta
    return result


def measure_workload(hosts,w,ryu,inv):
    # Sequential workload windows; streams within each window are concurrent.
    error=None;before=None
    try:before=counters(ryu,inv)
    except Exception as exc:error=type(exc).__name__+': '+str(exc)[:160]
    t0=time.monotonic();barrier=threading.Barrier(len(w.streams));rows=[]
    def one(s):
        try:return measure_stream(hosts,s,barrier)
        except Exception as exc:
            barrier.abort();return {'stream':s.model_dump(mode='json'),'error':type(exc).__name__+': '+str(exc)[:200]}
    with ThreadPoolExecutor(max_workers=len(w.streams)) as pool:rows=list(pool.map(one,w.streams))
    t1=time.monotonic();delta={}
    try:
        if before is not None:delta=differences(before,counters(ryu,inv))
    except Exception as exc:error=type(exc).__name__+': '+str(exc)[:160]
    good=[r for r in rows if 'result'in r]
    # Use sender/receiver execution interval rather than reporting fake simultaneity.
    overlap=max(0,min(r['ended'] for r in good)-max(r['started'] for r in good)) if len(good)==len(rows) else 0
    return {'workload_hash':w.key,'streams':rows,'counter_delta':delta,'counter_error':error,'window_seconds':t1-t0,'overlap_seconds':overlap}
