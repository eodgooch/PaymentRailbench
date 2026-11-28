"""Replay a Ledger's Inbox from scratch into an empty database (SPEC §4.2, ADR 0011).

The Ledger's inputs are its own decisions (open an Account, originate a Payment, close an
auction), the Provider Events in its Inbox, and its Clock (when its jobs ran). All three
are read back from the source database itself, nothing from the process that wrote it, and
fed in the same order, at the same Clock times, into a freshly migrated database: Accounts
and Payments as recorded (a stand-in Provider answers each origination with the Provider's
ID it gave the first time), each Auction Close from its lots and Payout requests with the fee
and Instant Payout limit it was booked under, every Inbox body applied through
`Payments.replay` at the time it was first received, and the availability and Payout
release jobs run at each moment they recorded doing something, and every Settlement Report
the Ledger received, raw, at the time it received it (ADR 0014), so its lines, and its
Provider Adjustments' bookings, come out the same. At one moment they go in this order:
Accounts, Auction Closes, originations, Provider Events, the two jobs, the ingest job's
retries of pending Provider Adjustments (at each moment one was decided), then Settlement
Reports, in the order received, then Reconciliation, at each moment it recorded a run
(ADR 0015; it reads only what the Ledger knew when the day's second report arrived, so it
finds the same Breaks), then each Daily Close, at the moment it was recorded, as recorded
(ADR 0016): not checked again, since the Break resolutions it may have waited for aren't
replayed, so every write after it finds the day closed, and every correction is placed on
the day it was first placed on. A Break's resolution is a person's act, like a Transaction posted
through the API, and isn't replayed. Every
Payment is originated from its row, a Payout's too, naming the Hold that reserves it (found
in the target by the Hold's Idempotency Key), so a Payout's Payment exists before Provider
Events about it arrive, even when the run made it and heard of it at one Clock moment.
Booking an Auction Close doesn't depend on Payments originated at the same moment, so
putting it first changes nothing else.

Because the Ledger reads time only from its Clock, Recorded Times come out the same too, and
`ledger_summary` of the two databases must be equal.
"""

from collections.abc import Collection, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import IntEnum
from typing import Any

from sqlalchemy import Connection, Engine, select

from railbench.common.clock import ManualClock
from railbench.daily_close.model import DailyClose
from railbench.daily_close.service import DailyCloses, recorded_closes
from railbench.ledger.journal import Journal
from railbench.ledger.model import AccountType, NewAccount
from railbench.ledger.tables import accounts, holds
from railbench.marketplace.model import NewAuctionClose, NewLot
from railbench.marketplace.service import PAYOUT_JOB, AuctionTerms, Marketplace
from railbench.marketplace.tables import auction_closes, lots, payout_steps, payouts
from railbench.payments.model import AdjustmentOutcome, NewPayment
from railbench.payments.provider import (
    FetchedReport,
    PaymentOrder,
    ProviderEvent,
    ProviderPayment,
    SettlementReport,
    SimulatorProvider,
)
from railbench.payments.reports import SettlementReports
from railbench.payments.service import AVAILABILITY_JOB, PaymentNotYetKnown, Payments
from railbench.payments.state_machine import PaymentState
from railbench.payments.tables import (
    inbox,
    payments,
    provider_adjustments,
    settlement_reports,
    transitions,
)
from railbench.reconciliation.service import Reconciliation
from railbench.reconciliation.tables import runs


class RecordedProvider:
    """A Provider that answers from what the original Provider said: each origination gets
    the Provider's ID it got the first time. It reads events like the Simulator adapter and
    never verifies one (replayed bodies were verified when they first arrived)."""

    def __init__(self, name: str, provider_ids: Mapping[str, str]) -> None:
        self.name = name
        self._ids = provider_ids
        self._reader = SimulatorProvider("http://replay.invalid", "unused")

    def create_payment(self, order: PaymentOrder) -> ProviderPayment:
        return ProviderPayment(
            provider_payment_id=self._ids[order.idempotency_key], status=PaymentState.SUBMITTED
        )

    def get_payment(self, provider_payment_id: str) -> ProviderPayment:
        raise NotImplementedError("a replay never asks the Provider")

    def verify_event(self, body: bytes, headers: Mapping[str, str], now: datetime) -> None:
        raise NotImplementedError("a replay never verifies: the Inbox holds verified events")

    def read_event(self, body: bytes) -> ProviderEvent:
        return self._reader.read_event(body)

    def fetch_settlement_report(self, report_date: date) -> FetchedReport | None:
        raise NotImplementedError("a replay never asks the Provider")

    def verify_report(self, body: bytes, headers: Mapping[str, str], now: datetime) -> None:
        raise NotImplementedError("a replay never verifies: reports were verified when fetched")

    def read_settlement_report(self, report_date: date, body: bytes) -> SettlementReport:
        return self._reader.read_settlement_report(report_date, body)


