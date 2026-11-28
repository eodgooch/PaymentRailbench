"""The Night's HTML report (SPEC §9, ADR 0018): pure, from a NightReport to one static,
self-contained page."""

import re
from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError

from railbench.night.render import day, render, when
from railbench.night.report import (
    DECLINED,
    INSTANT,
    OVER_LIMIT,
    SELLER_OWES,
    STANDARD,
    NightReport,
    PaymentRow,
    PayoutRow,
    QueueRow,
    ReturnExceptionRow,
    payout_kind,
)
from railbench.scenarios.checks import Check

START = datetime(2026, 9, 3, 19, 0, tzinfo=UTC)
END = datetime(2026, 11, 4, 5, 0, tzinfo=UTC)


def report(**changes: object) -> NightReport:
    base = NightReport(
        seed=2026,
        commit="0123abcd4567",
        start=START,
        auction_closed_at=datetime(2026, 9, 3, 21, 0, tzinfo=UTC),
        end=END,
        currency="USD",
        banking_days=(date(2026, 9, 3), date(2026, 9, 4), date(2026, 11, 3)),
        reconciled_days=2,
        customers=3,
        lots=2,
        hammer_total=120_000,
        fees=12_000,
        payouts=(
            PayoutRow(kind="Instant Payout", rail="RTP", payouts=1, amount=45_000, paid=1),
            PayoutRow(kind="Standard Payout", rail="ACH", payouts=1, amount=63_000, waiting=1),
        ),
        payments=(
            PaymentRow(
                rail="ACH",
                direction="pull",
                payments=2,
                amount=120_000,
                states=(("available", 1), ("returned", 1)),
            ),
        ),
        fault_counts=(("missing_report_line", 1), ("return", 2)),
        return_exceptions=(
            ReturnExceptionRow(
                customer="c-0001",
                name="Ines Ashgrove",
                return_code="R10",
                late=True,
                exposure=45_000,
                currency="USD",
                effective_at=datetime(2026, 10, 6, 12, 30, tzinfo=UTC),
            ),
        ),
        checks=(
            Check(name="Every Transaction balances per currency", passed=True, detail="9 Txns"),
        ),
        queue=(
            QueueRow(
                break_id="brk_0123456789abcdef01234567",
                break_type="amount_mismatch",
                banking_day=date(2026, 9, 4),
                exposure=500,
                currency="USD",
                age_seconds=61 * 86_400 + 4 * 3_600,
                payment="pull-0002",
                customer="c-0002",
                customer_name="Pilar Rookwood",
                detail="the report says 59500, the Ledger 60000",
            ),
        ),
    )
    return base.model_copy(update=changes)


def test_the_page_has_the_three_sections_and_the_seed_and_commit() -> None:
    page = render(report())
    for heading in ("Night summary", "Ledger checks", "Exception Queue"):
        assert f">{heading}</h2>" in page
    assert "2026" in page and "0123abcd4567" in page
    assert "Ines Ashgrove" in page and "R10" in page
    assert "brk_0123456789abcdef01234567" in page
    assert "450.00 USD" in page  # money in Minor Units, written out
    assert "61 d 4 h" in page  # a Break's age
    assert "Thu 3 Sep 2026, 17:00" in page  # the Auction Close, in New York time


def test_the_page_is_static_and_self_contained() -> None:
    page = render(report())
    assert page.startswith("<!doctype html>")
    assert "<script" not in page
    assert not re.search(r"""(src|href)=["']?(https?:)?//""", page)  # nothing fetched
    assert "<style>" in page


def test_the_same_report_renders_byte_for_byte_the_same() -> None:
    assert render(report()) == render(report())
    assert render(report()) != render(report(seed=2027))


def test_every_value_is_escaped() -> None:
    hostile = "<script>alert('x')</script> & co"
    page = render(
        report(
            return_exceptions=(
                ReturnExceptionRow(
                    customer="c-0001",
                    name=hostile,
                    return_code="R10",
                    late=False,
                    exposure=1,
                    currency="USD",
                    effective_at=START,
                ),
            )
        )
    )
    assert hostile not in page
    assert "&lt;script&gt;alert(&#39;x&#39;)&lt;/script&gt; &amp; co" in page


def test_no_bank_account_number_reaches_the_page() -> None:
    row = report().queue[0].model_copy(update={"detail": "routing 021000021, account 9876543210"})
    page = render(report(queue=(row,)))
    assert "021000021" not in page and "9876543210" not in page
    assert "****0021" in page and "****3210" in page


def test_a_failed_check_says_so_and_names_what_failed() -> None:
    failed = Check(
        name="Clearing Accounts net to zero once settled",
        passed=False,
        detail="2 Clearing Accounts",
        failures=("clearing:simulator:ach:usd: 500, expected 0",),
    )
    page = render(report(checks=(failed,)))
    assert "1 Ledger check failed" in page
    assert "clearing:simulator:ach:usd: 500, expected 0" in page
    assert "All Ledger checks passed" not in page
    assert "All Ledger checks passed" in render(report())


def test_an_empty_exception_queue_says_so() -> None:
    assert "No open Breaks" in render(report(queue=()))


def test_a_payout_is_told_apart_by_its_steps() -> None:
    def payout(requested: str, *steps: str, amount: int = 100) -> dict[str, object]:
        return {
            "requested": requested,
            "amount": amount,
            "steps": [{"step": step} for step in ("reserved", *steps)],
        }

    limit = 500
    assert payout_kind(payout("standard", "standard", "released"), limit) == STANDARD
    assert payout_kind(payout("instant", "instant"), limit) == INSTANT
    assert payout_kind(payout("instant", "instant", "standard", "released"), limit) == DECLINED
    assert payout_kind(payout("instant", "standard", amount=600), limit) == OVER_LIMIT
    assert payout_kind(payout("instant", "standard", amount=400), limit) == SELLER_OWES


def test_the_page_counts_faults_by_kind_and_never_names_their_payments() -> None:
    page = render(report())
    assert '<code>return</code></td><td class="num">2</td>' in page
    assert '>3</div><div class="sub">from the Fault Manifest' in page
    assert "cause_code" not in NightReport.model_fields  # nothing more to show


def test_dates_do_not_follow_the_locale() -> None:
    assert when(datetime(2026, 11, 4, 5, 0, tzinfo=UTC)) == "Wed 4 Nov 2026, 00:00 EST"
    assert day(date(2026, 9, 7)) == "Mon 7 Sep 2026"


def test_a_report_is_in_one_currency() -> None:
    row = report().return_exceptions[0].model_copy(update={"currency": "USDC"})
    with pytest.raises(ValidationError, match="a Night is in USD"):
        NightReport.model_validate(
            report().model_dump() | {"return_exceptions": [row.model_dump()]}
        )
