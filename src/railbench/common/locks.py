"""Every advisory lock space Railbench takes, in one place, so no two kinds of lock collide.

The app role has no UPDATE, so nothing takes row locks; work that must not race takes a
transaction-scoped Postgres advisory lock instead. The Journal uses the one-key form, keyed
by a Transaction's id. Everything else uses the two-key form, `(space, key)`, with a space
from `LockSpace`: Postgres keeps the one-key and two-key forms apart, so they never collide.
A lock that needs several keys takes them in sorted order, so two takers can't deadlock.

`lock_exact` passes its key through unchanged, for a lock that SQL also takes (migration
0011's triggers lock a Banking Day as `day - DATE '1970-01-01'`), so both compute the same
key, negative ones included.
"""

from enum import IntEnum

from sqlalchemy import Connection, func, select

INT4_MIN, INT4_MAX = -2_147_483_648, 2_147_483_647


class LockSpace(IntEnum):
    PAYMENT = 4  # applying a Provider Event to one Payment (Payments)
    AUCTION = 5  # closing one auction (marketplace)
    PAYOUT = 6  # moving one Payout on a step (marketplace)
    SELLER = 7  # one Customer's Instant Payout exposure (marketplace)
    CUSTOMER = 8  # booking a Return's deficit on one Customer Balance (Payments)
    REPORT = 9  # ingesting one Provider's Settlement Report for one Banking Day (Payments)
    RECONCILIATION = 10  # reconciling one Provider's Banking Day (Reconciliation)
    BREAK = 11  # resolving one Break (Reconciliation)
    # One Banking Day, keyed by days since 1970-01-01: shared by every write with an
    # Effective Time in it, exclusive for closing it (Daily Close). Migration 0011's
    # triggers take it by this number too, so it must never change.
    DAILY_CLOSE = 12


def lock(connection: Connection, space: LockSpace, key: int) -> None:
    """Hold `(space, key)` until the current transaction ends."""
    connection.execute(select(func.pg_advisory_xact_lock(int(space), key % INT4_MAX)))


def lock_exact(connection: Connection, space: LockSpace, key: int, *, shared: bool = False) -> None:
    """Hold `(space, key)`, with `key` exactly as given (it must fit a Postgres integer),
    until the current transaction ends. Shared: any number of shared holders at once, but
    none while another transaction holds it exclusively."""
    if not INT4_MIN <= key <= INT4_MAX:
        raise ValueError(f"advisory lock key {key} doesn't fit a Postgres integer")
    take = func.pg_advisory_xact_lock_shared if shared else func.pg_advisory_xact_lock
    connection.execute(select(take(int(space), key)))


def lock_name(connection: Connection, space: LockSpace, name: str) -> None:
    """Hold `(space, a hash of name)` until the current transaction ends. Two names can share
    a hash; that only makes them wait for each other."""
    connection.execute(select(func.pg_advisory_xact_lock(int(space), func.hashtext(name))))
