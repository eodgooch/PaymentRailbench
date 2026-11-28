"""The read-only MCP server (SPEC §7.2, ADR 0001, ADR 0017) against a real Postgres: its role
can read the Ledger's side and change nothing anywhere, it refuses to run on a connection
that could write, and its tools explain a Night's Payments, balances and Breaks, through the
MCP protocol too, without ever giving out a bank account number."""

import json
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest
from alembic import command
from hypothesis import HealthCheck, given, settings
from mcp import Client
from sqlalchemy import Engine, create_engine, insert, make_url, select, text
from sqlalchemy.exc import DBAPIError

from railbench.common.clock import ManualClock
from railbench.ledger.journal import Journal
from railbench.ledger.model import (
    AccountType,
    NewAccount,
    NewEntry,
    NewTransaction,
    SystemJob,
    TransactionStatus,
)
from railbench.mcp_server import tools
from railbench.mcp_server.server import (
    WritableConnection,
    check_read_only,
    create_server,
    read_only_engine,
)
from railbench.payments.accounts import ledger_key
from railbench.payments.tables import inbox, inbox_outcomes, payments, transitions
from railbench.reconciliation.reads import read_breaks
from railbench.scenarios.model import load
from railbench.scenarios.runner import Run, fresh_database, run
from tests.account_numbers import account_numbers
from tests.integration.helpers import alembic_config, unique

pytestmark = pytest.mark.integration

SCENARIOS = Path(__file__).parents[2] / "scenarios"
READONLY_ROLE = "railbench_readonly"
WRITABLE_SCHEMAS = ("ledger", "payments", "reconciliation", "marketplace", "simulator")
READ_SCHEMAS = ("ledger", "payments", "reconciliation", "marketplace")
# After everything in the Night: the Clock the tools read "now" from.
AFTER_THE_NIGHT = datetime(2026, 10, 1, tzinfo=UTC)


def readonly_url(owner_url: str) -> str:
    """A URL logging in as the read-only role, with a password set for this test (the
    migration gives the role none)."""
    password = secrets.token_hex(16)
    owner = create_engine(owner_url)
    with owner.begin() as connection:
        connection.execute(text(f"ALTER ROLE {READONLY_ROLE} PASSWORD '{password}'"))
    owner.dispose()
    url = make_url(owner_url).set(username=READONLY_ROLE, password=password)
    return url.render_as_string(hide_password=False)


@pytest.fixture
def readonly_engine(database_url: str) -> Iterator[Engine]:
    engine = read_only_engine(readonly_url(database_url))
    yield engine
    engine.dispose()


@pytest.fixture
def writable_readonly_engine(database_url: str) -> Iterator[Engine]:
    """The read-only role in a session that has turned read-only transactions off, so only
    its grants stand between it and a write."""
    engine = create_engine(readonly_url(database_url), isolation_level="AUTOCOMMIT")
    yield engine
    engine.dispose()


def relations(engine: Engine, schemas: tuple[str, ...], kinds: tuple[str, ...]) -> list[str]:
    with engine.connect() as connection:
        return [
            f"{schema}.{name}"
            for schema, name in connection.execute(
                text(
                    "SELECT table_schema, table_name FROM information_schema.tables "
                    "WHERE table_schema = ANY(:schemas) AND table_type = ANY(:kinds) "
                    "ORDER BY 1, 2"
                ),
                {"schemas": list(schemas), "kinds": list(kinds)},
            )
        ]


def first_updatable_column(engine: Engine, relation: str) -> str:
    schema, name = relation.split(".")
    with engine.connect() as connection:
        column: str = connection.scalar(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = :schema AND table_name = :name "
                # An identity column can't be updated at all, whoever asks.
                "AND is_identity = 'NO' AND is_generated = 'NEVER' ORDER BY ordinal_position"
            ),
            {"schema": schema, "name": name},
        )
    return column


