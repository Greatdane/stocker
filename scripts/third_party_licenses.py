#!/usr/bin/env python3
"""Rewrites the Python and Rust parts of THIRD_PARTY_LICENSES.

Give it a directory holding exactly the packages the image installs, as Linux
wheels, which is where the licence files of compiled-in libraries are:

    uv export --frozen --no-dev --no-emit-project -o /tmp/requirements.txt
    uv pip install --target /tmp/site --python-version 3.12 \
        --python-platform x86_64-manylinux_2_28 --only-binary :all: \
        --require-hashes -r /tmp/requirements.txt
    python3 scripts/third_party_licenses.py /tmp/site

Every licence, notice and authors file a package ships is copied in. The part
of the file from the "Bundled assets" heading on is written by hand and kept.

The "Rust crates" part is written from scripts/licences/rust-crates/: crates.toml
lists the crates compiled into each package that holds Rust code, and says how the
list is made; the folders beside it hold each crate's licence files. A package at
another version than crates.toml names stops the script: make its list again.

A package whose wheel ships no licence file stops the script. Copy the licence
file out of that package's source archive, at the version uv.lock names, into
scripts/licences/<the package's name as uv.lock writes it>/ and run it again.
"""

import re
import sys
import tomllib
from importlib.metadata import Distribution, distributions
from pathlib import Path

OUTPUT = Path(__file__).parent.parent / "THIRD_PARTY_LICENSES"
RULE = "=" * 78
HAND_WRITTEN_FROM = f"{RULE}\nBundled assets\n{RULE}\n"
RUST_FROM = f"{RULE}\nRust crates\n{RULE}\n"

