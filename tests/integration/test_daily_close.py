"""Daily Close (SPEC §3.4, ADR 0016): a closed Banking Day takes nothing new, in the Journal
and in the database, without racing the close; a correction takes effect on the next open
day and names the closed one; a day closes only when Reconciliation lets it or with an
override, by a person; and a Provider Adjustment decided after its day closed is booked
that way, in a Scenario that replays exactly.

Closing a day is permanent, so these tests run in databases of their own: one for the
Journal's checks, where each test closes Banking Days no other test uses, and one holding
the Settlement Report Faults Scenario, whose reconciled days the close rules are tried on.
"""

import logging
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import psycopg.errors
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.exc import DBAPIError

from railbench.common.calendar import at_new_york, banking_day_starts, banking_days_from
from railbench.common.clock import ManualClock
from railbench.common.db import LEDGER_APP_ROLE, make_engine
from railbench.common.locks import LockSpace, lock_exact, lock_name
from railbench.daily_close import __main__ as cli
from railbench.daily_close.model import Closer, NewDailyClose, Override
from railbench.daily_close.service import (
    AlreadyClosed,
    CloseRefused,
    DailyCloseNotFound,
    DailyCloses,
)
from railbench.ledger.app import create_app as create_ledger_app
from railbench.ledger.closed_days import day_key
from railbench.ledger.journal import DayClosed, Journal, NotAClosedDay
from railbench.ledger.model import (
    AccountType,
    NewAccount,
    NewEntry,
    NewHold,
    NewTransaction,
    ReleaseRequest,
    ReversalRequest,
    SettlementRequest,
    SystemJob,
    TransactionStatus,
)
from railbench.ledger.tables import entries
from railbench.payments.service import Payments
from railbench.reconciliation.matching import BreakType, ReportDay
from railbench.reconciliation.model import NewResolution, Resolver
from railbench.reconciliation.service import (
    CsvReports,
    Reconciliation,
    break_lock_key,
    run_lock_key,
)
from railbench.scenarios.model import Scenario, load
from railbench.scenarios.replay import RecordedProvider, replay_inbox
from railbench.scenarios.runner import Run, fresh_database, run
from railbench.scenarios.summary import ledger_summary
from tests.integration.helpers import unique

pytestmark = pytest.mark.integration

SCENARIOS = Path(__file__).parents[2] / "scenarios"
JOB = SystemJob(name="daily-close-test", version="1.0.0")
MARISOL = Closer(operator_id="op-marisol")
OVERRIDE = NewDailyClose(actor=MARISOL, override=Override(reason="closing it for a test"))
# Banking Days no other test in the module closes, one or more per test.
_DAYS = banking_days_from(date(2031, 1, 6))
# Well after every day the tests close, so each has ended.
LATER = datetime(2032, 1, 1, tzinfo=UTC)


def a_day() -> date:
    return next(_DAYS)


def noon(day: date) -> datetime:
    return at_new_york(day, time(12))


@dataclass
class Ledger:
    """A database of the module's own, with the app role's Journal and Daily Close."""

    owner: Engine
    app: Engine
    clock: ManualClock
    journal: Journal
    closes: DailyCloses

    def close(self, day: date) -> None:
        self.closes.close(day, OVERRIDE)

    def accounts(self) -> tuple[str, str]:
        clearing, customer = unique("clearing"), unique("customer")
        self.journal.open_account(NewAccount(code=clearing, type=AccountType.ASSET, currency="USD"))
        self.journal.open_account(
            NewAccount(code=customer, type=AccountType.LIABILITY, currency="USD")
        )
        return clearing, customer

    def transaction(
        self, at: datetime, status: TransactionStatus = TransactionStatus.POSTED, **extra: Any
    ) -> NewTransaction:
        clearing, customer = self.accounts()
        return NewTransaction(
            idempotency_key=unique("txn"),
            actor=JOB,
            effective_at=at,
            status=status,
            entries=[
                NewEntry(account=clearing, currency="USD", amount=700),
                NewEntry(account=customer, currency="USD", amount=-700),
            ],
            **extra,
        )


@pytest.fixture(scope="module")
def ledger(database_url: str) -> Iterator[Ledger]:
    with fresh_database(database_url, prefix="close") as url:
        owner, app = create_engine(url), make_engine(url, role=LEDGER_APP_ROLE)
        clock = ManualClock(LATER)
        try:
            yield Ledger(
                owner,
                app,
                clock,
                Journal(app, clock),
                DailyCloses(app, clock, [Reconciliation(app, clock, CsvReports("simulator"))], 0),
            )
        finally:
            app.dispose()
            owner.dispose()


# The Journal refuses a closed day.


