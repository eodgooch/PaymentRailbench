"""The Ledger's invariants, as checks over `ledger_summary` (SPEC §9, §10, ADR 0018).

One definition of each, used by the property tests after every step and by the Night's
report, which shows each one passed or failed with its numbers:

- every Transaction balances per currency;
- each Clearing Account nets to zero once everything it holds has settled: it holds exactly
  the ACH Payments through it still in flight, a pull's amount and minus a push's;
- every deficit a Return left is in Recovery Receivable: no Customer Balance that had a
  pull returned is short (Posted less unsettled outflows below zero), and each Recovery
  Receivable holds exactly what its return exceptions moved there;
- replaying the Inbox reproduces the Ledger: two summaries are equal.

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
from railbench.payments.accounts import clearing_account
from railbench.scenarios.summary import Summary

MAX_FAILURES = 20
CLEARING_PREFIX = "clearing:"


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


def _states(payment: dict[str, Any]) -> list[str]:
    return [step["state"] for step in payment["transitions"]]


def clearing_accounts_net_to_zero(summary: Summary) -> Check:
    """Each Clearing Account holds exactly its ACH Payments still in flight (submitted and
    not yet settled or ended): + a pull's amount, - a push's. Zero once all have settled."""
    held: Counter[str] = Counter()
    for transaction in summary["transactions"].values():
        for account, _currency, amount, *_ in transaction["entries"]:
            if account.startswith(CLEARING_PREFIX):
                held[account] += amount
    expected: Counter[str] = Counter()
    in_flight = 0
    for payment in summary["payments"].values():
        states = _states(payment)
        if states and states[-1] == "submitted":
            code = clearing_account(payment["provider"], payment["rail"], payment["currency"])
            sign = 1 if payment["direction"] == "pull" else -1
            expected[code] += sign * payment["amount"]
            in_flight += 1
    accounts = sorted(set(held) | set(expected))
    failures = [
        f"{code}: {held[code]}, expected {expected[code]}"
        for code in accounts
        if held[code] != expected[code]
    ]
    detail = f"{len(accounts)} Clearing Accounts, " + (
        f"{in_flight} Payments still in flight" if in_flight else "every one at zero"
    )
    return _check("Clearing Accounts net to zero once settled", detail, failures)


def deficits_are_in_recovery_receivable(
    summary: Summary, balance: Callable[[str], Balances]
) -> Check:
    """No Customer Balance that had a pull returned is short, and each Recovery Receivable
    holds exactly the exposures its return exceptions recorded (ADR 0013). `balance` reads
    an Account's balances as the Ledger derives them (at the moment checked)."""
    returned: set[str] = set()
    owed: Counter[str] = Counter()
    exceptions = 0
    for payment in summary["payments"].values():
        if payment["direction"] == "pull" and "returned" in _states(payment):
            returned.add(payment["customer_account"])
        for raised in payment["return_exceptions"]:
            owed[raised["recovery_account"]] += raised["exposure"]
            exceptions += 1
    failures = []
    for code in sorted(returned):
        found = balance(code)
        short = found.posted - found.unsettled_outflows
        if short < 0:
            failures.append(f"{code}: {short} after a Return")
    total = 0
    for code in sorted(owed):
        posted = balance(code).posted
        total += posted
        if posted != owed[code]:
            failures.append(f"{code}: {posted}, return exceptions say {owed[code]}")
    currencies = {code.rsplit(":", 1)[-1].upper() for code in owed} or {"USD"}
    moved = (
        format_amount(total, currencies.pop()) if len(currencies) == 1 else f"{total} Minor Units"
    )
    detail = (
        f"{len(returned)} Customer Balances had a pull returned; {exceptions} return exceptions "
        f"moved {moved} to {len(owed)} Recovery Receivables"
    )
    return _check("Every deficit a Return left is in Recovery Receivable", detail, failures)


def replay_reproduces_the_ledger(original: Summary, replayed: Summary) -> Check:
    """Replaying the Inbox into an empty Ledger gave the same summary, section by section."""
    failures = []
    for section in sorted(set(original) | set(replayed)):
        theirs, ours = original.get(section, {}), replayed.get(section, {})
        if theirs == ours:
            continue
        keys = set(theirs) | set(ours)
        differ = sum(1 for key in keys if theirs.get(key) != ours.get(key))
        failures.append(f"{section}: {differ} of {len(keys)} differ")
    rows = sum(len(value) for value in original.values())
    return _check(
        "Replaying the Inbox reproduces the Ledger",
        f"{rows} rows compared across {len(original)} sections",
        failures,
    )