HEADER = f"""\
THIRD-PARTY LICENCES

stocker is released under the MIT licence (see LICENSE). The container image
also holds the software listed here, each under its own licence.

The first part lists every Python package installed in the image: its name,
version, licence and project address, then every licence, notice and authors
file the package ships. It is written by scripts/third_party_licenses.py from
the Linux wheels named in uv.lock; do not edit it by hand.

The second part, "Rust crates", lists the Rust standard library, the crates it
is built from and every Rust crate compiled into one of those packages, each
with its version, licence and licence files. The same script writes it, from
scripts/licences/rust-crates/.

The third part, "Bundled assets", is written by hand. It lists the files kept
in this repository or built into the stylesheet, then the libraries compiled
into the packages above whose wheels carry no licence text for them. It ends
with "Corresponding source for LGPL components": where the source of the two
libraries under the GNU LGPL is, and how to put your own build of them in.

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
# The Rust crates compiled into packages, and their licence files: see crates.toml there.
RUST_CRATES = NOT_SHIPPED / "rust-crates"
RUST_STD = "Rust standard library"
APACHE_PRINTED_ONCE = f"""\
The crate's LICENSE-APACHE is the Apache License 2.0 with no notice of its own
added. That text is printed once above, under "{RUST_STD}"."""
RUST_INTRO = f"""\
Three of the packages above hold compiled Rust code: cryptography, pydantic-core
and watchfiles. This part lists the Rust standard library and the crates it is
itself built from, then, package by package, every crate compiled into that
package's file in the Linux wheels, at the version the package's own Cargo.lock
names. The package's own crates are under the package's licence, above. Crates
that only run while a package is built (build scripts and procedural macros)
are not in the built file, and have no entry. The licence files are each crate's own, as
its archive at crates.io carries them. A crate offered under the Apache License
2.0 that adds no notice of its own to that licence refers to the one copy of
its text, under "{RUST_STD}".
"""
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


def kept_files(folder: Path) -> list[tuple[str, str]]:
    """(name, text) of each licence file kept in a folder."""
    return sorted(
        (path.name, path.read_text(encoding="utf-8", errors="replace").strip("\n"))
        for path in folder.iterdir()
        if path.is_file()
    )


def rust_entry(lines: list[str], files: list[tuple[str, str]]) -> str:
    for name, text in files:
        lines += ["", f"--- {name} ---", "", text]
    return "\n".join(lines) + "\n"


def crate_entry(crate: dict[str, str], inside: str, folder: Path, files_line: str) -> str:
    files = kept_files(folder / f"{crate['name']}-{crate['version']}")
    apache = "Apache-2.0" in crate["license"].split(" OR ")
    if apache and not any(name == "LICENSE-APACHE" for name, _ in files):
        files = sorted([*files, ("LICENSE-APACHE", APACHE_PRINTED_ONCE)])
    return rust_entry(
        [
            f"Name: {crate['name']} (Rust crate, inside {inside})",
            f"Version: {crate['version']}",
            f"License: {crate['license']}",
            f"URL: https://crates.io/crates/{crate['name']}/{crate['version']}",
            files_line,
        ],
        files,
    )


def rust_part(versions: dict[str, str]) -> str:
    """The "Rust crates" part, for the installed packages and their versions."""
    listed = tomllib.loads((RUST_CRATES / "crates.toml").read_text(encoding="utf-8"))
    packages = listed["package"]
    where = f"{RUST_CRATES.relative_to(OUTPUT.parent)}/crates.toml"
    for package in packages:
        if versions.get(package["name"]) != package["version"]:
            raise SystemExit(
                f"{package['name']} is installed at {versions.get(package['name'])}, and "
                f"{where} lists the crates of {package['version']}: make the list again, "
                "as that file says."
            )
    # The standard library's own crates, and the compilers each is in.
    in_std: dict[tuple[str, str], tuple[dict[str, str], list[str]]] = {}
    for table in listed["std"]:
        for crate in table["crates"]:
            key = (crate["name"], crate["version"])
            in_std.setdefault(key, (crate, []))[1].append(table["rustc"])
    for package in packages:
        if package["rustc"] not in {table["rustc"] for table in listed["std"]}:
            raise SystemExit(
                f"{where} lists no crates of the standard library of Rust {package['rustc']}."
            )
    built_with = ", ".join(
        f"{package['rustc']} (in {package['name']} {package['version']})" for package in packages
    )
    newest = max(
        (package["rustc"] for package in packages),
        key=lambda version: [int(part) for part in version.split(".")],
    )
    entries = [
        rust_entry(
            [
                f"Name: {RUST_STD}",
                f"Version: {built_with}",
                "License: MIT OR Apache-2.0",
                "URL: https://github.com/rust-lang/rust",
                *(f"Files: {package['file']}" for package in packages),
                "",
                "The Rust compiler puts its standard library into each file it builds.",
                "COPYRIGHT, LICENSE-APACHE and LICENSE-MIT are those of rust-lang/rust.",
                "LICENSE-compiler-builtins.txt is LICENSE.txt of its library/compiler-builtins:",
                "that part of the library, and the libm inside it, is under MIT AND",
                "Apache-2.0 WITH LLVM-exception AND (MIT OR Apache-2.0). All four files are",
                "word for word the same at each of the versions above; these are the files",
                f"at the tag {newest}. The crates from crates.io that the library is built",
                "from have the entries that follow this one.",
            ],
            kept_files(RUST_CRATES / "rust-std"),
        )
    ]
    entries += [
        crate_entry(
            crate,
            "the Rust standard library",
            RUST_CRATES / "rust-std",
            f"Files: Rust standard library {', '.join(compilers)}",
        )
        for crate, compilers in in_std.values()
    ]
    entries += [
        crate_entry(
            crate,
            f"the {package['name']} package",
            RUST_CRATES / package["name"],
            f"Files: {package['file']} (in the {package['name']} {package['version']} wheel)",
        )
        for package in packages
        for crate in package["crates"]
    ]
    return RUST_INTRO + "\n" + f"\n{'-' * 78}\n\n".join(entries)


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
    rust = rust_part({canonical(dist.metadata["Name"]): dist.version for dist in installed})
    OUTPUT.write_text(
        f"{HEADER}\n{python_part}\n\n{RUST_FROM}\n{rust}\n\n"
        f"{HAND_WRITTEN_FROM if found else ''}{hand_written}",
        encoding="utf-8",
    )
    print(f"Wrote {len(installed)} packages and their Rust crates to {OUTPUT.name}.")


if __name__ == "__main__":
    main()
