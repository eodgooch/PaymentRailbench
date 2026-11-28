"""The MCP server's views never carry a bank account number, and give times in UTC (SPEC
§7.2, ADR 0017)."""

from datetime import UTC, datetime, timedelta, timezone

from hypothesis import given
from hypothesis import strategies as st

from railbench.mcp_server.views import (
    ActorView,
    EntryView,
    InboxEventView,
    mask_account_numbers,
)

account_numbers = st.text(alphabet="0123456789", min_size=8, max_size=17)
# Text around a number, with no digits of its own, that doesn't run into it: ending (or
# starting) with anything but an ASCII letter.
prose = st.text(
    alphabet=st.characters(exclude_characters="0123456789", exclude_categories=["Cs"]),
    max_size=30,
)
before = prose.filter(lambda s: not s or not s[-1].isascii() or not s[-1].isalnum())
after = prose.filter(lambda s: not s or not s[0].isascii() or not s[0].isalnum())


@given(before, account_numbers, after)
def test_an_account_number_in_text_is_cut_to_its_last_four_digits(
    head: str, number: str, tail: str
) -> None:
    masked = mask_account_numbers(f"{head}{number}{tail}")

    assert number not in masked
    assert f"****{number[-4:]}" in masked


def test_identifiers_times_and_short_numbers_are_left_alone() -> None:
    for text in (
        "brk_0123456789abcdef01234567",
        "evt_1a2b3c4d5e6f",
        "2026-09-04T12:30:00+00:00",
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


def test_times_are_given_in_utc() -> None:
    new_york = timezone(timedelta(hours=-4))
    event = InboxEventView(
        inbox_id=1,
        provider="simulator",
        event_id="evt_1",
        received_at=datetime(2026, 9, 4, 8, 30, tzinfo=new_york),
        outcome=None,
        detail=None,
        applied_at=None,
    )

    assert event.model_dump(mode="json")["received_at"] == "2026-09-04T12:30:00Z"