def test_posting_an_entry_inside_a_closed_day_fails_and_the_next_day_is_open(
    ledger: Ledger,
) -> None:
    day, following = a_day(), a_day()
    ledger.close(day)

    with pytest.raises(DayClosed, match=f"Banking Day {day} is closed"):
        ledger.journal.post(ledger.transaction(noon(day)))
    with pytest.raises(DayClosed):  # its first and last instants are inside it
        ledger.journal.post(ledger.transaction(banking_day_starts(day)))
    with pytest.raises(DayClosed):
        ledger.journal.post(
            ledger.transaction(banking_day_starts(day + timedelta(days=1)) - timedelta(seconds=1))
        )

    posted = ledger.journal.post(ledger.transaction(banking_day_starts(following)))
    assert posted.transaction.relates_to_day is None


def test_settling_holding_and_releasing_inside_a_closed_day_fail(ledger: Ledger) -> None:
    before, day = a_day(), a_day()
    pending = ledger.journal.post(
        ledger.transaction(noon(before), TransactionStatus.PENDING)
    ).transaction
    customer = pending.entries[1].account
    hold = ledger.journal.place_hold(
        NewHold(
            idempotency_key=unique("hold"),
            actor=JOB,
            effective_at=noon(before),
            account=customer,
            currency="USD",
            amount=100,
        )
    ).hold
    ledger.close(day)

    with pytest.raises(DayClosed):
        ledger.journal.settle(
            pending.id,
            SettlementRequest(idempotency_key=unique("s"), actor=JOB, effective_at=noon(day)),
        )
    with pytest.raises(DayClosed):
        ledger.journal.place_hold(
            NewHold(
                idempotency_key=unique("hold"),
                actor=JOB,
                effective_at=noon(day),
                account=customer,
                currency="USD",
                amount=100,
            )
        )
    with pytest.raises(DayClosed):
        ledger.journal.release_hold(
            hold.id,
            ReleaseRequest(idempotency_key=unique("r"), actor=JOB, effective_at=noon(day)),
        )
    assert ledger.journal.hold(hold.id).ended is None
    assert ledger.journal.transaction(pending.id).settlement is None


def test_a_retry_of_something_written_before_the_close_still_returns_the_original(
    ledger: Ledger,
) -> None:
    day = a_day()
    new = ledger.transaction(noon(day))
    original = ledger.journal.post(new).transaction
    hold = NewHold(
        idempotency_key=unique("hold"),
        actor=JOB,
        effective_at=noon(day),
        account=original.entries[1].account,
        currency="USD",
        amount=100,
    )
    placed = ledger.journal.place_hold(hold).hold
    ledger.close(day)

    again = ledger.journal.post(new)
    held = ledger.journal.place_hold(hold)

    assert (again.replayed, again.transaction) == (True, original)
    assert (held.replayed, held.hold) == (True, placed)


def test_a_correction_takes_effect_on_the_next_open_day_and_names_the_closed_one(
    ledger: Ledger,
) -> None:
    day, also_closed, following = a_day(), a_day(), a_day()
    ledger.close(day)
    ledger.close(also_closed)

    placed = ledger.journal.placement(noon(day))
    corrected = ledger.journal.post(
        ledger.transaction(placed.effective_at, relates_to_day=placed.relates_to_day)
    ).transaction

    assert placed.effective_at == banking_day_starts(following)
    assert corrected.relates_to_day == day
    assert {entry.effective_at for entry in corrected.entries} == {banking_day_starts(following)}
    assert ledger.journal.placement(noon(following)).relates_to_day is None


def test_a_correction_must_name_a_closed_day_before_its_own(ledger: Ledger) -> None:
    open_day, day, following = a_day(), a_day(), a_day()
    ledger.close(day)

    with pytest.raises(NotAClosedDay, match="not a closed Banking Day"):
        ledger.journal.post(ledger.transaction(noon(following), relates_to_day=open_day))
    with pytest.raises(NotAClosedDay, match="after it"):
        ledger.journal.post(ledger.transaction(noon(open_day), relates_to_day=day))


def test_reversing_a_transaction_from_a_closed_day_is_a_correction(ledger: Ledger) -> None:
    day = a_day()
    original = ledger.journal.post(ledger.transaction(noon(day))).transaction
    ledger.close(day)

    with pytest.raises(DayClosed):
        ledger.journal.reverse(
            original.id,
            ReversalRequest(idempotency_key=unique("rev"), actor=JOB, effective_at=noon(day)),
        )
    placed = ledger.journal.placement(noon(day))
    reversal = ledger.journal.reverse(
        original.id,
        ReversalRequest(
            idempotency_key=unique("rev"),
            actor=JOB,
            effective_at=placed.effective_at,
            relates_to_day=placed.relates_to_day,
        ),
    ).transaction

    assert (reversal.reverses, reversal.relates_to_day) == (original.id, day)


def test_the_api_refuses_a_transaction_inside_a_closed_day(ledger: Ledger) -> None:
    day = a_day()
    ledger.close(day)
    client = TestClient(
        create_ledger_app(ledger.app, ledger.clock, provider=RecordedProvider("simulator", {}))
    )

    refused = client.post(
        "/transactions", json=ledger.transaction(noon(day)).model_dump(mode="json")
    )

    assert refused.status_code == 422
    assert "closed" in refused.json()["detail"]


