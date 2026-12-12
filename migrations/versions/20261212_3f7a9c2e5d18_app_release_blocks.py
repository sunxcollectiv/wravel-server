"""a single app release can be blocked

- app_releases.blocked_reason: set, that exact version is turned away (426)
  whatever the cutoff, with this as the reason. Null for every existing row.

Revision ID: 3f7a9c2e5d18
Revises: 8b4d2e7f1c95
Create Date: 2026-12-12 10:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '3f7a9c2e5d18'
down_revision: Union[str, None] = '8b4d2e7f1c95'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('app_releases', sa.Column('blocked_reason', sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column('app_releases', 'blocked_reason')
