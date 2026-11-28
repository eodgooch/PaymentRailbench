"""What the MCP server's tools return (SPEC §7.2): plain values built field by field from the
rows they read, never a raw Provider Event body, header or Settlement Report.

- Times are ISO 8601 in UTC (`2026-09-04T12:30:00Z`).
- Money is integer Minor Units next to its currency.
- Customers appear by their Customer ID, read from their Customer Balance's code.
- No bank account number leaves the server (ADR 0017): every string in every view, at any
  depth, and every integer inside a free-form value (Break facts), is masked by
  `mask_account_numbers`.
"""

import re
from datetime import UTC, date, datetime
from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, field_validator

# At least this many digits in one number is treated as a possible account number: a US
# routing number has 9 digits, an account number up to 17; an amount or an ID in prose is
# shorter.
MASKED_DIGITS = 8

# Left as they are, digits and all: the identifiers Railbench and its Simulator generate
# (a hash, or a prefix and 24 hex digits of one) and ISO 8601 dates and times.
_KEPT = re.compile(
    r"(?<![0-9A-Za-z])(?:brk|simpay|simevt|simline)_[0-9a-f]{24}(?![0-9A-Za-z])"
    r"|(?<![0-9A-Za-z])[0-9a-f]{64}(?![0-9A-Za-z])"
    r"|(?<![0-9])(?:19|20)[0-9]{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"
    r"(?:[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|[+-][0-9]{2}:[0-9]{2})?)?"
    r"(?![0-9])"
)
# Digits, single spaces or dashes allowed between them ("1234 5678 9012", "123-456-789-0").
_NUMBER = re.compile(r"[0-9](?:[ -]?[0-9])*")


def _mask_number(match: re.Match[str]) -> str:
    digits = re.sub(r"[^0-9]", "", match.group())
    return "****" + digits[-4:] if len(digits) >= MASKED_DIGITS else match.group()


def mask_account_numbers(text: str) -> str:
    """`text` with every number of 8 or more digits, written straight or grouped by single
    spaces or dashes, whatever stands beside it, cut to its last four digits behind
    asterisks; except inside one of Railbench's own identifiers or an ISO 8601 date."""
    kept, at = [], 0
    for match in _KEPT.finditer(text):
        kept.append(_NUMBER.sub(_mask_number, text[at : match.start()]))
        kept.append(match.group())
        at = match.end()
    kept.append(_NUMBER.sub(_mask_number, text[at:]))
    return "".join(kept)


def _masked(value: Any, nested: bool = False) -> Any:
    """`value` masked: strings at any depth, and numbers inside free-form values (a typed
    integer field is an amount or an ID and says so)."""
    if isinstance(value, str) and not isinstance(value, Enum):
        return mask_account_numbers(value)
    if nested and isinstance(value, int | float) and not isinstance(value, bool):
        masked = mask_account_numbers(str(value))
        return value if masked == str(value) else masked
    if isinstance(value, list | tuple):
        return type(value)(_masked(item, nested=True) for item in value)
    if isinstance(value, dict):
        return {_masked(key): _masked(item, nested=True) for key, item in value.items()}
    return value


def _utc(moment: datetime) -> datetime:
    return moment.astimezone(UTC)


UtcTime = Annotated[datetime, AfterValidator(_utc)]


