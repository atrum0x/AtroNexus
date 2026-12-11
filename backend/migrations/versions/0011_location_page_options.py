"""location page options and IFS error details

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-11 23:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0011'
down_revision: Union[str, Sequence[str], None] = '0010'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # The server default fills existing pages: they keep showing every step.
    op.add_column('capture_targets', sa.Column('name_only', sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column('capture_targets', sa.Column('return_url', sa.String(length=500), nullable=True))
    op.add_column('captures', sa.Column('writeback_detail', sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column('captures', 'writeback_detail')
    op.drop_column('capture_targets', 'return_url')
    op.drop_column('capture_targets', 'name_only')