# The database refuses a closed day too, whoever writes.


def test_the_database_refuses_an_entry_inside_a_closed_day_even_from_the_owner(
    ledger: Ledger,
) -> None:
    day = a_day()
    posted = ledger.journal.post(ledger.transaction(noon(a_day()))).transaction
    ledger.close(day)

    with pytest.raises(DBAPIError) as raised, ledger.owner.begin() as connection:
        _insert_entry(connection, posted.id, noon(day))

    assert type(raised.value.orig) is psycopg.errors.CheckViolation
    assert _constraint(raised.value) == "effective_in_closed_day"


def test_the_database_holds_a_correction_to_a_closed_day_before_its_own(ledger: Ledger) -> None:
    open_day, day = a_day(), a_day()
    ledger.close(day)

    with pytest.raises(DBAPIError) as raised, ledger.owner.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO ledger.transactions (idempotency_key, payload_fingerprint, "
                "status, recorded_at, relates_to_day) VALUES (:key, :fp, 'posted', :at, :day)"
            ),
            {"key": unique("raw"), "fp": "0" * 64, "at": LATER, "day": open_day},
        )
    assert type(raised.value.orig) is psycopg.errors.ForeignKeyViolation


EDITS = {
    "update": "UPDATE ledger.daily_closes SET override_reason = 'edited'",
    "delete": "DELETE FROM ledger.daily_closes",
    "truncate": "TRUNCATE ledger.daily_closes CASCADE",
}


@pytest.mark.parametrize("edit", sorted(EDITS))
def test_daily_closes_are_append_only(ledger: Ledger, edit: str) -> None:
    ledger.close(a_day())

    with pytest.raises(DBAPIError) as as_app, ledger.app.begin() as connection:
        connection.execute(text(EDITS[edit]))
    with pytest.raises(DBAPIError) as as_owner, ledger.owner.begin() as connection:
        connection.execute(text(EDITS[edit]))

    assert type(as_app.value.orig) is psycopg.errors.InsufficientPrivilege
    assert type(as_owner.value.orig) is psycopg.errors.RestrictViolation


def test_a_select_only_reader_sees_the_closes(ledger: Ledger) -> None:
    """Closes are Ledger facts a read-only role can follow (the MCP server's, #11), though
    nothing it does can close a day."""
    ledger.close(day := a_day())
    with ledger.owner.begin() as connection:
        connection.execute(
            text(
                "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'close_reader')"
                " THEN CREATE ROLE close_reader NOLOGIN; END IF; END $$"
            )
        )
        connection.execute(text("GRANT USAGE ON SCHEMA ledger TO close_reader"))
        connection.execute(text("GRANT SELECT ON ledger.daily_closes TO close_reader"))
    reader = make_engine(str(ledger.owner.url.render_as_string(False)), role="close_reader")
    try:
        with reader.connect() as connection:
            days = set(connection.scalars(text("SELECT banking_day FROM ledger.daily_closes")))
        assert day in days
        with pytest.raises(DBAPIError) as raised, reader.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO ledger.daily_closes (banking_day, actor_operator_id, "
                    "threshold_cents, reconciliation, recorded_at) "
                    "VALUES (:day, 'op-model', 0, '[]', :at)"
                ),
                {"day": a_day(), "at": LATER},
            )
        assert type(raised.value.orig) is psycopg.errors.InsufficientPrivilege
    finally:
        reader.dispose()


# Closing and writing never race.

WAIT = 1.0  # seconds a blocked side is given to show it's blocked


def test_a_close_waits_for_a_write_already_inside_the_day_to_commit(ledger: Ledger) -> None:
    day = a_day()
    new = ledger.transaction(noon(day))
    with ThreadPoolExecutor(1) as pool, ledger.app.connect() as connection:
        with connection.begin():
            ledger.journal.within(connection).post(new)
            closing = pool.submit(ledger.close, day)
            with pytest.raises(TimeoutError):
                closing.result(timeout=WAIT)  # held back by the write's lock on the day
        closing.result(timeout=10)  # the write committed, then the day closed

    assert ledger.journal.post(new).replayed  # the write is in, before the close
    with pytest.raises(DayClosed):
        ledger.journal.post(ledger.transaction(noon(day)))


def _journal_write(ledger: Ledger, at: datetime) -> Callable[[], object]:
    new = ledger.transaction(at)
    return lambda: ledger.journal.post(new)


def _raw_write(ledger: Ledger, at: datetime) -> Callable[[], object]:
    """An Entry written straight into the database by its owner, past the Journal."""
    posted = ledger.journal.post(ledger.transaction(noon(a_day()))).transaction

    def write() -> None:
        with ledger.owner.begin() as connection:
            _insert_entry(connection, posted.id, at)

    return write


