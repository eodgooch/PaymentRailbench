"""Daily Close as pure rules (SPEC §3.4, ADR 0016): which Banking Day a moment falls in,
where a correction meant for a closed day takes effect, and whether a day may be closed."""

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from railbench.common.calendar import banking_day_starts, new_york_date
from railbench.daily_close.rules import close_refusal
from railbench.ledger.closed_days import (
    Placement,
    day_key,
    next_open_day,
    place,
)
from railbench.reconciliation.model import DayStatus

THURSDAY, FRIDAY, TUESDAY, WEDNESDAY = (
    date(2026, 9, 3),
    date(2026, 9, 4),
    date(2026, 9, 8),  # Monday 7 September is Labor Day
    date(2026, 9, 9),
)


def test_a_moment_falls_in_its_new_york_day() -> None:
    # 23:30 New York on Friday is already Saturday in UTC.
    assert new_york_date(datetime(2026, 9, 5, 3, 30, tzinfo=UTC)) == FRIDAY
    assert new_york_date(banking_day_starts(TUESDAY)) == TUESDAY
    assert new_york_date(banking_day_starts(TUESDAY) - timedelta(microseconds=1)) == date(
        2026, 9, 7
    )


def test_a_moment_in_an_open_day_takes_effect_when_it_happened() -> None:
    noon = datetime(2026, 9, 8, 16, 0, tzinfo=UTC)

    assert place(noon, closed={FRIDAY}) == Placement(noon, relates_to_day=None)


def test_a_moment_in_a_closed_day_takes_effect_at_the_start_of_the_next_open_banking_day() -> None:
    noon_tuesday = datetime(2026, 9, 8, 16, 0, tzinfo=UTC)

    assert place(noon_tuesday, closed={TUESDAY}) == Placement(
        banking_day_starts(WEDNESDAY), relates_to_day=TUESDAY
    )


def test_the_next_open_day_skips_weekends_fed_holidays_and_closed_days() -> None:
    # Friday 4 → (weekend, Labor Day) Tuesday 8, closed too → Wednesday 9.
    assert next_open_day(FRIDAY, closed={FRIDAY, TUESDAY}) == WEDNESDAY
    assert next_open_day(FRIDAY, closed={FRIDAY}) == TUESDAY
    # A closed day before it doesn't matter.
    assert next_open_day(TUESDAY, closed={THURSDAY, TUESDAY}) == WEDNESDAY


def test_a_correction_names_the_closed_day_it_relates_to_not_the_last_closed_one() -> None:
    late_friday = datetime(2026, 9, 4, 21, 0, tzinfo=UTC)

    placed = place(late_friday, closed={FRIDAY, TUESDAY})

    assert placed == Placement(banking_day_starts(WEDNESDAY), relates_to_day=FRIDAY)


def test_a_weekend_moment_after_a_closed_friday_is_not_inside_it() -> None:
    saturday = datetime(2026, 9, 5, 15, 0, tzinfo=UTC)

    assert place(saturday, closed={FRIDAY}) == Placement(saturday, relates_to_day=None)


def test_day_keys_are_days_since_the_epoch_like_the_database_computes_them() -> None:
    assert day_key(date(1970, 1, 1)) == 0
    assert day_key(TUESDAY) == (TUESDAY - date(1970, 1, 1)).days


# Whether a day may be closed.

NOW = datetime(2026, 9, 10, 13, 0, tzinfo=UTC)


def status(
    day: date = TUESDAY, reconciled: bool = True, open_exposure: dict[str, int] | None = None
) -> DayStatus:
    exposure = open_exposure or {}
    return DayStatus(
        provider="simulator",
        banking_day=day,
        reconciled=reconciled,
        breaks=len(exposure),
        open_breaks=len(exposure),
        open_exposure=exposure,
    )


def refusal(*args: Any, **kwargs: Any) -> str:
    """Why `close_refusal` refuses, failing the test when it doesn't."""
    found = close_refusal(*args, **kwargs)
    assert found is not None
    return found


def test_a_reconciled_day_with_no_open_breaks_may_close() -> None:
    assert close_refusal(TUESDAY, NOW, [status()], threshold_cents=0, override=False) is None


def test_open_exposure_up_to_the_threshold_may_close_and_above_it_may_not() -> None:
    at = {"USD": 500}

    assert close_refusal(TUESDAY, NOW, [status(open_exposure=at)], 500, override=False) is None
    refused = refusal(TUESDAY, NOW, [status(open_exposure=at)], 499, override=False)
    assert "500 USD" in refused
    assert "threshold" in refused


def test_the_threshold_is_in_cents_so_another_currencys_open_exposure_always_blocks() -> None:
    usdc = status(open_exposure={"USDC": 1})

    assert "USDC" in refusal(TUESDAY, NOW, [usdc], 10_000, override=False)


def test_every_provider_must_have_reconciled_the_day() -> None:
    other = status().model_copy(update={"provider": "other", "reconciled": False})

    refused = refusal(TUESDAY, NOW, [status(), other], 0, override=False)

    assert "other" in refused
    assert "not reconciled" in refused


def test_an_override_closes_a_day_over_the_threshold_or_not_reconciled() -> None:
    over = status(reconciled=False, open_exposure={"USD": 10_000})

    assert close_refusal(TUESDAY, NOW, [over], 0, override=True) is None


@pytest.mark.parametrize("override", [False, True])
def test_no_override_closes_a_day_that_is_not_a_banking_day(override: bool) -> None:
    labor_day = date(2026, 9, 7)

    refused = refusal(labor_day, NOW, [status(labor_day)], 0, override=override)

    assert "not a Banking Day" in refused


@pytest.mark.parametrize("override", [False, True])
def test_no_override_closes_a_day_before_it_has_ended(override: bool) -> None:
    during = banking_day_starts(WEDNESDAY) - timedelta(seconds=1)

    refused = refusal(TUESDAY, during, [status()], 0, override=override)

    assert "hasn't ended" in refused
    assert close_refusal(TUESDAY, banking_day_starts(WEDNESDAY), [status()], 0, override) is None
