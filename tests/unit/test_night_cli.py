"""`python -m railbench.night` exits non-zero when a Ledger check fails, and only then: open
Breaks are the Night's output."""

from pathlib import Path
from typing import Any

import pytest

from railbench.night import __main__ as cli
from railbench.night.run import DEFAULT_OUTPUT, NightRun
from railbench.scenarios.checks import Check
from railbench.scenarios.manifest import DEFAULT_DIRECTORY
from tests.unit.test_night_report import report


class _Run:
    ticks = (object(),)
    manifest_path = Path("manifest.json")


def fake_run(checks: tuple[Check, ...]) -> Any:
    def run_night(*_args: object, **_kwargs: object) -> NightRun:
        return NightRun(
            run=_Run(),  # type: ignore[arg-type]
            report=report(checks=checks),
            path=Path("index.html"),
            kept_database=None,
        )

    return run_night


@pytest.mark.parametrize("passed, exit_code", [(True, 0), (False, 1)])
def test_the_exit_code_says_whether_every_ledger_check_passed(
    monkeypatch: pytest.MonkeyPatch, passed: bool, exit_code: int
) -> None:
    check = Check(name="Every Transaction balances per currency", passed=passed, detail="")
    monkeypatch.setattr(cli, "run_night", fake_run((check,)))
    assert cli.main(["--database-url", "postgresql+psycopg://unused/x"]) == exit_code


def test_the_fault_manifest_is_never_written_where_the_page_is_published() -> None:
    published = DEFAULT_OUTPUT.parent.resolve()
    manifests = DEFAULT_DIRECTORY.resolve()
    assert published not in (manifests, *manifests.parents)
    assert manifests not in (published, *published.parents)
