"""delete a user's forwarded emails with their account

r_email_receipts.user_id was SET NULL, which kept a deleted user's booking
emails and made them look like ignored mail (no sender matched). CASCADE
deletes them with the account instead, as r_images already does for
screenshots. Items imported from them stay (their link is SET NULL).

Revision ID: 4e8a1c2b7d90
Revises: 3d9b61c07e42
Create Date: 2026-12-02 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = '4e8a1c2b7d90'
down_revision: Union[str, None] = '3d9b61c07e42'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

FK = 'fk_r_email_receipts_user_id_users'


def _user_fk(ondelete: str) -> None:
    op.drop_constraint(FK, 'r_email_receipts', type_='foreignkey')
    op.create_foreign_key(
        FK, 'r_email_receipts', 'users', ['user_id'], ['id'], ondelete=ondelete
    )


def upgrade() -> None:
    _user_fk('CASCADE')


def downgrade() -> None:
    _user_fk('SET NULL')
