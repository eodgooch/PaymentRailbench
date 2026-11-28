"""The MCP server's views never carry a bank account number, and give times in UTC (SPEC
§7.2, ADR 0017)."""

from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from hypothesis import given
from hypothesis import strategies as st

from railbench.common.masking import mask_account_numbers
from railbench.mcp_server.views import (
    ActorView,
    EntryView,
    InboxEventView,
    _View,
)
from tests.account_numbers import account_numbers

# Text around a number, with no digits of its own.
prose = st.text(
    alphabet=st.characters(exclude_characters="0123456789", exclude_categories=["Cs"]),
    max_size=30,
)


@given(prose, account_numbers, prose)
def test_an_account_number_in_text_is_cut_to_its_last_four_digits(
    head: str, number: tuple[str, str], tail: str
) -> None:
    written, digits = number
    masked = mask_account_numbers(f"{head}{written}{tail}")

    assert written not in masked
    assert digits not in masked
    assert f"****{digits[-4:]}" in masked


def test_our_identifiers_times_and_short_numbers_are_left_alone() -> None:
    for text in (
        "brk_012345678901234567890123",
        "simpay_0123456789abcdef01234567",
        "simevt_99999999aaaaaaaa99999999",
        "simline_0123456789abcdef01234567",
        "report:" + "1234567890" * 6 + "abcd:USD",
        "2026-09-04T12:30:00+00:00",
        "2026-09-04 12:30",
        "evt_1a2b3c4d5e6f",
        "reported 59500, settled 60000",
        "payment:42:pending",
        "scenario:settlement-report-faults:8:wren-funding",
    ):
        assert mask_account_numbers(text) == text


def test_every_string_in_a_view_is_masked_at_any_depth() -> None:
    entry = EntryView(
        id=1,
        transaction_id=2,
        transaction_description="Payout to account 000123456789",
        account="customer:c-avery:usd",
        amount=-100,
        currency="USD",
        effective_at=datetime(2026, 9, 4, tzinfo=UTC),
        recorded_at=datetime(2026, 9, 4, tzinfo=UTC),
        actor=ActorView(kind="person", operator_id="op 021000021", proposal_id="p-1"),
    )

    dumped = entry.model_dump_json()

    assert "000123456789" not in dumped
    assert "021000021" not in dumped
    assert "****6789" in dumped
    assert "****0021" in dumped


def test_identifier_shapes_we_do_not_generate_are_masked() -> None:
    assert mask_account_numbers("acct123456789") == "acct****6789"
    assert mask_account_numbers("ACH021000021") == "ACH****0021"
    assert mask_account_numbers("brk_123456789") == "brk_****6789"  # not 24 hex digits
    assert mask_account_numbers("1234 5678 9012") == "****9012"
    assert mask_account_numbers("123-456-789-0") == "****7890"


@given(st.integers(min_value=10_000_000, max_value=10**30) | st.integers(max_value=-10_000_000))
def test_a_large_number_inside_free_form_facts_is_masked(number: int) -> None:
    view = Facts(facts={"reported": number, "nested": [{"n": number}], "small": 59_500})

    dumped = view.model_dump(mode="json")["facts"]

    assert dumped["reported"].lstrip("-") == f"****{str(abs(number))[-4:]}"
    assert dumped["nested"] == [{"n": dumped["reported"]}]
    assert dumped["small"] == 59_500
    assert str(abs(number)) not in view.model_dump_json()


class Facts(_View):
    facts: dict[str, Any]


def test_times_are_given_in_utc() -> None:
    new_york = timezone(timedelta(hours=-4))
    event = InboxEventView(
        inbox_id=1,
        provider="simulator",
        event_id="evt_1",
        reported=None,
        occurred_at=None,
        received_at=datetime(2026, 9, 4, 8, 30, tzinfo=new_york),
        outcome=None,
        detail=None,
        applied_at=None,
    )

    assert event.model_dump(mode="json")["received_at"] == "2026-09-04T12:30:00Z"
