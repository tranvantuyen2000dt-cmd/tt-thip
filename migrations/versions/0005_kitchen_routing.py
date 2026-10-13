"""Kitchen routing V1.

Revision ID: 0005_kitchen_routing
Revises: 0004_loss_investigation
"""
from alembic import op
import sqlalchemy as sa

revision='0005_kitchen_routing'
down_revision='0004_loss_investigation'
branch_labels=None
depends_on=None

def upgrade():
    op.create_table(
        'pos_kitchen_routing_settings',
        sa.Column('branch_id',sa.BigInteger(),sa.ForeignKey('branches.id',ondelete='CASCADE'),primary_key=True),
        sa.Column('enabled',sa.Boolean(),nullable=False,server_default=sa.text('false')),
        sa.Column('station1_name',sa.String(100),nullable=False,server_default='Bếp 1'),
        sa.Column('station1_active',sa.Boolean(),nullable=False,server_default=sa.text('true')),
        sa.Column('station2_name',sa.String(100),nullable=False,server_default='Bếp 2'),
        sa.Column('station2_active',sa.Boolean(),nullable=False,server_default=sa.text('true')),
        sa.Column('station3_name',sa.String(100),nullable=False,server_default='Bếp 3'),
        sa.Column('station3_active',sa.Boolean(),nullable=False,server_default=sa.text('true')),
        sa.Column('station4_name',sa.String(100),nullable=False,server_default='Bếp 4'),
        sa.Column('station4_active',sa.Boolean(),nullable=False,server_default=sa.text('true')),
        sa.Column('updated_by',sa.BigInteger(),sa.ForeignKey('users.id'),nullable=True),
        sa.Column('updated_at',sa.DateTime(timezone=True),nullable=False,server_default=sa.text('now()')),
    )
    op.execute('''
      INSERT INTO pos_kitchen_routing_settings(branch_id,enabled)
      SELECT id,false FROM branches
      ON CONFLICT (branch_id) DO NOTHING
    ''')

def downgrade():
    op.drop_table('pos_kitchen_routing_settings')
