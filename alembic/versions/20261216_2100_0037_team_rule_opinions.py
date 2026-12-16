"""Keep advisory opinions separate from decisions and confirmed weights."""

from alembic import op

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE team_rule_runs ADD CONSTRAINT team_rule_runs_case_id_id_unique UNIQUE (case_id,id);
        CREATE TABLE team_rule_opinions (
            id uuid PRIMARY KEY,
            case_id uuid NOT NULL,
            run_id uuid NOT NULL,
            rule_id uuid NOT NULL,
            rule_version integer NOT NULL CHECK (rule_version >= 1),
            author text NOT NULL,
            request_id uuid NOT NULL,
            score integer NOT NULL CHECK (score BETWEEN 1 AND 10),
            reason text NOT NULL,
            advice jsonb,
            seq bigint GENERATED ALWAYS AS IDENTITY,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE (case_id,author,request_id),
            FOREIGN KEY (case_id,run_id) REFERENCES team_rule_runs(case_id,id) ON DELETE CASCADE
        );
        CREATE INDEX team_rule_opinions_latest ON team_rule_opinions
            (case_id,rule_id,author,rule_version DESC,seq DESC);
        CREATE INDEX team_rule_opinions_run ON team_rule_opinions (case_id,run_id,author,seq DESC);
    """)


def downgrade():
    op.execute("""
        LOCK TABLE team_rule_opinions IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM team_rule_opinions) THEN
                RAISE EXCEPTION 'Agent opinions exist: retain schema and roll back code only';
            END IF;
        END $$;
        DROP TABLE team_rule_opinions;
        ALTER TABLE team_rule_runs DROP CONSTRAINT team_rule_runs_case_id_id_unique;
    """)