@pytest.mark.parametrize("writer", [_journal_write, _raw_write], ids=["journal", "database"])
def test_a_write_waits_for_a_close_in_progress_and_then_finds_the_day_closed(
    ledger: Ledger, writer: Callable[[Ledger, datetime], Callable[[], object]]
) -> None:
    day = a_day()
    write = writer(ledger, noon(day))
    with ThreadPoolExecutor(1) as pool, ledger.app.connect() as connection:
        with connection.begin():
            _insert_close(connection, day)  # its trigger takes the day's lock exclusively
            writing = pool.submit(write)
            with pytest.raises(TimeoutError):
                writing.result(timeout=WAIT)  # held back by the close
        with pytest.raises((DayClosed, DBAPIError)) as raised:
            writing.result(timeout=10)

    assert "closed" in str(raised.value)
    with ledger.owner.connect() as connection:
        inside = connection.scalar(
            select(entries.c.id).where(
                entries.c.effective_at >= banking_day_starts(day),
                entries.c.effective_at < banking_day_starts(day + timedelta(days=1)),
            )
        )
    assert inside is None


def _insert_close(connection: Any, day: date) -> None:
    connection.execute(
        text(
            "INSERT INTO ledger.daily_closes (banking_day, actor_operator_id, override_reason, "
            "threshold_cents, reconciliation, recorded_at) "
            "VALUES (:day, 'op-marisol', 'a test', 0, '[]', :at)"
        ),
        {"day": day, "at": LATER},
    )


def _insert_entry(connection: Any, transaction_id: int, at: datetime) -> None:
    account_id = connection.scalar(
        text("SELECT account_id FROM ledger.entries WHERE transaction_id = :t LIMIT 1"),
        {"t": transaction_id},
    )
    connection.execute(
        text(
            "INSERT INTO ledger.entries (transaction_id, account_id, currency, amount, "
            "effective_at, recorded_at, actor_kind, actor_job_name, actor_job_version) "
            "VALUES (:t, :a, 'USD', 1, :at, :at, 'system_job', 'raw', '1')"
        ),
        {"t": transaction_id, "a": account_id, "at": at},
    )


@pytest.mark.parametrize("day", [date(1969, 12, 31), date(2026, 9, 8)], ids=["1969", "2026"])
def test_python_and_the_trigger_lock_a_day_by_the_same_key(ledger: Ledger, day: date) -> None:
    """The Journal and the close lock in Python, the triggers in SQL: the same key, a day
    before 1970 (negative) included, or they wouldn't wait for each other."""
    with ledger.app.connect() as holder, ledger.app.connect() as other:
        with holder.begin():
            lock_exact(holder, LockSpace.DAILY_CLOSE, day_key(day))
            with other.begin():
                taken = other.scalar(
                    text(
                        "SELECT pg_try_advisory_xact_lock_shared(:space, "
                        "CAST(:day AS DATE) - DATE '1970-01-01')"
                    ),
                    {"space": int(LockSpace.DAILY_CLOSE), "day": day},
                )
                key = other.scalar(
                    text("SELECT CAST(:day AS DATE) - DATE '1970-01-01'"), {"day": day}
                )
        assert (taken, key) == (False, day_key(day))


def test_the_database_holds_a_corrections_settlement_after_its_day(ledger: Ledger) -> None:
    before, day, following = a_day(), a_day(), a_day()
    ledger.close(day)
    pending = ledger.journal.post(
        ledger.transaction(
            banking_day_starts(following), TransactionStatus.PENDING, relates_to_day=day
        )
    ).transaction

    with pytest.raises(DBAPIError) as raised, ledger.owner.begin() as connection:
        # An open day, but not after the day the correction relates to.
        connection.execute(
            text(
                "INSERT INTO ledger.settlements (transaction_id, idempotency_key, "
                "payload_fingerprint, effective_at, recorded_at, actor_kind, actor_job_name, "
                "actor_job_version) VALUES (:t, :key, :fp, :at, :at, 'system_job', 'raw', '1')"
            ),
            {"t": pending.id, "key": unique("raw"), "fp": "0" * 64, "at": noon(before)},
        )
    assert _constraint(raised.value) == "correction_after_its_day"


def _constraint(error: DBAPIError) -> str | None:
    assert isinstance(error.orig, psycopg.Error)
    return error.orig.diag.constraint_name


def test_placement_waits_for_a_close_of_the_day_it_chose_and_then_chooses_again(
    ledger: Ledger,
) -> None:
    day, chosen, following = a_day(), a_day(), a_day()
    ledger.close(day)

    def correct() -> Any:
        with ledger.app.connect() as connection, connection.begin():
            journal = ledger.journal.within(connection)
            placed = journal.placement(noon(day))
            return journal.post(
                ledger.transaction(placed.effective_at, relates_to_day=placed.relates_to_day)
            ).transaction

    with ThreadPoolExecutor(1) as pool, ledger.app.connect() as connection:
        with connection.begin():
            _insert_close(connection, chosen)  # the next open day, closing as we speak
            correcting = pool.submit(correct)
            with pytest.raises(TimeoutError):
                correcting.result(timeout=WAIT)
        corrected = correcting.result(timeout=10)

    assert corrected.relates_to_day == day
    assert {e.effective_at for e in corrected.entries} == {banking_day_starts(following)}


