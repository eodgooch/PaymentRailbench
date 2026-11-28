"""Daily Close: closed Banking Days, and corrections that name the one they relate to
(SPEC §3.4, ADR 0002, ADR 0016).

- `ledger.daily_closes`: at most one per Banking Day, never edited: who closed it (an
  operator ID, and the approved Proposal ID when the close came from one), the override
  reason when it was closed despite Reconciliation, the threshold it was checked against,
  each Provider's Reconciliation of the day as it stood then, and when. A day closes only
  once it has ended in New York, and only a weekday (the Fed holidays are checked in code).
- `ledger.transactions.relates_to_day`: the closed Banking Day a correction relates to,
  a foreign key to a Daily Close. Its Entries, and its Settlement if it's pending, must
  take effect after that day.
- Nothing takes effect inside a closed day: a trigger on every table with an Effective Time
  (Entries, Settlements, Holds, Hold ends) refuses a row whose Effective Time falls in a
  closed day (its New York date). It first takes a shared advisory lock on the day
  (`LockSpace.DAILY_CLOSE`, 12, keyed by days since 1970-01-01), and a trigger on
  `daily_closes` takes the same lock exclusively, so a close and a write into its day never
  race, whoever the writer: the close waits for writes already in the day to commit, and a
  write after it waits for the close to commit and then sees it.

The app role gets SELECT and INSERT on `daily_closes` (explicitly: there are no default
privileges, ADR 0008), and the table the append-only trigger from 0002.

Revision ID: 0011
Revises: 0010
Create Date: 2026-11-28
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "railbench_app"
DAILY_CLOSE_LOCK_SPACE = 12  # railbench.common.locks.LockSpace.DAILY_CLOSE
EFFECTIVE_TABLES = ("entries", "settlements", "holds", "hold_ends")

UPGRADE = f"""
CREATE TABLE ledger.daily_closes (
    id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    banking_day       DATE NOT NULL UNIQUE CHECK (extract(isodow FROM banking_day) < 6),
    actor_operator_id TEXT NOT NULL CHECK (actor_operator_id <> ''),
    actor_proposal_id TEXT CHECK (actor_proposal_id <> ''),
    override_reason   TEXT CHECK (btrim(override_reason) <> ''),
    threshold_cents   BIGINT NOT NULL CHECK (threshold_cents >= 0),
    reconciliation    JSONB NOT NULL CHECK (jsonb_typeof(reconciliation) = 'array'),
    recorded_at       TIMESTAMPTZ NOT NULL,
    -- A day closes only once it has ended: midnight New York at the start of the next day.
    CONSTRAINT daily_close_after_the_day CHECK (
        recorded_at >= ((banking_day + 1)::timestamp AT TIME ZONE 'America/New_York')
    )
);

ALTER TABLE ledger.transactions
    ADD COLUMN relates_to_day DATE REFERENCES ledger.daily_closes (banking_day);

CREATE FUNCTION ledger.lock_closing_day() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_advisory_xact_lock({DAILY_CLOSE_LOCK_SPACE}, NEW.banking_day - DATE '1970-01-01');
    RETURN NEW;
END;
$$;

CREATE TRIGGER daily_closes_lock_the_day
    BEFORE INSERT ON ledger.daily_closes
    FOR EACH ROW EXECUTE FUNCTION ledger.lock_closing_day();

-- Nothing new takes effect inside a closed day; a correction takes effect after its day.
CREATE FUNCTION ledger.reject_closed_day() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    day DATE := (NEW.effective_at AT TIME ZONE 'America/New_York')::date;
    related DATE;
BEGIN
    -- Held until this transaction ends; the check below then sees any close committed.
    PERFORM pg_advisory_xact_lock_shared({DAILY_CLOSE_LOCK_SPACE}, day - DATE '1970-01-01');
    IF EXISTS (SELECT FROM ledger.daily_closes WHERE banking_day = day) THEN
        RAISE EXCEPTION 'Banking Day % is closed: nothing new takes effect inside it (ledger.%)',
            day, TG_TABLE_NAME
            USING ERRCODE = 'check_violation', CONSTRAINT = 'effective_in_closed_day';
    END IF;
    IF TG_TABLE_NAME IN ('entries', 'settlements') THEN
        SELECT relates_to_day INTO related
        FROM ledger.transactions WHERE id = NEW.transaction_id;
        IF related IS NOT NULL AND day <= related THEN
            RAISE EXCEPTION 'a correction relating to % must take effect after it, not on %',
                related, day
                USING ERRCODE = 'check_violation', CONSTRAINT = 'correction_after_its_day';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
"""

CLOSED_DAY_TRIGGERS = "\n".join(
    f"""
CREATE TRIGGER {table}_not_in_a_closed_day
    BEFORE INSERT ON ledger.{table}
    FOR EACH ROW EXECUTE FUNCTION ledger.reject_closed_day();
"""
    for table in EFFECTIVE_TABLES
)

APPEND_ONLY = """
CREATE TRIGGER daily_closes_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON ledger.daily_closes
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.reject_history_edits();
"""

GRANTS = f"GRANT SELECT, INSERT ON ledger.daily_closes TO {APP_ROLE};"


def upgrade() -> None:
    op.execute(UPGRADE)
    op.execute(CLOSED_DAY_TRIGGERS)
    op.execute(APPEND_ONLY)
    op.execute(GRANTS)


def downgrade() -> None:
    for table in EFFECTIVE_TABLES:
        op.execute(f"DROP TRIGGER {table}_not_in_a_closed_day ON ledger.{table}")
    op.execute("ALTER TABLE ledger.transactions DROP COLUMN relates_to_day")
    op.execute("DROP TABLE ledger.daily_closes")
    op.execute("DROP FUNCTION ledger.reject_closed_day(), ledger.lock_closing_day()")
