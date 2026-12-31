"""Typed database-driven constraints. Stage 7 manages definitions; Stage 8 evaluates."""
from typing import Annotated, Literal
from uuid import UUID, uuid4
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from digital_twin import models as m
from digital_twin.canonical import digest
from digital_twin.collector import now
from digital_twin.store import status

class Strict(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)

class Traffic(Strict):
    source:str
    destination:str
    protocol:Literal['tcp','udp','icmp','any']='tcp'
    direction:Literal['unidirectional','bidirectional']='unidirectional'
    source_ports:list[Annotated[int,Field(ge=1,le=65535)]]|None=None
    destination_ports:list[Annotated[int,Field(ge=1,le=65535)]]|None=None
    @model_validator(mode='after')
    def check(self):
        if self.source==self.destination:raise ValueError('distinct_hosts_required')
        for ports in (self.source_ports,self.destination_ports):
            if ports is not None and (not 1<=len(ports)<=16 or len(set(ports))!=len(ports) or self.protocol not in ('tcp','udp')):raise ValueError('invalid_transport_ports')
        return self

class Reachability(Strict):
    type:Literal['reachability']
    traffic:Traffic
    expected:Literal['reachable','blocked']

class Throughput(Strict):
    type:Literal['minimum_throughput','maximum_throughput']
    traffic:Traffic
    threshold_mbps:float=Field(gt=0,le=10000)
    offered_mbps:float=Field(gt=0,le=10000)
    duration_seconds:int=Field(default=10,ge=3,le=60)
    @model_validator(mode='after')
    def check(self):
        if self.traffic.protocol not in ('tcp','udp') or self.offered_mbps<=self.threshold_mbps:raise ValueError('throughput_requires_transport_and_sufficient_load')
        return self

class ResourceIntegrity(Strict):
    type:Literal['resource_integrity']
    switch:str

class LinkUtilization(Strict):
    type:Literal['link_utilization']
    link:str
    maximum_percent:float=Field(gt=0,le=100)
    direction:Literal['a_to_b','b_to_a','both']='both'
    # Evaluation needs an explicit workload profile in Stage 8; no invented traffic.

class Path(Strict):
    type:Literal['required_path','forbidden_path']
    traffic:Traffic
    target:str
    target_kind:Literal['switch','link','port']

class Distribution(Strict):
    type:Literal['group_distribution']
    switch:str
    traffic:Traffic
    ports:list[str]=Field(min_length=2,max_length=16)
    weights:list[Annotated[int,Field(ge=1,le=65535)]]=Field(min_length=2,max_length=16)
    tolerance_percentage_points:float=Field(gt=0,le=50)
    @model_validator(mode='after')
    def check(self):
        if len(self.ports)!=len(self.weights) or len(set(self.ports))!=len(self.ports):raise ValueError('invalid_distribution_targets')
        return self

Spec=Annotated[Reachability|Throughput|ResourceIntegrity|LinkUtilization|Path|Distribution,Field(discriminator='type')]
class Definition(Strict):
    network_id:str=Field(min_length=1,max_length=64)
    name:str=Field(min_length=1,max_length=120)
    severity:Literal['error','warning']
    enabled:bool=True
    spec:Spec


def targets(spec):
    out=[]
    if hasattr(spec,'traffic'):
        out.extend([('source','host',spec.traffic.source),('destination','host',spec.traffic.destination)])
    if isinstance(spec,(ResourceIntegrity,Distribution)):out.append(('switch','switch',spec.switch))
    if isinstance(spec,LinkUtilization):out.append(('link','link',spec.link))
    if isinstance(spec,Path):out.append(('path_target',spec.target_kind,spec.target))
    if isinstance(spec,Distribution):out.extend((f'port_{i}','port',p) for i,p in enumerate(spec.ports))
    return out


