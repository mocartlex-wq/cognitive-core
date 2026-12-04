"""Personal room archives and delivery to a bound room participant."""

from alembic import op

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None


def upgrade():
    # Rooms may be initialized after Alembic. Each API operation verifies the
    # room and its owner before changing state.
    op.execute("""
        CREATE TABLE room_personal_archive (
            user_id uuid NOT NULL REFERENCES accounts(user_id) ON DELETE CASCADE,
            room_id uuid NOT NULL,
            archived_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (user_id, room_id)
        );

        CREATE TABLE room_bound_routes (
            room_id uuid NOT NULL,
            route_id text NOT NULL,
            transport_agent_id text NOT NULL,
            display_name text NOT NULL,
            token_sha256 char(64) NOT NULL,
            PRIMARY KEY (room_id, route_id)
        );

        CREATE TABLE room_bound_deliveries (
            delivery_id uuid PRIMARY KEY,
            room_id uuid NOT NULL,
            route_id text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            claimed_at timestamptz,
            reply_message_id uuid UNIQUE,
            FOREIGN KEY (room_id, route_id) REFERENCES room_bound_routes(room_id, route_id)
                ON DELETE CASCADE
        );
        CREATE INDEX ix_room_bound_pending ON room_bound_deliveries(room_id, route_id, created_at, delivery_id)
            WHERE reply_message_id IS NULL;
    """)


def downgrade():
    op.execute("""
        LOCK TABLE room_bound_deliveries, room_bound_routes, room_personal_archive IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM room_bound_routes) OR EXISTS (SELECT 1 FROM room_personal_archive) THEN
                RAISE EXCEPTION 'Room delivery or archives exist: retain schema and roll back code only';
            END IF;
        END $$;
        DROP TABLE room_bound_deliveries, room_bound_routes, room_personal_archive;
    """)
