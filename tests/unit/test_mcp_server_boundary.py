"""The MCP server has no write path (ADR 0001): importing it loads none of the modules that
write to the database, it imports nothing from SQLAlchemy that builds a write, and it offers
exactly the read-only tools of SPEC §7.2 and no free-form SQL."""

import ast
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import anyio
import pytest
from mcp import Client
from sqlalchemy import create_engine

from railbench.common.clock import ManualClock
from railbench.mcp_server.__main__ import main
from railbench.mcp_server.server import create_server

PACKAGE = Path(__file__).parents[2] / "src" / "railbench" / "mcp_server"

# Every module that writes to the database (or drives the Simulator, which does).
WRITERS = (
    "railbench.ledger.journal",
    "railbench.ledger.app",
    "railbench.payments.service",
    "railbench.payments.reports",
    "railbench.reconciliation.service",
    "railbench.daily_close",
    "railbench.marketplace.service",
    "railbench.simulator",
    "railbench.scenarios",
)


def test_importing_the_server_loads_no_module_that_writes() -> None:
    loaded = subprocess.run(
        [
            sys.executable,
            "-c",
            "import importlib, json, sys; "
            "importlib.import_module('railbench.mcp_server.__main__'); "
            "print(json.dumps(sorted(sys.modules)))",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    modules = json.loads(loaded.stdout)

    assert "railbench.mcp_server.server" in modules
    assert [m for m in modules if m.startswith(WRITERS)] == []


def test_the_server_imports_no_sqlalchemy_write_construct() -> None:
    writes = {"insert", "update", "delete", "Insert", "Update", "Delete"}
    found = [
        f"{path.name} imports {alias.name} from {node.module}"
        for path in sorted(PACKAGE.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("sqlalchemy")
        for alias in node.names
        if alias.name in writes
    ]

    assert found == []


def test_the_server_offers_exactly_the_read_only_tools() -> None:
    # Never connects: listing tools reads no rows.
    engine = create_engine("postgresql+psycopg://nobody@localhost:1/none")
    server = create_server(engine, ManualClock(datetime(2026, 9, 3, tzinfo=UTC)))

    async def listed() -> dict[str, bool]:
        async with Client(server) as client:
            result = await client.list_tools()
        return {
            tool.name: bool(tool.annotations and tool.annotations.read_only_hint)
            for tool in result.tools
        }

    tools = anyio.run(listed)

    assert tools == {"explain_balance": True, "explain_break": True, "trace_payment": True}


def test_as_of_needs_a_utc_offset(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--as-of", "2026-09-12T00:00:00"])

    assert "give a UTC offset" in capsys.readouterr().err
