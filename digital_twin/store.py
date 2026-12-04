"""Transactional publication, immutable deduplication and bounded retention."""
from datetime import datetime, timedelta, timezone
import os
from uuid import uuid4, uuid5, NAMESPACE_URL
from sqlalchemy import select, update, delete, func
from digital_twin import models as m
from digital_twin.canonical import canonical,digest
from digital_twin.collector import now


def utc(v):
    return v.replace(tzinfo=timezone.utc) if v and v.tzinfo is None else v


def entity_id(net,epoch,kind,identity):
    return str(uuid5(NAMESPACE_URL,canonical([net,epoch,kind,identity])))


def snapshot_body(db,sid):
    snap=db.get(m.Snapshot,sid)
    if not snap:raise KeyError('snapshot_not_found')
    parts=db.scalars(select(m.SnapshotPart).where(m.SnapshotPart.snapshot_id==sid)).all()
    body={p.kind:db.get(m.Component,p.component_hash).body for p in parts}
    if digest(body)!=snap.state_hash or any(digest(body[p.kind])!=p.component_hash for p in parts):raise ValueError('snapshot_integrity_failed')
    return body


def inventory_update(db,inv,at):
    net,epoch=inv['network_id'],inv['epoch']; alive=set(); mapping={}; states={}
    def put(kind,identity,key,model,data,up=True):
        eid=entity_id(net,epoch,kind,identity)
        row=db.get(m.Entity,eid)
        if not row:
            db.add(m.Entity(id=eid,network_id=net,epoch=epoch,kind=kind,identity=identity,present=True,last_seen=at));db.flush()
        else:row.present=True;row.last_seen=at
        db.merge(model(id=eid,**data));db.flush()
        alive.add(eid);mapping[key]=eid;states[eid]=up
        return eid
    for s in inv['switches']:
        put('switch',str(s['dpid']),('switch',s['dpid']),m.Switch,dict(dpid=str(s['dpid']),name=s['name'],details=s))
    for h in inv['hosts']:
        # Same epoch+name+MAC; IP changes do not silently rebind a different host.
        put('host',canonical([h['name'],h['mac'].lower()]),('host',h['name']),m.Host,dict(name=h['name'],ip=h['ip'],mac=h['mac'],details=h),h['up'])
    for p in inv['ports']:
        put('port',canonical([p['dpid'],p['number'],p['mac'].lower()]),('port',p['dpid'],p['number']),m.Port,
            dict(switch_id=mapping['switch',p['dpid']],number=p['number'],name=p['name'],up=p['up'],details=p),p['up'])
    def key(e):return ('host',e['host']) if e['kind']=='host' else ('port',e['dpid'],e['port'])
    for l in inv['links']:
        a,b=mapping[key(l['a'])],mapping[key(l['b'])]
        lid=put('link',canonical(sorted([a,b])),('link',a,b),m.Link,dict(a_id=a,b_id=b,bandwidth_mbps=l['bandwidth_mbps'],up=states[a] and states[b],details=l))
        if l['a']['kind']=='host' or l['b']['kind']=='host':
            h,p=(a,b) if l['a']['kind']=='host' else (b,a)
            db.merge(m.Attachment(host_id=h,port_id=p));db.flush()
    # Never rebind constraints to a new session. Retain referenced old identities.
    db.execute(update(m.Entity).where(m.Entity.network_id==net,m.Entity.present.is_(True),m.Entity.id.not_in(alive)).values(present=False))


def compact_counters(telemetry):
    keys={'port':('port_no','rx_packets','tx_packets','rx_bytes','tx_bytes','rx_dropped','tx_dropped','rx_errors','tx_errors'),
          'meter':('meter_id','flow_count','packet_in_count','byte_in_count','band_stats'),
          'group':('group_id','packet_count','byte_count','bucket_stats')}
    return {k:{d:[{x:r[x] for x in keys[k] if x in r} for r in rows] for d,rows in dpids.items()} for k,dpids in telemetry.items()}


