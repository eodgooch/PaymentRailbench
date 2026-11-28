"""The Ledger checks shared by the property tests and the Night's report (SPEC §9, §10,
ADR 0018), on hand-built summaries in `ledger_summary`'s shape."""

from datetime import UTC, datetime
from typing import Any

from railbench.ledger.model import Balances
from railbench.scenarios.checks import (
    clearing_accounts_net_to_zero,
    deficits_are_in_recovery_receivable,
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
            {"customer_account": customer, "recovery_account": RECOVERY, "exposure": exposure}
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


def test_a_clearing_account_holds_exactly_what_is_still_in_flight() -> None:
    # A pull submitted (Clearing debited) and settled (swept to Bank Cash): nets to zero.
    settled = summary(
        {
            "p1/pending": transaction(
                (CLEARING, 500), (CUSTOMER, -500), pending=True, settled=True
            ),
            "p1/sweep": transaction(("bank-cash:usd", 500), (CLEARING, -500)),
        },
        {"p1": payment("pull", 500, "created", "submitted", "settled")},
    )
    assert clearing_accounts_net_to_zero(settled).passed

    # A pull still submitted holds its amount; an ACH push in flight holds minus its amount.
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
    check = clearing_accounts_net_to_zero(in_flight)
    assert check.passed
    assert "in flight" in check.detail

    # Money left in a Clearing Account with nothing in flight is a failure.
    stuck = summary(
        {"p1/pending": transaction((CLEARING, 500), (CUSTOMER, -500), pending=True, settled=True)},
        {"p1": payment("pull", 500, "created", "submitted", "settled")},
    )
    check = clearing_accounts_net_to_zero(stuck)
    assert not check.passed
    assert check.failures == (f"{CLEARING}: 500, expected 0",)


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


def test_a_returns_deficit_is_in_recovery_receivable() -> None:
    # Spent 800 of a 500 pull, which was returned: 300 moved to Recovery Receivable.
    returned = summary({}, {"p1": payment("pull", 500, *RETURNED, exposures=(300,))})
    check = deficits_are_in_recovery_receivable(
        returned, {CUSTOMER: balances(0), RECOVERY: balances(300)}.__getitem__
    )
    assert check.passed, check.failures
    assert check.detail == (
        "1 Customer Balances had a pull returned; 1 return exceptions moved 3.00 USD to 1 "
        "Recovery Receivables"
    )

    # The deficit left in the Customer Balance.
    check = deficits_are_in_recovery_receivable(
        returned, {CUSTOMER: balances(-300), RECOVERY: balances(300)}.__getitem__
    )
    assert not check.passed
    assert check.failures == (f"{CUSTOMER}: -300 after a Return",)

    # A Recovery Receivable that doesn't hold what its return exceptions say.
    check = deficits_are_in_recovery_receivable(
        returned, {CUSTOMER: balances(0), RECOVERY: balances(800)}.__getitem__
    )
    assert check.failures == (f"{RECOVERY}: 800, return exceptions say 300",)


def test_an_unsettled_outflow_counts_against_the_customer_balance() -> None:
    returned = summary({}, {"p1": payment("pull", 100, *RETURNED)})
    lookup = {CUSTOMER: balances(400, unsettled_outflows=400)}
    assert deficits_are_in_recovery_receivable(returned, lookup.__getitem__).passed
    lookup = {CUSTOMER: balances(400, unsettled_outflows=500)}
    check = deficits_are_in_recovery_receivable(returned, lookup.__getitem__)
    assert check.failures == (f"{CUSTOMER}: -100 after a Return",)


def test_a_customer_balance_never_returned_is_not_asked_about() -> None:
    # A buyer whose pull is still in flight is short until it settles: not a Return's doing.
    found = summary({}, {"p1": payment("pull", 100, "created", "submitted")})
    nothing: dict[str, Balances] = {}
    check = deficits_are_in_recovery_receivable(found, nothing.__getitem__)
    assert check.passed


def test_a_replay_that_differs_is_named_by_section() -> None:
    original = {"transactions": {"a": 1}, "payments": {"p": 1}, "holds": {}}
    assert replay_reproduces_the_ledger(original, dict(original)).passed

    check = replay_reproduces_the_ledger(original, {**original, "payments": {"p": 2}})
    assert not check.passed
    assert check.failures == ("payments: 1 of 1 differ",)
