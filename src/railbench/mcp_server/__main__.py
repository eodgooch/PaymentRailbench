"""Run the MCP server over stdio, for an MCP client such as Claude Desktop or Claude Code:
`python -m railbench.mcp_server [--as-of 2026-09-10T00:00:00Z]` (or `make mcp`), with
LEDGER_READONLY_DATABASE_URL set to a URL that logs in as `railbench_readonly`.

"Now", for a balance's default `known_at` and a Break's age, is the wall clock, unless
`--as-of` fixes it: give a kept Scenario's database the moment its Night ended, or every
Break reads as weeks old.

Over stdio, stdout carries the protocol, so nothing else may print to it: the SDK logs to
stderr, and Railbench's JSON logging (which writes to stdout) is not configured here.
"""

import argparse
import sys
from collections.abc import Sequence
from datetime import datetime

from railbench.common.clock import Clock, ManualClock, WallClock
from railbench.common.settings import Settings
from railbench.mcp_server.server import (
    WritableConnection,
    check_read_only,
    create_server,
    read_only_engine,
)


def _moment(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    if moment.utcoffset() is None:
        raise argparse.ArgumentTypeError("give a UTC offset, e.g. 2026-09-10T00:00:00Z")
    return moment


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m railbench.mcp_server")
    parser.add_argument(
        "--as-of",
        type=_moment,
        default=None,
        help="the server's fixed 'now' (ISO 8601 with an offset); default: the wall clock",
    )
    args = parser.parse_args(argv)
    url = Settings().ledger_readonly_database_url
    if not url:
        sys.exit(
            "LEDGER_READONLY_DATABASE_URL is not set: the MCP server connects only as the "
            "read-only role railbench_readonly (see the README)"
        )
    engine = read_only_engine(url)
    try:
        check_read_only(engine)
    except WritableConnection as error:
        sys.exit(str(error))
    clock: Clock = WallClock() if args.as_of is None else ManualClock(args.as_of)
    create_server(engine, clock).run("stdio")


if __name__ == "__main__":
    main()
