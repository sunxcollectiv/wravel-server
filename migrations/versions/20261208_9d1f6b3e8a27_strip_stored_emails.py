"""strip the emails stored before forwarding was cut away

Emails used to be stored as Resend's whole retrieve payload: every header,
the attachment list, and the forwarders' notes, signatures and quoted headers
around the booking. New ones keep only the original message
(app.services.forwarded_mail). This cuts the ones already stored down the same
way, so no row keeps more than that.

Only the stored copy changes: items already imported from these emails stay as
they are. A row whose forwarding names no senders keeps the chain Claude read
when it was extracted (see `strip_stored_payload`).

Downgrade is a no-op: the cut-away parts are gone. Deploy dumps the database
before applying migrations; restore from that dump to get them back.

Revision ID: 9d1f6b3e8a27
Revises: 7c3e9a2f4d61
Create Date: 2026-12-08 15:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from app.services.forwarded_mail import strip_stored_payload

# revision identifiers, used by Alembic.
revision: str = '9d1f6b3e8a27'
down_revision: Union[str, None] = '7c3e9a2f4d61'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    # Only the old shape: Resend's payload carries its `id`; a stripped one doesn't.
    ids = bind.execute(sa.text("SELECT id FROM r_email WHERE raw ? 'id'")).scalars().all()
    update = sa.text("UPDATE r_email SET raw = :raw WHERE id = :id").bindparams(
        sa.bindparam('raw', type_=JSONB)
    )
    # One row at a time: a payload can be a few hundred KB of HTML.
    for row_id in ids:
        raw = bind.execute(sa.text("SELECT raw FROM r_email WHERE id = :id"), {'id': row_id}).scalar()
        stripped = strip_stored_payload(raw)
        if stripped is not None:
            bind.execute(update, {'id': row_id, 'raw': stripped})


def downgrade() -> None:
    pass
