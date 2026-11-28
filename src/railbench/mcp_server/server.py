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
from railbench.mcp_server import tools
from railbench.mcp_server.views import BalanceExplanation, BreakExplanation, PaymentTrace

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
    """Refuse a connection whose user is a superuser, can create roles or databases, is a
    member of any other role, owns any table, view or sequence, or may change one (any
    table privilege but SELECT; USAGE or UPDATE on a sequence)."""
    with engine.connect() as connection:
        problems = list(connection.execute(text(_WRITE_PATHS)).scalars())
    if problems:
        raise WritableConnection(
            "the MCP server only connects as a read-only role (railbench_readonly); this "
            f"connection's user {'; '.join(problems)}"
        )


_WRITE_PATHS = """
SELECT 'is a superuser, or can create roles or databases, or bypasses row security'
FROM pg_roles
WHERE rolname = current_user AND (rolsuper OR rolcreaterole OR rolcreatedb OR rolbypassrls)
UNION ALL
SELECT 'is a member of ' || string_agg(r.rolname, ', ' ORDER BY r.rolname)
FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid
WHERE m.member = (SELECT oid FROM pg_roles WHERE rolname = current_user)
HAVING count(*) > 0
UNION ALL
SELECT 'owns or may change ' || count(*) || ' tables, views or sequences, such as '
       || array_to_string((array_agg(n.nspname || '.' || c.relname
                                     ORDER BY n.nspname, c.relname))[1:3], ', ')
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg_toast%'
  AND (pg_get_userbyid(c.relowner) = current_user
       OR CASE WHEN c.relkind = 'S' THEN has_sequence_privilege(c.oid, 'USAGE, UPDATE')
          ELSE has_table_privilege(c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
          END)
HAVING count(*) > 0
"""


def create_server(engine: Engine, clock: Clock) -> MCPServer:
    server = MCPServer("railbench", instructions=INSTRUCTIONS)

    @server.tool(annotations=READ_ONLY)
    def trace_payment(payment_id: int) -> PaymentTrace:
        """Trace one Payment, by the Ledger's Payment ID: the Provider Events received for it
        in the Inbox (by receipt, with what applying each did), then the state changes they
        and the system jobs made (by Recorded Time), then the Entries booked for it (by
        Recorded Time). Use it to see why a Payment stands where it does."""
        with _reading(engine) as connection, _anticipated():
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
        with _reading(engine) as connection, _anticipated():
            return tools.explain_balance(
                connection, account, effective_at, known_at, now=clock.now()
            )

    @server.tool(annotations=READ_ONLY)
    def explain_break(break_id: str) -> BreakExplanation:
        """Explain one Reconciliation Break, by its ID (`brk_...`): its Break Type, exposure,
        age and status, the facts Reconciliation recorded, every evidence row in full (Payments,
        state changes, Inbox events, Transactions, Settlement Reports and their lines, Provider
        Adjustments), the Payments it concerns and the Breaks related to it."""
        with _reading(engine) as connection, _anticipated():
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
def _anticipated() -> Iterator[None]:
    """Turn a lookup or argument the tools refuse into a tool error the model can read."""
    try:
        yield
    except (tools.NotFound, ValueError) as error:  # NotYetKnown is a ValueError
        raise ToolError(str(error)) from error