def test_an_availability_release_inside_a_closed_day_is_logged_and_the_rest_still_move(
    ledger: Ledger, caplog: pytest.LogCaptureFixture
) -> None:
    settled_on = a_day()
    a_day()
    due_day = a_day()  # the second Banking Day after it, when its funds become Available
    stuck = _settled_pull(ledger, noon(settled_on))
    fine = _settled_pull(ledger, noon(date(2031, 12, 1)))
    ledger.close(due_day)
    payments = Payments(ledger.app, ledger.clock, ledger.journal, RecordedProvider("simulator", {}))

    with caplog.at_level(logging.WARNING):
        moved = payments.make_available()

    assert moved >= 1
    assert ledger.journal.hold(stuck).ended is None
    assert ledger.journal.hold(fine).ended is not None
    [refused] = [r for r in caplog.records if r.getMessage() == "ACH funds not made Available"]
    assert "closed" in refused.__dict__["reason"]


def _settled_pull(ledger: Ledger, settled_at: datetime) -> int:
    """A settled ACH pull with its availability Hold, written by hand: the Hold through the
    Journal, the Payment and its state changes straight into the database."""
    _clearing, customer = ledger.accounts()
    hold = ledger.journal.place_hold(
        NewHold(
            idempotency_key=unique("availability"),
            actor=JOB,
            effective_at=settled_at,
            account=customer,
            currency="USD",
            amount=700,
        )
    ).hold
    with ledger.owner.begin() as connection:
        payment_id = connection.scalar(
            text(
                "INSERT INTO payments.payments (idempotency_key, payload_fingerprint, provider, "
                "provider_payment_id, rail, direction, customer_account, currency, amount, "
                "description, recorded_at) VALUES (:key, :fp, 'simulator', :key, 'ach', 'pull', "
                ":customer, 'USD', 700, '', :at) RETURNING id"
            ),
            {"key": unique("pull"), "fp": "0" * 64, "customer": customer, "at": settled_at},
        )
        for state, hold_id in (("created", None), ("settled", hold.id)):
            connection.execute(
                text(
                    "INSERT INTO payments.transitions (payment_id, state, job_name, "
                    "job_version, hold_id, effective_at, recorded_at) "
                    "VALUES (:p, :state, 'by-hand', '1', :hold, :at, :at)"
                ),
                {"p": payment_id, "state": state, "hold": hold_id, "at": settled_at},
            )
    return hold.id


# Whether a day may close, against a reconciled Scenario.

THURSDAY, FRIDAY, TUESDAY, WEDNESDAY, THURSDAY_10 = (
    date(2026, 9, 3),
    date(2026, 9, 4),
    date(2026, 9, 8),
    date(2026, 9, 9),
    date(2026, 9, 10),
)


@dataclass(frozen=True)
class Reconciled:
    url: str
    engine: Engine
    clock: ManualClock
    reconciliation: Reconciliation

    def closes(self, threshold_cents: int = 0) -> DailyCloses:
        return DailyCloses(self.engine, self.clock, [self.reconciliation], threshold_cents)


@pytest.fixture(scope="module")
def reconciled(database_url: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Reconciled]:
    """The Settlement Report Faults Scenario, reconciled: Thursday 3 has a duplicate (27000
    open), Friday 4 four Breaks (25500), Tuesday 8 the orphan adjustment (450), Wednesday 9
    none, and Thursday 10 isn't reconciled (Friday 11's report never comes)."""
    with fresh_database(database_url, prefix="closeable") as url:
        found = run(
            load(SCENARIOS / "settlement-report-faults.yaml"),
            url,
            manifest_path=tmp_path_factory.mktemp("manifests") / "faults.json",
        )
        engine = make_engine(url, role=LEDGER_APP_ROLE)
        clock = ManualClock(max(found.ticks[-1], datetime(2026, 9, 20, tzinfo=UTC)))
        try:
            yield Reconciled(
                url, engine, clock, Reconciliation(engine, clock, CsvReports("simulator"))
            )
        finally:
            engine.dispose()