def aggregate_counters(db,net,epoch,previous,data,end):
    # Sum only monotonic counter deltas within one epoch and one hour. Skip resets,
    # gaps and boundaries rather than fabricate rates. Decimal strings preserve uint64.
    start=utc(previous.observed_at);seconds=(end-start).total_seconds()
    bucket=end.replace(minute=0,second=0,microsecond=0)
    if not 0<seconds<=3*float(os.getenv('TWIN_TELEMETRY_INTERVAL','60')) or start<bucket:return
    for dpid,rows in data.get('port',{}).items():
        old={str(r.get('port_no')):r for r in previous.counters.get('port',{}).get(dpid,[])}
        for r in rows:
            p=str(r.get('port_no'));before=old.get(p,{})
            if not p.isdecimal() or int(p)>=0xffffff00:continue
            vals=[before.get(k) for k in ('rx_bytes','tx_bytes')]+[r.get(k) for k in ('rx_bytes','tx_bytes')]
            if any(type(x) is not int or x<0 or x>=2**64-1 for x in vals) or vals[2]<vals[0] or vals[3]<vals[1]:continue
            key=f'{dpid}:{p}';row=db.get(m.TelemetryAggregate,(net,epoch,bucket,key))
            rx,tx=vals[2]-vals[0],vals[3]-vals[1]
            if row:
                row.rx_bytes=str(int(row.rx_bytes)+rx);row.tx_bytes=str(int(row.tx_bytes)+tx);row.seconds+=seconds;row.samples+=1
            else:db.add(m.TelemetryAggregate(network_id=net,epoch=epoch,bucket=bucket,port_key=key,rx_bytes=str(rx),tx_bytes=str(tx),seconds=seconds,samples=1))

def publish(db,body,telemetry,telemetry_error,start,end):
    inv=body['inventory'];net=inv['network_id'];epoch=inv['epoch'];state_hash=digest(body)
    if len(canonical(body).encode())>int(os.getenv('TWIN_MAX_SNAPSHOT_BYTES','8388608')):raise ValueError('snapshot_size_budget_exceeded')
    n=db.get(m.Network,net,with_for_update=True)
    if n is None:
        n=m.Network(id=net,epoch=epoch,last_attempt=end,status='initializing',constraint_version=0,telemetry_status='unknown');db.add(n);db.flush()
    for other in db.scalars(select(m.Network).where(m.Network.id!=net)):
        if other.status!='unavailable':
            other.status='unavailable';other.error='primary_source_switched_network'
            db.add(m.SyncEvent(network_id=other.id,at=end,status='unavailable',detail={'error':other.error}))
    old_snapshot=db.get(m.Snapshot,n.head_id) if n.head_id else None
    changed=old_snapshot is None or old_snapshot.state_hash!=state_hash
    previous=n.status
    old_parts={p.kind:p.component_hash for p in db.scalars(select(m.SnapshotPart).where(m.SnapshotPart.snapshot_id==n.head_id))} if n.head_id else {}
    changed_components=[k for k,v in body.items() if old_parts.get(k)!=digest(v)]
    epoch_changed=old_snapshot is not None and old_snapshot.epoch!=epoch
    snap=db.scalar(select(m.Snapshot).where(m.Snapshot.network_id==net,m.Snapshot.state_hash==state_hash))
    if not snap:
        snap=m.Snapshot(id=str(uuid4()),network_id=net,epoch=epoch,state_hash=state_hash,captured_at=start,last_seen=end,pinned=False)
        db.add(snap);db.flush()
        for kind,part in body.items():
            h=digest(part)
            if not db.get(m.Component,h):db.add(m.Component(hash=h,body=part,size_bytes=len(canonical(part).encode())));db.flush()
            db.add(m.SnapshotPart(snapshot_id=snap.id,kind=kind,component_hash=h))
        db.flush()
    else:snap.last_seen=end
    # Same state: only freshness and sampled counters are updated.
    if changed:inventory_update(db,inv,end)
    n.head_id=snap.id;n.epoch=epoch;n.last_seen=end;n.last_attempt=end;n.status='synchronized';n.error=None
    n.telemetry_status='available' if telemetry is not None else 'unavailable'
    if changed or previous!='synchronized':db.add(m.SyncEvent(network_id=net,at=end,status='synchronized',detail={'snapshot_id':snap.id,'changed':changed,'changed_components':changed_components,'epoch_changed':epoch_changed,'classification':'observed_state_change_not_policy_drift'}))
    if telemetry is not None:
        previous_sample=db.scalar(select(m.Telemetry).where(m.Telemetry.network_id==net,m.Telemetry.epoch==epoch).order_by(m.Telemetry.observed_at.desc()).limit(1))
        latest=previous_sample.observed_at if previous_sample else None
        if latest is None or (end-utc(latest)).total_seconds()>=float(os.getenv('TWIN_TELEMETRY_INTERVAL','60')):
            data=compact_counters(telemetry)
            if len(canonical(data).encode())<=int(os.getenv('TWIN_MAX_TELEMETRY_BYTES','262144')):
                if previous_sample:aggregate_counters(db,net,epoch,previous_sample,data,end)
                db.add(m.Telemetry(network_id=net,epoch=epoch,observed_at=end,counters=data))
            else:n.telemetry_status='budget_exceeded'
    db.flush();return snap.id,changed


