"""add areas geo columns

Where an area is on the map, from Google: a center, a viewport and the Google
place id, plus when they were fetched (Google's 30-day caching limit applies
to the coordinates). Place search uses them to prefer results inside a trip's
areas when nothing on the itinerary says more precisely where the user is.

Revision ID: e0f1a2b3c4d5
Revises: d9e0f1a2b3c4
Create Date: 2026-11-25 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'e0f1a2b3c4d5'
down_revision: Union[str, None] = 'd9e0f1a2b3c4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('areas', sa.Column('latitude', sa.Float(), nullable=True))
    op.add_column('areas', sa.Column('longitude', sa.Float(), nullable=True))
    op.add_column(
        'areas', sa.Column('viewport', postgresql.JSONB(astext_type=sa.Text()), nullable=True)
    )
    op.add_column('areas', sa.Column('google_place_id', sa.String(length=255), nullable=True))
    op.add_column(
        'areas', sa.Column('geo_fetched_at', sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column('areas', 'geo_fetched_at')
    op.drop_column('areas', 'google_place_id')
    op.drop_column('areas', 'viewport')
    op.drop_column('areas', 'longitude')
    op.drop_column('areas', 'latitude')
