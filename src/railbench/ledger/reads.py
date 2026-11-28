"""Read-only queries over the Ledger: bitemporal Balances and the rows behind them, and an
Entry's Actor. The Journal reads through these, and so does the MCP server (SPEC §7.2), which
must not import the Journal (ADR 0001): one definition of a Balance for both.

Both time bounds are inclusive: a row counts when its Effective Time is at or before
`effective_at` and its Recorded Time is at or before `known_at` (ADR 0002). Nothing here
reads the Clock; callers decide what "now" is.
"""

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Connection,
    Row,
    Select,
    case,
    exists,
    func,
    literal,
    or_,
    select,
)

from railbench.ledger.model import (
    AccountType,
    Actor,
    Balances,
    Person,
    ProviderEventActor,
    SystemJob,
    TransactionStatus,
)
from railbench.ledger.tables import accounts, entries, hold_ends, holds, settlements, transactions


def read_balances(
    connection: Connection, code: str, effective_at: datetime, known_at: datetime
) -> Balances | None:
    """The Account's Posted, Pending and Available Balances at `effective_at`, as known at
    `known_at`, in its normal direction (ADR 0009); None if there is no such Account."""
    account = connection.execute(
        select(accounts.c.id, accounts.c.type, accounts.c.currency).where(accounts.c.code == code)
    ).one_or_none()
    if account is None:
        return None
    sign = AccountType(account.type).normal_sign
    sums = connection.execute(_entry_balances(account.id, sign, effective_at, known_at)).one()
    held_sum = connection.execute(_held(account.id, effective_at, known_at)).scalar_one()
    posted, pending, outflows, held = (int(v) for v in (*sums, held_sum))
    return Balances(
        account=code,
        currency=account.currency,
        effective_at=effective_at,
        known_at=known_at,
        posted=posted,
        pending=pending,
        held=held,
        unsettled_outflows=outflows,
        available=posted - held - outflows,
    )


def entries_with_transactions() -> Select[Any]:
    """Entries with their Account's code (`account_code`) and their Transaction's
    description, status and `reverses_id`, to filter and order as needed."""
    return (
        select(
            entries,
            accounts.c.code.label("account_code"),
            transactions.c.description.label("transaction_description"),
            transactions.c.status.label("transaction_status"),
            transactions.c.reverses_id,
        )
        .join(transactions, transactions.c.id == entries.c.transaction_id)
        .join(accounts, accounts.c.id == entries.c.account_id)
    )


def balance_entries(
    connection: Connection, code: str, effective_at: datetime, known_at: datetime
) -> list[Row[Any]]:
    """The Entries that make up the Account's balances at `effective_at` as known at
    `known_at`, oldest Effective Time first (then by id), each with its Transaction and
    whether it counts as settled (`settled`): Posted if so, Pending if not."""
    return list(
        connection.execute(
            entries_with_transactions()
            .add_columns(_settled(effective_at, known_at).label("settled"))
            .where(
                accounts.c.code == code,
                entries.c.effective_at <= effective_at,
                entries.c.recorded_at <= known_at,
            )
            .order_by(entries.c.effective_at, entries.c.id)
        )
    )


def open_holds(
    connection: Connection, code: str, effective_at: datetime, known_at: datetime
) -> list[Row[Any]]:
    """The Account's Holds in place at `effective_at` as known at `known_at`, oldest first:
    the ones its `held` total counts."""
    return list(
        connection.execute(
            select(holds)
            .join(accounts, accounts.c.id == holds.c.account_id)
            .where(accounts.c.code == code, *_hold_open(effective_at, known_at))
            .order_by(holds.c.effective_at, holds.c.id)
        )
    )


def actor_from(row: Row[Any]) -> Actor:
    """The Actor stored in a row's `actor_*` columns."""
    match row.actor_kind:
        case "system_job":
            return SystemJob(name=row.actor_job_name, version=row.actor_job_version)
        case "provider_event":
            return ProviderEventActor(inbox_id=row.actor_inbox_id)
        case "person":
            return Person(operator_id=row.actor_operator_id, proposal_id=row.actor_proposal_id)
    raise ValueError(f"unknown Actor kind {row.actor_kind!r}")


def _settled(effective_at: datetime, known_at: datetime) -> ColumnElement[bool]:
    """Whether a Transaction's Entries count as settled: it was posted, or its Settlement
    is known by `known_at` and in effect by `effective_at`."""
    return or_(
        transactions.c.status == TransactionStatus.POSTED,
        exists().where(
            settlements.c.transaction_id == transactions.c.id,
            settlements.c.effective_at <= effective_at,
            settlements.c.recorded_at <= known_at,
        ),
    )


def _entry_balances(
    account_id: int, sign: int, effective_at: datetime, known_at: datetime
) -> Select[Decimal, Decimal, Decimal]:
    """Posted, Pending and unsettled outflows of one Account, in its normal direction
    (Postgres sums BIGINTs as NUMERIC, hence Decimal).

    Unsettled Entries are grouped by Transaction, with a pending Reversal (a decline) in its
    original's group, so a declined Transaction nets out; each group that takes money out
    of the Account adds its net to the unsettled outflows.
    """
    base = func.coalesce(transactions.c.reverses_id, transactions.c.id)
    settled = _settled(effective_at, known_at)
    visible = (
        select(
            base.label("base"),
            settled.label("settled"),
            func.sum(entries.c.amount * sign).label("net"),
        )
        .join(transactions, transactions.c.id == entries.c.transaction_id)
        .where(
            entries.c.account_id == account_id,
            entries.c.effective_at <= effective_at,
            entries.c.recorded_at <= known_at,
        )
        .group_by(base, settled)
        .subquery()
    )

    def total(value: ColumnElement[Any], where: ColumnElement[bool]) -> ColumnElement[Any]:
        return func.coalesce(func.sum(case((where, value), else_=literal(0))), 0)

    return select(
        total(visible.c.net, visible.c.settled),
        total(visible.c.net, ~visible.c.settled),
        total(-func.least(visible.c.net, 0), ~visible.c.settled),
    )


def _hold_open(effective_at: datetime, known_at: datetime) -> list[ColumnElement[bool]]:
    """A Hold placed and not yet ended, at `effective_at` as known at `known_at`."""
    ended = exists().where(
        hold_ends.c.hold_id == holds.c.id,
        hold_ends.c.effective_at <= effective_at,
        hold_ends.c.recorded_at <= known_at,
    )
    return [holds.c.effective_at <= effective_at, holds.c.recorded_at <= known_at, ~ended]


def _held(account_id: int, effective_at: datetime, known_at: datetime) -> Select[Decimal]:
    """The total of the Account's Holds placed and not yet ended, at `effective_at` as known
    at `known_at`."""
    return select(func.coalesce(func.sum(holds.c.amount), 0)).where(
        holds.c.account_id == account_id, *_hold_open(effective_at, known_at)
    )
