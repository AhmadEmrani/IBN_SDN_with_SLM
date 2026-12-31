"""Independent read/management API. Stage 7 does not authorize primary execution."""
from contextlib import asynccontextmanager
import os
import hmac
from fastapi import FastAPI,HTTPException,Query,Header,Depends
from sqlalchemy import select,func,text
from digital_twin import models as m
from digital_twin.database import make_factory
from digital_twin.service import Service,experiment_view
from digital_twin.store import status,get_topology,snapshot_body,prune
from digital_twin.constraints import Definition,save,view,profile,catalog
from digital_twin.experiment_contract import ExperimentRequest
from digital_twin.graph import graph
from digital_twin.validation.contracts import ValidationRequest
from digital_twin.validation.engine import validate,view as validation_view
from digital_twin.validation.automatic import AutomaticRequest,derive
from digital_twin.validation.guard import ExecutionFence
from digital_twin.validation.screening import dependency_index
from digital_twin.experiment_contract import Strict,Change

class FenceRequest(Strict):
    token:str
class AcquireRequest(Strict):
    report_id:str
    request_hash:str
class StepRequest(FenceRequest):
    change:Change

def internal(x_twin_gate_token:str|None=Header(None,alias="X-Twin-Gate-Token")):
    expected=os.getenv("TWIN_GATE_TOKEN", "")
    if not expected or not x_twin_gate_token or not hmac.compare_digest(expected,x_twin_gate_token):
        raise HTTPException(403,"forbidden")


