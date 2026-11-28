"""What the Night's report says (SPEC §9, ADR 0018), built from a finished run.

`build_report` is pure: it reads the run's `ledger_summary`, its Fault Manifest, the Ledger
checks and the open Breaks, and returns a `NightReport` of plain values in a fixed order,
so the same Night gives the same report. Customers appear by ID and fictional name, and
amounts stay integers in Minor Units until the page writes them out.

The report has three sections now: the Night summary, the Ledger checks and the Exception
Queue (with the return exceptions beside it, ADR 0015). The triage agent's ranked list
(#16) and the eval table (#19) are further fields and sections when they exist.
"""

from collections import Counter
from collections.abc import Iterable
from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict

from railbench.marketplace.model import payout_key
from railbench.payments.accounts import customer_of
from railbench.reconciliation.model import Break
from railbench.scenarios.checks import Check
from railbench.scenarios.manifest import Manifest
from railbench.scenarios.model import Scenario
from railbench.scenarios.summary import Summary


class _Value(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class PayoutRow(_Value):
    """The Payouts of one kind: how many, how much, how many paid and still waiting."""

    kind: str
    rail: str
    payouts: int
    amount: int
    paid: int = 0
    waiting: int = 0


class PaymentRow(_Value):
    """The Payments on one Rail in one direction, and the states they ended in."""

    rail: str
    direction: str
    payments: int
    amount: int
    states: tuple[tuple[str, int], ...]


class FaultRow(_Value):
    """One Fault from the Fault Manifest, with its true root cause."""

    fault_id: str
    kind: str
    cause_code: str
    payment: str
    root_cause: str


class ReturnExceptionRow(_Value):
    customer: str
    name: str
    return_code: str
    late: bool
    exposure: int
    currency: str
    effective_at: datetime


class QueueRow(_Value):
    """One open Break, in Exception Queue order."""

    break_id: str
    break_type: str
    banking_day: date
    exposure: int
    currency: str
    age_seconds: int
    payment: str | None  # the Scenario's name for the Payment it concerns, if any
    customer: str | None
    customer_name: str | None
    detail: str


class NightReport(_Value):
    seed: int
    commit: str | None
    start: datetime
    auction_closed_at: datetime
    end: datetime  # the moment the Night stopped: what every age counts to
    currency: str
    banking_days: tuple[date, ...]  # every Banking Day with a Settlement Report
    reconciled_days: int
    customers: int
    lots: int
    hammer_total: int
    fees: int
    payouts: tuple[PayoutRow, ...]
    payments: tuple[PaymentRow, ...]
    faults: tuple[FaultRow, ...]
    return_exceptions: tuple[ReturnExceptionRow, ...]
    checks: tuple[Check, ...]
    queue: tuple[QueueRow, ...]

    @property
    def passed(self) -> bool:
        """Whether every Ledger check passed. Open Breaks are the Night's output, not a
        failure."""
        return all(check.passed for check in self.checks)


def build_report(
    scenario: Scenario,
    seed: int,
    commit: str | None,
    summary: Summary,
    manifest: Manifest,
    checks: Iterable[Check],
    open_breaks: Iterable[Break],
    end: datetime,
) -> NightReport:
    """The report of `scenario` run with `seed`, ended at `end`."""
    [(auction_id, close)] = summary["auction_closes"].items()
    names = {c.account(close["currency"]): c.name for c in scenario.customers}
    plan_names = {plan.idempotency_key: name for name, plan in scenario.plans(seed).items()}
    lots = close["lots"].values()
    return NightReport(
        seed=seed,
        commit=commit,
        start=scenario.start,
        auction_closed_at=datetime.fromisoformat(close["closed_at"]),
        end=end,
        currency=close["currency"],
        banking_days=tuple(
            sorted(
                {date.fromisoformat(key.split(":")[-1]) for key in summary["settlement_reports"]}
            )
        ),
        reconciled_days=len(summary["reconciliation"]["runs"]),
        customers=len({code for lot in lots for code in (lot["buyer"], lot["seller"])}),
        lots=len(close["lots"]),
        hammer_total=sum(lot["hammer_price"] for lot in lots),
        fees=sum(lot["fee"] for lot in lots),
        payouts=_payouts(auction_id, close, summary["payments"]),
        payments=_payments(summary["payments"]),
        faults=tuple(
            FaultRow(
                fault_id=fault.fault_id,
                kind=fault.kind,
                cause_code=fault.cause_code,
                payment=fault.payment,
                root_cause=fault.root_cause,
            )
            for fault in sorted(manifest.faults, key=lambda f: (f.kind, f.fault_id, f.payment))
        ),
        return_exceptions=tuple(
            sorted(
                (
                    ReturnExceptionRow(
                        customer=customer_of(raised["customer_account"]) or "",
                        name=names.get(raised["customer_account"], ""),
                        return_code=raised["return_code"],
                        late=raised["late"],
                        exposure=raised["exposure"],
                        currency=raised["currency"],
                        effective_at=datetime.fromisoformat(raised["effective_at"]),
                    )
                    for payment in summary["payments"].values()
                    for raised in payment["return_exceptions"]
                ),
                key=lambda row: (-row.exposure, row.effective_at, row.customer),
            )
        ),
        checks=tuple(checks),
        queue=tuple(_queue_row(b, summary["payments"], plan_names, names) for b in open_breaks),
    )


def _states(payment: dict[str, Any]) -> list[str]:
    return [step["state"] for step in payment["transitions"]]


INSTANT = "Instant Payout"
DECLINED = "Instant, declined over RTP: sent Standard"
OVER_LIMIT = "Instant, over the risk limit: sent Standard"
SELLER_OWES = "Instant, seller owes for purchases: sent Standard"
STANDARD = "Standard Payout"
PAYOUT_KINDS = (INSTANT, DECLINED, OVER_LIMIT, SELLER_OWES, STANDARD)


def payout_kind(payout: dict[str, Any], limit: int) -> str:
    """How a Payout went, from its steps: Instant over RTP; Instant that fell back to
    Standard, because RTP declined it (`instant` then `standard`) or at the close (over the
    limit, or else the seller owed for their own purchases; in a one-auction Night no
    exposure is outstanding before the close); or Standard as asked."""
    steps = [step["step"] for step in payout["steps"]]
    if payout["requested"] == "standard":
        return STANDARD
    if "standard" not in steps:
        return INSTANT
    if "instant" in steps:
        return DECLINED
    return OVER_LIMIT if payout["amount"] > limit else SELLER_OWES


def _payouts(
    auction_id: str, close: dict[str, Any], payments: dict[str, Any]
) -> tuple[PayoutRow, ...]:
    """Payouts by kind. Paid: the Payment that sent it settled; waiting: a Standard Payout
    not released yet (its funds aren't Available)."""
    groups: dict[str, list[tuple[int, bool, bool]]] = {}
    for account, payout in close["payouts"].items():
        kind = payout_kind(payout, close["instant_payout_limit"])
        rail = "rtp" if kind == INSTANT else "ach"
        sent = payments.get(payout_key(auction_id, account, rail))
        paid = sent is not None and "settled" in _states(sent)
        waiting = rail == "ach" and all(step["step"] != "released" for step in payout["steps"])
        groups.setdefault(kind, []).append((payout["amount"], paid, waiting))
    return tuple(
        PayoutRow(
            kind=kind,
            rail="RTP" if kind == INSTANT else "ACH",
            payouts=len(rows),
            amount=sum(amount for amount, _, _ in rows),
            paid=sum(paid for _, paid, _ in rows),
            waiting=sum(waiting for _, _, waiting in rows),
        )
        for kind in PAYOUT_KINDS
        if (rows := groups.get(kind))
    )


def _payments(payments: dict[str, Any]) -> tuple[PaymentRow, ...]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for payment in payments.values():
        groups.setdefault((payment["rail"], payment["direction"]), []).append(payment)
    rows = []
    for (rail, direction), found in sorted(groups.items()):
        ended = Counter(_states(p)[-1] for p in found)
        rows.append(
            PaymentRow(
                rail=rail.upper(),
                direction=direction,
                payments=len(found),
                amount=sum(p["amount"] for p in found),
                states=tuple(sorted(ended.items())),
            )
        )
    return tuple(rows)


def _queue_row(
    found: Break,
    payments: dict[str, Any],
    plan_names: dict[str, str],
    names: dict[str, str],
) -> QueueRow:
    key = found.facts.get("idempotency_key")
    payment = payments.get(key) if isinstance(key, str) else None
    account = None if payment is None else payment["customer_account"]
    return QueueRow(
        break_id=found.id,
        break_type=found.break_type.value,
        banking_day=found.banking_day,
        exposure=found.exposure,
        currency=found.currency,
        age_seconds=found.age_seconds,
        payment=plan_names.get(key) if isinstance(key, str) else None,
        customer=None if account is None else customer_of(account),
        customer_name=None if account is None else names.get(account),
        detail=str(found.facts.get("detail", "")),
    )