def catalog():
    return {'schema_version':'1.0','evaluation_available':False,'validation_available':True,'evaluation_mode':'on_demand_validation_only','enforcement_available':False,'definition_schema':Definition.model_json_schema(),
            'types':[{'type':k,'target_kinds':v,'evaluation_status':'bounded_validation_available'} for k,v in {
            'reachability':['host','host'],'minimum_throughput':['host','host'],'maximum_throughput':['host','host'],
            'resource_integrity':['switch'],'link_utilization':['link'],'required_path':['host','host','switch|link|port'],
            'forbidden_path':['host','host','switch|link|port'],'group_distribution':['switch','host','host','port[]']}.items()]}


def view(db,row):
    rev=db.scalar(select(m.ConstraintRevision).where(m.ConstraintRevision.constraint_id==row.id,m.ConstraintRevision.revision==row.revision))
    target_rows=db.scalars(select(m.ConstraintTarget).where(m.ConstraintTarget.revision_id==rev.id)).all()
    n=db.get(m.Network,row.network_id)
    current=all((e:=db.get(m.Entity,t.entity_id)) is not None and e.present and e.epoch==n.epoch for t in target_rows)
    return {'id':row.id,'revision':row.revision,'revision_id':rev.id,'definition_hash':rev.definition_hash,'definition':rev.definition,
            'target_status':'current' if current and status(n)['status']=='synchronized' else 'unknown', 'evaluation_status':'not_evaluated_stage7'}


def save(db,definition,*,cid=None,expected_revision=None):
    n=db.get(m.Network,definition.network_id,with_for_update=True)
    if not n:raise KeyError('network_not_found')
    row=db.get(m.Constraint,cid,with_for_update=True) if cid else None
    if cid and (row is None or row.network_id!=n.id):raise KeyError('constraint_not_found')
    if row and expected_revision!=row.revision:raise RuntimeError('constraint_revision_conflict')
    if definition.enabled and status(n)['status']!='synchronized':raise RuntimeError('fresh_topology_required')
    if definition.enabled and isinstance(definition.spec,Throughput):
        spec=definition.spec
        if spec.duration_seconds>15 or spec.offered_mbps>100:
            raise ValueError('throughput_outside_worker_budget')
        if any(len(ports or [])>1 for ports in (spec.traffic.source_ports,spec.traffic.destination_ports)):
            raise ValueError('throughput_requires_single_port_per_direction')
    ts=targets(definition.spec)
    for role,kind,eid in ts:
        try:UUID(eid)
        except ValueError:raise ValueError('target_requires_entity_id')
        e=db.get(m.Entity,eid)
        if not e or e.network_id!=n.id or e.kind!=kind:raise ValueError('invalid_constraint_target:'+role)
        if definition.enabled and (not e.present or e.epoch!=n.epoch):raise ValueError('stale_constraint_target:'+role)
    if isinstance(definition.spec,Distribution):
        if any(db.get(m.Port,p).switch_id!=definition.spec.switch for p in definition.spec.ports):raise ValueError('port_not_on_selected_switch')
    data=definition.model_dump(mode='json');h=digest(data)
    if row:
        previous=view(db,row)
        if previous['definition_hash']==h:return previous
        row.revision+=1;row.name=definition.name;row.kind=definition.spec.type;row.severity=definition.severity;row.enabled=definition.enabled
    else:
        row=m.Constraint(id=str(uuid4()),network_id=n.id,revision=1,name=definition.name,kind=definition.spec.type,severity=definition.severity,enabled=definition.enabled);db.add(row)
    db.flush()
    rev=m.ConstraintRevision(id=str(uuid4()),constraint_id=row.id,revision=row.revision,created_at=now(),definition=data,definition_hash=h);db.add(rev);db.flush()
    for role,kind,eid in ts:db.add(m.ConstraintTarget(revision_id=rev.id,role=role,entity_id=eid))
    n.constraint_version+=1;db.flush();return view(db,row)


def profile(db,net):
    n=db.get(m.Network,net)
    if not n:raise KeyError('network_not_found')
    rows=[view(db,r) for r in db.scalars(select(m.Constraint).where(m.Constraint.network_id==net,m.Constraint.enabled.is_(True)).order_by(m.Constraint.id))]
    return {'network_id':net,'version':n.constraint_version,'hash':digest([r['definition_hash'] for r in rows]),'constraints':rows,'evaluation_status':'not_evaluated_stage7'}