def availability_job_runs(
    connection: Connection, payment_ids: Collection[int] | None = None
) -> list[datetime]:
    """When the Ledger's availability job did something, read from what it recorded: each
    `available` state change it appended, at its Recorded Time (the job's Clock reading).
    A run that released nothing wrote nothing, and replaying it would release nothing, so
    these are all the runs a replay needs."""
    query = select(transitions.c.recorded_at).where(
        transitions.c.job_name == AVAILABILITY_JOB.name,
        transitions.c.state == PaymentState.AVAILABLE,
    )
    if payment_ids is not None:
        query = query.where(transitions.c.payment_id.in_(payment_ids))
    return sorted(set(connection.scalars(query)))


def adjustment_retry_runs(connection: Connection) -> list[datetime]:
    """When the ingest job decided a Provider Adjustment it had left pending: each such
    decision, at its Recorded Time. A retry that decided nothing wrote nothing."""
    was_pending = select(provider_adjustments.c.line_id).where(
        provider_adjustments.c.outcome == AdjustmentOutcome.PENDING
    )
    query = select(provider_adjustments.c.recorded_at).where(
        provider_adjustments.c.outcome != AdjustmentOutcome.PENDING,
        provider_adjustments.c.line_id.in_(was_pending),
    )
    return sorted(set(connection.scalars(query)))


def payout_job_runs(connection: Connection) -> list[datetime]:
    """When the Payout release job did something: each step it appended, at its Recorded
    Time. (A run that only sent a Payment the Provider refused earlier wrote no step; that
    Payment is replayed as an origination.)"""
    query = select(payout_steps.c.recorded_at).where(payout_steps.c.job_name == PAYOUT_JOB.name)
    return sorted(set(connection.scalars(query)))


class StepKind(IntEnum):
    """What the Ledger did, in the order it does them at one moment of a run."""

    OPEN_ACCOUNT = 0
    CLOSE_AUCTION = 1
    ORIGINATE = 2
    RECEIVE_EVENT = 3
    RUN_AVAILABILITY_JOB = 4
    RUN_PAYOUT_JOB = 5
    RETRY_ADJUSTMENTS = 6
    RECEIVE_REPORT = 7
    RECONCILE = 8
    CLOSE_DAY = 9


@dataclass(frozen=True)
class Step:
    at: datetime
    kind: StepKind
    order: int  # the source row's id, to keep the original order within a moment
    row: Any = field(default=None, compare=False)

    @property
    def sort_key(self) -> tuple[datetime, int, int]:
        return (self.at, self.kind, self.order)


