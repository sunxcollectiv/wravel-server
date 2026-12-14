"""terms and conditions, versioned by when each takes effect

- terms_versions: one row per version, in force from effective_at until the
  next one's. Whoever created their account at T agreed to the latest
  version with effective_at <= T, so nothing is stored per user.
- terms_versions_locked: a trigger that refuses to change or delete a
  version once it is in force, to put one in force in the past (with five
  minutes' slack, since the API reads its clock before the transaction
  starts), or to empty the table. The API refuses all of these first; this
  holds against SQL run by hand. Changing a version in force on purpose
  takes a migration that drops the trigger.

Revision ID: 8f2a4c6e1b37
Revises: 3f7a9c2e5d18
Create Date: 2026-12-15 12:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '8f2a4c6e1b37'
down_revision: Union[str, None] = '3f7a9c2e5d18'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'terms_versions',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('effective_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('title', sa.String(length=200), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_terms_versions')),
        sa.UniqueConstraint('effective_at', name=op.f('uq_terms_versions_effective_at')),
    )

    op.execute(
        """
        CREATE FUNCTION terms_versions_locked() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'TRUNCATE' THEN
                RAISE EXCEPTION 'terms_versions can''t be emptied: people agreed to them';
            END IF;
            IF TG_OP IN ('UPDATE', 'DELETE') THEN
                IF OLD.effective_at <= now() THEN
                    RAISE EXCEPTION 'terms version % is in force and can''t change', OLD.id
                        USING HINT = 'Publish a new version';
                END IF;
            END IF;
            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;
            IF NEW.effective_at < now() - interval '5 minutes' THEN
                RAISE EXCEPTION 'terms version % can''t take effect in the past', NEW.id;
            END IF;
            RETURN NEW;
        END
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER terms_versions_locked
        BEFORE INSERT OR UPDATE OR DELETE ON terms_versions
        FOR EACH ROW EXECUTE FUNCTION terms_versions_locked()
        """
    )
    op.execute(
        """
        CREATE TRIGGER terms_versions_not_emptied
        BEFORE TRUNCATE ON terms_versions
        FOR EACH STATEMENT EXECUTE FUNCTION terms_versions_locked()
        """
    )


def downgrade() -> None:
    op.drop_table('terms_versions')
    op.execute('DROP FUNCTION terms_versions_locked()')
