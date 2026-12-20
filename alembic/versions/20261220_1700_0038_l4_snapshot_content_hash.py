"""Separate L4 change detection from whole-object integrity."""

from alembic import op

revision = "0038"
down_revision = "0037"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE l4_snapshots ADD COLUMN l3_content_hash varchar(64)")


def downgrade():
    op.execute("ALTER TABLE l4_snapshots DROP COLUMN l3_content_hash")