def test_a_close_waits_for_a_reconciliation_run_of_the_day_and_counts_its_breaks(
    reconciled: Reconciled,
) -> None:
    """A run in flight that adds a Break to Wednesday 9 (stood in for by its lock and an
    uncommitted Break) holds the close back; the close then sees the Break and refuses."""
    owner = create_engine(reconciled.url)
    identity = "brk_" + "0" * 24
    try:
        with ThreadPoolExecutor(1) as pool, owner.connect() as connection:
            with connection.begin():
                lock_name(
                    connection,
                    LockSpace.RECONCILIATION,
                    run_lock_key(ReportDay("simulator", WEDNESDAY)),
                )
                connection.execute(
                    text(
                        "INSERT INTO reconciliation.breaks (id, run_id, provider, banking_day, "
                        "break_type, match_key, exposure, currency, facts, detected_at) "
                        "SELECT :id, id, provider, banking_day, 'status_mismatch', 'by-hand', "
                        "300, 'USD', '{}', recorded_at FROM reconciliation.runs "
                        "WHERE banking_day = :day"
                    ),
                    {"id": identity, "day": WEDNESDAY},
                )
                closing = pool.submit(
                    reconciled.closes().close, WEDNESDAY, NewDailyClose(actor=MARISOL)
                )
                with pytest.raises(TimeoutError):
                    closing.result(timeout=WAIT)
            with pytest.raises(CloseRefused, match="300 USD"):
                closing.result(timeout=10)
    finally:
        owner.dispose()
    # Resolved, so the next test finds Wednesday 9 with nothing open.
    reconciled.reconciliation.resolve(
        identity, NewResolution(actor=Resolver(operator_id="op-marisol"), reason="by hand")
    )


def test_a_reconciled_day_with_no_open_breaks_closes_once(reconciled: Reconciled) -> None:
    closes = reconciled.closes()
    new = NewDailyClose(actor=MARISOL)

    first = closes.close(WEDNESDAY, new)
    again = closes.close(WEDNESDAY, new)
    closed = first.close

    assert (first.replayed, again.replayed) == (False, True)
    assert again.close == closed == closes.find(WEDNESDAY)
    assert closed.override is None
    assert [(s.provider, s.reconciled, s.open_breaks) for s in closed.reconciliation] == [
        ("simulator", True, 0)
    ]
    assert closed.recorded_at == reconciled.clock.now()
    with pytest.raises(AlreadyClosed):
        closes.close(WEDNESDAY, OVERRIDE)
    with pytest.raises(AlreadyClosed):
        closes.close(WEDNESDAY, NewDailyClose(actor=Closer(operator_id="op-other")))


def test_open_breaks_up_to_the_threshold_close_a_day_and_above_it_do_not(
    reconciled: Reconciled,
) -> None:
    with pytest.raises(CloseRefused, match="27000 USD"):
        reconciled.closes(threshold_cents=26_999).close(THURSDAY, NewDailyClose(actor=MARISOL))

    closed = (
        reconciled.closes(threshold_cents=27_000)
        .close(THURSDAY, NewDailyClose(actor=MARISOL))
        .close
    )

    assert closed.threshold_cents == 27_000
    assert closed.reconciliation[0].open_exposure == {"USD": 27_000}


def test_a_close_waits_for_a_resolution_in_flight_and_records_what_it_checked(
    reconciled: Reconciled,
) -> None:
    """Tuesday 8's one Break is being resolved (its lock held, the resolution uncommitted)
    when the close starts: the close waits, then checks and records the day with it
    resolved, never a status read before the resolution committed."""
    closes = reconciled.closes()
    with pytest.raises(CloseRefused, match="above the threshold"):
        closes.close(TUESDAY, NewDailyClose(actor=MARISOL))
    [orphan] = reconciled.reconciliation.breaks(banking_day=TUESDAY)
    assert orphan.break_type is BreakType.MISSING_IN_LEDGER
    with ThreadPoolExecutor(1) as pool, reconciled.engine.connect() as connection:
        with connection.begin():
            lock_name(connection, LockSpace.BREAK, break_lock_key(orphan.id))
            connection.execute(
                text(
                    "INSERT INTO reconciliation.break_resolutions (break_id, "
                    "actor_operator_id, reason, recorded_at) VALUES (:id, 'op-marisol', "
                    "'a stranger''s fee', :at)"
                ),
                {"id": orphan.id, "at": reconciled.clock.now()},
            )
            closing = pool.submit(closes.close, TUESDAY, NewDailyClose(actor=MARISOL))
            with pytest.raises(TimeoutError):
                closing.result(timeout=WAIT)
        closed = closing.result(timeout=10).close

    assert closed.reconciliation[0].open_breaks == 0


def test_an_override_closes_a_day_with_open_breaks_and_records_who_why_and_what_was_open(
    reconciled: Reconciled,
) -> None:
    with pytest.raises(CloseRefused):
        reconciled.closes(threshold_cents=25_499).close(FRIDAY, NewDailyClose(actor=MARISOL))
    override = NewDailyClose(
        actor=Closer(operator_id="op-marisol", proposal_id="prop-1"),
        override=Override(reason="the four Breaks are with the Provider; closing on time"),
    )

    closed = reconciled.closes().close(FRIDAY, override).close

    assert (closed.actor, closed.override) == (override.actor, override.override)
    [status] = closed.reconciliation
    assert (status.reconciled, status.open_breaks, status.open_exposure) == (
        True,
        4,
        {"USD": 25_500},
    )


