"""Closed Banking Days, as the Journal enforces them (SPEC §3.4, ADR 0016).

A Daily Close locks one Banking Day: from then on nothing new may take effect inside it, so
no Entry, Settlement, Hold or end of a Hold may have an Effective Time in it. A day is a
calendar date in New York, where the Fed keeps its hours (ADR 0010): a moment falls in the
day `new_york_date` gives it, so a closed Friday ends at midnight New York and the weekend
after it stays open.

A correction meant for a moment inside a closed day (`place`) takes effect instead at the
start (midnight New York) of the next open day, the first Banking Day after it that isn't
closed, and names the closed day it relates to. The rule reads only the moment and the set
of closed days, never the Clock, so replaying the Ledger with its Daily Closes at the
moments they were recorded places every correction where it went the first time.

Closing a day and writing into it never race. Each write takes a shared advisory lock on
the day its Effective Time falls in (`LockSpace.DAILY_CLOSE`, keyed by `day_key`) before it
checks the day is open, and holds it until its transaction ends; a close takes the same lock
exclusively. So a close waits for every write already inside the day to commit, and a write
that starts after it waits for the close and then sees it. The database does the same in a
trigger on every table with an Effective Time (migration 0011), for any writer.
"""

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import Connection, select

from railbench.common.calendar import banking_day_starts, new_york_date, next_banking_day
from railbench.common.locks import LockSpace, lock_shared
from railbench.ledger.tables import daily_closes

EPOCH = date(1970, 1, 1)


@dataclass(frozen=True)
class Placement:
    """Where a write meant for a moment takes effect: at the moment itself, or, when it falls
    in a closed day, at the start of the next open day, naming the closed day."""

    effective_at: datetime
    relates_to_day: date | None


def banking_day_of(moment: datetime) -> date:
    """The day `moment` falls in, for Daily Close: its date in New York."""
    return new_york_date(moment)


def day_key(day: date) -> int:
    """The advisory lock key for `day`: days since 1970-01-01, as migration 0011's trigger
    computes it (`day - DATE '1970-01-01'`)."""
    return (day - EPOCH).days


def next_open_day(day: date, closed: Collection[date]) -> date:
    """The first Banking Day after `day` that isn't closed."""
    following = next_banking_day(day)
    while following in closed:
        following = next_banking_day(following)
    return following


def place(moment: datetime, closed: Collection[date]) -> Placement:
    """Where a correction meant for `moment` takes effect, given the closed days."""
    day = banking_day_of(moment)
    if day not in closed:
        return Placement(moment, relates_to_day=None)
    return Placement(banking_day_starts(next_open_day(day, closed)), relates_to_day=day)


# The Journal's side, on its connection.


def hold_open(connection: Connection, days: Iterable[date]) -> set[date]:
    """Take the shared lock on each of `days`, in order, until the transaction ends, and
    return those of them that are closed. While the lock is held no close of these days can
    commit, so an open day stays open until this transaction ends."""
    wanted = sorted(set(days))
    for day in wanted:
        lock_shared(connection, LockSpace.DAILY_CLOSE, day_key(day))
    if not wanted:
        return set()
    return set(
        connection.scalars(
            select(daily_closes.c.banking_day).where(daily_closes.c.banking_day.in_(wanted))
        )
    )


def closed_days(connection: Connection) -> set[date]:
    return set(connection.scalars(select(daily_closes.c.banking_day)))


def placement(connection: Connection, moment: datetime) -> Placement:
    """`place(moment)` against the closed days as they stand, holding the day it falls in and
    the day it's placed in open (shared locks) until the transaction ends, so a close can't
    commit between choosing the day and writing into it."""
    day = banking_day_of(moment)
    if not hold_open(connection, [day]):
        return Placement(moment, relates_to_day=None)
    placed = place(moment, closed_days(connection))
    # A close of the day chosen may have committed since the read; then choose again.
    while hold_open(connection, [banking_day_of(placed.effective_at)]):
        placed = place(moment, closed_days(connection))
    return placed
