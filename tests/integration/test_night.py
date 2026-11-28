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
        "Clearing Accounts net to zero, nothing in flight",
        "No Customer Balance is left short: deficits are in Recovery Receivable",
        "Replaying the Inbox reproduces the Ledger",
    ]
    # Nothing is left in flight once the Return Windows have passed.
    payments = first.run.summary["payments"].values()
    assert not [p for p in payments if p["transitions"][-1]["state"] in {"created", "submitted"}]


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
    returned = sum(1 for f in first.run.manifest.faults if f.kind == "return")
    assert 0 < len(report.return_exceptions) <= returned
    assert dict(report.fault_counts)["return"] == returned


def test_the_same_seed_writes_the_same_page_and_another_seed_another(
    first: NightRun, database_url: str, tmp_path: Path
) -> None:
    again = small_night(database_url, tmp_path, seed=11)
    assert again.path.read_bytes() == first.path.read_bytes()
    other = small_night(database_url, tmp_path, seed=12)
    assert other.path.read_bytes() != first.path.read_bytes()
    assert other.report.passed
    # The page names no Payment a Fault hit and no root cause; the manifest has them.
    page = first.path.read_text()
    for fault in first.run.manifest.faults:
        assert fault.root_cause not in page
        assert fault.fault_id not in page
