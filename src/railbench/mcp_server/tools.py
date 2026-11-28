"""The MCP server's tools, as plain functions over a read-only database connection (SPEC §7.2).

Each reads only, through SELECTs, and returns a view (`views`), so its answer is the same
every time for the same rows: every list has a fixed order. A question it can't answer (an
unknown ID or Account, a time it can't know or use) is a `Refused`, whose message is built
from the arguments only; the server turns it into a tool error the model can read. The server runs
each call in one REPEATABLE READ, read-only transaction, so a tool's several queries see one
snapshot.
"""

from collections.abc import Iterable
from datetime import datetime
from typing import Any

from pydantic import BaseModel
from sqlalchemy import ColumnElement, Connection, Row, Table, exists, or_, select

from railbench.ledger.model import Person, ProviderEventActor, SystemJob, job_label
from railbench.ledger.reads import (
    actor_from,
    balance_entries,
    entries_with_transactions,
    open_holds,
    read_balances,
)
from railbench.ledger.tables import entries, transactions
from railbench.mcp_server.views import (
    ActorView,
    BalanceEntryView,
    BalanceExplanation,
    BreakExplanation,
    EntryView,
    EvidenceDetail,
    HoldView,
    InboxEventView,
    PaymentTrace,
    PaymentView,
    ProviderAdjustmentView,
    RelatedBreakView,
    ReportLineView,
    ReportView,
    ResolutionView,
    StateChangeView,
    TransactionView,
)
from railbench.payments.accounts import customer_of, ledger_key
from railbench.payments.provider import EVENT_READERS, MalformedEvent
from railbench.payments.state_machine import PaymentState, current_state
from railbench.payments.tables import (
    inbox,
    inbox_outcomes,
    payments,
    provider_adjustments,
    settlement_report_lines,
    settlement_reports,
    transitions,
)
from railbench.reconciliation.reads import read_breaks
from railbench.reconciliation.tables import breaks


class Refused(Exception):
    """A question a tool can't answer, with a message safe to show the model: built here,
    from the arguments, never from a row."""


class NotFound(Refused):
    """No row has the ID, or no Account the code, a tool was asked about."""


class NotYetKnown(Refused):
    """A balance was asked for as known at a time after now: that answer could still change."""


class BadArgument(Refused):
    """An argument the tool can't use, such as a time without a UTC offset."""


def trace_payment(connection: Connection, payment_id: int) -> PaymentTrace:
    """The Payment, then the Provider Events received for it, the state changes they made
    and the Entries booked for it, each in order."""
    found = _payments(connection, [payment_id])
    if not found:
        raise NotFound(f"no Payment {payment_id}")
    booked = select(transitions.c.transaction_id).where(
        transitions.c.payment_id == payment_id, transitions.c.transaction_id.is_not(None)
    )
    entry_rows = connection.execute(
        entries_with_transactions()
        .where(
            or_(
                # Every Ledger row a Payment's step books is keyed by the Payment.
                transactions.c.idempotency_key.startswith(
                    ledger_key(payment_id, ""), autoescape=True
                ),
                transactions.c.id.in_(booked),
            )
        )
        .order_by(entries.c.recorded_at, entries.c.transaction_id, entries.c.id)
    )
    payment = found[0]
    # The view masks; match on the stored values.
    provider, provider_payment_id = connection.execute(
        select(payments.c.provider, payments.c.provider_payment_id).where(
            payments.c.id == payment_id
        )
    ).one()
    # An event applied to the Payment names it in its outcome; one never applied (it
    # arrived before the Ledger knew the Payment, and wasn't redelivered) has no outcome, so
    # it's found by the Provider's Payment ID read out of the stored event.
    unapplied = [
        row.id
        for row in connection.execute(
            select(inbox.c.id, inbox.c.body).where(
                inbox.c.provider == provider,
                ~exists().where(inbox_outcomes.c.inbox_id == inbox.c.id),
            )
        )
        if _read(provider, row.body).get("provider_payment_id") == provider_payment_id
    ]
    return PaymentTrace(
        payment=payment,
        inbox_events=_inbox_events(
            connection, or_(inbox_outcomes.c.payment_id == payment_id, inbox.c.id.in_(unapplied))
        ),
        state_changes=_state_changes(connection, transitions.c.payment_id == payment_id),
        entries=[_entry(row) for row in entry_rows],
    )


