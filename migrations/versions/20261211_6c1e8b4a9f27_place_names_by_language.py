"""places keep their name and address by language

- places.name_language / address_language: the language `name` / `address`
  are in (BCP-47), null when unknown.
- places.names / addresses: the name and address in every language Google
  has given us, {"en": ..., "ja": ...}.

Until now Google was only ever asked in English. So every Google-backed place
starts with what its cached answer holds under "en", and its own name and
address are marked English where they are still Google's (not retyped by
someone, not printed on a booking). No request is made here: a place gets its
native name the next time it is refreshed from Google, and from then on `name`
is the native one and the English one lives in `names`.

Downgrade drops the columns. A place already switched to its native name
keeps that name: put the English one back from `names` first if that matters.

Revision ID: 6c1e8b4a9f27
Revises: 2a6d4f8c1e53
Create Date: 2026-12-11 12:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '6c1e8b4a9f27'
down_revision: Union[str, None] = '2a6d4f8c1e53'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('places', sa.Column('name_language', sa.String(length=35), nullable=True))
    op.add_column('places', sa.Column('names', postgresql.JSONB(), nullable=True))
    op.add_column('places', sa.Column('address_language', sa.String(length=35), nullable=True))
    op.add_column('places', sa.Column('addresses', postgresql.JSONB(), nullable=True))
    op.execute(
        """
        UPDATE places
        SET names = jsonb_build_object(
                coalesce(google_data #>> '{displayName,languageCode}', 'en'),
                google_data #>> '{displayName,text}'
            ),
            name_language = CASE
                WHEN name = google_data #>> '{displayName,text}'
                THEN coalesce(google_data #>> '{displayName,languageCode}', 'en')
            END
        WHERE google_data #>> '{displayName,text}' IS NOT NULL
        """
    )
    op.execute(
        """
        UPDATE places
        SET addresses = jsonb_build_object('en', google_data ->> 'formattedAddress'),
            address_language = CASE
                WHEN address = google_data ->> 'formattedAddress' THEN 'en'
            END
        WHERE google_data ->> 'formattedAddress' IS NOT NULL
        """
    )


def downgrade() -> None:
    op.drop_column('places', 'addresses')
    op.drop_column('places', 'address_language')
    op.drop_column('places', 'names')
    op.drop_column('places', 'name_language')
