"""Whether a Banking Day may be closed, as a pure rule (SPEC §3.4, ADR 0016).

A day closes only once it has ended (midnight New York at the start of the next day), and
only a Banking Day closes. Then, without an override, every Provider must have reconciled
it, and its open Breaks' total exposure must be at most the threshold in each currency.
The threshold (`DAILY_CLOSE_THRESHOLD_CENTS`) is in US cents, so it applies to USD; until a
currency has a threshold of its own (USDC, M4), any open exposure in it blocks the close.
With an override, a person closes the day whatever Reconciliation says, and the close
records who and why.
"""

from collections.abc import Sequence
from datetime import date, datetime, timedelta

from railbench.common.calendar import banking_day_starts, is_banking_day
from railbench.reconciliation.model import DayStatus

THRESHOLD_CURRENCY = "USD"


def close_refusal(
    day: date,
    now: datetime,
    statuses: Sequence[DayStatus],
    threshold_cents: int,
    override: bool,
) -> str | None:
    """Why `day` can't be closed at `now`, or None when it can. `statuses` is each
    Provider's Reconciliation of the day."""
    if not is_banking_day(day):
        return f"{day} is not a Banking Day"
    ends = banking_day_starts(day + timedelta(days=1))
    if now < ends:
        return f"{day} hasn't ended yet (it ends at {ends.isoformat()})"
    if override:
        return None
    unreconciled = sorted(s.provider for s in statuses if not s.reconciled)
    if unreconciled or not statuses:
        named = ", ".join(unreconciled) or "any Provider"
        return f"{day} is not reconciled by {named}; close it with an override, or wait"
    over = []
    for currency, exposure in sorted(_total_exposure(statuses).items()):
        allowed = threshold_cents if currency == THRESHOLD_CURRENCY else 0
        if exposure > allowed:
            over.append(f"{exposure} {currency} (threshold {allowed})")
    if over:
        return (
            f"{day} has open Breaks above the threshold: {', '.join(over)}; resolve them, "
            "or close it with an override"
        )
    return None


def _total_exposure(statuses: Sequence[DayStatus]) -> dict[str, int]:
    total: dict[str, int] = {}
    for status in statuses:
        for currency, exposure in status.open_exposure.items():
            total[currency] = total.get(currency, 0) + exposure
    return total