def explain_balance(
    connection: Connection,
    account: str,
    effective_at: datetime,
    known_at: datetime | None,
    now: datetime,
) -> BalanceExplanation:
    """The Account's balances at `effective_at` as known at `known_at` (default: now), read
    the way the Journal reads them, and the Entries and Holds they are made of."""
    known_at = now if known_at is None else known_at
    for moment in (effective_at, known_at):
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise BadArgument("balance times must be timezone-aware (give a UTC offset)")
    if known_at > now:
        raise NotYetKnown(f"the Ledger can't know {known_at.isoformat()} yet")
    balances = read_balances(connection, account, effective_at, known_at)
    if balances is None:
        raise NotFound(f"no Account {account}")
    return BalanceExplanation(
        **balances.model_dump(),
        customer=customer_of(account),
        entries=[
            BalanceEntryView(
                **_entry(row).model_dump(),
                transaction_status=row.transaction_status,
                reverses=row.reverses_id,
                settled=row.settled,
            )
            for row in balance_entries(connection, account, effective_at, known_at)
        ],
        holds=[
            HoldView(
                id=row.id,
                amount=row.amount,
                currency=row.currency,
                description=row.description,
                effective_at=row.effective_at,
                recorded_at=row.recorded_at,
                actor=_actor(row),
            )
            for row in open_holds(connection, account, effective_at, known_at)
        ],
    )


def explain_break(connection: Connection, break_id: str, now: datetime) -> BreakExplanation:
    """The Break, its evidence read in full, the Payments it concerns and the Breaks related
    to it."""
    found = read_breaks(connection, now, breaks.c.id == break_id)
    if not found:
        raise NotFound(f"no Break {break_id}")
    [view] = found
    evidence = view.evidence
    concerned = sorted(
        {
            *evidence.payments,
            *([view.facts["payment_id"]] if isinstance(view.facts.get("payment_id"), int) else []),
        }
    )
    related = read_breaks(connection, now, breaks.c.id.in_(view.related_breaks))
    return BreakExplanation(
        id=view.id,
        provider=view.provider,
        banking_day=view.banking_day,
        break_type=view.break_type,
        status=view.status,
        exposure=view.exposure,
        currency=view.currency,
        age_seconds=view.age_seconds,
        detected_at=view.detected_at,
        match_key=view.match_key,
        facts=view.facts,
        evidence=EvidenceDetail(
            payments=_payments(connection, evidence.payments),
            state_changes=_state_changes(connection, transitions.c.id.in_(evidence.transitions)),
            inbox_events=_inbox_events(connection, inbox.c.id.in_(evidence.inbox)),
            transactions=_transactions(connection, evidence.transactions),
            reports=_rows(connection, ReportView, settlement_reports, evidence.reports),
            report_lines=_rows(
                connection, ReportLineView, settlement_report_lines, evidence.report_lines
            ),
            provider_adjustments=_rows(
                connection,
                ProviderAdjustmentView,
                provider_adjustments,
                evidence.provider_adjustments,
            ),
        ),
        related_payments=_payments(connection, concerned),
        related_breaks=[
            RelatedBreakView(
                id=other.id,
                break_type=other.break_type,
                banking_day=other.banking_day,
                exposure=other.exposure,
                currency=other.currency,
                status=other.status,
            )
            for other in sorted(related, key=lambda other: other.id)
        ],
        resolution=None
        if view.resolution is None
        else ResolutionView(
            operator_id=view.resolution.actor.operator_id,
            proposal_id=view.resolution.actor.proposal_id,
            correcting_transaction_id=view.resolution.correcting_transaction_id,
            reason=view.resolution.reason,
            recorded_at=view.resolution.recorded_at,
        ),
    )


def _payments(connection: Connection, ids: Iterable[int]) -> list[PaymentView]:
    """The Payments with these ids, by id, each in its current state."""
    wanted = sorted(set(ids))
    states: dict[int, list[PaymentState]] = {}
    for step in connection.execute(
        select(transitions.c.payment_id, transitions.c.state)
        .where(transitions.c.payment_id.in_(wanted))
        .order_by(transitions.c.id)
    ):
        states.setdefault(step.payment_id, []).append(PaymentState(step.state))
    return [
        PaymentView(
            id=row.id,
            idempotency_key=row.idempotency_key,
            provider=row.provider,
            provider_payment_id=row.provider_payment_id,
            rail=row.rail,
            direction=row.direction,
            customer=customer_of(row.customer_account),
            account=row.customer_account,
            amount=row.amount,
            currency=row.currency,
            description=row.description,
            state=current_state(states.get(row.id, [PaymentState.CREATED])),
            recorded_at=row.recorded_at,
        )
        for row in connection.execute(
            select(payments).where(payments.c.id.in_(wanted)).order_by(payments.c.id)
        )
    ]