def sqlstate(engine: Engine, statement: str) -> str | None:
    """The SQLSTATE `statement` fails with, or None if it succeeds."""
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("SET default_transaction_read_only = off")
            connection.exec_driver_sql(statement)
    except DBAPIError as error:
        return getattr(error.orig, "sqlstate", "?")
    return None


INSUFFICIENT_PRIVILEGE = "42501"


def test_the_readonly_role_can_change_no_table_in_any_schema(
    engine: Engine, writable_readonly_engine: Engine
) -> None:
    tables = relations(engine, WRITABLE_SCHEMAS, ("BASE TABLE",))
    views = relations(engine, WRITABLE_SCHEMAS, ("VIEW",))
    # Every schema has tables, so a new one is covered as soon as it exists.
    assert {table.split(".")[0] for table in tables} == set(WRITABLE_SCHEMAS)

    allowed = {}
    for relation in tables + views:
        column = first_updatable_column(engine, relation)
        statements = [
            f"INSERT INTO {relation} DEFAULT VALUES",
            f"UPDATE {relation} SET {column} = {column}",
            f"DELETE FROM {relation}",
            *([f"TRUNCATE {relation}"] if relation in tables else []),
        ]
        for statement in statements:
            state = sqlstate(writable_readonly_engine, statement)
            if state != INSUFFICIENT_PRIVILEGE:
                allowed[statement] = state

    assert allowed == {}


def test_the_readonly_role_can_create_nothing(
    engine: Engine, writable_readonly_engine: Engine
) -> None:
    for schema in (*WRITABLE_SCHEMAS, "public"):
        state = sqlstate(writable_readonly_engine, f"CREATE TABLE {schema}.mcp_probe (x int)")
        assert state == INSUFFICIENT_PRIVILEGE, schema
    assert sqlstate(writable_readonly_engine, "CREATE SCHEMA mcp_probe") == INSUFFICIENT_PRIVILEGE


def test_the_readonly_role_reads_every_table_on_the_ledger_side_but_not_the_simulator(
    engine: Engine, readonly_engine: Engine
) -> None:
    readable = relations(engine, READ_SCHEMAS, ("BASE TABLE", "VIEW"))
    refused = {
        relation: sqlstate(readonly_engine, f"SELECT * FROM {relation} LIMIT 1")
        for relation in readable
    }
    assert {relation: state for relation, state in refused.items() if state} == {}

    for relation in relations(engine, ("simulator",), ("BASE TABLE",)):
        # The Faults' true root causes live here; the triage agent is scored against them.
        assert sqlstate(readonly_engine, f"SELECT * FROM {relation}") == INSUFFICIENT_PRIVILEGE


def test_the_readonly_roles_sessions_start_read_only(database_url: str) -> None:
    plain = create_engine(readonly_url(database_url))
    with plain.connect() as connection:
        assert connection.scalar(text("SHOW transaction_read_only")) == "on"
    plain.dispose()


def test_the_server_refuses_a_connection_that_could_write(
    engine: Engine, app_engine: Engine, readonly_engine: Engine
) -> None:
    check_read_only(readonly_engine)

    with pytest.raises(WritableConnection, match="superuser"):
        check_read_only(engine)
    # The Ledger API's role: SELECT and INSERT.
    with pytest.raises(WritableConnection, match=r"may change tables, views or sequences \(\d+\)"):
        check_read_only(app_engine)


# A Night with a Break of every Break Type, Provider Adjustments, a late settlement and an
# Instant Payout (scenarios/settlement-report-faults.yaml).


@pytest.fixture(scope="module")
def night(database_url: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Run, str]]:
    scenario = load(SCENARIOS / "settlement-report-faults.yaml")
    manifest = tmp_path_factory.mktemp("manifests") / "night.json"
    with fresh_database(database_url, prefix="mcp") as url:
        yield run(scenario, url, manifest_path=manifest), url


@pytest.fixture
def night_engine(night: tuple[Run, str]) -> Iterator[Engine]:
    engine = read_only_engine(readonly_url(night[1]))
    yield engine
    engine.dispose()


