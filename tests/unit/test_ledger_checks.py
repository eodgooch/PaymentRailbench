"""The Ledger checks shared by the property tests and the Night's report (SPEC §9, §10,
ADR 0018), on hand-built summaries in `ledger_summary`'s shape."""

from datetime import UTC, datetime
from typing import Any

from railbench.ledger.model import Balances
from railbench.scenarios.checks import (
    clearing_accounts_hold_what_is_in_flight,
    clearing_accounts_net_to_zero,
    no_customer_balance_is_short,
    replay_reproduces_the_ledger,
    transactions_balance,
)

T = "2026-09-04T12:30:00+00:00"
ACTOR = "system_job:test@1"
CLEARING = "clearing:simulator:ach:usd"
CUSTOMER = "customer:c-ines:usd"
RECOVERY = "recovery-receivable:customer:c-ines:usd"


def transaction(*entries: tuple[str, int], pending: bool = False, settled: bool = False) -> Any:
    return {
        "status": "pending" if pending else "posted",
        "description": "",
        "recorded_at": T,
        "reverses": None,
        "entries": [(account, "USD", amount, T, T, ACTOR) for account, amount in entries],
        "settlement": {"idempotency_key": "s", "effective_at": T} if settled else None,
        "relates_to_day": None,
    }


def payment(
    direction: str,
    amount: int,
    *states: str,
    customer: str = CUSTOMER,
    exposures: tuple[int, ...] = (),
) -> Any:
    return {
        "provider": "simulator",
        "rail": "ach",
        "direction": direction,
        "customer_account": customer,
        "currency": "USD",
        "amount": amount,
        "transitions": [{"state": state} for state in states],
        "return_exceptions": [
            {
                "customer_account": customer,
                "recovery_account": RECOVERY,
                "currency": "USD",
                "exposure": exposure,
            }
            for exposure in exposures
        ],
    }


def summary(transactions: dict[str, Any], payments: dict[str, Any] | None = None) -> Any:
    return {"transactions": transactions, "payments": payments or {}}


def test_balanced_transactions_pass_and_an_unbalanced_one_is_named() -> None:
    good = summary({"t1": transaction((CLEARING, 500), (CUSTOMER, -500))})
    check = transactions_balance(good)
    assert check.passed
    assert "1 Transactions" in check.detail

    bad = summary(
        {
            "t1": transaction((CLEARING, 500), (CUSTOMER, -500)),
            "t2": transaction((CLEARING, 500), (CUSTOMER, -499)),
        }
    )
    check = transactions_balance(bad)
    assert not check.passed
    assert check.failures == ("t2: USD off by 1",)


SETTLED = ("created", "submitted", "settled")


def test_a_settled_pull_leaves_its_clearing_account_at_zero() -> None:
    # Submitted (Clearing debited), then settled and swept to Bank Cash.
    settled = summary(
        {
            "p1/pending": transaction(
                (CLEARING, 500), (CUSTOMER, -500), pending=True, settled=True
            ),
            "p1/sweep": transaction(("bank-cash:usd", 500), (CLEARING, -500)),
        },
        {"p1": payment("pull", 500, *SETTLED)},
    )
    assert clearing_accounts_net_to_zero(settled).passed
    assert clearing_accounts_hold_what_is_in_flight(settled).passed


def test_a_payment_in_flight_is_held_but_fails_the_end_of_run_check() -> None:
    # A pull submitted holds its amount; an ACH push submitted holds minus its amount.
    in_flight = summary(
        {
            "p1/pending": transaction((CLEARING, 500), (CUSTOMER, -500), pending=True),
            "p2/pending": transaction((CUSTOMER, 200), (CLEARING, -200), pending=True),
        },
        {
            "p1": payment("pull", 500, "created", "submitted"),
            "p2": payment("push", 200, "created", "submitted"),
        },
    )
    held = clearing_accounts_hold_what_is_in_flight(in_flight)
    assert held.passed, held.failures
    assert "2 Payments in flight" in held.detail
    ended = clearing_accounts_net_to_zero(in_flight)
    assert ended.failures == (
        "p1: still in flight",
        "p2: still in flight",
        f"{CLEARING}: at 300, not zero",
    )


def test_two_wrong_payments_cannot_cancel_out() -> None:
    # Each leaves 500 the wrong way in the Clearing Account; the account sums to zero.
    wrong = summary(
        {
            "p1/pending": transaction((CLEARING, 500), (CUSTOMER, -500), settled=True),
            "p2/pending": transaction((CUSTOMER, 500), (CLEARING, -500), settled=True),
        },
        {"p1": payment("pull", 500, *SETTLED), "p2": payment("push", 500, *SETTLED)},
    )
    check = clearing_accounts_net_to_zero(wrong)
    assert check.failures == (
        "p1: holds 500, has 0 in flight",
        "p2: holds -500, has 0 in flight",
    )
    assert not clearing_accounts_hold_what_is_in_flight(wrong).passed


