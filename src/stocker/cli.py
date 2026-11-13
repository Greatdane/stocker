"""The ``stocker`` command line: ``stocker serve`` and ``stocker dev``."""

import argparse
from collections.abc import Sequence

import uvicorn

HOST = "0.0.0.0"
PORT = 8080


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="stocker")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve")
    commands.add_parser("dev")
    args = parser.parse_args(argv)

    # Exactly one worker: the scheduler lives in the web process and must not be duplicated.
    uvicorn.run(
        "stocker.main:create_app",
        factory=True,
        host=HOST,
        port=PORT,
        workers=1,
        reload=args.command == "dev",
    )
