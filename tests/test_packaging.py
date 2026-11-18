"""The files that ship beside the code: the licence list, the README and the vendored files."""

import hashlib
import json
import re
import shutil
import subprocess
import tomllib
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).parent.parent
PROJECT = "stocker"
VENDOR = ROOT / "src/stocker/web/static/vendor"
FONTS = ROOT / "src/stocker/web/static/fonts"
TEMPLATES = ROOT / "src/stocker/web/templates"
CHART_BUILD = ROOT / "scripts/echarts"
CHART_FILE = VENDOR / "echarts.custom.min.js"
RULE = "=" * 78
# The heading the hand-written part starts at, as scripts/third_party_licenses.py has it.
HAND_WRITTEN_FROM = f"{RULE}\nBundled assets\n{RULE}\n"
# The packages the chart file is built from: the name in the licence list, the npm package,
# its licence, and the copy of its licence file kept beside the chart file.
IN_THE_CHART_FILE = (
    ("Apache ECharts", "echarts", "Apache-2.0", "echarts.LICENSE"),
    ("zrender", "zrender", "BSD-3-Clause", "echarts.LICENSE-zrender"),
    ("tslib", "tslib", "0BSD", "echarts.LICENSE-tslib"),
)
# ECharts' own LICENSE names code it copied from d3; two of those files are in the build.
D3_IN_ECHARTS = "d3 (code copied into Apache ECharts)"


