"""Independent Twin persistence. SQL-friendly inventory plus immutable components."""
from datetime import datetime
from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, JSON, Index
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

J=JSON().with_variant(JSONB(),'postgresql')
class Base(DeclarativeBase):pass

class Network(Base):
    __tablename__='networks'
    id:Mapped[str]=mapped_column(String(64),primary_key=True)
    epoch:Mapped[str]=mapped_column(String(64))
    head_id:Mapped[str|None]=mapped_column(ForeignKey('snapshots.id',use_alter=True,name='fk_network_head'),nullable=True)
    last_seen:Mapped[datetime|None]=mapped_column(DateTime(timezone=True))
    last_attempt:Mapped[datetime]=mapped_column(DateTime(timezone=True))
    status:Mapped[str]=mapped_column(String(32))
    error:Mapped[str|None]=mapped_column(Text)
    constraint_version:Mapped[int]=mapped_column(Integer,default=0)
    telemetry_status:Mapped[str]=mapped_column(String(32),default='unknown')

class Entity(Base):
    __tablename__='entities'
    id:Mapped[str]=mapped_column(String(36),primary_key=True)
    network_id:Mapped[str]=mapped_column(ForeignKey('networks.id'),index=True)
    epoch:Mapped[str]=mapped_column(String(64))
    kind:Mapped[str]=mapped_column(String(16))
    identity:Mapped[str]=mapped_column(String(256))
    present:Mapped[bool]=mapped_column(Boolean,default=True)
    last_seen:Mapped[datetime]=mapped_column(DateTime(timezone=True))
    __table_args__=(UniqueConstraint('network_id','epoch','kind','identity'),)

class Switch(Base):
    __tablename__='switches'
    id:Mapped[str]=mapped_column(ForeignKey('entities.id',ondelete='CASCADE'),primary_key=True)
    dpid:Mapped[str]=mapped_column(String(20))
    name:Mapped[str]=mapped_column(String(64))
    details:Mapped[dict]=mapped_column(J)

class Host(Base):
    __tablename__='hosts'
    id:Mapped[str]=mapped_column(ForeignKey('entities.id',ondelete='CASCADE'),primary_key=True)
    name:Mapped[str]=mapped_column(String(64))
    ip:Mapped[str]=mapped_column(String(64))
    mac:Mapped[str]=mapped_column(String(17))
    details:Mapped[dict]=mapped_column(J)

class Port(Base):
    __tablename__='ports'
    id:Mapped[str]=mapped_column(ForeignKey('entities.id',ondelete='CASCADE'),primary_key=True)
    switch_id:Mapped[str]=mapped_column(ForeignKey('switches.id',ondelete='CASCADE'),index=True)
    number:Mapped[int]=mapped_column(Integer)
    name:Mapped[str]=mapped_column(String(64))
    up:Mapped[bool]=mapped_column(Boolean)
    details:Mapped[dict]=mapped_column(J)

class Attachment(Base):
    __tablename__='host_attachments'
    host_id:Mapped[str]=mapped_column(ForeignKey('hosts.id',ondelete='CASCADE'),primary_key=True)
    port_id:Mapped[str]=mapped_column(ForeignKey('ports.id',ondelete='CASCADE'),index=True)

class Link(Base):
    __tablename__='links'
    id:Mapped[str]=mapped_column(ForeignKey('entities.id',ondelete='CASCADE'),primary_key=True)
    a_id:Mapped[str]=mapped_column(ForeignKey('entities.id'),index=True)
    b_id:Mapped[str]=mapped_column(ForeignKey('entities.id'),index=True)
    bandwidth_mbps:Mapped[float|None]
    up:Mapped[bool]=mapped_column(Boolean)
    details:Mapped[dict]=mapped_column(J)

class Component(Base):
    __tablename__='state_components'
    hash:Mapped[str]=mapped_column(String(64),primary_key=True)
    body:Mapped[dict|list]=mapped_column(J)
    size_bytes:Mapped[int]=mapped_column(Integer)

class Snapshot(Base):
    __tablename__='snapshots'
    id:Mapped[str]=mapped_column(String(36),primary_key=True)
    network_id:Mapped[str]=mapped_column(ForeignKey('networks.id'),index=True)
    epoch:Mapped[str]=mapped_column(String(64))
    state_hash:Mapped[str]=mapped_column(String(64))
    captured_at:Mapped[datetime]=mapped_column(DateTime(timezone=True))
    last_seen:Mapped[datetime]=mapped_column(DateTime(timezone=True),index=True)
    pinned:Mapped[bool]=mapped_column(Boolean,default=False)
    __table_args__=(UniqueConstraint('network_id','state_hash'),)

