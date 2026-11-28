"""Run the Night: `python -m railbench.night [--seed N] [--out build/night/index.html]`.

`make night [SEED=n]` runs this against `make dev`'s Postgres (DATABASE_URL), on simulated
time, and writes the static HTML report. It exits 1 if a Ledger check failed; open Breaks
are the Night's output, not a failure. `--dump` prints the Night's Scenario as YAML instead,
a file `make scenario` can run. The Fault Manifest is written to its own file, never next to
the published page. `--keep` keeps the Night's database for the MCP server; like every
Night database, it doesn't wait for the disk on commit (`synchronous_commit = off`).
"""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

import yaml

from railbench.common.settings import Settings
from railbench.night.generate import DEFAULT_PAYOUTS, DEFAULT_SEED, night
from railbench.night.run import DEFAULT_OUTPUT, run_night


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m railbench.night")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help=f"default {DEFAULT_SEED}")
    parser.add_argument(
        "--payouts", type=int, default=DEFAULT_PAYOUTS, help=f"default {DEFAULT_PAYOUTS}"
    )
    parser.add_argument(
        "--out", type=Path, default=DEFAULT_OUTPUT, help=f"default {DEFAULT_OUTPUT}"
    )
    parser.add_argument("--commit", default=None, help="the commit to name on the page")
    parser.add_argument(
        "--manifest", type=Path, default=None, help="where to write the Fault Manifest"
    )
    parser.add_argument(
        "--database-url", default=None, help="a Postgres server to make throwaway databases on"
    )
    parser.add_argument(
        "--keep",
        action="store_true",
        help="keep the Night's database, and print its name (it has synchronous_commit off)",
    )
    parser.add_argument(
        "--dump", action="store_true", help="print the Night's Scenario as YAML and stop"
    )
    args = parser.parse_args(argv)

    if args.dump:
        scenario = night(args.seed, args.payouts)
        print(yaml.safe_dump(scenario.model_dump(mode="json", exclude_none=True), sort_keys=False))
        return 0

    finished = run_night(
        args.database_url or Settings().database_url,
        seed=args.seed,
        payouts=args.payouts,
        commit=args.commit or None,
        output=args.out,
        manifest_path=args.manifest,
        keep=args.keep,
    )
    report = finished.report
    print(
        f"Night, seed {report.seed}: {sum(p.payouts for p in report.payouts)} Payouts, "
        f"{report.faults} Faults, {len(report.banking_days)} Banking Days, "
        f"{len(finished.run.ticks)} ticks"
    )
    for check in report.checks:
        print(f"  {'pass' if check.passed else 'FAIL'}  {check.name}: {check.detail}")
        for failure in check.failures:
            print(f"        {failure}")
    print(f"Exception Queue: {len(report.queue)} open Breaks")
    print(f"Fault Manifest: {finished.run.manifest_path}")
    print(f"Report: {finished.path}")
    if finished.kept_database:
        db = finished.kept_database
        print(f'Kept database {db}: drop it with DROP DATABASE "{db}" when done')
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
