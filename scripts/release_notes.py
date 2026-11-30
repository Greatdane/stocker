#!/usr/bin/env python3
"""Print one version's section of CHANGELOG.md: the notes of its release.

    python3 scripts/release_notes.py 0.1.0

What is printed is what lies under the heading "## 0.1.0 — <date>" up to the next
"## " heading, without the heading itself (the release is titled by its version) and
without blank lines at either end. Nothing else is printed. The exit code is 1 when
the changelog has no section for that version, 2 when no version is given.

It reads CHANGELOG.md in the folder it is run from, and needs nothing beyond Python.
"""

import re
import sys
from pathlib import Path


def section(changelog: str, version: str) -> str | None:
    heading = re.compile(rf"## \[?{re.escape(version)}\]?(?: (?:—|-) .*)?")
    lines = changelog.splitlines()
    for index, line in enumerate(lines):
        if heading.fullmatch(line.rstrip()):
            body: list[str] = []
            for following in lines[index + 1 :]:
                if following.startswith("## "):
                    break
                body.append(following.rstrip())
            return "\n".join(body).strip("\n")
    return None


def main(arguments: list[str]) -> int:
    if len(arguments) != 1:
        print("usage: scripts/release_notes.py VERSION", file=sys.stderr)
        return 2
    version = arguments[0]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        print(f"release_notes: {version!r} is not a version of the form 1.2.3.", file=sys.stderr)
        return 1
    try:
        changelog = Path("CHANGELOG.md").read_text(encoding="utf-8")
    except OSError:
        print("release_notes: there is no CHANGELOG.md here.", file=sys.stderr)
        return 1
    notes = section(changelog, version)
    if not notes:
        print(f"release_notes: CHANGELOG.md has no section for {version}.", file=sys.stderr)
        return 1
    print(notes)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
