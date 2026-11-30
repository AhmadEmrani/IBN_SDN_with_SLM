"""Persist workflow, exact candidate, operator decision and event timeline."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0005_intent_workflow'
down_revision = '0004_resource_lifecycle'
branch_labels = None
depends_on = None


def upgrade():
    def string(name, length, **kw):
        return sa.Column(name, sa.String(length), **kw)
    def stamp(name, nullable=False):
        return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)
    def fk(name, length, target, **kw):
        return sa.Column(name, sa.String(length), sa.ForeignKey(target), **kw)
    op.create_table('intent_workflows', string('id', 36, primary_key=True),
        string('requester_id', 128, nullable=False), string('request_key', 160, nullable=False),
        string('request_hash', 64, nullable=False), sa.Column('original_text', sa.Text(), nullable=False),
        string('network_id', 100, nullable=False), string('execution_mode', 24, nullable=False),
        string('status', 32, nullable=False), sa.Column('result', JSONB()), string('error_code', 80),
        fk('policy_id', 64, 'policies.id'), fk('operation_id', 36, 'policy_operations.id', unique=True),
        string('generation_token', 36), stamp('generation_until', True), stamp('created_at'), stamp('updated_at'),
        sa.UniqueConstraint('requester_id', 'request_key', name='uq_intent_request'))
    op.create_table('intent_candidates', string('id', 36, primary_key=True),
        fk('intent_id', 36, 'intent_workflows.id', unique=True, nullable=False),
        sa.Column('definition', JSONB(), nullable=False), string('candidate_hash', 64, nullable=False),
        sa.Column('preview', JSONB(), nullable=False), stamp('created_at'))
    op.create_table('intent_approvals', string('id', 36, primary_key=True),
        fk('candidate_id', 36, 'intent_candidates.id', unique=True, nullable=False),
        string('candidate_hash', 64, nullable=False), string('operator_id', 128, nullable=False),
        string('decision', 16, nullable=False), stamp('decided_at'))
    op.create_table('intent_events', string('id', 36, primary_key=True),
        fk('intent_id', 36, 'intent_workflows.id', nullable=False),
        sa.Column('sequence', sa.Integer(), nullable=False), string('level', 12, nullable=False),
        string('code', 80, nullable=False), sa.Column('details', JSONB(), nullable=False), stamp('created_at'),
        sa.UniqueConstraint('intent_id', 'sequence', name='uq_intent_event_sequence'))


def downgrade():
    raise RuntimeError('Restore a verified backup; destructive downgrade disabled.')
