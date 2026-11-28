"""Closing a Banking Day (SPEC §3.4, ADR 0016).

`close-day` locks one Banking Day once it has ended, every Provider has reconciled it and
its open Breaks' exposure is at most the threshold (`rules.close_refusal`), or, with an
override, whatever Reconciliation says. A close is appended once per day to
`ledger.daily_closes`, never edited, with the person who closed it, the override reason, the
threshold and each Provider's Reconciliation of the day as it stood. A retry of the same
close returns it; a different close of a closed day is refused.

Closing is one database transaction. It first takes the day's Daily Close lock
exclusively, so it waits for every write already taking effect in the day to commit, and
every write after it waits for the close and then finds the day closed (the Journal's
check, and migration 0011's trigger). It then holds each Provider's day still
(`reconciliation.service.hold_still`: the day's run lock, then each of its Breaks' locks, in
sorted order), so neither a run adding a Break nor a resolution can commit between the check
and the close, and the Reconciliation it records is exactly what it checked.
"""

from collections.abc import Sequence
from datetime import date
from typing import Any

from sqlalchemy import Connection, Engine, insert, select

from railbench.common.clock import Clock
from railbench.common.locks import LockSpace, lock_exact
from railbench.daily_close.model import Closed, Closer, DailyClose, NewDailyClose, Override
from railbench.daily_close.rules import close_refusal
from railbench.ledger.closed_days import day_key
from railbench.ledger.tables import daily_closes
from railbench.reconciliation.matching import ReportDay
from railbench.reconciliation.model import DayStatus
from railbench.reconciliation.service import Reconciliation, hold_still


class DailyCloseError(Exception):
    pass


class CloseRefused(DailyCloseError):
    """The day can't be closed (yet): why is in the message."""


class AlreadyClosed(DailyCloseError):
    """The day is closed already, by another close than the one asked for."""


class DailyCloseNotFound(DailyCloseError):
    pass


class DailyCloses:
    def __init__(
        self,
        engine: Engine,
        clock: Clock,
        reconciliations: Sequence[Reconciliation],
        threshold_cents: int,
    ) -> None:
        if threshold_cents < 0:
            raise ValueError("the Daily Close threshold can't be negative")
        self._engine = engine
        self._clock = clock
        self._reconciliations = list(reconciliations)
        self._threshold = threshold_cents

    def close(self, day: date, new: NewDailyClose) -> Closed:
        """Close `day`, once. Returns the close, `replayed` for a retry of it. Raises
        CloseRefused, or AlreadyClosed for a day closed otherwise."""
        report_days = [ReportDay(r.provider, day) for r in self._reconciliations]
        with self._engine.begin() as connection:
            lock_exact(connection, LockSpace.DAILY_CLOSE, day_key(day))
            hold_still(connection, report_days)
            # Read once the writes the lock waited for have committed, so the close is
            # recorded after every write inside the day.
            now = self._clock.now()
            existing = _find(connection, day)
            if existing is not None:
                if NewDailyClose(actor=existing.actor, override=existing.override) != new:
                    raise AlreadyClosed(f"{day} is already closed, by another close")
                return Closed(close=existing, replayed=True)
            statuses = [
                reconciliation.day_status(report_day, connection)
                for reconciliation, report_day in zip(
                    self._reconciliations, report_days, strict=True
                )
            ]
            refusal = close_refusal(
                day, now, statuses, self._threshold, override=new.override is not None
            )
            if refusal is not None:
                raise CloseRefused(refusal)
            closed = DailyClose(
                banking_day=day,
                actor=new.actor,
                override=new.override,
                threshold_cents=self._threshold,
                reconciliation=statuses,
                recorded_at=now,
            )
            _insert(connection, closed)
        return Closed(close=closed, replayed=False)

    def closes(self) -> list[DailyClose]:
        """Every closed Banking Day, oldest day first."""
        with self._engine.connect() as connection:
            return sorted(recorded_closes(connection), key=lambda c: c.banking_day)

    def find(self, day: date) -> DailyClose:
        with self._engine.connect() as connection:
            found = _find(connection, day)
        if found is None:
            raise DailyCloseNotFound(f"{day} is not closed")
        return found


def _insert(connection: Connection, closed: DailyClose) -> None:
    connection.execute(
        insert(daily_closes).values(
            banking_day=closed.banking_day,
            actor_operator_id=closed.actor.operator_id,
            actor_proposal_id=closed.actor.proposal_id,
            override_reason=None if closed.override is None else closed.override.reason,
            threshold_cents=closed.threshold_cents,
            reconciliation=[status.model_dump(mode="json") for status in closed.reconciliation],
            recorded_at=closed.recorded_at,
        )
    )


def replay_close(engine: Engine, recorded: DailyClose) -> None:
    """Record a close exactly as it was first recorded, without checking it again: a replay
    of the Ledger (ADR 0011) has no Break resolutions to check against, since those are a
    person's acts and aren't replayed. In-process only."""
    with engine.begin() as connection:
        _insert(connection, recorded)


def recorded_closes(connection: Connection) -> list[DailyClose]:
    """Every Daily Close, in the order recorded."""
    return [
        _from_row(row)
        for row in connection.execute(select(daily_closes).order_by(daily_closes.c.id))
    ]


def _find(connection: Connection, day: date) -> DailyClose | None:
    row = connection.execute(
        select(daily_closes).where(daily_closes.c.banking_day == day)
    ).one_or_none()
    return None if row is None else _from_row(row)


def _from_row(row: Any) -> DailyClose:
    return DailyClose(
        banking_day=row.banking_day,
        actor=Closer(operator_id=row.actor_operator_id, proposal_id=row.actor_proposal_id),
        override=None if row.override_reason is None else Override(reason=row.override_reason),
        threshold_cents=row.threshold_cents,
        reconciliation=[DayStatus.model_validate(status) for status in row.reconciliation],
        recorded_at=row.recorded_at,
    )