def test_a_day_not_reconciled_closes_only_with_an_override(reconciled: Reconciled) -> None:
    with pytest.raises(CloseRefused, match="not reconciled by simulator"):
        reconciled.closes().close(THURSDAY_10, NewDailyClose(actor=MARISOL))

    closed = reconciled.closes().close(THURSDAY_10, OVERRIDE).close

    assert closed.reconciliation[0].reconciled is False


def test_a_day_closes_only_once_it_has_ended_and_only_a_banking_day(
    reconciled: Reconciled,
) -> None:
    closes = DailyCloses(
        reconciled.engine,
        ManualClock(banking_day_starts(date(2026, 9, 15)) - timedelta(seconds=1)),
        [reconciled.reconciliation],
        0,
    )
    with pytest.raises(CloseRefused, match="hasn't ended"):
        closes.close(date(2026, 9, 14), OVERRIDE)
    with pytest.raises(CloseRefused, match="not a Banking Day"):
        closes.close(date(2026, 9, 7), OVERRIDE)  # Labor Day
    with pytest.raises(DailyCloseNotFound):
        closes.find(date(2026, 9, 14))


def test_the_api_closes_a_day_lists_closes_and_reads_one(reconciled: Reconciled) -> None:
    client = TestClient(
        create_ledger_app(
            reconciled.engine, reconciled.clock, provider=RecordedProvider("simulator", {})
        )
    )
    day = "2026-09-11"  # Friday 11: nothing reconciled
    body = {"actor": {"operator_id": "op-marisol"}}

    assert client.post(f"/daily-closes/{day}", json=body).status_code == 409
    assert client.post(f"/daily-closes/{day}", json={"actor": {}}).status_code == 422
    blank = body | {"override": {"reason": "  "}}
    assert client.post(f"/daily-closes/{day}", json=blank).status_code == 422
    assert client.get(f"/daily-closes/{day}").status_code == 404
    overridden = body | {"override": {"reason": "no report came"}}
    created = client.post(f"/daily-closes/{day}", json=overridden)
    again = client.post(f"/daily-closes/{day}", json=overridden)

    assert created.status_code == 201, created.text
    assert created.headers["Location"] == f"/daily-closes/{day}"
    assert (again.status_code, again.headers["Idempotent-Replayed"]) == (200, "true")
    assert client.post(f"/daily-closes/{day}", json=body).status_code == 409
    assert client.get(f"/daily-closes/{day}").json() == created.json()
    assert day in [c["banking_day"] for c in client.get("/daily-closes").json()]


