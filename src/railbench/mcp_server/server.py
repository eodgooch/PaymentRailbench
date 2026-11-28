"""The MCP server: a fixed set of read-only tools over the Ledger (SPEC §7.2, ADR 0001,
ADR 0017).

It connects as `railbench_readonly`, a role with SELECT only, through its own database URL
(`LEDGER_READONLY_DATABASE_URL`), and refuses to start on a connection that could write
anything (`check_read_only`). Its sessions are read-only too, and each tool call runs in one
REPEATABLE READ, read-only transaction. There is no free-form SQL tool, and nothing here
imports a module that writes (the Journal, Payments, Reconciliation, Daily Close, the
marketplace, the Simulator): a test checks.

A tool is a function in `tools` that takes a connection and returns a view; registering it
here is a few lines in `create_server`.
"""

from collections.abc import Iterator
from contextlib import contextmanager

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import AwareDatetime
from sqlalchemy import Connection, Engine, create_engine, text

from railbench.common.clock import Clock
from railbench.common.masking import mask_account_numbers
from railbench.mcp_server import tools
from railbench.mcp_server.views import (
    BalanceExplanation,
    BreakExplanation,
    PaymentTrace,
)

# Every tool only reads, and reads the same rows the same way every time.
READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)

INSTRUCTIONS = """\
Read-only tools over Mintwharf's Ledger (a fictional collectibles marketplace). Use them to
explain where a discrepancy came from. Money is integer Minor Units of the currency beside it
(cents for USD); times are ISO 8601 UTC. Balances are bitemporal: `effective_at` is when the
money moved, `known_at` what the Ledger knew by then. Nothing here can change the Ledger."""


class WritableConnection(RuntimeError):
    """The MCP server was pointed at a database user that can write, or could become one
    that can."""


def read_only_engine(database_url: str) -> Engine:
    """An Engine whose sessions start read-only, whatever the role's own default."""
    return create_engine(
        database_url,
        pool_pre_ping=True,
        connect_args={"connect_timeout": 3, "options": "-c default_transaction_read_only=on"},
    )


def check_read_only(engine: Engine) -> None:
    """Refuse a connection whose user could write anything, or become someone who could:

    - a superuser, or one that can create roles or databases, or bypasses row security;
    - a member of any other role (it could SET ROLE into it);
    - CREATE or TEMPORARY on the database, or CREATE on any schema;
    - owning any table, view or sequence, or any privilege on one but SELECT, on the whole
      relation or on any of its columns (USAGE or UPDATE, for a sequence);
    - EXECUTE on any SECURITY DEFINER function outside the system catalogs (it would run
      with its owner's privileges).
    """
    with engine.connect() as connection:
        problems = list(connection.execute(text(_WRITE_PATHS)).scalars())
    if problems:
        raise WritableConnection(
            "the MCP server only connects as a read-only role (railbench_readonly); this "
            f"connection's user {'; '.join(problems)}"
        )


def _listed(what: str, name: str) -> str:
    """One problem line for the relations or functions matched: how many, and the first
    three by name."""
    return f"""
SELECT '{what} (' || count(*) || '), such as '
       || array_to_string((array_agg({name} ORDER BY {name}))[1:3], ', ')"""


_SYSTEM_SCHEMA = "(n.nspname IN ('pg_catalog', 'information_schema') OR n.nspname LIKE 'pg_toast%')"