def test_trace_payment_gives_inbox_events_then_state_changes_then_entries_in_order(
    night: tuple[Run, str], night_engine: Engine
) -> None:
    found, _ = night
    rosa = found.payments["rosa-funding"]

    with night_engine.connect() as connection:
        trace = tools.trace_payment(connection, rosa)

    assert trace.payment.id == rosa
    assert trace.payment.customer == "c-rosa"
    assert (trace.payment.amount, trace.payment.currency) == (5_000, "USD")
    assert trace.payment.state == "available"
    received = [event.received_at for event in trace.inbox_events]
    assert received == sorted(received)
    assert [event.outcome for event in trace.inbox_events] == ["applied", "applied"]
    # Rosa's settlement webhook landed five days late (Wednesday 9, 08:30 New York).
    assert trace.inbox_events[-1].received_at == datetime(2026, 9, 9, 12, 30, tzinfo=UTC)
    assert [step.state for step in trace.state_changes] == [
        "created",
        "submitted",
        "settled",
        "available",
    ]
    settled = trace.state_changes[2]
    assert settled.inbox_id == trace.inbox_events[-1].inbox_id
    assert settled.effective_at == datetime(2026, 9, 4, 12, 30, tzinfo=UTC)
    recorded = [(entry.recorded_at, entry.transaction_id, entry.id) for entry in trace.entries]
    assert recorded == sorted(recorded)
    by_transaction: dict[int, int] = {}
    for entry in trace.entries:
        by_transaction[entry.transaction_id] = by_transaction.get(entry.transaction_id, 0)
        by_transaction[entry.transaction_id] += entry.amount
    assert set(by_transaction.values()) == {0}
    # The pending funding, its sweep to Bank Cash, and the fee correction booked once the
    # late settlement landed.
    assert {step.transaction_id for step in trace.state_changes} - {None} <= set(by_transaction)
    assert {e.account for e in trace.entries} >= {
        "customer:c-rosa:usd",
        "clearing:simulator:ach:usd",
        "bank-cash:usd",
    }
    assert any(e.account.startswith("provider-fees") for e in trace.entries)


def test_trace_payment_of_an_unknown_payment_is_not_found(night_engine: Engine) -> None:
    with night_engine.connect() as connection, pytest.raises(tools.NotFound, match="no Payment"):
        tools.trace_payment(connection, 999_999_999)


def balance_moments() -> list[datetime]:
    thursday = datetime(2026, 9, 3, 19, tzinfo=UTC)
    return [thursday + timedelta(hours=hours) for hours in (0, 2, 18, 22, 40, 120, 160, 400)]


@pytest.mark.parametrize(
    "account",
    [
        "customer:c-wren:usd",
        "customer:c-rosa:usd",
        "customer:c-ottoline:usd",
        "clearing:simulator:ach:usd",
        "bank-cash:usd",
    ],
)
def test_explain_balance_agrees_with_the_ledger_and_adds_up(
    night: tuple[Run, str], night_engine: Engine, account: str
) -> None:
    _, url = night
    owner = create_engine(url)
    journal = Journal(owner, ManualClock(AFTER_THE_NIGHT))
    try:
        for effective_at in balance_moments():
            for known_at in balance_moments():
                with night_engine.connect() as connection:
                    explained = tools.explain_balance(
                        connection, account, effective_at, known_at, now=AFTER_THE_NIGHT
                    )
                expected = journal.balances(account, effective_at, known_at)

                totals = ("currency", "posted", "pending", "held", "unsettled_outflows")
                assert explained.model_dump(include={*totals, "available"}) == (
                    expected.model_dump(include={*totals, "available"})
                ), (effective_at, known_at)
                sign = journal.account(account).type.normal_sign
                posted = sum(e.amount * sign for e in explained.entries if e.settled)
                pending = sum(e.amount * sign for e in explained.entries if not e.settled)
                assert (posted, pending) == (expected.posted, expected.pending)
                assert sum(hold.amount for hold in explained.holds) == expected.held
                assert all(
                    e.effective_at <= effective_at and e.recorded_at <= known_at
                    for e in explained.entries
                )
    finally:
        owner.dispose()