def _rows[V: BaseModel](
    connection: Connection, view: type[V], table: Table, ids: Iterable[int]
) -> list[V]:
    """The rows of `table` with these ids, by id, as `view`: exactly the view's columns."""
    return [
        view.model_validate(row._asdict())
        for row in connection.execute(
            select(*(table.c[name] for name in view.model_fields))
            .where(table.c.id.in_(sorted(set(ids))))
            .order_by(table.c.id)
        )
    ]


def _read(provider: str, body: bytes) -> dict[str, Any]:
    """What an Inbox event reports, read by its Provider's reader in memory: its Provider
    Payment ID, the state it reported and when the Provider says it happened. Empty if
    the Provider is unknown or the body unreadable. The body itself is never returned."""
    reader = EVENT_READERS.get(provider)
    if reader is None:
        return {}
    try:
        event = reader(body)
    except MalformedEvent:
        return {}
    return {
        "provider_payment_id": event.provider_payment_id,
        "reported": event.reported,
        "occurred_at": event.occurred_at,
    }


def _inbox_events(connection: Connection, where: ColumnElement[bool]) -> list[InboxEventView]:
    """Inbox events, by receipt (then id), with what each reported and what applying it
    did. Never the body or headers as received."""
    rows = connection.execute(
        select(
            inbox.c.id,
            inbox.c.provider,
            inbox.c.event_id,
            inbox.c.body,
            inbox.c.received_at,
            inbox_outcomes.c.outcome,
            inbox_outcomes.c.detail,
            inbox_outcomes.c.recorded_at.label("applied_at"),
        )
        .outerjoin(inbox_outcomes, inbox_outcomes.c.inbox_id == inbox.c.id)
        .where(where)
        .order_by(inbox.c.received_at, inbox.c.id)
    )
    views = []
    for row in rows:
        read = _read(row.provider, row.body)
        views.append(
            InboxEventView(
                inbox_id=row.id,
                provider=row.provider,
                event_id=row.event_id,
                reported=read.get("reported"),
                occurred_at=read.get("occurred_at"),
                received_at=row.received_at,
                outcome=row.outcome,
                detail=row.detail,
                applied_at=row.applied_at,
            )
        )
    return views


def _state_changes(connection: Connection, where: ColumnElement[bool]) -> list[StateChangeView]:
    """State changes, in the order they were recorded."""
    return [
        StateChangeView(
            id=row.id,
            payment_id=row.payment_id,
            state=row.state,
            effective_at=row.effective_at,
            recorded_at=row.recorded_at,
            inbox_id=row.inbox_id,
            job=None if row.job_name is None else job_label(row.job_name, row.job_version),
            transaction_id=row.transaction_id,
            hold_id=row.hold_id,
        )
        for row in connection.execute(
            select(transitions).where(where).order_by(transitions.c.recorded_at, transitions.c.id)
        )
    ]


def _transactions(connection: Connection, ids: Iterable[int]) -> list[TransactionView]:
    wanted = sorted(set(ids))
    by_transaction: dict[int, list[EntryView]] = {}
    for row in connection.execute(
        entries_with_transactions()
        .where(entries.c.transaction_id.in_(wanted))
        .order_by(entries.c.id)
    ):
        by_transaction.setdefault(row.transaction_id, []).append(_entry(row))
    return [
        TransactionView(
            id=row.id,
            idempotency_key=row.idempotency_key,
            description=row.description,
            status=row.status,
            reverses=row.reverses_id,
            relates_to_day=row.relates_to_day,
            recorded_at=row.recorded_at,
            entries=by_transaction.get(row.id, []),
        )
        for row in connection.execute(
            select(transactions).where(transactions.c.id.in_(wanted)).order_by(transactions.c.id)
        )
    ]


def _entry(row: Row[Any]) -> EntryView:
    return EntryView(
        id=row.id,
        transaction_id=row.transaction_id,
        transaction_description=row.transaction_description,
        account=row.account_code,
        amount=row.amount,
        currency=row.currency,
        effective_at=row.effective_at,
        recorded_at=row.recorded_at,
        actor=_actor(row),
    )


def _actor(row: Row[Any]) -> ActorView:
    match actor_from(row):
        case SystemJob() as job:
            return ActorView(kind=job.kind, job=job.label)
        case ProviderEventActor(inbox_id=inbox_id):
            return ActorView(kind="provider_event", inbox_id=inbox_id)
        case Person(operator_id=operator_id, proposal_id=proposal_id):
            return ActorView(kind="person", operator_id=operator_id, proposal_id=proposal_id)
    raise AssertionError("unreachable")
