"""The Night's Scenario, generated from a seed (SPEC §9, ADR 0018): pure, so these tests need
no database."""

from collections import Counter
from datetime import timedelta

import pytest
import yaml

from railbench.common.returns import is_late, return_code
from railbench.night.__main__ import main
from railbench.night.generate import (
    DEFAULT_PAYOUTS,
    FIRST_NAMES,
    INSTANT_PAYOUT_LIMIT,
    SURNAMES,
    night,
    owed_to,
)
from railbench.scenarios.model import (
    AfterCutoff,
    Delay,
    Duplicate,
    ListedTwice,
    OutOfOrder,
    Return,
    Scenario,
    ScenarioPayment,
)
from railbench.simulator.provider import ach_settles_at


@pytest.fixture(scope="module")
def scenario() -> Scenario:
    return night(7)


def test_the_same_seed_gives_the_same_night_and_another_seed_another() -> None:
    assert night(7, payouts=60) == night(7, payouts=60)
    assert night(7, payouts=60) != night(8, payouts=60)


def test_one_auction_close_pays_every_seller_one_payout(scenario: Scenario) -> None:
    [close] = scenario.auction_closes
    sellers = {lot.seller for lot in close.lots}
    assert len(close.payouts) == DEFAULT_PAYOUTS == len(sellers)
    assert {p.seller for p in close.payouts} == sellers
    assert all(lot.buyer != lot.seller for lot in close.lots)


def test_payouts_mix_standard_and_instant_with_fallbacks(scenario: Scenario) -> None:
    [close] = scenario.auction_closes
    speeds = Counter(p.speed for p in close.payouts)
    assert speeds["instant"] >= DEFAULT_PAYOUTS // 5
    assert speeds["standard"] >= DEFAULT_PAYOUTS // 5
    instant = [p for p in close.payouts if p.speed == "instant"]
    # Some ask for more than the risk limit, and fall back to a Standard Payout.
    assert any(owed_to(scenario, close, p.seller) > INSTANT_PAYOUT_LIMIT for p in instant)
    # RTP declines some, which fall back too.
    assert any(p.rtp_outcome == "decline" for p in instant)
    assert scenario.instant_payout_limit == INSTANT_PAYOUT_LIMIT


def test_every_buyer_funds_their_purchases_by_one_ach_pull_before_the_close(
    scenario: Scenario,
) -> None:
    [close] = scenario.auction_closes
    owes: Counter[str] = Counter()
    for lot in close.lots:
        owes[lot.buyer] += lot.hammer_price
    pulls = {p.customer: p for p in scenario.payments}
    assert len(pulls) == len(scenario.payments)  # one each
    assert {c: p.amount for c, p in pulls.items()} == dict(owes)
    assert all(p.at < close.at for p in scenario.payments)
    # Some Customers both buy and sell.
    assert set(pulls) & {lot.seller for lot in close.lots}


def test_customers_have_unique_fictional_names(scenario: Scenario) -> None:
    names = [c.name for c in scenario.customers]
    assert len(names) == len(set(names))
    for name in names:
        first, last = name.split(" ", 1)
        assert first in FIRST_NAMES and last in SURNAMES


def test_the_night_seeds_every_kind_of_fault(scenario: Scenario) -> None:
    named = {fault.kind for fault in scenario.faults}
    assert named == {
        "duplicate",
        "delay",
        "out_of_order",
        "return",
        "missing_report_line",
        "wrong_report_amount",
        "settlement_after_cutoff",
        "duplicate_report_line",
        "provider_adjustment",
        "orphan_adjustment",
    }
    reasons = {f.reason for f in scenario.faults if f.kind == "provider_adjustment"}
    assert {r.value for r in reasons} == {"fee_correction", "payout_recall"}


def test_returns_include_late_ones_after_an_instant_payout_and_early_ones(
    scenario: Scenario,
) -> None:
    [close] = scenario.auction_closes
    instant_sellers = {p.seller for p in close.payouts if p.speed == "instant"}
    pulls = {p.id: p for p in scenario.payments}
    late: list[tuple[Return, ScenarioPayment]] = []
    early: list[tuple[Return, ScenarioPayment]] = []
    for fault in scenario.faults:
        if not isinstance(fault, Return):
            continue
        pull = pulls[fault.payment]
        settles_at = ach_settles_at(scenario.start + pull.at)
        (late if is_late(settles_at, settles_at + fault.at) else early).append((fault, pull))
    assert late and early
    for _fault, pull in late:
        sold_to = {lot.seller for lot in close.lots if lot.buyer == pull.customer}
        assert sold_to & instant_sellers  # the headline: the money already went out


def test_faults_land_on_different_payments(scenario: Scenario) -> None:
    # Each Payment gets at most one report Fault or Return, so each Fault's Break (or
    # return exception) is its own.
    exclusive = [
        f.payment
        for f in scenario.faults
        if not isinstance(f, Duplicate | Delay | OutOfOrder) and f.kind != "orphan_adjustment"
    ]
    assert len(exclusive) == len(set(exclusive))
    assert any(isinstance(f, AfterCutoff) for f in scenario.faults)
    assert any(isinstance(f, ListedTwice) for f in scenario.faults)


def test_the_night_runs_until_every_pulls_return_window_has_closed(scenario: Scenario) -> None:
    assert scenario.until is not None
    end = scenario.start + scenario.until
    r10 = return_code("R10")
    deadlines = [r10.deadline(ach_settles_at(scenario.start + p.at)) for p in scenario.payments]
    assert end == max(deadlines)
    assert scenario.until > timedelta(days=60)


def test_a_smaller_night_keeps_every_kind_of_fault() -> None:
    small = night(3, payouts=24)
    [close] = small.auction_closes
    assert len(close.payouts) == 24
    assert {f.kind for f in small.faults} == {f.kind for f in night(3).faults}


def test_a_night_needs_enough_payouts_for_its_faults() -> None:
    with pytest.raises(ValueError, match="at least"):
        night(1, payouts=5)


def test_the_night_dumps_as_a_scenario_file_that_loads_back(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["--dump", "--seed", "5", "--payouts", "24"]) == 0
    dumped = Scenario.model_validate(yaml.safe_load(capsys.readouterr().out))
    assert dumped == night(5, payouts=24)


@pytest.mark.parametrize("seed", range(7, 15))
def test_no_fault_lands_on_a_payout_that_waits_behind_a_returned_buyer(seed: int) -> None:
    # Such a Payout is never sent, so a Fault on it would never be injected.
    scenario = night(seed)
    [close] = scenario.auction_closes
    pulls = {p.id: p.customer for p in scenario.payments}
    returned = {pulls[f.payment] for f in scenario.faults if isinstance(f, Return)}
    waiting = {
        p.id
        for p in close.payouts
        if p.speed == "standard"
        and any(lot.seller == p.seller and lot.buyer in returned for lot in close.lots)
    }
    assert waiting  # there are some
    assert not {f.payment for f in scenario.faults} & waiting
