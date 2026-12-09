"""Store the owner's assistant labels independently from L1 and agent keys."""

from alembic import op

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE IF NOT EXISTS owner_memory_assistants (
            owner_user_id uuid NOT NULL REFERENCES accounts(user_id) ON DELETE CASCADE,
            id uuid NOT NULL DEFAULT gen_random_uuid(),
            name text NOT NULL CHECK (char_length(btrim(name)) BETWEEN 1 AND 100),
            PRIMARY KEY (owner_user_id, id)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS owner_memory_assistants_name
            ON owner_memory_assistants (owner_user_id, lower(name));

        CREATE TABLE IF NOT EXISTS owner_memory_assistant_chats (
            owner_user_id uuid NOT NULL,
            source_agent varchar(64) NOT NULL,
            chat_id text NOT NULL CHECK (char_length(chat_id) BETWEEN 1 AND 200),
            assistant_id uuid NOT NULL,
            PRIMARY KEY (owner_user_id, source_agent, chat_id),
            FOREIGN KEY (owner_user_id, assistant_id)
                REFERENCES owner_memory_assistants (owner_user_id, id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS owner_memory_assistant_chats_assistant
            ON owner_memory_assistant_chats (owner_user_id, assistant_id);
    """)


def downgrade():
    # Keep private names and chat links on application rollback.
    pass
