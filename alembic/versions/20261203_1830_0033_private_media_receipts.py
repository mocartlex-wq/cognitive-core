"""Bind media reads to receipts issued by the upload endpoint."""

from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE media_upload_receipts (
            media_id text PRIMARY KEY,
            event_id uuid NOT NULL UNIQUE REFERENCES l1_raw_events(id) ON DELETE CASCADE,
            owner_user_id uuid REFERENCES accounts(user_id) ON DELETE CASCADE
        );

        -- Historical media uploads wrote L1 without a tenant column. Require
        -- the receipt shape and corroborate account ownership independently.
        -- Ambiguous IDs and receipts without verified provenance stay closed.
        WITH candidates AS (
            SELECT e.id, e.raw_payload->>'media_id' AS media_id, a.user_id,
                   count(*) OVER (PARTITION BY e.raw_payload->>'media_id') AS matches
            FROM l1_raw_events e
            LEFT JOIN accounts a ON a.deleted_at IS NULL AND (
                (e.raw_payload->>'user_id' = a.user_id::text
                 AND e.raw_payload->>'uploaded_by' = a.email)
                OR (e.source_agent = 'media_uploader_resumable'
                    AND e.raw_payload->>'uploader_email' = a.email)
            )
            WHERE e.domain = 'media_analysis' AND e.owner_user_id IS NULL
              AND e.raw_payload->>'media_id' ~ '^[0-9a-f]{32}$'
              AND e.raw_payload->>'kind' IN ('video', 'audio', 'image', 'document')
              AND e.raw_payload ? 'filename'
              AND (
                (a.user_id IS NOT NULL AND (
                    (a.is_admin AND e.source_agent IN ('media_uploader', 'media_uploader_resumable'))
                    OR EXISTS (SELECT 1 FROM agent_states s WHERE s.agent_id=e.source_agent
                               AND s.owner_user_id=a.user_id)
                ))
                OR (e.source_agent = 'media_uploader' AND e.raw_payload->>'user_id' = 'owner-key'
                    AND e.raw_payload->>'uploaded_by' = 'owner-key@cognitive-core')
                OR (e.source_agent = 'media_uploader_resumable'
                    AND e.raw_payload->>'uploader_email' = 'owner-key@cognitive-core')
              )
        )
        INSERT INTO media_upload_receipts (media_id, event_id, owner_user_id)
        SELECT media_id, id, user_id FROM candidates WHERE matches = 1;
    """)


def downgrade():
    op.execute("DROP TABLE media_upload_receipts")
