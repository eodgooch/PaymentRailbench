"""The Ledger's invariants, as checks over `ledger_summary` (SPEC §9, §10, ADR 0018).

One definition of each, used by the property tests after every step and by the Night's
report, which shows each one passed or failed with its numbers:

- every Transaction balances per currency;
- each Payment's own Entries in its Clearing Account add up to what it still has in flight
  (an ACH Payment submitted and not yet settled or ended: + a pull's amount, - a push's;
  anything else: zero), and every Clearing Account Entry belongs to a Payment
  (`clearing_accounts_hold_what_is_in_flight`, true after every step); and, once a run has
  ended, nothing is in flight and every Clearing Account is at exactly zero
  (`clearing_accounts_net_to_zero`). Checked per Payment, so two wrong ones can't cancel;
- no Customer Balance is short (Posted less unsettled outflows below zero), except a
  buyer's by at most their own ACH pulls still in flight, and each Recovery Receivable
  holds exactly what its return exceptions moved there: a deficit is never left in a
  Customer Balance, whatever caused it (`no_customer_balance_is_short`);
- replaying the Inbox reproduces the Ledger: two summaries are equal, row by row.

A check reads only the summary (and, for balances, the Ledger's own derivation through a
lookup the caller gives it), so it works on a summary narrowed to some Customer Balances as
on a whole Night. A failed check names what failed, at most `MAX_FAILURES` of them.
"""

from collections import Counter
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict

from railbench.common.money import format_amount
from railbench.ledger.model import Balances
from railbench.payments.accounts import (
    clearing_account,
    is_clearing_account,
    is_customer_balance,
)
from railbench.scenarios.summary import Summary, payment_states

MAX_FAILURES = 20
# How many differing rows a failed replay names per section.
MAX_DIFFERENCES = 5
# The states of an ACH pull not yet settled or ended: its buyer awaits it.
AWAITED = {"created", "submitted"}


class Check(BaseModel):
    """One invariant, checked: what it says, whether it held, and the numbers behind it."""

    model_config = ConfigDict(frozen=True)

    name: str
    passed: bool
    detail: str
    failures: tuple[str, ...] = ()


def _check(name: str, detail: str, failures: list[str]) -> Check:
    return Check(
        name=name, passed=not failures, detail=detail, failures=tuple(failures[:MAX_FAILURES])
    )


def transactions_balance(summary: Summary) -> Check:
    """Every Transaction's Entries sum to zero in each currency."""
    failures: list[str] = []
    count = 0
    for key, transaction in summary["transactions"].items():
        totals: Counter[str] = Counter()
        for _account, currency, amount, *_ in transaction["entries"]:
            totals[currency] += amount
            count += 1
        failures.extend(
            f"{key}: {currency} off by {total}"
            for currency, total in sorted(totals.items())
            if total
        )
    return _check(
        "Every Transaction balances per currency",
        f"{len(summary['transactions'])} Transactions, {count} Entries",
        failures,
    )


class _Clearing:
    """Each Payment's Entries in its own Clearing Account, what it has in flight, and each
    Clearing Account's balance."""

    def __init__(self, summary: Summary) -> None:
        self.held: Counter[str] = Counter()  # by Payment Idempotency Key
        self.in_flight: Counter[str] = Counter()
        self.balances: Counter[str] = Counter()  # by Clearing Account
        self.unattributed: list[str] = []
        accounts = {
            key: clearing_account(p["provider"], p["rail"], p["currency"])
            for key, p in summary["payments"].items()
        }
        for key, payment in summary["payments"].items():
            if payment_states(payment)[-1:] == ["submitted"]:
                sign = 1 if payment["direction"] == "pull" else -1
                self.in_flight[key] = sign * payment["amount"]
        for transaction_key, transaction in summary["transactions"].items():
            # The summary keys a Payment's Ledger rows `<its Idempotency Key>/<step>`.
            owner = transaction_key.rsplit("/", 1)[0]
            for account, _currency, amount, *_ in transaction["entries"]:
                if not is_clearing_account(account):
                    continue
                self.balances[account] += amount
                if accounts.get(owner) == account:
                    self.held[owner] += amount
                else:
                    self.unattributed.append(f"{transaction_key}: {amount} in {account}")
        self.payments = sorted(set(self.held) | set(self.in_flight))

    @property
    def flying(self) -> int:
        return sum(1 for amount in self.in_flight.values() if amount)

    def failures(self) -> list[str]:
        wrong = [
            f"{key}: holds {self.held[key]}, has {self.in_flight[key]} in flight"
            for key in self.payments
            if self.held[key] != self.in_flight[key]
        ]
        return wrong + [f"no Payment's: {entry}" for entry in self.unattributed]

    def detail(self) -> str:
        accounts = ", ".join(f"{code} at {total}" for code, total in sorted(self.balances.items()))
        return (
            f"{len(self.payments)} Payments through {len(self.balances)} Clearing Accounts"
            f" ({accounts or 'none'}); {self.flying} Payments in flight"
        )


