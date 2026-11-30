"""Durable intent aggregate, immutable candidate, decision and timeline."""
from datetime import datetime, timezone
from sqlalchemy import DateTime, ForeignKey, String, Text, UniqueConstraint, Integer
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from app.infrastructure.database.session import Base


def now():
    return datetime.now(timezone.utc)


class IntentWorkflow(Base):
    __tablename__ = 'intent_workflows'
    __table_args__ = (UniqueConstraint('requester_id', 'request_key', name='uq_intent_request'),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    requester_id: Mapped[str] = mapped_column(String(128), nullable=False)
    request_key: Mapped[str] = mapped_column(String(160), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    original_text: Mapped[str] = mapped_column(Text, nullable=False)
    network_id: Mapped[str] = mapped_column(String(100), nullable=False)
    execution_mode: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    result: Mapped[dict | None] = mapped_column(JSONB)
    error_code: Mapped[str | None] = mapped_column(String(80))
    policy_id: Mapped[str | None] = mapped_column(String(64), ForeignKey('policies.id'))
    operation_id: Mapped[str | None] = mapped_column(String(36), ForeignKey('policy_operations.id'), unique=True)
    generation_token: Mapped[str | None] = mapped_column(String(36))
    generation_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now, nullable=False)


class IntentCandidate(Base):
    __tablename__ = 'intent_candidates'
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    intent_id: Mapped[str] = mapped_column(String(36), ForeignKey('intent_workflows.id'), unique=True, nullable=False)
    definition: Mapped[dict] = mapped_column(JSONB, nullable=False)
    candidate_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    preview: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, nullable=False)


class IntentApproval(Base):
    __tablename__ = 'intent_approvals'
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    candidate_id: Mapped[str] = mapped_column(String(36), ForeignKey('intent_candidates.id'), unique=True, nullable=False)
    candidate_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    operator_id: Mapped[str] = mapped_column(String(128), nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, nullable=False)


class IntentEvent(Base):
    __tablename__ = 'intent_events'
    __table_args__ = (UniqueConstraint('intent_id', 'sequence', name='uq_intent_event_sequence'),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    intent_id: Mapped[str] = mapped_column(String(36), ForeignKey('intent_workflows.id'), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    level: Mapped[str] = mapped_column(String(12), nullable=False)
    code: Mapped[str] = mapped_column(String(80), nullable=False)
    details: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, nullable=False)