def test_explain_balance_names_the_customer_and_refuses_what_it_cannot_know(
    night_engine: Engine,
) -> None:
    moment = datetime(2026, 9, 5, tzinfo=UTC)
    with night_engine.connect() as connection:
        explained = tools.explain_balance(
            connection, "customer:c-wren:usd", moment, None, now=AFTER_THE_NIGHT
        )
        assert (explained.customer, explained.known_at) == ("c-wren", AFTER_THE_NIGHT)
        with pytest.raises(tools.NotFound, match="no Account"):
            tools.explain_balance(connection, "customer:c-nobody:usd", moment, None, moment)
        with pytest.raises(tools.NotYetKnown):
            tools.explain_balance(
                connection, "customer:c-wren:usd", moment, AFTER_THE_NIGHT, now=moment
            )
        with pytest.raises(tools.BadArgument, match="timezone-aware"):
            tools.explain_balance(
                connection, "customer:c-wren:usd", moment.replace(tzinfo=None), None, moment
            )


def test_explain_break_gives_every_break_its_evidence_and_related_payments(
    night: tuple[Run, str], night_engine: Engine
) -> None:
    _, url = night
    owner = create_engine(url)
    with owner.connect() as connection:
        breaks = read_breaks(connection, AFTER_THE_NIGHT, text("true"))
    owner.dispose()
    assert {b.break_type for b in breaks} == {
        "duplicate",
        "amount_mismatch",
        "missing_at_provider",
        "timing_mismatch",
        "status_mismatch",
        "missing_in_ledger",
    }

    for expected in breaks:
        with night_engine.connect() as connection:
            explained = tools.explain_break(connection, expected.id, AFTER_THE_NIGHT)

        assert (explained.break_type, explained.exposure, explained.currency) == (
            expected.break_type,
            expected.exposure,
            expected.currency,
        )
        assert explained.age_seconds == expected.age_seconds > 0
        evidence = explained.evidence
        assert [p.id for p in evidence.payments] == sorted(set(expected.evidence.payments))
        assert {c.id for c in evidence.state_changes} == set(expected.evidence.transitions)
        assert {e.inbox_id for e in evidence.inbox_events} == set(expected.evidence.inbox)
        received = [e.received_at for e in evidence.inbox_events]
        assert received == sorted(received)
        assert [t.id for t in evidence.transactions] == sorted(set(expected.evidence.transactions))
        assert [r.id for r in evidence.reports] == sorted(set(expected.evidence.reports))
        assert [line.id for line in evidence.report_lines] == sorted(
            set(expected.evidence.report_lines)
        )
        assert [a.id for a in evidence.provider_adjustments] == sorted(
            set(expected.evidence.provider_adjustments)
        )
        assert [b.id for b in explained.related_breaks] == expected.related_breaks
        payment_id = expected.facts.get("payment_id")
        if payment_id is not None:
            assert payment_id in [p.id for p in explained.related_payments]

    wren = next(b for b in breaks if b.break_type == "amount_mismatch")
    with night_engine.connect() as connection:
        explained = tools.explain_break(connection, wren.id, AFTER_THE_NIGHT)
    assert [p.customer for p in explained.related_payments] == ["c-wren"]
    assert explained.exposure == 500
    assert [line.amount for line in explained.evidence.report_lines] == [59_500]


def test_explain_break_of_an_unknown_break_is_not_found(night_engine: Engine) -> None:
    with night_engine.connect() as connection, pytest.raises(tools.NotFound, match="no Break"):
        tools.explain_break(connection, "brk_nope", AFTER_THE_NIGHT)


