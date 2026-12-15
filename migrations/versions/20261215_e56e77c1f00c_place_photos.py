"""photos of places that we hold ourselves

- place_photos: several per place, each a JPEG stored inline with where it came
  from (source_type; source_url when that is external) and when it was uploaded
  (created_at). The one marked is_cover is what the apps show for the place,
  ahead of Google's.

Starts empty: every place keeps showing Google's photo until a cover is picked.

Revision ID: e56e77c1f00c
Revises: 8f2a4c6e1b37
Create Date: 2026-12-15 12:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'e56e77c1f00c'
down_revision: Union[str, None] = '8f2a4c6e1b37'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_SOURCES = ('external', 'internal', 'user_upload')


def upgrade() -> None:
    op.create_table(
        'place_photos',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('place_id', sa.Uuid(), nullable=False),
        sa.Column('data', sa.LargeBinary(), nullable=False),
        sa.Column('content_type', sa.String(length=100), nullable=False),
        sa.Column('byte_size', sa.Integer(), nullable=False),
        sa.Column('width', sa.Integer(), nullable=False),
        sa.Column('height', sa.Integer(), nullable=False),
        sa.Column('sha256', sa.String(length=64), nullable=False),
        sa.Column(
            'source_type',
            sa.Enum(*_SOURCES, name='place_photo_source', native_enum=False, length=32),
            nullable=False,
        ),
        sa.Column('source_url', sa.String(length=2048), nullable=True),
        sa.Column('uploaded_by_id', sa.Uuid(), nullable=True),
        sa.Column('attribution', sa.String(length=500), nullable=True),
        sa.Column('note', sa.Text(), nullable=True),
        sa.Column('is_cover', sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint(
            "source_type IN ('external', 'internal', 'user_upload')",
            name=op.f('ck_place_photos_place_photo_source'),
        ),
        sa.CheckConstraint(
            "(source_type = 'external') = (source_url IS NOT NULL)",
            name=op.f('ck_place_photos_source_url_for_external'),
        ),
        sa.ForeignKeyConstraint(
            ['place_id'], ['places.id'],
            name=op.f('fk_place_photos_place_id_places'), ondelete='CASCADE',
        ),
        sa.ForeignKeyConstraint(
            ['uploaded_by_id'], ['users.id'],
            name=op.f('fk_place_photos_uploaded_by_id_users'), ondelete='SET NULL',
        ),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_place_photos')),
        sa.UniqueConstraint('place_id', 'sha256', name='uq_place_photos_place_id_sha256'),
    )
    op.create_index(op.f('ix_place_photos_place_id'), 'place_photos', ['place_id'])
    op.create_index(
        'uq_place_photos_cover', 'place_photos', ['place_id'],
        unique=True, postgresql_where=sa.text('is_cover'),
    )


def downgrade() -> None:
    op.drop_table('place_photos')