def mark_failed(db,error):
    at=now()
    for n in db.scalars(select(m.Network).with_for_update()):
        if n.status!='unavailable' or n.error!=error:db.add(m.SyncEvent(network_id=n.id,at=at,status='unavailable',detail={'error':error}))
        n.status='unavailable';n.error=error;n.last_attempt=at;n.telemetry_status='unavailable'


def status(n):
    age=(now()-utc(n.last_seen)).total_seconds() if n.last_seen else None
    s=n.status
    if s=='synchronized' and (age is None or age>float(os.getenv('TWIN_MAX_AGE','60'))):s='stale'
    return {'network_id':n.id,'epoch':n.epoch,'snapshot_id':n.head_id,'status':s,'last_seen':n.last_seen,'last_attempt':n.last_attempt,'age_seconds':age,'error':n.error,'constraint_version':n.constraint_version,'telemetry_status':n.telemetry_status}


def prune(db,at=None):
    """No chained deltas. Never delete heads, pinned rows or experiment references."""
    at=at or now();counts={}
    hours=int(os.getenv('TWIN_TELEMETRY_RETENTION_HOURS','24')); days=int(os.getenv('TWIN_SNAPSHOT_RETENTION_DAYS','7'))
    counts['telemetry']=db.execute(delete(m.Telemetry).where(m.Telemetry.observed_at<at-timedelta(hours=hours))).rowcount
    counts['aggregates']=db.execute(delete(m.TelemetryAggregate).where(m.TelemetryAggregate.bucket<at-timedelta(days=int(os.getenv('TWIN_AGGREGATE_RETENTION_DAYS','30'))))).rowcount
    counts['events']=db.execute(delete(m.SyncEvent).where(m.SyncEvent.at<at-timedelta(days=days))).rowcount
    counts['validations']=db.execute(delete(m.ValidationRun).where(m.ValidationRun.status!='running',m.ValidationRun.created_at<at-timedelta(days=days))).rowcount
    counts['experiments']=db.execute(delete(m.Experiment).where(m.Experiment.pinned.is_(False),m.Experiment.status!='running',m.Experiment.created_at<at-timedelta(days=days))).rowcount
    for n in db.scalars(select(m.Network)):
        for model,col,cap in ((m.Telemetry,m.Telemetry.observed_at,int(os.getenv('TWIN_MAX_TELEMETRY_SAMPLES','1440'))),(m.SyncEvent,m.SyncEvent.at,2000)):
            ids=list(db.scalars(select(model.id).where(model.network_id==n.id).order_by(col.desc(),model.id.desc()).offset(cap)))
            if ids:db.execute(delete(model).where(model.id.in_(ids)))
        vids=list(db.scalars(select(m.ValidationRun.id).where(m.ValidationRun.network_id==n.id,m.ValidationRun.status!='running').order_by(m.ValidationRun.created_at.desc(),m.ValidationRun.id.desc()).offset(100)))
        if vids:counts['validations']+=db.execute(delete(m.ValidationRun).where(m.ValidationRun.id.in_(vids))).rowcount
        expids=list(db.scalars(select(m.Experiment.id).where(m.Experiment.network_id==n.id,m.Experiment.pinned.is_(False),m.Experiment.status!='running').order_by(m.Experiment.created_at.desc()).offset(100)))
        if expids:db.execute(delete(m.Experiment).where(m.Experiment.id.in_(expids)))
    db.flush()
    candidates=select(m.Snapshot).where(m.Snapshot.pinned.is_(False),m.Snapshot.id.not_in(select(m.Network.head_id).where(m.Network.head_id.is_not(None))),m.Snapshot.id.not_in(select(m.Experiment.snapshot_id)),m.Snapshot.id.not_in(select(m.ValidationRun.snapshot_id)))
    ids=set(db.scalars(candidates.with_only_columns(m.Snapshot.id).where(m.Snapshot.last_seen<at-timedelta(days=days))))
    for n in db.scalars(select(m.Network)):
        ids.update(db.scalars(candidates.with_only_columns(m.Snapshot.id).where(m.Snapshot.network_id==n.id).order_by(m.Snapshot.last_seen.desc()).offset(int(os.getenv('TWIN_MAX_SNAPSHOTS','500')))))
    counts['snapshots']=db.execute(delete(m.Snapshot).where(m.Snapshot.id.in_(ids))).rowcount if ids else 0
    db.flush()
    orphan=delete(m.Component).where(m.Component.hash.not_in(select(m.SnapshotPart.component_hash)))
    counts['components']=db.execute(orphan).rowcount
    # Global logical component byte budget; pinned/head/report references survive.
    budget=int(os.getenv('TWIN_COMPONENT_BUDGET_BYTES','134217728'))
    total=lambda:db.scalar(select(func.coalesce(func.sum(m.Component.size_bytes),0)))
    while total()>budget:
        oldest=list(db.scalars(candidates.with_only_columns(m.Snapshot.id).order_by(m.Snapshot.last_seen,m.Snapshot.id).limit(10)))
        if not oldest:break
        counts['snapshots']+=db.execute(delete(m.Snapshot).where(m.Snapshot.id.in_(oldest))).rowcount
        db.flush();counts['components']+=db.execute(orphan).rowcount
    counts['component_payload_bytes']=total();counts['budget_exceeded']=counts['component_payload_bytes']>budget
    # Historical entity identity only retained if still current or referenced by constraint revisions.
    protected=select(m.ConstraintTarget.entity_id)
    # Links reference endpoint identities; delete stale links first, then ports/hosts/switches only if safe.
    stale=select(m.Entity.id).where(m.Entity.present.is_(False),m.Entity.last_seen<at-timedelta(days=days),m.Entity.id.not_in(protected))
    db.execute(delete(m.Entity).where(m.Entity.id.in_(stale.where(m.Entity.kind=='link'))))
    db.flush()
    protected_links=select(m.Link.a_id).union(select(m.Link.b_id))
    # Keep a referenced port's parent and historical host attachment intact.
    used_ports=select(m.Attachment.port_id).union(select(m.Port.id).where(m.Port.id.in_(protected)))
    db.execute(delete(m.Entity).where(m.Entity.id.in_(stale.where(m.Entity.kind=='host',m.Entity.id.not_in(protected_links)))))
    db.flush()
    db.execute(delete(m.Entity).where(m.Entity.id.in_(stale.where(m.Entity.kind=='port',m.Entity.id.not_in(protected_links),m.Entity.id.not_in(used_ports)))))
    db.flush()
    db.execute(delete(m.Entity).where(m.Entity.id.in_(stale.where(m.Entity.kind=='switch',m.Entity.id.not_in(select(m.Port.switch_id))))))
    return counts


def get_topology(db,net):
    n=db.get(m.Network,net)
    if not n:raise KeyError('network_not_found')
    def entities(model):
        return db.execute(select(m.Entity,model).join(model,model.id==m.Entity.id).where(m.Entity.network_id==net,m.Entity.present.is_(True))).all()
    return {**status(n),'switches':[{'id':e.id,**r.details} for e,r in entities(m.Switch)],
        'hosts':[{'id':e.id,**r.details} for e,r in entities(m.Host)],
        'ports':[{'id':e.id,'switch_id':r.switch_id,**r.details} for e,r in entities(m.Port)],
        'links':[{'id':e.id,'a_id':r.a_id,'b_id':r.b_id,'up':r.up,**r.details} for e,r in entities(m.Link)],
        'host_attachments':[{'host_id':a.host_id,'port_id':a.port_id} for a in db.scalars(select(m.Attachment).join(m.Entity,m.Entity.id==m.Attachment.host_id).where(m.Entity.network_id==net,m.Entity.present.is_(True)))]}
