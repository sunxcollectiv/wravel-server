"""app releases and cutoffs

- app_releases: each store version of the iOS and Android apps, with what
  changed in it. Apps behind a release are shown its changes.
- app_cutoffs: per platform, the oldest version still served and why. Older
  apps are turned away (426). It points at a release, which can't be deleted
  while it does.

Both start empty: every version is served.

Revision ID: 8b4d2e7f1c95
Revises: 6c1e8b4a9f27
Create Date: 2026-12-11 20:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '8b4d2e7f1c95'
down_revision: Union[str, None] = '6c1e8b4a9f27'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_PLATFORMS = ('ios', 'android')
_PLATFORM_CHECK = "platform IN ('ios', 'android')"


def _platform() -> sa.Enum:
    return sa.Enum(*_PLATFORMS, name='app_platform', native_enum=False, length=32)


def upgrade() -> None:
    op.create_table(
        'app_releases',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('platform', _platform(), nullable=False),
        sa.Column('version', sa.String(length=20), nullable=False),
        sa.Column('released', sa.Date(), nullable=False),
        sa.Column('changes', postgresql.JSONB(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint(_PLATFORM_CHECK, name=op.f('ck_app_releases_app_platform')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_app_releases')),
        sa.UniqueConstraint('platform', 'version', name=op.f('uq_app_releases_platform')),
    )
    op.create_table(
        'app_cutoffs',
        sa.Column('platform', _platform(), nullable=False),
        sa.Column('minimum_version', sa.String(length=20), nullable=False),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(
            ['platform', 'minimum_version'], ['app_releases.platform', 'app_releases.version'],
            name='fk_app_cutoffs_minimum_version_app_releases', ondelete='RESTRICT',
        ),
        sa.CheckConstraint(_PLATFORM_CHECK, name=op.f('ck_app_cutoffs_app_platform')),
        sa.PrimaryKeyConstraint('platform', name=op.f('pk_app_cutoffs')),
    )


def downgrade() -> None:
    op.drop_table('app_cutoffs')
    op.drop_table('app_releases')
