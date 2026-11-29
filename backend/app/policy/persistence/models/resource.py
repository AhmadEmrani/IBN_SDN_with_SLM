"""Immutable resource allocation per revision; observed state is mutable."""
from datetime import datetime
from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, String, UniqueConstraint, Index, CheckConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from app.infrastructure.database.session import Base


class ResourceDeployment(Base):
    __tablename__ = 'resource_deployments'
    __table_args__ = (
        UniqueConstraint('dpid', 'kind', 'resource_id', name='uq_resource_physical_id'),
        UniqueConstraint('revision_id', name='uq_resource_revision'),
        CheckConstraint("kind IN ('meter', 'group')", name='ck_resource_kind'),
        CheckConstraint('resource_id BETWEEN 100 AND 999', name='ck_resource_id'),
        Index('ix_resource_policy', 'policy_id'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    policy_id: Mapped[str] = mapped_column(String(64), ForeignKey('policies.id', ondelete='RESTRICT'), nullable=False)
    revision_id: Mapped[str] = mapped_column(String(36), ForeignKey('policy_revisions.id', ondelete='RESTRICT'), nullable=False)
    dpid: Mapped[int] = mapped_column(BigInteger, nullable=False)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    resource_id: Mapped[int] = mapped_column(Integer, nullable=False)
    resource_spec: Mapped[dict] = mapped_column(JSONB, nullable=False)
    resource_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    epoch: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    deployment_status: Mapped[str] = mapped_column(String(20), nullable=False, server_default='unknown')
    last_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    observed_snapshot: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
