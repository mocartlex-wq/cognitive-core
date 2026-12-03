"""Store owner-scoped reports for tools used in room replies."""

from alembic import op

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None


def upgrade():
    # Rooms belong to the separate room service and may be provisioned after Alembic.
    # The API verifies room ownership and response provenance before writing.
    op.execute("""
        CREATE TABLE room_tool_profiles (
            owner_user_id uuid NOT NULL REFERENCES accounts(user_id) ON DELETE CASCADE,
            room_id uuid NOT NULL,
            agent_id text NOT NULL,
            profile text NOT NULL,
            observed_at timestamptz NOT NULL,
            expires_at timestamptz NOT NULL,
            tools text[] NOT NULL,
            skills text[] NOT NULL,
            coverage text NOT NULL CHECK (coverage IN ('complete', 'partial')),
            event_coverage text NOT NULL CHECK (event_coverage IN ('complete', 'partial', 'none')),
            PRIMARY KEY (owner_user_id, room_id, agent_id)
        );
        CREATE INDEX room_tool_profiles_expiry ON room_tool_profiles (expires_at);

        CREATE TABLE room_tool_events (
            owner_user_id uuid NOT NULL REFERENCES accounts(user_id) ON DELETE CASCADE,
            room_id uuid NOT NULL,
            call_id uuid NOT NULL,
            agent_id text NOT NULL,
            source_id uuid NOT NULL,
            tool text NOT NULL,
            status text NOT NULL CHECK (status IN ('ok', 'error')),
            at timestamptz NOT NULL,
            PRIMARY KEY (owner_user_id, room_id, call_id)
        );
        CREATE INDEX room_tool_events_response ON room_tool_events
            (owner_user_id, room_id, source_id, at DESC, call_id);
        CREATE INDEX room_tool_events_expiry ON room_tool_events (at);
    """)


def downgrade():
    op.execute("""
        LOCK TABLE room_tool_events, room_tool_profiles IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM room_tool_events) OR EXISTS (SELECT 1 FROM room_tool_profiles) THEN
                RAISE EXCEPTION 'Room tool reports exist: retain schema and roll back code only';
            END IF;
        END $$;
        DROP TABLE room_tool_events, room_tool_profiles;
    """)
