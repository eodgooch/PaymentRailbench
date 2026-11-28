"""Run the Night and write its report (SPEC §9, ADR 0018).

`run_night` generates the Night's Scenario from the seed, runs it with the Scenario runner in
a fresh database (ADR 0011: determinism holds per fresh database), replays its Inbox into a
second fresh one, checks the Ledger's invariants as known at the Night's end, reads the
Exception Queue, and writes the page. Both databases are dropped afterwards, unless the
Night's is kept to look at through the MCP server.
"""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import Connection, create_engine, make_url

from railbench.common.db import LEDGER_APP_ROLE, make_engine
from railbench.ledger.model import Balances
from railbench.ledger.reads import read_balances
from railbench.night.generate import DEFAULT_PAYOUTS, DEFAULT_SEED, night
from railbench.night.render import render
from railbench.night.report import NightReport, build_report
from railbench.reconciliation.reads import read_breaks
from railbench.reconciliation.tables import break_resolutions
from railbench.scenarios.checks import (
    Check,
    clearing_accounts_net_to_zero,
    deficits_are_in_recovery_receivable,
    replay_reproduces_the_ledger,
    transactions_balance,
)
from railbench.scenarios.replay import replay_inbox
from railbench.scenarios.runner import Run, fresh_database, run
from railbench.scenarios.summary import Summary, ledger_summary

DEFAULT_OUTPUT = Path("build") / "night" / "index.html"


@dataclass(frozen=True)
class NightRun:
    run: Run
    report: NightReport
    path: Path
    kept_database: str | None


def run_night(
    server_url: str,
    seed: int = DEFAULT_SEED,
    payouts: int = DEFAULT_PAYOUTS,
    commit: str | None = None,
    output: Path = DEFAULT_OUTPUT,
    manifest_path: Path | None = None,
    keep: bool = False,
) -> NightRun:
    """Run the Night for `seed` on the Postgres server at `server_url` (whose user may
    create databases) and write its report to `output`."""
    scenario = night(seed, payouts)
    with (
        fresh_database(server_url, "night", keep=keep, durable=False) as source,
        fresh_database(server_url, "night_replay", durable=False) as target,
    ):
        found = run(scenario, source, seed, manifest_path)
        end = found.ticks[-1]
        owner = create_engine(source)
        replay_owner = create_engine(target)
        replay_app = make_engine(target, role=LEDGER_APP_ROLE)
        try:
            replay_inbox(owner, replay_app)
            replayed = ledger_summary(replay_owner)
            with owner.connect() as connection:
                checks = ledger_checks(found.summary, replayed, connection, end)
                open_breaks = read_breaks(connection, end, break_resolutions.c.id.is_(None))
        finally:
            for engine in (owner, replay_owner, replay_app):
                engine.dispose()
        kept = make_url(source).database if keep else None
    report = build_report(
        scenario, seed, commit, found.summary, found.manifest, checks, open_breaks, end
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render(report))
    return NightRun(run=found, report=report, path=output, kept_database=kept)


def ledger_checks(
    summary: Summary, replayed: Summary, connection: Connection, at: datetime
) -> list[Check]:
    """Every Ledger check on the Night, balances as known at `at` (its end)."""

    def balance(code: str) -> Balances:
        found = read_balances(connection, code, at, at)
        if found is None:
            raise LookupError(f"no Account {code}")
        return found

    return [
        transactions_balance(summary),
        clearing_accounts_net_to_zero(summary),
        deficits_are_in_recovery_receivable(summary, balance),
        replay_reproduces_the_ledger(summary, replayed),
    ]
