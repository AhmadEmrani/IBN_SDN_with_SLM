"""Bounded pre-deployment validation reports; no execution authority."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
revision='0002_validation_reports'
down_revision='0001_twin_foundation'
branch_labels=None
depends_on=None

def upgrade():
    j=sa.JSON().with_variant(postgresql.JSONB(),'postgresql')
    op.create_table('validation_runs',
        sa.Column('id',sa.String(36),primary_key=True),
        sa.Column('network_id',sa.String(64),sa.ForeignKey('networks.id'),nullable=False),
        sa.Column('snapshot_id',sa.String(36),sa.ForeignKey('snapshots.id'),nullable=False),
        sa.Column('created_at',sa.DateTime(timezone=True),nullable=False),
        sa.Column('completed_at',sa.DateTime(timezone=True),nullable=True),
        sa.Column('status',sa.String(32),nullable=False),
        sa.Column('request',j,nullable=False),sa.Column('context',j,nullable=False),
        sa.Column('result',j,nullable=True))
    for key in ('network_id','snapshot_id','created_at'):op.create_index('ix_validation_runs_'+key,'validation_runs',[key])

def downgrade():
    op.drop_table('validation_runs')
