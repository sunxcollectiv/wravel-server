"""trip_members.seq: the order people were added in

created_at couldn't order a roster: the owner and everyone added with them
share one transaction's timestamp, so ties fell to random ids. Existing rows
are numbered by (created_at, id), the order they were listed in before; ties
among them keep that arbitrary order. New rows take the next number.

Revision ID: 7d2b9e4f1a83
Revises: 4c1e8b7a2d60
Create Date: 2026-12-15 19:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '7d2b9e4f1a83'
down_revision: Union[str, None] = '4c1e8b7a2d60'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('trip_members', sa.Column('seq', sa.BigInteger(), nullable=True))
    op.execute(
        """
        UPDATE trip_members SET seq = numbered.n
          FROM (SELECT id, row_number() OVER (ORDER BY created_at, id) AS n
                  FROM trip_members) AS numbered
         WHERE trip_members.id = numbered.id
        """
    )
    op.alter_column('trip_members', 'seq', nullable=False)
    next_seq = op.get_bind().scalar(sa.text("SELECT COALESCE(max(seq), 0) + 1 FROM trip_members"))
    op.execute(
        f"ALTER TABLE trip_members ALTER COLUMN seq"
        f" ADD GENERATED ALWAYS AS IDENTITY (START WITH {int(next_seq)})"
    )
    op.create_unique_constraint(op.f('uq_trip_members_seq'), 'trip_members', ['seq'])


def downgrade() -> None:
    op.drop_constraint(op.f('uq_trip_members_seq'), 'trip_members', type_='unique')
    op.drop_column('trip_members', 'seq')
