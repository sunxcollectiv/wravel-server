"""verify email addresses before an account can log in

users.email_verified_at, and email_verifications for the code last sent to
each unverified account. Every existing account counts as verified (as of
this migration): they registered before there was anything to verify.

Revision ID: 7b3e5d9a1f20
Revises: 4e8a1c2b7d90
Create Date: 2026-12-02 12:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '7b3e5d9a1f20'
down_revision: Union[str, None] = '4e8a1c2b7d90'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('users', sa.Column('email_verified_at', sa.DateTime(timezone=True), nullable=True))
    op.execute('UPDATE users SET email_verified_at = now()')
    op.create_table(
        'email_verifications',
        sa.Column('user_id', sa.Uuid(), nullable=False),
        sa.Column('code_hash', sa.String(length=64), nullable=False),
        sa.Column('sent_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ['user_id'], ['users.id'],
            name=op.f('fk_email_verifications_user_id_users'), ondelete='CASCADE',
        ),
        sa.PrimaryKeyConstraint('user_id', name=op.f('pk_email_verifications')),
    )


def downgrade() -> None:
    op.drop_table('email_verifications')
    op.drop_column('users', 'email_verified_at')