def test_a_clearing_entry_that_is_no_payments_fails() -> None:
    stray = summary({"manual": transaction((CLEARING, 5), ("bank-cash:usd", -5))})
    check = clearing_accounts_hold_what_is_in_flight(stray)
    assert check.failures == (f"no Payment's: manual: 5 in {CLEARING}",)


def balances(posted: int, unsettled_outflows: int = 0) -> Balances:
    moment = datetime(2026, 9, 4, tzinfo=UTC)
    return Balances(
        account="any",
        currency="USD",
        effective_at=moment,
        known_at=moment,
        posted=posted,
        pending=0,
        held=0,
        unsettled_outflows=unsettled_outflows,
        available=posted - unsettled_outflows,
    )


RETURNED = ("created", "submitted", "settled", "returned")
SELLER = "customer:c-otto:usd"


def spent(amount: int) -> Any:
    """A purchase from the seller, so both Customer Balances are in the summary."""
    return {"lot": transaction((CUSTOMER, amount), (SELLER, -amount))}


def test_a_returns_deficit_is_in_recovery_receivable() -> None:
    # Spent 800 of a 500 pull, which was returned: 300 moved to Recovery Receivable.
    returned = summary(spent(800), {"p1": payment("pull", 500, *RETURNED, exposures=(300,))})
    lookup = {CUSTOMER: balances(0), SELLER: balances(800), RECOVERY: balances(300)}
    check = no_customer_balance_is_short(returned, lookup.__getitem__)
    assert check.passed, check.failures
    assert check.detail == (
        "2 Customer Balances, none short but for buyers' pulls in flight; 1 return "
        "exceptions moved 3.00 USD to 1 Recovery Receivables"
    )

    # The deficit left in the Customer Balance.
    lookup[CUSTOMER] = balances(-300)
    check = no_customer_balance_is_short(returned, lookup.__getitem__)
    assert check.failures == (f"{CUSTOMER}: short 300, with 0 in pulls in flight",)

    # A Recovery Receivable that doesn't hold what its return exceptions say.
    lookup[CUSTOMER], lookup[RECOVERY] = balances(0), balances(800)
    check = no_customer_balance_is_short(returned, lookup.__getitem__)
    assert check.failures == (f"{RECOVERY}: 800, return exceptions say 300",)


def test_any_short_customer_balance_fails_whatever_made_it_short() -> None:
    # A seller short with no Return at all (say, money taken back after a Payout went out).
    found = summary(spent(100), {})
    lookup = {CUSTOMER: balances(0), SELLER: balances(-40)}
    check = no_customer_balance_is_short(found, lookup.__getitem__)
    assert check.failures == (f"{SELLER}: short 40, with 0 in pulls in flight",)


def test_an_unsettled_outflow_counts_against_the_customer_balance() -> None:
    found = summary(spent(100), {})
    lookup = {CUSTOMER: balances(400, unsettled_outflows=400), SELLER: balances(0)}
    assert no_customer_balance_is_short(found, lookup.__getitem__).passed
    lookup[CUSTOMER] = balances(400, unsettled_outflows=500)
    check = no_customer_balance_is_short(found, lookup.__getitem__)
    assert check.failures == (f"{CUSTOMER}: short 100, with 0 in pulls in flight",)


def test_a_buyer_short_by_no_more_than_their_pulls_in_flight_is_fine() -> None:
    # Bought 100 at the close; their 100 pull is submitted but not settled.
    found = summary(spent(100), {"p1": payment("pull", 100, "created", "submitted")})
    lookup = {CUSTOMER: balances(-100), SELLER: balances(100)}
    assert no_customer_balance_is_short(found, lookup.__getitem__).passed
    lookup[CUSTOMER] = balances(-150)
    check = no_customer_balance_is_short(found, lookup.__getitem__)
    assert check.failures == (f"{CUSTOMER}: short 150, with 100 in pulls in flight",)


def test_a_replay_that_differs_is_named_by_section() -> None:
    original = {"transactions": {"a": 1}, "payments": {"p": 1}, "holds": {}}
    assert replay_reproduces_the_ledger(original, dict(original)).passed

    check = replay_reproduces_the_ledger(original, {**original, "payments": {"p": 2}})
    assert check.failures == ("payments: 1 of 1 differ: p",)


def test_a_replay_that_differs_names_the_rows_and_fields() -> None:
    original = {"transactions": {f"t{n}": {"amount": n, "actor": "a"} for n in range(8)}}
    replayed = {"transactions": {f"t{n}": {"amount": n, "actor": "b"} for n in range(1, 8)}}
    replayed["transactions"]["t9"] = {"amount": 9, "actor": "b"}
    [failure] = replay_reproduces_the_ledger(original, replayed).failures
    assert failure == (
        "transactions: 9 of 9 differ: t0 missing from the replay; t1 (actor); t2 (actor); "
        "t3 (actor); t4 (actor); and 4 more"
    )