_WRITE_PATHS = f"""
SELECT 'is a superuser, or can create roles or databases, or bypasses row security'
FROM pg_roles
WHERE rolname = current_user AND (rolsuper OR rolcreaterole OR rolcreatedb OR rolbypassrls)
UNION ALL
SELECT 'is a member of ' || string_agg(r.rolname, ', ' ORDER BY r.rolname)
FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid
WHERE m.member = (SELECT oid FROM pg_roles WHERE rolname = current_user)
HAVING count(*) > 0
UNION ALL
SELECT 'may create in or make temporary tables in this database'
WHERE has_database_privilege(current_database(), 'CREATE, TEMPORARY')
UNION ALL
{_listed("may create in schemas", "n.nspname")}
FROM pg_namespace n
WHERE NOT {_SYSTEM_SCHEMA} AND has_schema_privilege(n.oid, 'CREATE')
HAVING count(*) > 0
UNION ALL
{_listed("owns or may change tables, views or sequences", "n.nspname || '.' || c.relname")}
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
  AND NOT {_SYSTEM_SCHEMA}
  AND (pg_get_userbyid(c.relowner) = current_user
       OR CASE WHEN c.relkind = 'S' THEN has_sequence_privilege(c.oid, 'USAGE, UPDATE')
          ELSE has_table_privilege(c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
               OR has_any_column_privilege(c.oid, 'INSERT, UPDATE, REFERENCES')
          END)
HAVING count(*) > 0
UNION ALL
{_listed("may run SECURITY DEFINER functions", "n.nspname || '.' || p.proname")}
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE p.prosecdef AND NOT {_SYSTEM_SCHEMA} AND has_function_privilege(p.oid, 'EXECUTE')
HAVING count(*) > 0
"""


def create_server(engine: Engine, clock: Clock) -> MCPServer:
    server = MCPServer("railbench", instructions=INSTRUCTIONS)

    @server.tool(annotations=READ_ONLY)
    def trace_payment(payment_id: int) -> PaymentTrace:
        """Trace one Payment, by the Ledger's Payment ID: every Provider Event received for it
        in the Inbox (by receipt, with the state it reported and what applying it did,
        including one never applied because it arrived before the Ledger knew the Payment),
        then the state changes they and the system jobs made (by Recorded Time), then the
        Entries booked for it (by Recorded Time). Use it to see why a Payment stands where it
        does."""
        with _translating_errors(), _reading(engine) as connection:
            return tools.trace_payment(connection, payment_id)

    @server.tool(annotations=READ_ONLY)
    def explain_balance(
        account: str, effective_at: AwareDatetime, known_at: AwareDatetime | None = None
    ) -> BalanceExplanation:
        """Explain an Account's balances (Posted, Pending, held, unsettled outflows and
        Available, in its normal direction) at `effective_at` as the Ledger knew them at
        `known_at` (default: now), and list every Entry and open Hold they are made of.
        `account` is an Account code, e.g. `customer:c-avery:usd` for a Customer Balance or
        `clearing:simulator:ach:usd`. Times are ISO 8601 with an offset."""
        with _translating_errors(), _reading(engine) as connection:
            return tools.explain_balance(
                connection, account, effective_at, known_at, now=clock.now()
            )

    @server.tool(annotations=READ_ONLY)
    def explain_break(break_id: str) -> BreakExplanation:
        """Explain one Reconciliation Break, by its ID (`brk_...`): its Break Type, exposure,
        age (in seconds, from when its Banking Day's report was due until the server's now,
        or until it was resolved) and status, the facts Reconciliation recorded, every
        evidence row in full (Payments, state changes, Inbox events, Transactions, Settlement
        Reports and their lines, Provider Adjustments), the Payments it concerns and the
        Breaks related to it."""
        with _translating_errors(), _reading(engine) as connection:
            return tools.explain_break(connection, break_id, now=clock.now())

    return server


@contextmanager
def _reading(engine: Engine) -> Iterator[Connection]:
    """One read-only snapshot for a whole tool call."""
    with (
        engine.connect().execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True
        ) as connection,
        connection.begin(),
    ):
        yield connection


@contextmanager
def _translating_errors() -> Iterator[None]:
    """Translate what a tool refuses (`tools.Refused`: an unknown ID, an unknowable or
    unusable time) into a tool error the model reads, its message masked like any output.
    Anything else propagates, and the SDK answers it with only `Error executing tool
    <name>`, so no row data in an exception's message reaches the client."""
    try:
        yield
    except tools.Refused as error:
        raise ToolError(mask_account_numbers(str(error))) from error
