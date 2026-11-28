"""Close one Banking Day: `python -m railbench.daily_close close-day <date> --operator <id>`.

Runs against the Ledger's database at DATABASE_URL as the Ledger's app role, on the wall
clock, and prints the close. It refuses (exit 2) a day that isn't a Banking Day or hasn't
ended, and, without `--override-reason`, one some Provider hasn't reconciled or whose open
Breaks' exposure is above DAILY_CLOSE_THRESHOLD_CENTS. Closing a closed day again the same
way prints it again; any other way is refused (exit 2).
"""

import argparse
import sys
from collections.abc import Sequence
from datetime import date, timedelta

from railbench.common.clock import WallClock
from railbench.common.db import make_engine
from railbench.common.settings import Settings
from railbench.daily_close.model import Closer, NewDailyClose, Override
from railbench.daily_close.service import AlreadyClosed, CloseRefused, DailyCloses
from railbench.reconciliation.service import CsvReports, Reconciliation


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m railbench.daily_close")
    commands = parser.add_subparsers(dest="command", required=True)
    close = commands.add_parser("close-day", help="close one Banking Day")
    close.add_argument("day", type=date.fromisoformat)
    close.add_argument("--operator", required=True, help="the operator ID of who closes it")
    close.add_argument("--proposal", help="the approved Proposal ID acted on, if any")
    close.add_argument(
        "--override-reason",
        help="close it whatever Reconciliation says, recording why",
    )
    close.add_argument("--provider", action="append", default=None)
    args = parser.parse_args(argv)

    settings = Settings()
    engine = make_engine(settings.database_url, role=settings.ledger_database_role or None)
    settle = timedelta(seconds=settings.reconciliation_settle_seconds)
    clock = WallClock()
    closes = DailyCloses(
        engine,
        clock,
        [
            Reconciliation(engine, clock, CsvReports(provider), settle=settle)
            for provider in args.provider or ["simulator"]
        ],
        threshold_cents=settings.daily_close_threshold_cents,
    )
    new = NewDailyClose(
        actor=Closer(operator_id=args.operator, proposal_id=args.proposal),
        override=None if args.override_reason is None else Override(reason=args.override_reason),
    )
    try:
        return _close(closes, args.day, new)
    finally:
        engine.dispose()


def _close(closes: DailyCloses, day: date, new: NewDailyClose) -> int:
    try:
        outcome = closes.close(day, new)
    except (CloseRefused, AlreadyClosed) as error:
        print(error, file=sys.stderr)
        return 2
    closed = outcome.close
    how = "with an override" if closed.override is not None else "reconciled"
    again = " (already, the same way)" if outcome.replayed else ""
    print(f"{day} closed {how} by {closed.actor.operator_id}{again}")
    for status in closed.reconciliation:
        print(
            f"  {status.provider}: reconciled {status.reconciled}, {status.open_breaks} open, "
            f"exposure {status.open_exposure or 0}"
        )
    if closed.override is not None:
        print(f"  override: {closed.override.reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
