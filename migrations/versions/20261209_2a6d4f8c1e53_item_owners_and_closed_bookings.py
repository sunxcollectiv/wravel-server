"""item owners, lodging and transit are never open, and no leftover "optional"

Two changes for the new item privileges, and one clean-up.

Items get owners (`trip_item_owners`, by trip member): the people who may
delete an item and change its visibility. Each existing item goes to whoever
added it, if they're still on its trip with an account. Otherwise to the
participant with an account who has been on it longest. An item with neither
(its people have no accounts) goes to the trip's organizers, so there's always
someone who can tidy it away.

Only an activity can be open to the whole trip now. Every open stay and
transit becomes closed, and a check constraint keeps it that way.

The clean-up: `requirement` is cleared wherever it says `optional`. Group items
had to carry a requirement until 6f7a8b9c0d1e, and `optional` was what they
were given when nobody chose; no client sends it now, so every one of them is
that leftover and not a choice. `mandatory` and `recommended` are kept.

Downgrade drops the owners and the constraint. It can't tell which stays and
transits used to be open, or which items said `optional`, so those stay as
upgraded. Deploy dumps the database
before applying migrations; restore from that dump to get them back.

Revision ID: 2a6d4f8c1e53
Revises: 9d1f6b3e8a27
Create Date: 2026-12-09 12:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '2a6d4f8c1e53'
down_revision: Union[str, None] = '9d1f6b3e8a27'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'trip_item_owners',
        sa.Column('item_id', sa.Uuid(), nullable=False),
        sa.Column('member_id', sa.Uuid(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['item_id'], ['trip_items.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['member_id'], ['trip_members.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('item_id', 'member_id'),
    )
    op.create_index(op.f('ix_trip_item_owners_member_id'), 'trip_item_owners', ['member_id'])

    # Whoever added it, when they're still on its trip.
    op.execute(
        """
        INSERT INTO trip_item_owners (item_id, member_id)
        SELECT i.id, m.id
        FROM trip_items i
        JOIN trip_members m ON m.trip_id = i.trip_id AND m.user_id = i.created_by_id
        """
    )
    # Failing that, the participant with an account who has been on it longest.
    op.execute(
        """
        INSERT INTO trip_item_owners (item_id, member_id)
        SELECT DISTINCT ON (p.item_id) p.item_id, p.member_id
        FROM trip_item_participants p
        JOIN trip_members m ON m.id = p.member_id AND m.user_id IS NOT NULL
        WHERE NOT EXISTS (SELECT 1 FROM trip_item_owners o WHERE o.item_id = p.item_id)
        ORDER BY p.item_id, p.created_at, p.member_id
        """
    )
    # Failing that too, the trip's organizers: nobody with an account has a
    # claim on it, and someone has to be able to remove it.
    op.execute(
        """
        INSERT INTO trip_item_owners (item_id, member_id)
        SELECT i.id, m.id
        FROM trip_items i
        JOIN trip_members m
          ON m.trip_id = i.trip_id AND m.role = 'organizer' AND m.user_id IS NOT NULL
        WHERE NOT EXISTS (SELECT 1 FROM trip_item_owners o WHERE o.item_id = i.id)
        """
    )

    op.execute(
        "UPDATE trip_items SET visibility = 'closed'"
        " WHERE visibility = 'open' AND kind IN ('lodging', 'transit')"
    )
    op.execute("UPDATE trip_items SET requirement = NULL WHERE requirement = 'optional'")
    op.create_check_constraint(
        'open_only_activity', 'trip_items', "kind = 'activity' OR visibility <> 'open'"
    )


def downgrade() -> None:
    op.drop_constraint('open_only_activity', 'trip_items', type_='check')
    op.drop_index(op.f('ix_trip_item_owners_member_id'), table_name='trip_item_owners')
    op.drop_table('trip_item_owners')
