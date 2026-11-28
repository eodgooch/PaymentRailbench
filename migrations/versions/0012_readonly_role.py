"""The read-only role the MCP server and the triage agent connect as (SPEC §7.2, ADR 0001,
ADR 0017).

`railbench_readonly` logs in (it is the role the MCP server's own database URL names, not one
it SET ROLEs into: a SET ROLE can be reset by the session), with no password: an operator
sets one outside the repository (`make dev` sets a development one). It has SELECT, and
nothing else, on every table and view of the Ledger's side, the `ledger`, `payments`,
`reconciliation` and `marketplace` schemas, and USAGE on those schemas only. It has no
USAGE on `simulator`: the Simulator's state includes the Faults it injected and their true
root causes, which the triage agent is scored against and must not read (SPEC §6, §7.4).
It owns nothing, can create nothing, and its sessions start read-only
(`default_transaction_read_only`), a second guard behind the grants.

The grants cover the tables that exist now (there are no default privileges, ADR 0008): a
later migration that adds a table on the Ledger's side grants the role SELECT on it
explicitly, and a test fails until it does.

Revision ID: 0012
Revises: 0011
Create Date: 2026-11-28
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

READONLY_ROLE = "railbench_readonly"
READ_SCHEMAS = ("ledger", "payments", "reconciliation", "marketplace")

UPGRADE = f"""
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{READONLY_ROLE}') THEN
        CREATE ROLE {READONLY_ROLE} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT
            NOREPLICATION NOBYPASSRLS;
    END IF;
END
$$;

ALTER ROLE {READONLY_ROLE} SET default_transaction_read_only = on;
"""

GRANTS = "\n".join(
    f"""
GRANT USAGE ON SCHEMA {schema} TO {READONLY_ROLE};
GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {READONLY_ROLE};
"""
    for schema in READ_SCHEMAS
)


def upgrade() -> None:
    op.execute(UPGRADE)
    op.execute(GRANTS)


def downgrade() -> None:
    # Removes the role's grants in this database, then the role.
    op.execute(f"DROP OWNED BY {READONLY_ROLE}")
    op.execute(f"DROP ROLE {READONLY_ROLE}")