def replay_inbox(
    source: Engine, target: Engine, accounts_in_scope: Collection[str] | None = None
) -> None:
    """Rebuild the Ledger in `source` (read as its owner) into the empty `target` (written
    as the Ledger's app role), from the source database alone. `accounts_in_scope` limits the
    replay to the Payments funding those Customer Balances, and leaves Auction Closes out, for
    a source shared with other work."""
    with source.connect() as connection:
        account_rows = connection.execute(select(accounts).order_by(accounts.c.id)).all()
        payment_rows = connection.execute(select(payments).order_by(payments.c.id)).all()
        inbox_rows = connection.execute(select(inbox).order_by(inbox.c.id)).all()
        hold_keys = dict(connection.execute(select(holds.c.id, holds.c.idempotency_key)).all())
        if accounts_in_scope is not None:
            account_rows = [a for a in account_rows if a.code in accounts_in_scope]
            payment_rows = [p for p in payment_rows if p.customer_account in accounts_in_scope]
        job_runs = availability_job_runs(
            connection, None if accounts_in_scope is None else [p.id for p in payment_rows]
        )
        closes: list[tuple[Any, NewAuctionClose]] = []
        payout_runs: list[datetime] = []
        report_rows: list[Any] = []
        retry_runs: list[datetime] = []
        reconciled: list[datetime] = []
        day_closes: list[DailyClose] = []
        if accounts_in_scope is None:
            closes = _auction_closes(connection)
            payout_runs = payout_job_runs(connection)
            report_rows = list(
                connection.execute(select(settlement_reports).order_by(settlement_reports.c.id))
            )
            retry_runs = adjustment_retry_runs(connection)
            reconciled = sorted(set(connection.scalars(select(runs.c.recorded_at))))
            day_closes = recorded_closes(connection)
    providers = {p.provider for p in payment_rows}
    if len(providers) > 1:
        raise NotImplementedError(f"replaying more than one Provider: {sorted(providers)}")
    provider = RecordedProvider(
        next(iter(providers), "simulator"),
        {p.idempotency_key: p.provider_payment_id for p in payment_rows},
    )
    ours = {p.provider_payment_id for p in payment_rows}
    inbox_rows = [
        row
        for row in inbox_rows
        if row.provider == provider.name
        and provider.read_event(row.body).provider_payment_id in ours
    ]

    steps = sorted(
        [
            *(Step(a.recorded_at, StepKind.OPEN_ACCOUNT, a.id, a) for a in account_rows),
            *(Step(p.recorded_at, StepKind.ORIGINATE, p.id, p) for p in payment_rows),
            *(Step(e.received_at, StepKind.RECEIVE_EVENT, e.id, e) for e in inbox_rows),
            *(Step(at, StepKind.RUN_AVAILABILITY_JOB, n) for n, at in enumerate(job_runs)),
            *(Step(c.recorded_at, StepKind.CLOSE_AUCTION, c.id, (c, new)) for c, new in closes),
            *(Step(at, StepKind.RUN_PAYOUT_JOB, n) for n, at in enumerate(payout_runs)),
            *(Step(at, StepKind.RETRY_ADJUSTMENTS, n) for n, at in enumerate(retry_runs)),
            *(Step(r.received_at, StepKind.RECEIVE_REPORT, r.id, r) for r in report_rows),
            *(Step(at, StepKind.RECONCILE, n) for n, at in enumerate(reconciled)),
            *(Step(d.recorded_at, StepKind.CLOSE_DAY, n, d) for n, d in enumerate(day_closes)),
        ],
        key=lambda step: step.sort_key,
    )
    if not steps:
        return
    clock = ManualClock(steps[0].at)
    journal = Journal(target, clock)
    service = Payments(target, clock, journal, provider)
    # Each Auction Close is booked under the terms it recorded; the release job needs none.
    marketplace = Marketplace(target, clock, journal, service)
    reports = SettlementReports(target, clock, journal, provider)
    reconciliation = Reconciliation(target, clock, provider)  # no settle margin, as recorded
    daily = DailyCloses(target, clock, [reconciliation], threshold_cents=0)  # replayed as is

    for step in steps:
        clock.set(step.at)
        row = step.row
        match step.kind:
            case StepKind.OPEN_ACCOUNT:
                journal.open_account(
                    NewAccount(code=row.code, type=AccountType(row.type), currency=row.currency)
                )
            case StepKind.ORIGINATE:
                service.originate(
                    NewPayment(
                        idempotency_key=row.idempotency_key,
                        rail=row.rail,
                        direction=row.direction,
                        customer_account=row.customer_account,
                        amount=row.amount,
                        currency=row.currency,
                        description=row.description,
                        hold_id=None
                        if row.hold_id is None
                        else _hold_in(target, hold_keys[row.hold_id]),
                    )
                )
            case StepKind.RECEIVE_EVENT:
                with suppress(PaymentNotYetKnown):  # kept with no outcome, as the first time
                    service.replay(provider.name, bytes(row.body), row.headers)
            case StepKind.RUN_AVAILABILITY_JOB:
                service.make_available()
            case StepKind.CLOSE_AUCTION:
                close, new = row
                marketplace.close(
                    new, AuctionTerms(close.seller_fee_bps, close.instant_payout_limit)
                )
            case StepKind.RUN_PAYOUT_JOB:
                marketplace.release_payouts()
            case StepKind.RETRY_ADJUSTMENTS:
                reports.retry_pending()
            case StepKind.RECEIVE_REPORT:
                reports.replay(row.provider, row.report_date, bytes(row.body), row.headers)
            case StepKind.RECONCILE:
                reconciliation.reconcile_due()
            case StepKind.CLOSE_DAY:
                daily.replay(row)


def _auction_closes(connection: Connection) -> list[tuple[Any, NewAuctionClose]]:
    """Each Auction Close as the Ledger was asked for it: its lots in order and the sellers
    who asked for an Instant Payout."""
    found = []
    for close in connection.execute(select(auction_closes).order_by(auction_closes.c.id)):
        its_lots = connection.execute(
            select(lots).where(lots.c.auction_close_id == close.id).order_by(lots.c.id)
        ).all()
        instant = connection.scalars(
            select(payouts.c.customer_account).where(
                payouts.c.auction_close_id == close.id, payouts.c.requested == "instant"
            )
        ).all()
        new = NewAuctionClose(
            auction_id=close.auction_id,
            closed_at=close.closed_at,
            currency=close.currency,
            lots=[
                NewLot(
                    lot_id=lot.lot_id,
                    buyer=lot.buyer,
                    seller=lot.seller,
                    hammer_price=lot.hammer_price,
                )
                for lot in its_lots
            ],
            instant_payouts=list(instant),
        )
        found.append((close, new))
    return found


def _hold_in(target: Engine, key: str) -> int:
    """The id of the Hold with this Idempotency Key in the target database."""
    with target.connect() as connection:
        found: int = connection.execute(
            select(holds.c.id).where(holds.c.idempotency_key == key)
        ).scalar_one()
    return found
