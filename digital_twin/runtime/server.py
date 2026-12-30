"""Private worker; one experiment at a time; no Docker socket/host namespace."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from digital_twin.runtime.replica import execute
from digital_twin.canonical import digest

LOCK=threading.Lock();MAX=16*1024*1024
class Handler(BaseHTTPRequestHandler):
    def send_json(self,code,body):
        raw=json.dumps(body,allow_nan=False).encode()
        if len(raw)>MAX:
            code=422;raw=json.dumps({'status':'inconclusive','error':'runtime_evidence_budget_exceeded','safety_decision':'not_evaluated_stage7'}).encode()
        self.send_response(code);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
    def do_GET(self):
        if self.path=='/health':self.send_json(200,{'status':'busy' if LOCK.locked() else 'idle','isolated':os.getenv('LLNET_TWIN_RUNTIME')=='isolated'})
        else:self.send_json(404,{'error':'not_found'})
    def do_POST(self):
        if self.path!='/experiment':self.send_json(404,{'error':'not_found'});return
        if not LOCK.acquire(blocking=False):self.send_json(409,{'error':'runtime_busy'});return
        try:
            n=int(self.headers.get('Content-Length','0'))
            if not 0<n<=MAX:raise ValueError('invalid_body_size')
            self.connection.settimeout(15);body=json.loads(self.rfile.read(n))
            if set(body)!={'snapshot','snapshot_hash','request'} or digest(body['snapshot'])!=body['snapshot_hash']:raise ValueError('snapshot_hash_mismatch')
            self.send_json(200,execute(body['snapshot'],body['request']))
        except Exception as exc:
            self.send_json(422,{'status':'inconclusive','error':type(exc).__name__+': '+str(exc)[:500],'safety_decision':'not_evaluated_stage7'})
        finally:LOCK.release()

if __name__=='__main__':
    if os.getenv('LLNET_TWIN_RUNTIME')!='isolated':raise SystemExit('refusing non-isolated runtime')
    ThreadingHTTPServer(('0.0.0.0',8078),Handler).serve_forever()
