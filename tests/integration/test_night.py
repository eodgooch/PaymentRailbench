"""The Night end to end (SPEC §9, ADR 0018): generated from a seed, run on simulated time in
fresh databases through its Return Windows and Reconciliation, checked, and written up. A
small Night keeps the suite quick; CI runs the full-size one with `make night`."""

from pathlib import Path

import pytest

from railbench.night.report import DECLINED, INSTANT, STANDARD
from railbench.night.run import NightRun, run_night
from railbench.reconciliation.matching import BreakType

pytestmark = pytest.mark.integration

PAYOUTS = 24


def small_night(database_url: str, out: Path, seed: int) -> NightRun:
    return run_night(
        database_url,
        seed=seed,
        payouts=PAYOUTS,
        commit="0123abcd4567",
        output=out / f"night-{seed}.html",
        manifest_path=out / f"manifest-{seed}.json",
    )


@pytest.fixture(scope="module")
def first(database_url: str, tmp_path_factory: pytest.TempPathFactory) -> NightRun:
    return small_night(database_url, tmp_path_factory.mktemp("first"), seed=11)


def test_the_night_passes_every_ledger_check(first: NightRun) -> None:
    assert first.report.passed
    assert [check.name for check in first.report.checks] == [
        "Every Transaction balances per currency",
        "Clearing Accounts net to zero once settled",
        "Every deficit a Return left is in Recovery Receivable",
        "Replaying the Inbox reproduces the Ledger",
    ]


def test_the_night_pays_out_over_both_rails_and_waits_out_the_return_windows(
    first: NightRun,
) -> None:
    report = first.report
    kinds = {row.kind: row for row in report.payouts}
    assert {INSTANT, DECLINED, STANDARD} <= set(kinds)
    assert sum(row.payouts for row in report.payouts) == PAYOUTS
    assert kinds[INSTANT].rail == "RTP" and kinds[INSTANT].paid == kinds[INSTANT].payouts
    scenario = first.run.scenario
    assert scenario.until is not None
    assert report.end == scenario.start + scenario.until  # the last R10 Return Window
    assert report.banking_days[-1] < report.end.date()
    assert report.reconciled_days == len(report.banking_days) - 1  # the last waits for more


def test_every_seeded_fault_shows_up_as_its_break_or_return_exception(first: NightRun) -> None:
    report = first.report
    assert {row.break_type for row in report.queue} == {t.value for t in BreakType}
    queue = [(row.exposure, -row.age_seconds) for row in report.queue]
    assert queue == sorted(queue, reverse=True)  # by exposure, then oldest
    assert any(row.late for row in report.return_exceptions)
    assert any(not row.late for row in report.return_exceptions)
    returned = {f.payment for f in report.faults if f.kind == "return"}
    assert len(report.return_exceptions) <= len(returned)


def test_the_same_seed_writes_the_same_page_and_another_seed_another(
    first: NightRun, database_url: str, tmp_path: Path
) -> None:
    again = small_night(database_url, tmp_path, seed=11)
    assert again.path.read_bytes() == first.path.read_bytes()
    other = small_night(database_url, tmp_path, seed=12)
    assert other.path.read_bytes() != first.path.read_bytes()
    assert other.report.passed
