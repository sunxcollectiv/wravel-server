"""verify emails at registration, and reset forgotten passwords by email

- users.email_verified_at: when the account proved its email. Every
  existing account counts as verified (as of this migration): they
  registered before there was anything to verify.
- auth_email_verifications: the code last sent to each unverified account,
  and its daily counts of codes sent and failed tries.
- auth_password_resets: the reset link last sent to each account (its
  token's hash), and its daily count of links sent.

The "auth_" prefix keeps the account-security tables together.

Revision ID: 8e4c1a6d3b92
Revises: 4e8a1c2b7d90
Create Date: 2026-12-03 18:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '8e4c1a6d3b92'
down_revision: Union[str, None] = '4e8a1c2b7d90'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('users', sa.Column('email_verified_at', sa.DateTime(timezone=True), nullable=True))
    op.execute('UPDATE users SET email_verified_at = now()')

    op.create_table(
        'auth_email_verifications',
        sa.Column('user_id', sa.Uuid(), nullable=False),
        sa.Column('code_hash', sa.String(length=64), nullable=False),
        sa.Column('sent_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('window_started_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('codes_sent', sa.Integer(), nullable=False),
        sa.Column('failed_tries', sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ['user_id'], ['users.id'],
            name=op.f('fk_auth_email_verifications_user_id_users'), ondelete='CASCADE',
        ),
        sa.PrimaryKeyConstraint('user_id', name=op.f('pk_auth_email_verifications')),
    )

    op.create_table(
        'auth_password_resets',
        sa.Column('user_id', sa.Uuid(), nullable=False),
        sa.Column('token_hash', sa.String(length=64), nullable=False),
        sa.Column('sent_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('window_started_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('links_sent', sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ['user_id'], ['users.id'],
            name=op.f('fk_auth_password_resets_user_id_users'), ondelete='CASCADE',
        ),
        sa.PrimaryKeyConstraint('user_id', name=op.f('pk_auth_password_resets')),
        sa.UniqueConstraint('token_hash', name=op.f('uq_auth_password_resets_token_hash')),
    )


def downgrade() -> None:
    op.drop_table('auth_password_resets')
    op.drop_table('auth_email_verifications')
    op.drop_column('users', 'email_verified_at')