def create_app(factory=None,source=None,runtime=None,auto_start=True):
    f=factory or make_factory();svc=Service(f,source,runtime)
    @asynccontextmanager
    async def lifespan(app):
        if auto_start:svc.start()
        try:yield
        finally:svc.close()
    app=FastAPI(title='LLNet Network Digital Twin',version='0.8.0',lifespan=lifespan)
    app.state.service=svc
    fence=ExecutionFence(svc)
    app.state.fence=fence
    prefix='/api/v1'
    def guard(fn):
        try:return fn()
        except KeyError as e:raise HTTPException(404,detail={'code':str(e.args[0])}) from e
        except ValueError as e:raise HTTPException(422,detail={'code':str(e)[:500]}) from e
        except RuntimeError as e:raise HTTPException(409,detail={'code':str(e)[:500]}) from e
    @app.get('/health')
    def health():
        with f() as db:db.execute(text('SELECT 1'))
        return {'status':'ok','sync_error':svc.last_error,'safety_decision':'per_operation_only','validation_available':True,'execution_gate_available':bool(os.getenv('TWIN_GATE_TOKEN')),'deployment_authorized':False}
    @app.get(prefix+'/validation-settings')
    def validation_settings():
        return dict(settings=svc.settings.public(),events=svc.monitor.stats(),graph=svc.graph.stats())
    @app.post(prefix+'/sync')
    def sync():return svc.sync()
    @app.get(prefix+'/networks')
    def networks():
        with f() as db:return [status(n) for n in db.scalars(select(m.Network).order_by(m.Network.id))]
    @app.get(prefix+'/networks/{net}/topology')
    def topology(net:str):
        with f() as db:return guard(lambda:get_topology(db,net))
    @app.get(prefix+'/networks/{net}/graph')
    def network_graph(net:str):
        with f() as db:return guard(lambda:graph(get_topology(db,net)))
    @app.get(prefix+'/networks/{net}/snapshots')
    def snapshots(net:str,limit:int=Query(50,ge=1,le=200)):
        with f() as db:
            if not db.get(m.Network,net):raise HTTPException(404,'network_not_found')
            return [{'id':s.id,'state_hash':s.state_hash,'epoch':s.epoch,'captured_at':s.captured_at,'last_seen':s.last_seen,'pinned':s.pinned} for s in db.scalars(select(m.Snapshot).where(m.Snapshot.network_id==net).order_by(m.Snapshot.last_seen.desc()).limit(limit))]
    @app.get(prefix+'/snapshots/{sid}')
    def snapshot(sid:str):
        with f() as db:return guard(lambda:snapshot_body(db,sid))
    @app.put(prefix+'/snapshots/{sid}/pin')
    def pin(sid:str,pinned:bool):
        with svc.write_lock,f.begin() as db:
            s=db.get(m.Snapshot,sid)
            if not s:raise HTTPException(404,'snapshot_not_found')
            if pinned and not s.pinned and db.scalar(select(func.count()).select_from(m.Snapshot).where(m.Snapshot.network_id==s.network_id,m.Snapshot.pinned.is_(True)))>=50:raise HTTPException(409,'pin_budget_exceeded')
            s.pinned=pinned;return {'id':sid,'pinned':pinned}
    @app.get(prefix+'/networks/{net}/events')
    def events(net:str,limit:int=Query(50,ge=1,le=200)):
        with f() as db:return [{'at':x.at,'status':x.status,'detail':x.detail} for x in db.scalars(select(m.SyncEvent).where(m.SyncEvent.network_id==net).order_by(m.SyncEvent.id.desc()).limit(limit))]
    @app.get(prefix+'/networks/{net}/telemetry')
    def telemetry(net:str,limit:int=Query(10,ge=1,le=100)):
        with f() as db:return [{'at':x.observed_at,'epoch':x.epoch,'counters':x.counters} for x in db.scalars(select(m.Telemetry).where(m.Telemetry.network_id==net).order_by(m.Telemetry.id.desc()).limit(limit))]
    @app.get(prefix+'/networks/{net}/telemetry/aggregates')
    def aggregates(net:str,limit:int=Query(100,ge=1,le=500)):
        with f() as db:return [{'bucket':r.bucket,'epoch':r.epoch,'port':r.port_key,'rx_bytes':r.rx_bytes,'tx_bytes':r.tx_bytes,'seconds':r.seconds,'samples':r.samples} for r in db.scalars(select(m.TelemetryAggregate).where(m.TelemetryAggregate.network_id==net).order_by(m.TelemetryAggregate.bucket.desc()).limit(limit))]
    @app.get(prefix+'/storage')
    def storage():
        with f() as db:return {'snapshots':db.scalar(select(func.count()).select_from(m.Snapshot)),'components':db.scalar(select(func.count()).select_from(m.Component)),'validation_runs':db.scalar(select(func.count()).select_from(m.ValidationRun)),'component_payload_bytes':db.scalar(select(func.coalesce(func.sum(m.Component.size_bytes),0))),'telemetry_samples':db.scalar(select(func.count()).select_from(m.Telemetry)),'component_budget_bytes':int(os.getenv('TWIN_COMPONENT_BUDGET_BYTES','134217728')),'note':'logical payload, not PostgreSQL disk allocation'}
    @app.post(prefix+'/storage/prune')
    def clean():
        with svc.write_lock,f.begin() as db:return prune(db)
    @app.get(prefix+'/constraint-types')
    def types():return catalog()
    @app.get(prefix+'/networks/{net}/constraints')
    def constraints(net:str):
        with f() as db:return [view(db,r) for r in db.scalars(select(m.Constraint).where(m.Constraint.network_id==net).order_by(m.Constraint.id))]
    @app.get(prefix+'/networks/{net}/constraint-profile')
    def active_profile(net:str):
        with f() as db:return guard(lambda:profile(db,net))
    @app.post(prefix+'/constraints',status_code=201)
    def create_constraint(body:Definition):
        with svc.write_lock,f.begin() as db:
            guard(fence.assert_mutable)
            result=guard(lambda:save(db,body))
        svc.monitor.signal('constraint_events')
        return result
    @app.get(prefix+'/constraints/{cid}')
    def read_constraint(cid:str):
        with f() as db:
            r=db.get(m.Constraint,cid)
            if not r:raise HTTPException(404,'constraint_not_found')
            return view(db,r)
    @app.get(prefix+'/constraints/{cid}/revisions')
    def revisions(cid:str):
        with f() as db:return [{'id':r.id,'revision':r.revision,'definition':r.definition,'definition_hash':r.definition_hash,'created_at':r.created_at} for r in db.scalars(select(m.ConstraintRevision).where(m.ConstraintRevision.constraint_id==cid).order_by(m.ConstraintRevision.revision))]
    @app.put(prefix+'/constraints/{cid}')
    def revise_constraint(cid:str,body:Definition,if_match:int=Header(alias='If-Match')):
        with svc.write_lock,f.begin() as db:
            guard(fence.assert_mutable)
            result=guard(lambda:save(db,body,cid=cid,expected_revision=if_match))
        svc.monitor.signal('constraint_events')
        return result
    @app.post(prefix+'/experiments')
    def experiment(body:ExperimentRequest):return guard(lambda:svc.experiment(body))
    @app.get(prefix+'/experiments/{eid}')
    def read_exp(eid:str):
        with f() as db:
            row=db.get(m.Experiment,eid)
            if not row:raise HTTPException(404,'experiment_not_found')
            return experiment_view(row)
    @app.get(prefix+'/networks/{net}/experiments')
    def experiments(net:str,limit:int=Query(20,ge=1,le=100)):
        with f() as db:return [experiment_view(row) for row in db.scalars(select(m.Experiment).where(m.Experiment.network_id==net).order_by(m.Experiment.created_at.desc()).limit(limit))]
    @app.post(prefix+'/validations')
    def run_validation(body:ValidationRequest):return guard(lambda:validate(svc,body))
    @app.get(prefix+'/validations/{vid}')
    def read_validation(vid:str):
        with f() as db:
            row=db.get(m.ValidationRun,vid)
            if not row:raise HTTPException(404,'validation_not_found')
            return validation_view(row)
    @app.get(prefix+'/validations/{vid}/dependencies')
    def validation_dependencies(vid:str):
        with f() as db:
            row=db.get(m.ValidationRun,vid)
            if not row:raise HTTPException(404,'validation_not_found')
            return dependency_index(row.result or {})
    @app.get(prefix+'/networks/{net}/validations')
    def validations(net:str,limit:int=Query(20,ge=1,le=100)):
        with f() as db:
            if not db.get(m.Network,net):raise HTTPException(404,'network_not_found')
            return [{'id':row.id,'status':row.status,'snapshot_id':row.snapshot_id,'created_at':row.created_at,'decision':(row.result or {}).get('decision','UNKNOWN'),'deployment_authorized':False} for row in db.scalars(select(m.ValidationRun).where(m.ValidationRun.network_id==net).order_by(m.ValidationRun.created_at.desc()).limit(limit))]
    @app.post(prefix+'/internal/validations',dependencies=[Depends(internal)],include_in_schema=False)
    def automatic(body:AutomaticRequest):
        def run():
            with f() as db:
                snap=snapshot_body(db,body.snapshot_id)
            return validate(svc,derive(body,snap),purpose=body.purpose)
        return guard(run)
    @app.post(prefix+'/internal/fence/acquire',dependencies=[Depends(internal)],include_in_schema=False)
    def acquire(body:AcquireRequest):return guard(lambda:fence.acquire(body.report_id,body.request_hash))
    @app.post(prefix+'/internal/fence/step',dependencies=[Depends(internal)],include_in_schema=False)
    def step(body:StepRequest):return guard(lambda:fence.step(body.token,body.change.model_dump(mode='json')))
    @app.post(prefix+'/internal/fence/rollback',dependencies=[Depends(internal)],include_in_schema=False)
    def rollback(body:FenceRequest):return guard(lambda:fence.rollback(body.token))
    @app.post(prefix+'/internal/fence/finish',dependencies=[Depends(internal)],include_in_schema=False)
    def finish(body:FenceRequest):return guard(lambda:fence.finish(body.token))
    @app.post(prefix+'/internal/fence/release',dependencies=[Depends(internal)],include_in_schema=False)
    def release(body:FenceRequest):return guard(lambda:fence.release(body.token))
    return app

# Uvicorn factory mode; no import-time DB connection for tests.
