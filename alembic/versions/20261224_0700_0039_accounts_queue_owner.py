"""Bind a browser executor to an existing owner's task queue."""

from alembic import op

revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE accounts ADD COLUMN queue_owner_id uuid REFERENCES accounts(user_id)")
    op.execute("CREATE INDEX ix_accounts_queue_owner_id ON accounts(queue_owner_id)")


def downgrade():
    op.execute("DROP INDEX ix_accounts_queue_owner_id")
    op.execute("ALTER TABLE accounts DROP COLUMN queue_owner_id")
