"""credit Wravel, not outbound, in saved Unsplash attribution links

The utm_source on a photographer link is the app's name, and it is baked into
the link when the photo is fetched, so renaming `unsplash_app_name` only reaches
photos fetched afterwards. This brings the saved links in line.

Revision ID: 3d9b61c07e42
Revises: e0f1a2b3c4d5
Create Date: 2026-12-01 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = '3d9b61c07e42'
down_revision: Union[str, None] = 'e0f1a2b3c4d5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _rename(old: str, new: str) -> None:
    # The links are built by _attribution_url (app/services/unsplash.py), which
    # always puts utm_source first.
    for table, column in (
        ('area_photos', 'attribution_url'),
        ('areas', 'default_photo_attribution_url'),
    ):
        op.execute(
            f"UPDATE {table} SET {column} = "
            f"replace({column}, '?utm_source={old}&', '?utm_source={new}&') "
            f"WHERE {column} LIKE 'https://unsplash.com/%?utm\\_source={old}&%'"
        )


def upgrade() -> None:
    _rename('outbound', 'Wravel')


def downgrade() -> None:
    _rename('Wravel', 'outbound')