def runtime_dependency_names() -> list[str]:
    """The direct dependencies in pyproject.toml, without extras or version limits."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    return [
        re.split(r"[\[<>=!~; ]", requirement, maxsplit=1)[0]
        for requirement in pyproject["project"]["dependencies"]
    ]


def locked_runtime_packages() -> dict[str, str]:
    """Name and version of every package uv.lock installs without the dev group.

    Walks from the project through each package's dependencies, and through the
    extras a dependant asks for (``uvicorn[standard]``).
    """
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    packages: dict[str, dict[str, Any]] = {package["name"]: package for package in lock["package"]}
    found: dict[str, str] = {}
    seen: set[tuple[str, str | None]] = set()
    queue: list[tuple[str, str | None]] = [(PROJECT, None)]
    while queue:
        name, extra = queue.pop()
        if (name, extra) in seen:
            continue
        seen.add((name, extra))
        package = packages[name]
        if name != PROJECT:
            found[name] = package["version"]
        if extra is None:
            wanted = package.get("dependencies", [])
        else:
            wanted = package.get("optional-dependencies", {}).get(extra, [])
        for dependency in wanted:
            queue.append((dependency["name"], None))
            queue.extend((dependency["name"], asked) for asked in dependency.get("extra", []))
    return found


def licence_entries() -> dict[str, str]:
    """Name and version of every entry in THIRD_PARTY_LICENSES, names in lower case."""
    text = (ROOT / "THIRD_PARTY_LICENSES").read_text()
    return {
        name.lower(): version
        for name, version in re.findall(r"^Name: (.+)\nVersion: (.+)$", text, flags=re.MULTILINE)
    }


def test_every_runtime_dependency_has_a_licence_entry() -> None:
    text = (ROOT / "THIRD_PARTY_LICENSES").read_text().lower()
    for name in runtime_dependency_names():
        assert name.lower() in text
    for asset in ("htmx", "alpine", "ibm plex"):
        assert asset in text


def test_the_lock_file_walk_finds_direct_and_indirect_packages() -> None:
    locked = locked_runtime_packages()
    # Direct, indirect, and reached only through an extra (uvicorn[standard]).
    assert {"fastapi", "starlette", "uvloop"} <= locked.keys()
    # The dev group is not installed in the image.
    assert not {"pytest", "ruff", "mypy"} & locked.keys()


def test_every_installed_package_has_a_licence_entry_at_its_locked_version() -> None:
    entries = licence_entries()
    for name, version in locked_runtime_packages().items():
        assert entries.get(name) == version, f"{name} {version}"


def test_the_calendar_library_ships_with_the_app() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert "exchange-calendars" in runtime_dependency_names()
    for requirement in pyproject["dependency-groups"]["dev"]:
        assert not requirement.startswith("exchange-calendars")
    # It, and what only it brings in, are installed in the image and have their licences.
    locked = locked_runtime_packages()
    entries = licence_entries()
    for name in ("exchange-calendars", "korean-lunar-calendar", "pyluach", "toolz"):
        assert name in locked, name
        assert entries.get(name) == locked[name], name


def test_every_licence_entry_names_a_licence_and_carries_text() -> None:
    text = (ROOT / "THIRD_PARTY_LICENSES").read_text()
    # An entry starts with a name and a version; a licence text may hold other "Name:" lines.
    entries = re.split(r"^(?=Name: .+\nVersion: )", text, flags=re.MULTILINE)[1:]
    assert entries
    for entry in entries:
        name = entry.splitlines()[0]
        licence = re.search(r"^License: (.+)$", entry, flags=re.MULTILINE)
        assert licence and licence[1].strip().upper() != "UNKNOWN", name
        # A full licence text, or failing that the address it can be read at.
        assert len(entry.splitlines()) > 8 or "https://" in entry, name


def test_readme_carries_the_required_notices() -> None:
    readme = (ROOT / "README.md").read_text()
    assert (
        "Prices come from Yahoo Finance through the unofficial yfinance library. "
        "They are for your personal use, may be delayed or wrong, and you are "
        "responsible for how you use them. stocker ships no market data."
    ) in readme
    assert "stocker is not financial or tax advice and never places trades." in readme


def test_readme_documents_every_setting() -> None:
    from stocker.config import Settings

    readme = (ROOT / "README.md").read_text()
    for field in Settings.model_fields:
        assert f"STOCKER_{field.upper()}" in readme


def test_nothing_is_pinned_to_latest() -> None:
    for name in ("Dockerfile", "docker-compose.yml", "README.md", ".github/workflows/ci.yml"):
        assert ":latest" not in (ROOT / name).read_text(), name


def test_ci_pins_every_action_to_a_full_commit() -> None:
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    uses = re.findall(r"^\s*-?\s*uses:\s*(\S+)(.*)$", workflow, flags=re.MULTILINE)
    assert uses
    for action, rest in uses:
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", action), action
        assert re.search(r"#\s*v\d+\.\d+\.\d+", rest), action


def test_readme_names_the_made_up_stocks_of_the_fake_provider() -> None:
    readme = (ROOT / "README.md").read_text()
    for symbol in ("DEMO.A", "DEMO.B", "DEMO-USD"):
        assert f"`{symbol}`" in readme


def test_image_listens_on_every_interface_and_the_checkout_does_not() -> None:
    from stocker.config import Settings

    assert "STOCKER_HOST=0.0.0.0" in (ROOT / "Dockerfile").read_text()
    assert Settings.model_fields["host"].default == "127.0.0.1"


def test_the_exchange_table_ships_in_the_wheel(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    assert uv, "uv is needed to build the wheel"
    subprocess.run(
        [uv, "build", "--wheel", "--out-dir", str(tmp_path), str(ROOT)],
        check=True,
        capture_output=True,
    )
    (wheel,) = tmp_path.glob("*.whl")
    names = zipfile.ZipFile(wheel).namelist()
    assert "stocker/data/exchanges.toml" in names
    assert "stocker/data/__init__.py" in names


def names_in(checksums: Path) -> set[str]:
    return {line.split()[1] for line in checksums.read_text().splitlines()}


def bundled_entries() -> dict[str, str]:
    """Each entry of the hand-written part of THIRD_PARTY_LICENSES, by its name."""
    text = (ROOT / "THIRD_PARTY_LICENSES").read_text()
    assert text.count(HAND_WRITTEN_FROM) == 1
    bundled = text.split(HAND_WRITTEN_FROM, 1)[1]
    entries = re.split(r"^(?=Name: .+\nVersion: )", bundled, flags=re.MULTILINE)[1:]
    return {entry.splitlines()[0].removeprefix("Name: "): entry for entry in entries}


def locked_chart_packages() -> dict[str, dict[str, Any]]:
    """Every package scripts/echarts/package-lock.json installs, by its name."""
    lock = json.loads((CHART_BUILD / "package-lock.json").read_text())
    return {
        path.removeprefix("node_modules/"): package
        for path, package in lock["packages"].items()
        if path
    }


def test_the_licence_script_and_this_file_agree_on_where_the_hand_written_part_starts() -> None:
    script = (ROOT / "scripts/third_party_licenses.py").read_text()
    assert 'RULE = "=" * 78\n' in script
    assert 'HAND_WRITTEN_FROM = f"{RULE}\\nBundled assets\\n{RULE}\\n"\n' in script


def test_vendored_files_match_their_checksums() -> None:
    for folder in (VENDOR, FONTS):
        lines = (folder / "CHECKSUMS").read_text().splitlines()
        assert lines, folder.name
        for line in lines:
            digest, name = line.split()
            assert hashlib.sha256((folder / name).read_bytes()).hexdigest() == digest, name


def test_every_vendored_script_has_a_checksum() -> None:
    assert {path.name for path in VENDOR.glob("*.js")} == names_in(VENDOR / "CHECKSUMS")
    assert CHART_FILE.name in names_in(VENDOR / "CHECKSUMS")


def test_the_chart_library_and_what_is_inside_it_have_licence_entries() -> None:
    entries = bundled_entries()
    named = [(name, licence) for name, _, licence, _ in IN_THE_CHART_FILE]
    for name, licence in [*named, (D3_IN_ECHARTS, "BSD-3-Clause")]:
        assert name in entries, name
        entry = entries[name]
        assert f"License: {licence}\n" in entry, name
        assert "Files: src/stocker/web/static/vendor/echarts.custom.min.js\n" in entry, name
    # Each licence text whole, and the notice Apache-2.0 asks to be passed on.
    echarts = entries["Apache ECharts"]
    assert "--- LICENSE ---" in echarts and "--- NOTICE ---" in echarts
    assert "Apache License\n                           Version 2.0, January 2004" in echarts
    assert "END OF TERMS AND CONDITIONS" in echarts
    assert "The Apache Software Foundation" in echarts
    assert "Redistribution and use in source and binary forms" in entries["zrender"]
    assert "Neither the name of the copyright holder" in entries["zrender"]
    assert "Permission to use, copy, modify, and/or distribute" in entries["tslib"]
    assert "Copyright (c) Microsoft Corporation." in entries["tslib"]
    assert "Copyright 2010-2016 Mike Bostock" in entries[D3_IN_ECHARTS]
    # The licence of ECharts says which of its files hold code from d3.
    assert "See `/licenses/LICENSE-d3` for details of the license." in echarts


def test_the_licence_files_beside_the_chart_file_are_the_ones_in_the_list() -> None:
    entries = bundled_entries()
    beside = {
        "echarts.NOTICE": "Apache ECharts",
        "echarts.LICENSE-d3": D3_IN_ECHARTS,
        **{file: name for name, _, _, file in IN_THE_CHART_FILE},
    }
    assert {path.name for path in VENDOR.glob("echarts.*")} == {*beside, CHART_FILE.name}
    for file, name in beside.items():
        assert (VENDOR / file).read_text().strip("\n") in entries[name], file


def test_the_recorded_versions_are_the_locked_ones() -> None:
    locked = locked_chart_packages()
    entries = bundled_entries()
    for name, package, licence, _ in IN_THE_CHART_FILE:
        assert f"Version: {locked[package]['version']}\n" in entries[name], name
        # The licence the package itself declares.
        assert locked[package]["license"] == licence, name
        assert locked[package]["integrity"].startswith("sha512-"), name
    echarts = locked["echarts"]["version"]
    assert f"Version: as copied into Apache ECharts {echarts}\n" in entries[D3_IN_ECHARTS]
    # The file says which releases it was built from.
    top = CHART_FILE.read_text()[:400]
    for name, package, _, _ in IN_THE_CHART_FILE:
        assert f"{name} {locked[package]['version']} " in top, name


def test_the_chart_build_pins_exact_versions_and_ships_nothing_else() -> None:
    package = json.loads((CHART_BUILD / "package.json").read_text())
    pins = package["dependencies"] | package["devDependencies"]
    assert pins.keys() == {"echarts", "esbuild"}
    for name, version in pins.items():
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), name
    locked = locked_chart_packages()
    assert locked["echarts"]["version"] == package["dependencies"]["echarts"]
    assert locked["esbuild"]["version"] == package["devDependencies"]["esbuild"]
    # What goes into the file is the three packages with licence entries; the rest is the tool.
    shipped = {name for name, found in locked.items() if not found.get("dev")}
    built_with = {name for name in locked if name not in shipped}
    assert shipped == {package for _, package, _, _ in IN_THE_CHART_FILE}
    assert all(name == "esbuild" or name.startswith("@esbuild/") for name in built_with)


def test_the_chart_build_is_the_small_one() -> None:
    text = CHART_FILE.read_text()
    assert len(text) < 600_000
    assert '="candlestick"' in text
    for kept in ("markLine", "markPoint", "axisPointer", "legend", "tooltip"):
        assert kept in text, kept
    # The names of every chart type are in any build: ECharts' core carries them in its
    # English and Chinese texts and its default theme. So look for a setting that only the
    # code of a left-out chart reads: the Sankey, treemap, funnel, box plot and pie charts,
    # the zoom slider, and the SVG renderer.
    for only_in_what_is_left_out in (
        "nodeGap",
        "squareRatio",
        "funnelAlign",
        "boxWidth",
        "roseType",
        "zoomLock",
        "createElementNS",
    ):
        assert only_in_what_is_left_out not in text, only_in_what_is_left_out


def test_the_chart_file_loads_nothing_from_another_origin() -> None:
    text = CHART_FILE.read_text()
    assert "sourceMappingURL" not in text
    for call in ("fetch(", "XMLHttpRequest", "importScripts(", "import("):
        assert call not in text, call


def test_no_template_loads_anything_from_another_origin() -> None:
    templates = list(TEMPLATES.glob("*.html"))
    assert templates
    for path in templates:
        assert not re.search(r'(src|href)="(https?:)?//', path.read_text()), path.name


def test_the_chart_build_folder_is_not_copied_into_the_image_or_committed_with_its_packages() -> (
    None
):
    assert "scripts/echarts/node_modules/" in (ROOT / ".gitignore").read_text().splitlines()
    assert "scripts/echarts" not in (ROOT / ".dockerignore").read_text()


def test_readme_says_how_the_chart_file_is_made() -> None:
    readme = " ".join((ROOT / "README.md").read_text().split())
    assert "scripts/echarts/build.sh" in readme
    assert "Node is needed only to remake that file" in readme