def test_the_tools_answer_through_the_mcp_protocol(
    night: tuple[Run, str], night_engine: Engine
) -> None:
    found, _ = night
    wren = found.payments["wren-funding"]
    server = create_server(night_engine, ManualClock(AFTER_THE_NIGHT))

    async def calls() -> tuple[Any, Any, Any]:
        async with Client(server) as client:
            traced = await client.call_tool("trace_payment", {"payment_id": wren})
            balance = await client.call_tool(
                "explain_balance",
                {"account": "customer:c-wren:usd", "effective_at": "2026-09-10T00:00:00-04:00"},
            )
            missing = await client.call_tool("trace_payment", {"payment_id": 999_999})
        return traced, balance, missing

    traced, balance, missing = anyio.run(calls)

    with night_engine.connect() as connection:
        expected = tools.trace_payment(connection, wren)
    assert not traced.is_error
    assert traced.structured_content == expected.model_dump(mode="json")
    assert not balance.is_error
    assert balance.structured_content["known_at"] == "2026-10-01T00:00:00Z"
    assert balance.structured_content["effective_at"] == "2026-09-10T04:00:00Z"
    assert missing.is_error
    assert "no Payment 999999" in json.dumps(missing.model_dump(mode="json"))


# No bank account number in any output, wherever one was written down.


