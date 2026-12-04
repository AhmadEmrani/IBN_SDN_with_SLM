"""Bounded generic traffic probes in explicit host namespaces; no lab constants."""
import argparse
from ipaddress import IPv4Interface
import json
import subprocess
import sys
import tempfile
import time
from digital_twin.lab.inventory import SESSION,proc_start,in_node


def probe(hosts,source,destination,kind='ping',port=5241,offered_mbps=20,duration=5):
    if source==destination or source not in hosts or destination not in hosts:raise ValueError('invalid_probe_pair')
    src,dst=hosts[source],hosts[destination]
    if not 1024<=port<=65535 or not 1<=duration<=30 or not 0<offered_mbps<=100:raise ValueError('probe_budget')
    ip=str(IPv4Interface(dst['ip']).ip)
    def ns(h,*args):return ['nsenter','-t',str(h['pid']),'-n',*args]
    if kind=='ping':
        p=subprocess.run(ns(src,'ping','-n','-c','3','-W','1',ip),capture_output=True,text=True,timeout=8)
        if p.returncode not in (0,1):raise RuntimeError('ping_execution_failed:'+p.stderr[:200])
        import re
        match=re.search(r'(\d+) received',p.stdout)
        if not match:raise RuntimeError('ping_output_invalid')
        return {'kind':'ping','received':int(match[1]),'sent':3,'reachable':int(match[1])>0}
    if kind=='tcp':
        server_code='import socket,sys; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind((sys.argv[1],int(sys.argv[2]))); s.listen(1); print("READY",flush=True); s.settimeout(8); c,a=s.accept(); c.settimeout(2); c.sendall(c.recv(32)); c.close(); s.close()'
        client_code='import socket,sys; s=socket.create_connection((sys.argv[1],int(sys.argv[2])),timeout=2); s.settimeout(2); s.sendall(b"llnet-probe"); assert s.recv(32)==b"llnet-probe"'
        with tempfile.TemporaryFile(mode='w+t') as f:
            server=subprocess.Popen(ns(dst,'python3','-c',server_code,ip,str(port)),stdout=f,stderr=subprocess.STDOUT,text=True)
            try:
                end=time.monotonic()+3
                while time.monotonic()<end:
                    f.seek(0)
                    if 'READY' in f.read():break
                    if server.poll() is not None:raise RuntimeError('tcp_listener_failed')
                    time.sleep(.1)
                else:raise RuntimeError('tcp_listener_not_ready')
                p=subprocess.run(ns(src,'python3','-c',client_code,ip,str(port)),capture_output=True,text=True,timeout=5)
                if p.returncode==0:return {'kind':'tcp','reachable':True,'port':port}
                if 'TimeoutError' in p.stderr and server.poll() is None:return {'kind':'tcp','reachable':False,'port':port,'reason':'timeout_with_live_listener'}
                raise RuntimeError('tcp_probe_inconclusive:'+p.stderr[-200:])
            finally:
                if server.poll() is None:server.terminate()
                try:server.wait(timeout=3)
                except subprocess.TimeoutExpired:server.kill();server.wait()
    if kind!='udp':raise ValueError('unsupported_probe')
    with tempfile.TemporaryFile(mode='w+t') as f:
        server=subprocess.Popen(ns(dst,'iperf3','-s','-1','-B',ip,'-p',str(port),'-J'),stdout=f,stderr=subprocess.STDOUT,text=True)
        try:
            time.sleep(.5)
            if server.poll() is not None:raise RuntimeError('iperf_listener_failed')
            client=subprocess.run(ns(src,'iperf3','-c',ip,'-u','-b',f'{offered_mbps}M','-p',str(port),'-t',str(duration),'-J'),capture_output=True,text=True,timeout=duration+15)
            if client.returncode or 'error' in json.loads(client.stdout):raise RuntimeError('iperf_client_failed:'+client.stderr[:200])
            if server.wait(timeout=10):raise RuntimeError('iperf_server_failed')
            f.seek(0);r=json.load(f)
            if 'error' in r:raise RuntimeError('iperf_server_error')
            received=r.get('end',{}).get('sum_received')
            if received is not None:
                samples=[received]
            else:
                samples=[i['sum'] for i in r.get('intervals',[]) if not i['sum'].get('omitted',False)]
            if not samples or any(s.get('sender') is not False or type(s.get('bytes')) is not int or s['bytes']<0 or type(s.get('seconds')) not in (int,float) or s['seconds']<=0 for s in samples):raise RuntimeError('receiver_measurement_invalid')
            return {'kind':'udp','receiver_mbps':8*sum(s['bytes'] for s in samples)/sum(s['seconds'] for s in samples)/1e6,'offered_mbps':offered_mbps,'duration_seconds':duration,'port':port}
        finally:
            if server.poll() is None:server.terminate()
            try:server.wait(timeout=3)
            except subprocess.TimeoutExpired:server.kill();server.wait()


def primary_hosts():
    from digital_twin.lab.inventory import cmd
    data=json.loads(SESSION.read_text())
    if proc_start(data['owner'])!=data['start']:raise RuntimeError('stale_primary_session')
    for h,row in data['hosts'].items():
        if proc_start(row['pid'])!=row['start']:raise RuntimeError('stale_primary_host')
        records=json.loads(cmd('nsenter','-t',str(row['pid']),'-n','ip','-j','address','show'))
        ips=[f"{a['local']}/{a['prefixlen']}" for r in records if r['ifname']!='lo' for a in r.get('addr_info',[]) if a['family']=='inet']
        if len(ips)!=1:raise RuntimeError('invalid_primary_host_ip')
        row['ip']=ips[0]
    return data['hosts']


def main():
    p=argparse.ArgumentParser();p.add_argument('source');p.add_argument('destination');p.add_argument('--kind',choices=('ping','tcp','udp'),default='ping');p.add_argument('--port',type=int,default=5241);p.add_argument('--offered-mbps',type=float,default=20);p.add_argument('--duration',type=int,default=5);a=p.parse_args()
    print(json.dumps(probe(primary_hosts(),a.source,a.destination,a.kind,a.port,a.offered_mbps,a.duration)))
if __name__=='__main__':main()