class SnapshotPart(Base):
    __tablename__='snapshot_parts'
    snapshot_id:Mapped[str]=mapped_column(ForeignKey('snapshots.id',ondelete='CASCADE'),primary_key=True)
    kind:Mapped[str]=mapped_column(String(32),primary_key=True)
    component_hash:Mapped[str]=mapped_column(ForeignKey('state_components.hash'),index=True)

class SyncEvent(Base):
    __tablename__='sync_events'
    id:Mapped[int]=mapped_column(Integer,primary_key=True,autoincrement=True)
    network_id:Mapped[str]=mapped_column(ForeignKey('networks.id'),index=True)
    at:Mapped[datetime]=mapped_column(DateTime(timezone=True),index=True)
    status:Mapped[str]=mapped_column(String(32))
    detail:Mapped[dict]=mapped_column(J)

class Telemetry(Base):
    __tablename__='telemetry_samples'
    id:Mapped[int]=mapped_column(Integer,primary_key=True,autoincrement=True)
    network_id:Mapped[str]=mapped_column(ForeignKey('networks.id'),index=True)
    epoch:Mapped[str]=mapped_column(String(64))
    observed_at:Mapped[datetime]=mapped_column(DateTime(timezone=True),index=True)
    counters:Mapped[dict]=mapped_column(J)

class Constraint(Base):
    __tablename__='constraints'
    id:Mapped[str]=mapped_column(String(36),primary_key=True)
    network_id:Mapped[str]=mapped_column(ForeignKey('networks.id'),index=True)
    revision:Mapped[int]=mapped_column(Integer)
    name:Mapped[str]=mapped_column(String(120))
    kind:Mapped[str]=mapped_column(String(32))
    severity:Mapped[str]=mapped_column(String(16))
    enabled:Mapped[bool]=mapped_column(Boolean)

class ConstraintRevision(Base):
    __tablename__='constraint_revisions'
    id:Mapped[str]=mapped_column(String(36),primary_key=True)
    constraint_id:Mapped[str]=mapped_column(ForeignKey('constraints.id'),index=True)
    revision:Mapped[int]=mapped_column(Integer)
    created_at:Mapped[datetime]=mapped_column(DateTime(timezone=True))
    definition:Mapped[dict]=mapped_column(J)
    definition_hash:Mapped[str]=mapped_column(String(64))
    __table_args__=(UniqueConstraint('constraint_id','revision'),)

class ConstraintTarget(Base):
    __tablename__='constraint_targets'
    revision_id:Mapped[str]=mapped_column(ForeignKey('constraint_revisions.id',ondelete='CASCADE'),primary_key=True)
    role:Mapped[str]=mapped_column(String(32),primary_key=True)
    entity_id:Mapped[str]=mapped_column(ForeignKey('entities.id'),index=True)

class Experiment(Base):
    __tablename__='twin_experiments'
    id:Mapped[str]=mapped_column(String(36),primary_key=True)
    network_id:Mapped[str]=mapped_column(ForeignKey('networks.id'),index=True)
    snapshot_id:Mapped[str]=mapped_column(ForeignKey('snapshots.id'),index=True)
    created_at:Mapped[datetime]=mapped_column(DateTime(timezone=True),index=True)
    status:Mapped[str]=mapped_column(String(32))
    request:Mapped[dict]=mapped_column(J)
    result:Mapped[dict|None]=mapped_column(J)
    pinned:Mapped[bool]=mapped_column(Boolean,default=False)

class TelemetryAggregate(Base):
    __tablename__='telemetry_aggregates'
    network_id:Mapped[str]=mapped_column(ForeignKey('networks.id'),primary_key=True)
    epoch:Mapped[str]=mapped_column(String(64),primary_key=True)
    bucket:Mapped[datetime]=mapped_column(DateTime(timezone=True),primary_key=True)
    port_key:Mapped[str]=mapped_column(String(64),primary_key=True)
    rx_bytes:Mapped[str]=mapped_column(String(32))
    tx_bytes:Mapped[str]=mapped_column(String(32))
    seconds:Mapped[float]
    samples:Mapped[int]=mapped_column(Integer)

class ValidationRun(Base):
    """Immutable lab validation report; no authorization token is issued."""
    __tablename__='validation_runs'
    id:Mapped[str]=mapped_column(String(36),primary_key=True)
    network_id:Mapped[str]=mapped_column(ForeignKey('networks.id'),index=True)
    snapshot_id:Mapped[str]=mapped_column(ForeignKey('snapshots.id'),index=True)
    created_at:Mapped[datetime]=mapped_column(DateTime(timezone=True),index=True)
    completed_at:Mapped[datetime|None]=mapped_column(DateTime(timezone=True))
    status:Mapped[str]=mapped_column(String(32))
    request:Mapped[dict]=mapped_column(J)
    context:Mapped[dict]=mapped_column(J)
    result:Mapped[dict|None]=mapped_column(J)