def clearing_accounts_hold_what_is_in_flight(summary: Summary) -> Check:
    """Each Payment's Clearing Account Entries add up to what it has in flight, and every
    Clearing Account Entry is a Payment's. True after every step of a run."""
    clearing = _Clearing(summary)
    return _check(
        "Each Payment's Clearing Account holds exactly what it has in flight",
        clearing.detail(),
        clearing.failures(),
    )


def clearing_accounts_net_to_zero(summary: Summary) -> Check:
    """Once a run has ended: no ACH Payment is in flight, each Payment's Clearing Account
    Entries net to zero, every Entry there is a Payment's, and every Clearing Account is
    at exactly zero."""
    clearing = _Clearing(summary)
    failures = clearing.failures()
    failures += [f"{key}: still in flight" for key, v in sorted(clearing.in_flight.items()) if v]
    failures += [
        f"{code}: at {total}, not zero"
        for code, total in sorted(clearing.balances.items())
        if total
    ]
    return _check("Clearing Accounts net to zero, nothing in flight", clearing.detail(), failures)


def no_customer_balance_is_short(summary: Summary, balance: Callable[[str], Balances]) -> Check:
    """No Customer Balance is short (Posted less unsettled outflows below zero), except a
    buyer's by at most their own ACH pulls still in flight (ADR 0012: an Auction Close books
    before the buyer's funds settle), and each Recovery Receivable holds exactly the
    exposures its return exceptions recorded (ADR 0013). `balance` reads an Account's
    balances as the Ledger derives them, at the moment checked."""
    customers: set[str] = set()
    for transaction in summary["transactions"].values():
        customers |= {entry[0] for entry in transaction["entries"] if is_customer_balance(entry[0])}
    awaited: Counter[str] = Counter()  # each Customer Balance's pulls still in flight
    owed: Counter[str] = Counter()  # by Recovery Receivable
    moved: Counter[str] = Counter()  # by currency
    exceptions = 0
    for payment in summary["payments"].values():
        states = payment_states(payment)
        if payment["direction"] == "pull" and states and states[-1] in AWAITED:
            awaited[payment["customer_account"]] += payment["amount"]
        for raised in payment["return_exceptions"]:
            owed[raised["recovery_account"]] += raised["exposure"]
            moved[raised["currency"]] += raised["exposure"]
            exceptions += 1
    failures = []
    for code in sorted(customers):
        balances = balance(code)
        left = balances.posted - balances.unsettled_outflows
        if left + awaited[code] < 0:
            failures.append(f"{code}: short {-left}, with {awaited[code]} in pulls in flight")
    for code in sorted(owed):
        posted = balance(code).posted
        if posted != owed[code]:
            failures.append(f"{code}: {posted}, return exceptions say {owed[code]}")
    total = ", ".join(format_amount(v, c) for c, v in sorted(moved.items())) or "nothing"
    detail = (
        f"{len(customers)} Customer Balances, none short but for buyers' pulls in flight; "
        f"{exceptions} return exceptions moved {total} to {len(owed)} Recovery Receivables"
    )
    return _check(
        "No Customer Balance is left short: deficits are in Recovery Receivable",
        detail,
        failures,
    )


def replay_reproduces_the_ledger(original: Summary, replayed: Summary) -> Check:
    """Replaying the Inbox into an empty Ledger gave the same summary, row by row. A
    failure names the first rows that differ in each section, and their differing fields."""
    failures = []
    for section in sorted(set(original) | set(replayed)):
        theirs, ours = original.get(section, {}), replayed.get(section, {})
        if theirs == ours:
            continue
        keys = sorted(set(theirs) | set(ours))
        differ = [key for key in keys if theirs.get(key) != ours.get(key)]
        named = "; ".join(_difference(key, theirs, ours) for key in differ[:MAX_DIFFERENCES])
        more = len(differ) - MAX_DIFFERENCES
        failures.append(
            f"{section}: {len(differ)} of {len(keys)} differ: {named}"
            + (f"; and {more} more" if more > 0 else "")
        )
    rows = sum(len(value) for value in original.values())
    return _check(
        "Replaying the Inbox reproduces the Ledger",
        f"{rows} rows compared across {len(original)} sections",
        failures,
    )


def _difference(key: str, original: dict[str, Any], replayed: dict[str, Any]) -> str:
    if key not in replayed:
        return f"{key} missing from the replay"
    if key not in original:
        return f"{key} only in the replay"
    theirs, ours = original[key], replayed[key]
    if isinstance(theirs, dict) and isinstance(ours, dict):
        fields = sorted(f for f in set(theirs) | set(ours) if theirs.get(f) != ours.get(f))
        return f"{key} ({', '.join(fields)})"
    return key
