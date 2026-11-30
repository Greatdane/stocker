#!/usr/bin/env python3
"""Rewrites the Python part of THIRD_PARTY_LICENSES from installed packages.

Give it a directory holding exactly the packages the image installs, as Linux
wheels, which is where the licence files of compiled-in libraries are:

    uv export --frozen --no-dev --no-emit-project -o /tmp/requirements.txt
    uv pip install --target /tmp/site --python-version 3.12 \
        --python-platform x86_64-manylinux_2_28 --only-binary :all: \
        --require-hashes -r /tmp/requirements.txt
    python3 scripts/third_party_licenses.py /tmp/site

Every licence, notice and authors file a package ships is copied in. The part
of the file from the "Bundled assets" heading on is written by hand and kept.

A package whose wheel ships no licence file stops the script. Copy the licence
file out of that package's source archive, at the version uv.lock names, into
scripts/licences/<the package's name as uv.lock writes it>/ and run it again.
"""

import re
import sys
from importlib.metadata import Distribution, distributions
from pathlib import Path

OUTPUT = Path(__file__).parent.parent / "THIRD_PARTY_LICENSES"
RULE = "=" * 78
HAND_WRITTEN_FROM = f"{RULE}\nBundled assets\n{RULE}\n"

HEADER = f"""\
THIRD-PARTY LICENCES

stocker is released under the MIT licence (see LICENSE). The container image
also holds the software listed here, each under its own licence.

The first part lists every Python package installed in the image: its name,
version, licence and project address, then every licence, notice and authors
file the package ships. It is written by scripts/third_party_licenses.py from
the Linux wheels named in uv.lock; do not edit it by hand.

The second part, "Bundled assets", is written by hand. It lists the files kept
in this repository or built into the stylesheet, then the libraries compiled
into the packages above whose wheels carry no licence text for them.

The image is built on the Docker Official Image for Python on Debian. The
licences of that software are inside the image under /usr/share/doc/*/copyright
and /usr/local/lib/python3.12/LICENSE.txt.

{RULE}
Python packages
{RULE}
"""

# Packages whose metadata names no licence, or no address; read from their licence files.
LICENCE_WHEN_UNNAMED = {"peewee": "MIT"}
LICENCE_FILE_NAMES = re.compile(r"(?i)^(licen[cs]e|copying|notice|authors)")
# The licence files of packages whose wheels ship none, one directory to a package.
NOT_SHIPPED = Path(__file__).parent / "licences"
URL_LABELS = ("homepage", "source", "source code", "repository", "github", "documentation")


def canonical(name: str) -> str:
    """The name as uv.lock writes it."""
    return re.sub(r"[-_.]+", "-", name).lower()


def licence_name(dist: Distribution) -> str:
    meta = dist.metadata
    named = meta.get("License-Expression") or meta.get("License")
    if named and "\n" not in named.strip():
        return named.strip()
    classifiers = [
        value.rsplit(" :: ", 1)[-1]
        for value in meta.get_all("Classifier", [])
        if value.startswith("License ::")
    ]
    if classifiers:
        return "; ".join(classifiers)
    return LICENCE_WHEN_UNNAMED[canonical(meta["Name"])]


def project_url(dist: Distribution) -> str:
    urls = {}
    for value in dist.metadata.get_all("Project-URL", []):
        label, _, url = value.partition(",")
        urls[label.strip().lower()] = url.strip()
    for label in URL_LABELS:
        if label in urls:
            return urls[label]
    return dist.metadata.get("Home-page") or f"https://pypi.org/project/{dist.metadata['Name']}/"


def licence_files(dist: Distribution) -> list[tuple[str, str]]:
    """(name, text) of each licence file in the package's .dist-info directory.

    For a package that ships none there, the files kept for it in ``NOT_SHIPPED``.
    """
    found = []
    for file in dist.files or []:
        parts = file.parts
        if not parts[0].endswith(".dist-info"):
            continue
        inside = parts[1:]
        if inside[0] == "licenses" or LICENCE_FILE_NAMES.match(inside[0]):
            shown = "/".join(inside[1:] if inside[0] == "licenses" else inside)
            text = Path(str(dist.locate_file(file))).read_text(encoding="utf-8", errors="replace")
            found.append((shown, text.strip("\n")))
    if not found:
        kept = NOT_SHIPPED / canonical(dist.metadata["Name"])
        for path in kept.glob("*") if kept.is_dir() else ():
            text = path.read_text(encoding="utf-8", errors="replace")
            found.append((path.name, text.strip("\n")))
    return sorted(found)


def entry(dist: Distribution) -> str:
    files = licence_files(dist)
    if not files:
        name = canonical(dist.metadata["Name"])
        raise SystemExit(
            f"{name} ships no licence file: copy it from the package's source archive "
            f"into {NOT_SHIPPED.relative_to(OUTPUT.parent)}/{name}/."
        )
    lines = [
        f"Name: {canonical(dist.metadata['Name'])}",
        f"Version: {dist.version}",
        f"License: {licence_name(dist)}",
        f"URL: {project_url(dist)}",
    ]
    for name, text in files:
        lines += ["", f"--- {name} ---", "", text]
    return "\n".join(lines) + "\n"


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    installed = sorted(
        distributions(path=[sys.argv[1]]), key=lambda dist: canonical(dist.metadata["Name"])
    )
    if not installed:
        raise SystemExit(f"No installed packages were found in {sys.argv[1]}.")
    current = OUTPUT.read_text(encoding="utf-8") if OUTPUT.exists() else ""
    _, found, hand_written = current.partition(HAND_WRITTEN_FROM)
    python_part = f"\n{'-' * 78}\n\n".join(entry(dist) for dist in installed)
    OUTPUT.write_text(
        f"{HEADER}\n{python_part}\n\n{HAND_WRITTEN_FROM if found else ''}{hand_written}",
        encoding="utf-8",
    )
    print(f"Wrote {len(installed)} packages to {OUTPUT.name}.")


if __name__ == "__main__":
    main()
