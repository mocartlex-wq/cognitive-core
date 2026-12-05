"""Private weekly report revisions, including backups for an atomic restore."""

from alembic import op

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE IF NOT EXISTS weekly_report_revisions (
            owner_user_id uuid NOT NULL REFERENCES accounts(user_id),
            sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
            document bytea NOT NULL CHECK (octet_length(document) BETWEEN 1 AND 2097152),
            created_at timestamptz NOT NULL DEFAULT now(),
            active boolean NOT NULL DEFAULT false,
            PRIMARY KEY (owner_user_id, sha256)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_weekly_report_active
            ON weekly_report_revisions(active) WHERE active;
    """)


def downgrade():
    # A code rollback must retain the private HTML and all backups.
    pass
