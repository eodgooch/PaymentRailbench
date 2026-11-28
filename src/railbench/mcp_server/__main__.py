"""Run the MCP server over stdio, for an MCP client such as Claude Desktop or Claude Code:
`python -m railbench.mcp_server` (or `make mcp`), with LEDGER_READONLY_DATABASE_URL set to a
URL that logs in as `railbench_readonly`.

Over stdio, stdout carries the protocol, so nothing else may print to it: the SDK logs to
stderr, and Railbench's JSON logging (which writes to stdout) is not configured here.
"""

import sys

from railbench.common.clock import WallClock
from railbench.common.settings import Settings
from railbench.mcp_server.server import (
    WritableConnection,
    check_read_only,
    create_server,
    read_only_engine,
)


def main() -> None:
    url = Settings().ledger_readonly_database_url.get_secret_value()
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
    create_server(engine, WallClock()).run("stdio")


if __name__ == "__main__":
    main()
