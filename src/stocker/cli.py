"""The ``stocker`` command line: ``stocker serve`` and ``stocker dev``."""

import argparse
import subprocess
from collections.abc import Sequence
from pathlib import Path

import uvicorn

from stocker.config import Settings
from stocker.i18n import _
from stocker.web.pages import STATIC_DIR

# Where scripts/fetch_tailwind.sh puts the Tailwind CLI, relative to the checkout.
TAILWIND = Path("bin") / "tailwindcss"
STYLESHEET_SOURCE = STATIC_DIR / "css" / "input.css"
STYLESHEET = STATIC_DIR / "css" / "app.css"


def build_stylesheet() -> None:
    """Build ``app.css`` from ``input.css``, or say how to make that possible."""
    if not TAILWIND.is_file():
        print(
            _(
                "The pages will be unstyled: run scripts/fetch_tailwind.sh to get the "
                "Tailwind CLI, then start stocker dev again."
            )
        )
        return
    subprocess.run(
        [str(TAILWIND), "-i", str(STYLESHEET_SOURCE), "-o", str(STYLESHEET), "--minify"],
        check=True,
    )


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="stocker")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve")
    commands.add_parser("dev")
    args = parser.parse_args(argv)

    if args.command == "dev":
        build_stylesheet()

    settings = Settings()
    # Exactly one worker: the scheduler lives in the web process and must not be duplicated.
    uvicorn.run(
        "stocker.main:create_app",
        factory=True,
        host=settings.host,
        port=settings.port,
        workers=1,
        reload=args.command == "dev",
    )