def test_close_day_from_the_command_line(
    reconciled: Reconciled, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """On the wall clock, which is long past September 2026."""
    monkeypatch.setenv("DATABASE_URL", reconciled.url)
    day = "2026-09-14"

    refused = cli.main(["close-day", day, "--operator", "op-marisol"])
    closed = cli.main(
        ["close-day", day, "--operator", "op-marisol", "--override-reason", "no reports"]
    )

    assert (refused, closed) == (2, 0)
    out = capsys.readouterr()
    assert "not reconciled" in out.err
    assert f"{day} closed with an override by op-marisol" in out.out


# The issue's case, end to end: a Provider Adjustment arriving for a closed day.


@dataclass(frozen=True)
class Kept:
    url: str
    found: Run


@pytest.fixture(scope="module")
def adjusted(database_url: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Kept]:
    with fresh_database(database_url, prefix="adjusted") as url:
        yield Kept(
            url,
            run(
                load(SCENARIOS / "provider-adjustment-on-a-closed-day.yaml"),
                url,
                manifest_path=tmp_path_factory.mktemp("manifests") / "adjusted.json",
            ),
        )


def test_a_provider_adjustment_for_a_closed_day_takes_effect_on_the_next_open_day(
    adjusted: Kept,
) -> None:
    summary = adjusted.found.summary
    [report] = summary["settlement_reports"]["simulator:2026-09-08"]
    [line] = [line for line in report["lines"] if line["type"] == "adjustment"]
    assert [d["outcome"] for d in line["adjustments"]] == ["pending", "booked"]
    booked = line["adjustments"][-1]
    corrections = {
        key: t for key, t in summary["transactions"].items() if t["relates_to_day"] is not None
    }

    assert set(corrections) == {booked["transaction"], f"{booked['transaction']}:bank-cash"}
    wednesday_midnight = banking_day_starts(WEDNESDAY)
    for correction in corrections.values():
        assert correction["relates_to_day"] == "2026-09-08"
        assert {datetime.fromisoformat(e[3]) for e in correction["entries"]} == {wednesday_midnight}
    by_account = {e[0]: e[2] for e in corrections[booked["transaction"]]["entries"]}
    assert by_account["provider-fees:usd"] == 100
    # It was decided after the close, once the late webhook landed on Saturday 12.
    close = summary["daily_closes"]["2026-09-08"]
    decided_at = datetime.fromisoformat(booked["recorded_at"])
    assert decided_at > datetime.fromisoformat(close["recorded_at"])
    assert decided_at == at_new_york(
        date(2026, 9, 12), datetime.min.time().replace(hour=8, minute=30)
    )
    assert close["override"]["reason"].startswith("Rosa's settlement webhook is late")
    assert close["actor"]["operator_id"] == "op-marisol"
    [status] = close["reconciliation"]
    assert (status["reconciled"], status["open_exposure"]) == (True, {"USD": 100})


def test_the_adjustment_shows_where_it_took_effect_and_the_day_it_relates_to(
    adjusted: Kept,
) -> None:
    engine = make_engine(adjusted.url, role=LEDGER_APP_ROLE)
    try:
        client = TestClient(
            create_ledger_app(
                engine,
                ManualClock(adjusted.found.ticks[-1]),
                provider=RecordedProvider("simulator", {}),
            )
        )
        [report] = client.get("/settlement-reports/simulator/2026-09-08").json()
        [adjustment] = [line["adjustment"] for line in report["lines"] if line["adjustment"]]
        assert adjustment["outcome"] == "booked"
        assert datetime.fromisoformat(adjustment["effective_at"]) == banking_day_starts(WEDNESDAY)
        assert adjustment["relates_to_day"] == "2026-09-08"
        transaction = client.get(f"/transactions/{adjustment['transaction_id']}").json()
        assert transaction["relates_to_day"] == "2026-09-08"
    finally:
        engine.dispose()


def test_nothing_took_effect_inside_the_closed_day(adjusted: Kept) -> None:
    owner = create_engine(adjusted.url)
    try:
        with owner.connect() as connection:
            inside = {
                table: connection.scalar(
                    text(
                        f"SELECT count(*) FROM ledger.{table} WHERE "
                        "(effective_at AT TIME ZONE 'America/New_York')::date = '2026-09-08'"
                    )
                )
                for table in ("entries", "settlements", "holds", "hold_ends")
            }
    finally:
        owner.dispose()
    assert inside == dict.fromkeys(inside, 0)


def test_the_closed_day_scenario_replays_exactly(adjusted: Kept, database_url: str) -> None:
    with fresh_database(database_url, prefix="adjusted_replay") as target_url:
        owner = create_engine(adjusted.url)
        target = make_engine(target_url, role=LEDGER_APP_ROLE)
        try:
            replay_inbox(owner, target)
        finally:
            owner.dispose()
            target.dispose()
        replayed = create_engine(target_url)
        try:
            assert ledger_summary(replayed) == adjusted.found.summary
        finally:
            replayed.dispose()


# A Provider Event whose booking falls inside a closed day is refused, not moved.

SETTLED_INTO_A_CLOSED_DAY = Scenario.model_validate(
    {
        "name": "settled-into-a-closed-day",
        "start": "2026-09-03T15:00:00-04:00",
        "customers": [{"id": "c-rosa", "name": "Rosa Kettleby"}],
        "payments": [{"id": "rosa-funding", "customer": "c-rosa", "amount": 5000}],
        # Friday 4, the day the pull settles, closed with an override before its webhook.
        "daily_closes": [
            {"day": "2026-09-04", "at": "P6DT18H", "operator": "op-marisol", "override": "late"}
        ],
        "faults": [
            {
                "id": "rosa-settled-late",
                "kind": "delay",
                "payment": "rosa-funding",
                "event": "settled",
                "by": "P8D",
            }
        ],
    }
)


@pytest.fixture(scope="module")
def refused(database_url: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Kept]:
    with fresh_database(database_url, prefix="refused") as url:
        yield Kept(
            url,
            run(
                SETTLED_INTO_A_CLOSED_DAY,
                url,
                manifest_path=tmp_path_factory.mktemp("manifests") / "refused.json",
            ),
        )


def test_a_settlement_webhook_for_a_closed_day_is_an_inbox_exception_with_no_ledger_write(
    refused: Kept,
) -> None:
    [payment] = refused.found.summary["payments"].values()
    outcomes = [(o["outcome"], o["detail"]) for o in payment["inbox_outcomes"]]

    assert ("exception", outcomes[-1][1]) == outcomes[-1]
    assert "Banking Day 2026-09-04 is closed" in outcomes[-1][1]
    assert [t["state"] for t in payment["transitions"]] == ["created", "submitted"]
    # Only the pending funding: no Settlement, no sweep to Bank Cash, no Hold.
    [funding] = refused.found.summary["transactions"].values()
    assert (funding["status"], funding["settlement"]) == ("pending", None)
    assert refused.found.summary["holds"] == {}


def test_the_refused_settlement_replays_the_same_way(refused: Kept, database_url: str) -> None:
    with fresh_database(database_url, prefix="refused_replay") as target_url:
        owner = create_engine(refused.url)
        target = make_engine(target_url, role=LEDGER_APP_ROLE)
        try:
            replay_inbox(owner, target)
        finally:
            owner.dispose()
            target.dispose()
        replayed = create_engine(target_url)
        try:
            assert ledger_summary(replayed) == refused.found.summary
        finally:
            replayed.dispose()
