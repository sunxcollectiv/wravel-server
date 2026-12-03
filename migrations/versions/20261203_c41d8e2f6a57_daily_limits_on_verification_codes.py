"""limit verification codes and failed tries per account per day

A code allows 5 tries, but a new one can be had every minute, which added
up to thousands of guesses a day at a 6-digit code. email_verifications now
counts codes sent and failed tries across codes, in a window that restarts
a day after it began.

Revision ID: c41d8e2f6a57
Revises: 7b3e5d9a1f20
Create Date: 2026-12-03 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'c41d8e2f6a57'
down_revision: Union[str, None] = '7b3e5d9a1f20'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Pending codes start a window now, counting the one already sent.
    op.add_column(
        'email_verifications',
        sa.Column('window_started_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.add_column(
        'email_verifications',
        sa.Column('codes_sent', sa.Integer(), nullable=False, server_default='1'),
    )
    op.add_column(
        'email_verifications',
        sa.Column('failed_tries', sa.Integer(), nullable=False, server_default='0'),
    )
    for column in ('window_started_at', 'codes_sent', 'failed_tries'):
        op.alter_column('email_verifications', column, server_default=None)
    op.execute('UPDATE email_verifications SET failed_tries = attempts')


def downgrade() -> None:
    for column in ('failed_tries', 'codes_sent', 'window_started_at'):
        op.drop_column('email_verifications', column)