@settings(
    max_examples=15,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(number=account_numbers)
def test_no_tool_output_carries_a_bank_account_number(
    database_url: str, engine: Engine, number: tuple[str, str]
) -> None:
    written, digits = number
    # A day no other test closes.
    clock = ManualClock(datetime(2031, 6, 11, 19, tzinfo=UTC))
    journal = Journal(engine, clock)
    customer = unique("c-acct")
    account = f"customer:{customer}:usd"
    journal.open_account(NewAccount(code=account, type=AccountType.LIABILITY, currency="USD"))
    cash = unique("bank-cash-acct")
    journal.open_account(NewAccount(code=cash, type=AccountType.ASSET, currency="USD"))
    now = clock.now()
    with engine.begin() as connection:
        payment_id = connection.scalar(
            insert(payments)
            .values(
                idempotency_key=unique("acct"),
                payload_fingerprint="0" * 64,
                provider="simulator",
                provider_payment_id=f"{unique('simpay')}_{written}",
                rail="ach",
                direction="pull",
                customer_account=account,
                currency="USD",
                amount=1_000,
                description=f"Funding from checking {written}, routing 021000021",
                recorded_at=now,
            )
            .returning(payments.c.id)
        )
        inbox_id = connection.scalar(
            insert(inbox)
            .values(
                provider="simulator",
                event_id=unique("evt"),
                body=json.dumps({"account_number": written}).encode(),
                headers={"x-account": written},
                received_at=now,
            )
            .returning(inbox.c.id)
        )
        connection.execute(
            insert(inbox_outcomes).values(
                inbox_id=inbox_id,
                payment_id=payment_id,
                outcome="exception",
                detail=f"account {written} closed",
                recorded_at=now,
            )
        )
        connection.execute(
            insert(transitions).values(
                payment_id=payment_id,
                state="created",
                inbox_id=inbox_id,
                effective_at=now,
                recorded_at=now,
            )
        )
    journal.post(
        NewTransaction(
            idempotency_key=ledger_key(payment_id, "pending"),
            actor=SystemJob(name="test", version=written),
            effective_at=now,
            description=f"Pull from account {written}",
            status=TransactionStatus.POSTED,
            entries=[
                NewEntry(account=cash, currency="USD", amount=1_000),
                NewEntry(account=account, currency="USD", amount=-1_000),
            ],
        )
    )

    # And one the Ledger never applied, found by the Provider's Payment ID it names.
    provider_payment_id = connection_scalar(
        engine, select(payments.c.provider_payment_id).where(payments.c.id == payment_id)
    )
    with engine.begin() as connection:
        connection.execute(
            insert(inbox).values(
                provider="simulator",
                event_id=f"{unique('evt')} {written}",
                body=simulator_event(provider_payment_id, "submitted", now, written),
                headers={},
                received_at=now,
            )
        )

    readonly = read_only_engine(readonly_url(database_url))
    try:
        with readonly.connect() as connection:
            trace = tools.trace_payment(connection, payment_id)
            balance = tools.explain_balance(connection, account, now, now, now)
    finally:
        readonly.dispose()

    assert len(trace.inbox_events) == 2
    for output in (trace, balance):
        dumped = output.model_dump_json()
        assert written not in dumped
        assert digits not in dumped
        assert "021000021" not in dumped


def connection_scalar(engine: Engine, query: Any) -> Any:
    with engine.connect() as connection:
        return connection.scalar(query)


def simulator_event(
    provider_payment_id: str, type_: str, occurred_at: datetime, event_id: str = ""
) -> bytes:
    """A Provider Event body the way the Simulator writes one."""
    return json.dumps(
        {
            "event_id": event_id or unique("simevt"),
            "type": f"payment.{type_}",
            "occurred_at": occurred_at.isoformat(),
            "payment": {"id": provider_payment_id},
        }
    ).encode()


# The startup check, against a throwaway copy of the role given one way to write each.


@pytest.fixture
def probe(database_url: str, engine: Engine) -> Iterator[tuple[str, Engine]]:
    """A login role granted exactly what railbench_readonly is, and its engine."""
    role, password = f"mcp_probe_{secrets.token_hex(4)}", secrets.token_hex(16)
    with engine.begin() as connection:
        connection.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'"))
        for schema in READ_SCHEMAS:
            connection.execute(text(f"GRANT USAGE ON SCHEMA {schema} TO {role}"))
            connection.execute(text(f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {role}"))
    url = make_url(database_url).set(username=role, password=password)
    probe_engine = read_only_engine(url.render_as_string(hide_password=False))
    yield role, probe_engine
    probe_engine.dispose()
    with engine.begin() as connection:
        connection.execute(text(f"DROP FUNCTION IF EXISTS public.{role}_definer()"))
        connection.execute(text(f"DROP OWNED BY {role}"))
        connection.execute(text(f"DROP ROLE {role}"))


WAYS_TO_WRITE = {
    "column INSERT": ("GRANT INSERT (code) ON ledger.accounts TO {role}", "may change"),
    "column UPDATE": ("GRANT UPDATE (description) ON ledger.transactions TO {role}", "may change"),
    "CREATE on the database": ("GRANT CREATE ON DATABASE {database} TO {role}", "this database"),
    "TEMPORARY on the database": (
        "GRANT TEMPORARY ON DATABASE {database} TO {role}",
        "temporary tables",
    ),
    "CREATE on a schema": ("GRANT CREATE ON SCHEMA payments TO {role}", "create in schemas"),
    "a SECURITY DEFINER function": (
        "CREATE FUNCTION public.{role}_definer() RETURNS int LANGUAGE sql SECURITY DEFINER "
        "AS 'SELECT 1'",
        "SECURITY DEFINER",
    ),
    "membership of the app role": ("GRANT railbench_app TO {role}", "member of railbench_app"),
}


@pytest.mark.parametrize("way", sorted(WAYS_TO_WRITE))
def test_the_server_refuses_a_role_with_any_way_to_write(
    database_url: str, engine: Engine, probe: tuple[str, Engine], way: str
) -> None:
    role, probe_engine = probe
    check_read_only(probe_engine)  # exactly the read-only role's grants: accepted
    grant, problem = WAYS_TO_WRITE[way]

    with engine.begin() as connection:
        connection.execute(text(grant.format(role=role, database=make_url(database_url).database)))

    with pytest.raises(WritableConnection, match=problem):
        check_read_only(probe_engine)


def test_migration_0012_keeps_a_role_another_database_uses_and_resets_it_on_upgrade(
    database_url: str, engine: Engine
) -> None:
    config = alembic_config(database_url)
    with fresh_database(database_url, prefix="other"):
        with engine.begin() as connection:
            connection.execute(text(f"ALTER ROLE {READONLY_ROLE} CREATEDB INHERIT"))
        command.downgrade(config, "0011")
        with engine.connect() as connection:
            kept = connection.execute(
                text("SELECT rolcreatedb FROM pg_roles WHERE rolname = :role"),
                {"role": READONLY_ROLE},
            ).one_or_none()
        assert kept is not None  # the other database still grants it SELECT

        command.upgrade(config, "head")

    with engine.connect() as connection:
        role = connection.execute(
            text(
                "SELECT rolcanlogin, rolcreatedb, rolinherit, rolsuper FROM pg_roles "
                "WHERE rolname = :role"
            ),
            {"role": READONLY_ROLE},
        ).one()
    assert tuple(role) == (True, False, False, False)
    readonly = read_only_engine(readonly_url(database_url))
    try:
        check_read_only(readonly)
        with readonly.connect() as connection:
            connection.execute(text("SELECT count(*) FROM ledger.entries"))
    finally:
        readonly.dispose()


# Errors: what the tools refuse reaches the model, masked; anything else, nothing of it.


def test_a_refusal_is_masked_and_any_other_error_reveals_nothing(
    readonly_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = create_server(readonly_engine, ManualClock(AFTER_THE_NIGHT))

    def refused(connection: Any, payment_id: int) -> Any:
        raise tools.NotFound(f"no Payment for account 4111111111111111 ({payment_id})")

    def crashed(connection: Any, payment_id: int) -> Any:
        raise ValueError("row (42, 'checking 4111111111111111', 'Avery Quill')")

    async def call() -> str:
        async with Client(server) as client:
            result = await client.call_tool("trace_payment", {"payment_id": 1})
        assert result.is_error
        return json.dumps(result.model_dump(mode="json"))

    monkeypatch.setattr(tools, "trace_payment", refused)
    answered = anyio.run(call)
    assert "no Payment for account ****1111 (1)" in answered
    assert "4111111111111111" not in answered

    monkeypatch.setattr(tools, "trace_payment", crashed)
    answered = anyio.run(call)
    assert "Error executing tool trace_payment" in answered
    assert "4111111111111111" not in answered
    assert "Avery" not in answered
    assert "row" not in answered


# Every Inbox event about a Payment, applied or not, out of order or not.


def test_trace_payment_includes_out_of_order_and_never_applied_events(
    database_url: str, tmp_path: Path
) -> None:
    scenario = load(SCENARIOS / "ach-pull-out-of-order.yaml")
    with fresh_database(database_url, prefix="mcp") as url:
        found = run(scenario, url, manifest_path=tmp_path / "manifest.json")
        cleo = found.payments["cleo-funding"]
        owner = create_engine(url)
        provider_payment_id = connection_scalar(
            owner, select(payments.c.provider_payment_id).where(payments.c.id == cleo)
        )
        late = datetime(2026, 9, 20, tzinfo=UTC)
        with owner.begin() as connection:
            # Arrived before the Ledger knew the Payment, and never redelivered: no outcome.
            connection.execute(
                insert(inbox).values(
                    provider="simulator",
                    event_id=unique("simevt"),
                    body=simulator_event(provider_payment_id, "declined", late),
                    headers={},
                    received_at=late,
                )
            )
        owner.dispose()
        readonly = read_only_engine(readonly_url(url))
        try:
            with readonly.connect() as connection:
                trace = tools.trace_payment(connection, cleo)
        finally:
            readonly.dispose()

    events = [(e.reported, e.outcome) for e in trace.inbox_events]
    # The settlement was delivered before the submission it follows (the Fault), so the
    # submission came second and was stale.
    assert events == [("settled", "applied"), ("submitted", "stale"), ("declined", None)]
    received = [e.received_at for e in trace.inbox_events]
    assert received == sorted(received)
    assert trace.inbox_events[0].occurred_at is not None
