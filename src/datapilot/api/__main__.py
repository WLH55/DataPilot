"""CLI entrypoint for running the DataPilot governance server cleanly across OSes.

On Windows, psycopg3 async requires SelectorEventLoop rather than ProactorEventLoop.
Launching via ``python -m datapilot.api`` guarantees SelectorEventLoop before uvicorn
starts its event loop.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description="Run DataPilot Semantic Governance API server.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--log-level", default=None)
    args = parser.parse_args()

    if args.log_level:
        os.environ["DATAPILOT_LOG_LEVEL"] = args.log_level.strip().upper()

    config = uvicorn.Config(
        "datapilot.api.app:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        log_level=(args.log_level or "info").lower(),
        log_config=None,
    )
    server = uvicorn.Server(config)
    if sys.platform == "win32":
        asyncio.run(server.serve(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(server.serve())


if __name__ == "__main__":
    main()
