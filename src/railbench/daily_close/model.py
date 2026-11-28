"""What Daily Close accepts and returns (SPEC §3.4, ADR 0016)."""

from datetime import date, datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator

from railbench.ledger.model import NonEmpty, Reason
from railbench.reconciliation.model import DayStatus


class _Value(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Closer(_Value):
    """The person closing a Banking Day: an operator, and the approved Proposal they acted
    on, if any. Closing a day moves no money, so, like a Break's Resolver, it needs no
    Proposal. A system job never closes a day, and no model output ever does (ADR 0001)."""

    kind: Literal["person"] = "person"
    operator_id: NonEmpty
    proposal_id: NonEmpty | None = None


class Override(_Value):
    """Closing a day despite Reconciliation (not reconciled, or open Breaks above the
    threshold), and why."""

    reason: Reason

    @model_validator(mode="after")
    def _not_blank(self) -> Self:
        if not self.reason.strip():
            raise ValueError("an override's reason can't be blank")
        return self


class NewDailyClose(_Value):
    actor: Closer
    override: Override | None = None


class DailyClose(NewDailyClose):
    """A closed Banking Day: who closed it, the override if there was one, the threshold it
    was checked against, each Provider's Reconciliation of the day as it stood then, and
    when."""

    banking_day: date
    threshold_cents: int
    reconciliation: list[DayStatus]
    recorded_at: datetime


class Closed(_Value):
    """The outcome of closing a day. `replayed` is true when it was already closed by the
    same close, and `close` is that original (as the Journal's `Posted`)."""

    close: DailyClose
    replayed: bool
