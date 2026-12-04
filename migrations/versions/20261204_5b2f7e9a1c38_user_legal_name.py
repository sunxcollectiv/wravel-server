"""users get a legal name: first, middle and last, as on their passport

- users.first_name / middle_name / last_name: all optional, next to
  display_name (what they go by in the app), which stays as it is.
  Existing accounts start with their display name as their first name, to
  be corrected by hand.

Revision ID: 5b2f7e9a1c38
Revises: 8e4c1a6d3b92
Create Date: 2026-12-04 12:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '5b2f7e9a1c38'
down_revision: Union[str, None] = '8e4c1a6d3b92'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('users', sa.Column('first_name', sa.String(length=120), nullable=True))
    op.add_column('users', sa.Column('middle_name', sa.String(length=120), nullable=True))
    op.add_column('users', sa.Column('last_name', sa.String(length=120), nullable=True))
    op.execute('UPDATE users SET first_name = display_name')


def downgrade() -> None:
    op.drop_column('users', 'last_name')
    op.drop_column('users', 'middle_name')
    op.drop_column('users', 'first_name')