class _View(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    @field_validator("*", mode="after")
    @classmethod
    def _no_account_numbers(cls, value: Any) -> Any:
        return _masked(value)


class ActorView(_View):
    """Who or what created a Ledger row: a system job (`job`), a Provider Event (its
    `inbox_id`), or a person (`operator_id`, acting on `proposal_id`)."""

    kind: Literal["system_job", "provider_event", "person"]
    job: str | None = None
    inbox_id: str | None = None
    operator_id: str | None = None
    proposal_id: str | None = None


class EntryView(_View):
    """One Entry, with the Transaction it belongs to. `amount` is signed, debit-positive."""

    id: int
    transaction_id: int
    transaction_description: str
    account: str
    amount: int
    currency: str
    effective_at: UtcTime
    recorded_at: UtcTime
    actor: ActorView


class PaymentView(_View):
    """A Payment as the Ledger recorded it: `id` is the Ledger's (`GET /payments/{id}`),
    `customer` the Customer behind its Customer Balance (`account`)."""

    id: int
    idempotency_key: str
    provider: str
    provider_payment_id: str
    rail: str
    direction: str
    customer: str | None
    account: str
    amount: int
    currency: str
    description: str
    state: str
    recorded_at: UtcTime


class InboxEventView(_View):
    """One Provider Event in the Inbox: the state it reported and when the Provider says it
    happened (read from the stored event, which is never returned), and what applying it
    did: `applied`, `stale` (a state already passed: nothing done) or `exception`
    (impossible: no Ledger write), with the reason. No outcome means it was never applied:
    it arrived before the Ledger knew its Payment and hasn't been redelivered."""

    inbox_id: int
    provider: str
    event_id: str
    reported: str | None
    occurred_at: UtcTime | None
    received_at: UtcTime
    outcome: str | None
    detail: str | None
    applied_at: UtcTime | None


class StateChangeView(_View):
    """One state change of a Payment, by the Provider Event (`inbox_id`) or the system job
    (`job`) behind it, with the Transaction and Hold it booked, if any."""

    id: int
    payment_id: int
    state: str
    effective_at: UtcTime
    recorded_at: UtcTime
    inbox_id: int | None
    job: str | None
    transaction_id: int | None
    hold_id: int | None


class PaymentTrace(_View):
    """Where a Payment's money went, in causal order: the Provider Events received for it
    (by receipt), the state changes they and the system jobs made (by Recorded Time), and
    the Entries booked for it (by Recorded Time, then Transaction, then Entry)."""

    payment: PaymentView
    inbox_events: list[InboxEventView]
    state_changes: list[StateChangeView]
    entries: list[EntryView]


class BalanceEntryView(EntryView):
    """An Entry counted in a balance: in the Posted Balance if `settled`, otherwise in the
    Pending Balance. `transaction_status` is how the Transaction was posted."""

    transaction_status: str
    reverses: int | None
    settled: bool


class HoldView(_View):
    id: int
    amount: int
    currency: str
    description: str
    effective_at: UtcTime
    recorded_at: UtcTime
    actor: ActorView


class BalanceExplanation(_View):
    """An Account's balances at `effective_at` as known at `known_at`, in its normal direction
    (ADR 0009), and every row they are made of: the Entries (oldest Effective Time first) and
    the Holds still in place. `available` = `posted` - `held` - `unsettled_outflows`."""

    account: str
    customer: str | None
    currency: str
    effective_at: UtcTime
    known_at: UtcTime
    posted: int
    pending: int
    held: int
    unsettled_outflows: int
    available: int
    entries: list[BalanceEntryView]
    holds: list[HoldView]


class TransactionView(_View):
    id: int
    idempotency_key: str
    description: str
    status: str
    reverses: int | None
    relates_to_day: date | None
    recorded_at: UtcTime
    entries: list[EntryView]


class ReportView(_View):
    """A Settlement Report as received, without its body."""

    id: int
    provider: str
    report_date: date
    received_at: UtcTime
    outcome: str
    detail: str


class ReportLineView(_View):
    """One line of a Settlement Report, as the Provider stated it. `amount` is signed: into
    (+) or out of (-) Mintwharf's account at the Provider."""

    id: int
    report_id: int
    line_id: str
    type: str
    provider_payment_id: str
    idempotency_key: str
    rail: str
    direction: str
    amount: int
    currency: str
    settled_at: UtcTime
    original_line_id: str | None
    reason: str | None


class ProviderAdjustmentView(_View):
    """What the Ledger decided about one Provider Adjustment line."""

    id: int
    line_id: int
    outcome: str
    payment_id: int | None
    transaction_id: int | None
    detail: str
    recorded_at: UtcTime


class EvidenceDetail(_View):
    """The rows a Break rests on, each read in full."""

    payments: list[PaymentView]
    state_changes: list[StateChangeView]
    inbox_events: list[InboxEventView]
    transactions: list[TransactionView]
    reports: list[ReportView]
    report_lines: list[ReportLineView]
    provider_adjustments: list[ProviderAdjustmentView]


class RelatedBreakView(_View):
    id: str
    break_type: str
    banking_day: date
    exposure: int
    currency: str
    status: str


class ResolutionView(_View):
    operator_id: str
    proposal_id: str | None
    correcting_transaction_id: int | None
    reason: str | None
    recorded_at: UtcTime


class BreakExplanation(_View):
    """A Break and what it rests on (SPEC §7.1): its type, exposure, age (from when its
    Banking Day's report was due until now, or until it was resolved), the facts
    Reconciliation recorded, its evidence, the Payments concerned, and the other Breaks with
    the same cause."""

    id: str
    provider: str
    banking_day: date
    break_type: str
    status: str
    exposure: int
    currency: str
    age_seconds: int
    detected_at: UtcTime
    match_key: str
    facts: dict[str, Any]
    evidence: EvidenceDetail
    related_payments: list[PaymentView]
    related_breaks: list[RelatedBreakView]
    resolution: ResolutionView | None
