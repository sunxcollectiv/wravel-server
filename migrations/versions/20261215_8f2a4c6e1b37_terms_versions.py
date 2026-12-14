"""terms and conditions, versioned by when each takes effect

- terms_versions: one row per version, in force from effective_at until the
  next one's. Whoever created their account at T agreed to the latest
  version with effective_at <= T, so nothing is stored per user.

Revision ID: 8f2a4c6e1b37
Revises: 3f7a9c2e5d18
Create Date: 2026-12-15 12:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '8f2a4c6e1b37'
down_revision: Union[str, None] = '3f7a9c2e5d18'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'terms_versions',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('effective_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('title', sa.String(length=200), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_terms_versions')),
        sa.UniqueConstraint('effective_at', name=op.f('uq_terms_versions_effective_at')),
    )


def downgrade() -> None:
    op.drop_table('terms_versions')
