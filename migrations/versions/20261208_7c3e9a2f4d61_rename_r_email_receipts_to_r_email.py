"""r_email_receipts becomes r_email, with its columns reordered

Postgres can't move a column, so the table is rebuilt: r_email is created
with its columns in reading order (ids and links, then what the email is,
then what we made of it, then timestamps), the rows are copied across, the
trip_items link is repointed, and r_email_receipts is dropped. Constraint and
index names follow the new table name (the naming convention bakes it in).
Nothing outside the database (the API, clients) sees table names or column
order.

Downgrade renames it back; the column order stays as it is.

Revision ID: 7c3e9a2f4d61
Revises: 5b2f7e9a1c38
Create Date: 2026-12-08 12:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '7c3e9a2f4d61'
down_revision: Union[str, None] = '5b2f7e9a1c38'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD, NEW = 'r_email_receipts', 'r_email'

COLUMNS = (
    'id, trip_id, user_id, resend_email_id, status, from_address, subject, message_id,'
    ' extracted, raw, failures, received_at, extracted_at, created_at, updated_at'
)
STATUSES = ('received', 'pending', 'processing', 'extracted', 'processed', 'rejected', 'ignored')
SOURCE_FK = 'fk_trip_items_source_email_receipt_id_{t}'


def _link_trip_items(table: str) -> None:
    op.create_foreign_key(
        SOURCE_FK.format(t=table), 'trip_items', table,
        ['source_email_receipt_id'], ['id'], ondelete='SET NULL',
    )


def upgrade() -> None:
    op.create_table(
        NEW,
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('trip_id', sa.Uuid(), nullable=True),
        sa.Column('user_id', sa.Uuid(), nullable=True),
        sa.Column('resend_email_id', sa.String(length=255), nullable=False),
        sa.Column(
            'status',
            sa.Enum(*STATUSES, name='email_receipt_status', native_enum=False, length=32),
            nullable=False,
        ),
        sa.Column('from_address', sa.String(length=320), nullable=True),
        sa.Column('subject', sa.String(length=1024), nullable=True),
        sa.Column('message_id', sa.String(length=998), nullable=True),
        sa.Column('extracted', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('raw', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            'failures', postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"), nullable=False,
        ),
        sa.Column('received_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('extracted_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint(
            'status IN (' + ', '.join(f"'{s}'" for s in STATUSES) + ')',
            name=op.f(f'ck_{NEW}_email_receipt_status'),
        ),
        sa.ForeignKeyConstraint(
            ['trip_id'], ['trips.id'], name=op.f(f'fk_{NEW}_trip_id_trips'), ondelete='SET NULL',
        ),
        sa.ForeignKeyConstraint(
            ['user_id'], ['users.id'], name=op.f(f'fk_{NEW}_user_id_users'), ondelete='CASCADE',
        ),
        sa.PrimaryKeyConstraint('id', name=op.f(f'pk_{NEW}')),
        sa.UniqueConstraint('resend_email_id', name=op.f(f'uq_{NEW}_resend_email_id')),
    )
    op.execute(f'INSERT INTO {NEW} ({COLUMNS}) SELECT {COLUMNS} FROM {OLD}')
    op.drop_constraint(SOURCE_FK.format(t=OLD), 'trip_items', type_='foreignkey')
    op.drop_table(OLD)
    _link_trip_items(NEW)
    op.create_index(op.f(f'ix_{NEW}_trip_id'), NEW, ['trip_id'], unique=False)
    op.create_index(op.f(f'ix_{NEW}_user_id'), NEW, ['user_id'], unique=False)


def downgrade() -> None:
    op.rename_table(NEW, OLD)
    for on, name in [
        (OLD, 'pk_{t}'),
        (OLD, 'uq_{t}_resend_email_id'),
        (OLD, 'ck_{t}_email_receipt_status'),
        (OLD, 'fk_{t}_trip_id_trips'),
        (OLD, 'fk_{t}_user_id_users'),
        ('trip_items', SOURCE_FK),
    ]:
        op.execute(
            f'ALTER TABLE {on} RENAME CONSTRAINT {name.format(t=NEW)} TO {name.format(t=OLD)}'
        )
    for name in ['ix_{t}_trip_id', 'ix_{t}_user_id']:
        op.execute(f'ALTER INDEX {name.format(t=NEW)} RENAME TO {name.format(t=OLD)}')
