"""trips.locks_at: when a trip locks

24 hours into day 1, read in the trip's own zone: day 1's first zone, else the
zone of its place, else UTC-12. Never later than the moment the last day ends
(read the same way). Kept in step by app.services.trip_lock from then on; the
backfill below is the same rule in SQL. Postgres reads Etc/GMT+12 from the tz
database, so it is UTC-12 here too.

Revision ID: 4c1e8b7a2d60
Revises: e56e77c1f00c
Create Date: 2026-12-15 18:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '4c1e8b7a2d60'
down_revision: Union[str, None] = 'e56e77c1f00c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _zone(on: str) -> str:
    """The zone the trip's day `on` is read in."""
    return f"""
        COALESCE(
            (SELECT COALESCE(d.timezones[1], NULLIF(p.timezone, ''))
               FROM trip_days d LEFT JOIN places p ON p.id = d.place_id
              WHERE d.trip_id = trips.id AND d.date = {on}),
            'Etc/GMT+12'
        )"""


def upgrade() -> None:
    op.add_column('trips', sa.Column('locks_at', sa.DateTime(timezone=True), nullable=True))
    op.execute(
        f"""
        UPDATE trips SET locks_at = LEAST(
            (start_date::timestamp AT TIME ZONE {_zone('trips.start_date')}) + interval '24 hours',
            ((end_date + 1)::timestamp AT TIME ZONE {_zone('trips.end_date')})
        )
        """
    )
    op.alter_column('trips', 'locks_at', nullable=False)
    op.create_index(op.f('ix_trips_locks_at'), 'trips', ['locks_at'])


def downgrade() -> None:
    op.drop_index(op.f('ix_trips_locks_at'), table_name='trips')
    op.drop_column('trips', 'locks_at')
