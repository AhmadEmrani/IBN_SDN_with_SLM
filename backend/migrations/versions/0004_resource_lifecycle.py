"""Persist meter/group identity and serialize physical DPID reservations."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0004_resource_lifecycle'
down_revision = '0003_v02_observation'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'resource_deployments',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('policy_id', sa.String(64), sa.ForeignKey('policies.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('revision_id', sa.String(36), sa.ForeignKey('policy_revisions.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('dpid', sa.BigInteger(), nullable=False),
        sa.Column('kind', sa.String(10), nullable=False),
        sa.Column('resource_id', sa.Integer(), nullable=False),
        sa.Column('resource_spec', JSONB(), nullable=False),
        sa.Column('resource_hash', sa.String(64), nullable=False),
        sa.Column('epoch', sa.BigInteger(), nullable=True),
        sa.Column('deployment_status', sa.String(20), nullable=False, server_default='unknown'),
        sa.Column('last_observed_at', sa.DateTime(timezone=True)),
        sa.Column('observed_snapshot', JSONB()),
        sa.UniqueConstraint('dpid', 'kind', 'resource_id', name='uq_resource_physical_id'),
        sa.UniqueConstraint('revision_id', name='uq_resource_revision'),
        sa.CheckConstraint("kind IN ('meter', 'group')", name='ck_resource_kind'),
        sa.CheckConstraint('resource_id BETWEEN 100 AND 999', name='ck_resource_id'),
    )
    op.create_index('ix_resource_policy', 'resource_deployments', ['policy_id'])
    # Duplicate physical reservations, if any, cause a transactional migration failure.
    op.create_index('uq_scope_physical_dpid', 'scope_reservations', ['dpid'], unique=True)


def downgrade():
    raise RuntimeError('Destructive downgrade intentionally disabled; restore a verified database backup.')
