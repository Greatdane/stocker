"""The files that ship beside the code: the licence list, the README and the vendored files."""

import fnmatch
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tomllib
import warnings
import zipfile
from datetime import date
from pathlib import Path
from typing import Any

import pytest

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
# The whole Japanese faces, by the weight each is used for, with its size in bytes.
JAPANESE_FONTS = {
    "IBMPlexSansJP-Regular.woff2": 2_282_284,
    "IBMPlexSansJP-SemiBold.woff2": 2_439_764,
}
# What the npm registry gave as dist.integrity for @ibm/plex-sans-jp@3.0.0 on 2026-11-30.
JAPANESE_FONT_INTEGRITY = (
    "sha512-/v46f2qWBwOg0U/At3R9yVIWrHZKYHM0ByCz2lnNk60VqTHATcC"
    "HUT9djTmYBlRwaepybLzDsvx2DtxpHpIPvA=="
)
# Ninety days past the day 0.1.0 is released: every calendar is to reach this day.
CALENDARS_REACH = date(2027, 2, 28)
# The exchanges whose calendar, in the exchange_calendars version uv.lock names, ends
# sooner, with its last day. After it they read "opening hours unknown" and their alerts
# are judged on each fresh quote. Bombay's calendar is also the National Stock Exchange
# of India's, and Shanghai's is Shenzhen's.
KNOWN_SHORT = {
    "XBOM": date(2026, 12, 31),
    "XNSE": date(2026, 12, 31),
    "XSES": date(2026, 12, 31),
    "XSHG": date(2026, 12, 31),
    "XSHE": date(2026, 12, 31),
}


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


def test_the_browser_the_tests_drive_is_not_installed_in_the_image() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert "playwright" in pyproject["dependency-groups"]["dev"]
    assert "playwright" not in runtime_dependency_names()
    # The image installs what uv.lock names without the dev group, and nothing else.
    installed = locked_runtime_packages()
    assert "playwright" not in installed


def test_the_default_run_selects_no_browser_test() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert pyproject["tool"]["pytest"]["ini_options"]["addopts"] == "-m 'not live and not browser'"

    collected = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "tests/browser"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    # 5 is pytest's "no tests were collected".
    assert collected.returncode == 5, collected.stdout + collected.stderr
    summary = collected.stdout.strip().splitlines()[-1]
    found = re.fullmatch(r"no tests collected \((\d+) deselected\) in .*", summary)
    assert found is not None, summary
    # Every page in four looks, at the least: the folder is not simply empty.
    assert int(found[1]) >= 48


def test_readme_says_how_the_browser_tests_are_run() -> None:
    readme = " ".join((ROOT / "README.md").read_text().split())
    assert "`uv run pytest -m browser`" in readme
    assert "`uv run playwright install chromium`" in readme
    assert "made-up previous close" in readme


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


def test_no_calendar_stocker_ships_ends_within_ninety_days_of_the_release() -> None:
    from stocker.domain.exchanges import load_exchange_table
    from stocker.services.calendars import _read_calendar

    readme = " ".join((ROOT / "README.md").read_text().split())
    hours = readme.split("## Opening hours of exchanges", 1)[1].split(" ## ", 1)[0]
    last_days: dict[str, date] = {}
    short: dict[str, date] = {}
    read = 0
    for exchange in load_exchange_table().all():
        if exchange.calendar is None:
            continue
        if exchange.calendar not in last_days:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                last_days[exchange.calendar] = _read_calendar(
                    exchange.calendar, date(2026, 11, 1)
                ).last
        read += 1
        if last_days[exchange.calendar] < CALENDARS_REACH:
            short[exchange.mic] = last_days[exchange.calendar]
    # Every calendar the table names can be read, so none slips past unlooked at.
    assert read >= 60
    assert short == KNOWN_SHORT
    for mic, last in KNOWN_SHORT.items():
        assert f"(`{mic}`)" in hours, mic
        assert f"{last.day} {last:%B %Y}" in hours, mic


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
    names = ["Dockerfile", "docker-compose.yml", "README.md", "CHANGELOG.md"]
    names += [str(path.relative_to(ROOT)) for path in WORKFLOWS]
    names += [str(path.relative_to(ROOT)) for path in sorted((ROOT / "scripts").glob("*.*"))]
    names.append("unraid/stocker.xml")
    assert ".github/workflows/release.yml" in names and "scripts/release_image.sh" in names
    for name in names:
        assert ":latest" not in (ROOT / name).read_text(), name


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


def test_everything_the_pages_load_ships_in_the_wheel(tmp_path: Path) -> None:
    static = "src/stocker/web/static"
    stylesheet = ROOT / static / "css/app.css"
    # The built stylesheet is git-ignored: CI's checks and a fresh clone have none.
    was_built = stylesheet.exists()
    git = shutil.which("git")
    assert git, "git is needed to list the tracked files"
    listed = subprocess.run(
        [git, "-C", str(ROOT), "ls-files", "-z", "--", static],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    tracked = {name.removeprefix("src/") for name in listed.split("\0") if name}
    # The list is the one meant: it holds what each page asks for by name.
    for needed in (
        "vendor/echarts.custom.min.js",
        "vendor/echarts.LICENSE",
        "vendor/echarts.LICENSE-d3",
        "vendor/echarts.LICENSE-tslib",
        "vendor/echarts.LICENSE-zrender",
        "vendor/echarts.NOTICE",
        "vendor/htmx.min.js",
        "vendor/htmx.LICENSE",
        "vendor/alpine.min.js",
        "vendor/alpine.LICENSE.md",
        "fonts/IBMPlexSans-Regular-Latin1.woff2",
        "fonts/IBMPlexSans-Medium-Latin1.woff2",
        "fonts/IBMPlexSans-SemiBold-Latin1.woff2",
        "fonts/IBMPlexSansJP-Regular.woff2",
        "fonts/IBMPlexSansJP-SemiBold.woff2",
        "fonts/OFL.txt",
        "sample-trades.csv",
    ):
        assert f"stocker/web/static/{needed}" in tracked, needed
    uv = shutil.which("uv")
    assert uv, "uv is needed to build the wheel"
    subprocess.run(
        [uv, "build", "--wheel", "--out-dir", str(tmp_path), str(ROOT)],
        check=True,
        capture_output=True,
    )
    (wheel,) = tmp_path.glob("*.whl")
    names = set(zipfile.ZipFile(wheel).namelist())
    assert sorted(tracked - names) == []
    if was_built:
        assert "stocker/web/static/css/app.css" in names
    # Wherever it is built, the wheel is told to carry it.
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    wheel_target = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert f"{static}/css/app.css" in wheel_target["artifacts"]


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


def test_the_japanese_font_files_match_their_checksums() -> None:
    lines = dict(reversed(line.split()) for line in (FONTS / "CHECKSUMS").read_text().splitlines())
    for name, size in JAPANESE_FONTS.items():
        content = (FONTS / name).read_bytes()
        assert len(content) == size, name
        assert hashlib.sha256(content).hexdigest() == lines[name], name
    assert {path.name for path in FONTS.glob("IBMPlexSansJP-*")} == JAPANESE_FONTS.keys()
    # Every font file, and the licence beside them, has its line. A file whose name starts
    # with a dot is the machine's own (a Mac's .DS_Store), not one of stocker's.
    kept = {path.name for path in FONTS.iterdir() if not path.name.startswith(".")}
    assert kept - {"CHECKSUMS"} == names_in(FONTS / "CHECKSUMS")


def test_the_japanese_font_has_a_licence_entry() -> None:
    entries = bundled_entries()
    assert "IBM Plex Sans JP" in entries
    entry = entries["IBM Plex Sans JP"]
    assert "Version: 3.0.0\n" in entry
    assert "License: OFL-1.1\n" in entry
    assert "Files: src/stocker/web/static/fonts/IBMPlexSansJP-*.woff2\n" in entry
    # Where the files came from, so that anyone can fetch the same bytes.
    assert "@ibm/plex-sans-jp" in entry
    assert JAPANESE_FONT_INTEGRITY in entry
    for name in JAPANESE_FONTS:
        assert name in entry, name
    # The licence whole, as the package carries it and as it is kept beside the files.
    assert 'Copyright © 2017 IBM Corp. with Reserved Font Name "Plex"' in entry
    assert "SIL OPEN FONT LICENSE Version 1.1 - 26 February 2007" in entry
    assert "OTHER DEALINGS IN THE FONT SOFTWARE." in entry
    beside = (FONTS / "OFL.txt").read_text(encoding="utf-8")
    assert " ".join(beside.split()) in " ".join(entry.split())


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


DOCKER_CHECK = ROOT / "scripts/docker_check.sh"
PUBLISHED_IMAGE = "ghcr.io/greatdane/stocker"
LOCAL_IMAGE = "stocker:dev"


def project_version() -> str:
    version: str = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    return version


def test_the_compose_file_runs_a_versioned_image_and_builds_nothing() -> None:
    compose = (ROOT / "docker-compose.yml").read_text()
    settings = [line.strip() for line in compose.splitlines() if not line.strip().startswith("#")]
    assert f"image: ${{STOCKER_IMAGE:-{PUBLISHED_IMAGE}:{project_version()}}}" in settings
    assert len([line for line in settings if line.startswith("image:")]) == 1
    assert not [line for line in settings if line.startswith("build")]
    assert "--build" not in compose


def test_the_image_is_labelled_with_its_source_and_licence() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    runtime = dockerfile[dockerfile.rindex("\nFROM ") :]
    labels = dict(
        re.findall(r'^\s*(?:LABEL )?org\.opencontainers\.image\.(\w+)="([^"]*)"', runtime, re.M)
    )
    assert set(labels) == {"title", "description", "licenses", "source", "version", "revision"}
    assert labels["title"] == "stocker"
    assert labels["source"] == "https://github.com/Greatdane/stocker"
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert labels["licenses"] == pyproject["license"] == "MIT"
    assert labels["description"] == pyproject["description"]
    # What the image is of is told to the build, and a build told nothing says so.
    assert labels["version"] == "${VERSION}" and labels["revision"] == "${REVISION}"
    assert re.search(r"^ARG VERSION=dev$", runtime, re.M)
    assert re.search(r"^ARG REVISION=$", runtime, re.M)


def test_the_stylesheet_is_built_on_the_machine_that_builds() -> None:
    """Tailwind crashes under emulation, and its output is the same for every processor."""
    dockerfile = (ROOT / "Dockerfile").read_text()
    stages = re.split(r"^(?=FROM )", dockerfile, flags=re.M)[1:]
    stylesheet = [stage for stage in stages if " AS stylesheet" in stage.splitlines()[0]]
    assert len(stylesheet) == 1
    assert stylesheet[0].startswith("FROM --platform=$BUILDPLATFORM ")
    assert "bin/tailwindcss" in stylesheet[0] and "fetch_tailwind.sh" in stylesheet[0]
    for stage in stages:
        if stage is not stylesheet[0]:
            assert "tailwindcss" not in stage and "curl" not in stage, stage.splitlines()[0]
    assert "COPY --from=stylesheet " in dockerfile


def run_docker_check(
    tmp_path: Path,
    *arguments: str,
    rows: str | None = None,
    shell: dict[str, str] | None = None,
    failing: str = "run|compose|buildx",
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the script with a ``docker`` first on PATH that only writes down what it is asked.

    That ``docker`` starts nothing: ``run``, ``compose`` and ``buildx`` fail at once, so
    every row fails without waiting, and everything else answers nothing.
    """
    shims = tmp_path / "shims"
    shims.mkdir()
    calls = tmp_path / "calls"
    calls.touch()
    shim = shims / "docker"
    shim.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{calls}"\n'
        # What Compose would read from the shell it is run in, written down beside it.
        f'[ "$1" = compose ] && env | grep "^STOCKER_" | sort >> "{shims}/given"\n'
        f'case "$1" in {failing}) exit 1 ;; esac\n'
        "exit 0\n"
    )
    shim.chmod(0o755)
    environment = {
        "PATH": f"{shims}:/usr/bin:/bin",
        "TMPDIR": str(tmp_path),
        "HOME": str(tmp_path),
    }
    if rows is not None:
        environment["DOCKER_CHECK_ROWS"] = rows
    environment.update(shell or {})
    done = subprocess.run(
        ["/bin/bash", str(DOCKER_CHECK), *arguments],
        capture_output=True,
        text=True,
        env=environment,
        cwd=tmp_path,
        timeout=60,
        check=False,
    )
    return done, calls.read_text().splitlines()


@pytest.mark.parametrize("port", ["8080", "08080", "7865", "07865"])
def test_the_docker_check_refuses_port_8080_and_stockers_own(tmp_path: Path, port: str) -> None:
    done, calls = run_docker_check(tmp_path, "stocker:check", port)
    assert done.returncode == 2
    assert port.lstrip("0") in done.stderr and done.stdout == ""
    assert calls == []


@pytest.mark.parametrize(
    "arguments", [(), ("stocker:check", "http"), ("stocker:check", "0"), ("a", "8765", "b")]
)
def test_the_docker_check_refuses_what_it_cannot_run(
    tmp_path: Path, arguments: tuple[str, ...]
) -> None:
    done, calls = run_docker_check(tmp_path, *arguments)
    assert done.returncode == 2 and done.stdout == "" and calls == []


@pytest.mark.parametrize("rows", ["0", "11", "1 two", "1;2", ""])
def test_the_docker_check_refuses_a_row_it_does_not_have(tmp_path: Path, rows: str) -> None:
    done, calls = run_docker_check(tmp_path, "stocker:check", "8765", rows=rows)
    assert done.returncode == 2 and done.stdout == "" and calls == []


def test_the_docker_check_runs_only_the_rows_it_is_given(tmp_path: Path) -> None:
    done, calls = run_docker_check(tmp_path, "stocker:check", "8765", rows="1 2")
    assert done.returncode == 1
    assert [line.split()[:2] for line in done.stdout.splitlines()] == [
        ["FAILED", "1"],
        ["FAILED", "2"],
    ]
    asked = [call.split()[0] for call in calls]
    assert "run" in asked
    # Compose belongs to rows 5 and 8, volumes to 6 and 7, and a build to 10.
    assert not {"compose", "volume", "buildx", "build"} & set(asked)


def test_the_docker_check_runs_the_tenth_row_only_when_it_is_named(tmp_path: Path) -> None:
    done, calls = run_docker_check(tmp_path, "stocker:check", "8765", rows="10")
    assert done.returncode == 1
    assert [line.split()[:2] for line in done.stdout.splitlines()] == [["FAILED", "10"]]
    assert calls[0].startswith("buildx build --platform linux/amd64,linux/arm64 ")


def test_the_docker_check_leaves_nothing_behind_and_touches_only_what_it_named(
    tmp_path: Path,
) -> None:
    done, calls = run_docker_check(tmp_path, "stocker:check", "8765", rows="1 5 6 7")
    assert done.returncode == 1
    # The temp folder it made is gone: only the shim and its record are left.
    assert sorted(path.name for path in tmp_path.iterdir()) == ["calls", "shims"]
    for call in calls:
        words = call.split()
        if words[0] in ("rm", "rmi") or words[:2] in (["volume", "rm"], ["network", "rm"]):
            named = [word for word in words[1:] if not word.startswith("-") and word != "rm"]
            assert named and all(name.startswith("stocker-check-") for name in named), call
        assert "prune" not in words and "push" not in words and "login" not in words, call
        assert "pull" not in words, call


def test_the_docker_check_hands_compose_nothing_of_the_shell_it_is_run_from(
    tmp_path: Path,
) -> None:
    """A STOCKER_ variable in the shell would win over the .env the rows write."""
    shell = {
        "STOCKER_PASSWORD_HASH": "scrypt:of-the-shell",
        "STOCKER_PASSWORD": "of-the-shell",
        "STOCKER_SECRET_KEY": "of-the-shell",
        "STOCKER_ALLOWED_HOSTS": "of.the.shell",
        "STOCKER_IMAGE": "stocker:of-the-shell",
        "STOCKER_PROVIDER": "yfinance",
    }
    # `docker run` succeeds here, so that the rows get as far as Compose.
    done, calls = run_docker_check(
        tmp_path, "stocker:check", "8765", rows="5 8", shell=shell, failing="compose|buildx"
    )
    assert done.returncode == 1
    assert [call for call in calls if call.startswith("compose ")]
    given = (tmp_path / "shims" / "given").read_text().splitlines()
    # The image to run is the one the script was given, and nothing else is handed on.
    assert given and set(given) == {"STOCKER_IMAGE=stocker:check"}


def test_the_docker_check_never_publishes_port_8080_or_asks_a_real_source() -> None:
    script = DOCKER_CHECK.read_text()
    code = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
    assert not re.search(r"(^|[\s\"':])(8080|7865):", code)
    for word in ("docker push", "docker login", "docker pull", "system prune", "yfinance"):
        assert word not in code, word
    # Every container it starts is on the made-up prices.
    assert "STOCKER_PROVIDER=fake" in code and "STOCKER_PROVIDER: fake" in code


def test_ci_never_pushes_or_logs_in() -> None:
    for path in (CI, DOCKER_CHECK):
        text = path.read_text()
        for word in ("docker push", "docker login", "packages:", "imagetools create"):
            assert word not in text, (path.name, word)


def test_the_docker_check_never_pulls_the_image_it_is_given() -> None:
    """A missing image is an error, never a reason to fetch one from a registry."""
    script = DOCKER_CHECK.read_text()
    code = [line for line in script.splitlines() if not line.lstrip().startswith("#")]
    runs = [line for line in code if re.search(r"\bdocker run -", line)]
    assert len(runs) >= 6
    for line in runs:
        assert "--pull=never" in line, line
    assert "pull_policy: never" in script


# --- the workflows -----------------------------------------------------------------

WORKFLOW_DIR = ROOT / ".github/workflows"
WORKFLOWS = sorted(WORKFLOW_DIR.glob("*.yml")) + sorted(WORKFLOW_DIR.glob("*.yaml"))
CI = WORKFLOW_DIR / "ci.yml"
RELEASE = WORKFLOW_DIR / "release.yml"
KNOWN_ACTIONS = {"actions/checkout", "astral-sh/setup-uv"}


def workflow(path: Path) -> dict[Any, Any]:
    import yaml

    loaded: dict[Any, Any] = yaml.safe_load(path.read_text())
    return loaded


def triggers(path: Path) -> Any:
    # YAML 1.1 reads a bare `on` as true.
    loaded = workflow(path)
    return loaded["on"] if "on" in loaded else loaded[True]


def every_step(path: Path) -> list[tuple[str, dict[str, Any]]]:
    return [
        (name, step)
        for name, job in workflow(path)["jobs"].items()
        for step in job.get("steps", [])
    ]


def test_both_workflows_are_there() -> None:
    assert [path.name for path in WORKFLOWS] == ["ci.yml", "release.yml"]


def test_every_workflow_pins_every_action_to_a_full_commit() -> None:
    for path in WORKFLOWS:
        uses = re.findall(r"^\s*-?\s*uses:\s*(\S+)(.*)$", path.read_text(), flags=re.MULTILINE)
        assert uses, path.name
        for action, rest in uses:
            assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", action), (path.name, action)
            assert re.search(r"#\s*v\d+\.\d+\.\d+", rest), (path.name, action)
        # Every step that uses an action is found by the line search above.
        steps = [step["uses"] for _, step in every_step(path) if "uses" in step]
        assert sorted(steps) == sorted(action for action, _ in uses), path.name


def test_only_the_two_known_actions_are_used() -> None:
    pins: dict[str, set[str]] = {}
    for path in WORKFLOWS:
        for _, step in every_step(path):
            if "uses" in step:
                action, _, sha = step["uses"].partition("@")
                pins.setdefault(action, set()).add(sha)
        # A job may also use a workflow or an action of its own: none does.
        for name, job in workflow(path)["jobs"].items():
            assert "uses" not in job, (path.name, name)
    assert set(pins) == KNOWN_ACTIONS
    for action, shas in pins.items():
        assert len(shas) == 1, (action, shas)


def test_every_workflow_starts_with_read_only_permissions() -> None:
    for path in WORKFLOWS:
        assert workflow(path)["permissions"] == {"contents": "read"}, path.name


def test_only_the_jobs_that_push_or_release_may_write() -> None:
    written = {
        (path.name, name): job["permissions"]
        for path in WORKFLOWS
        for name, job in workflow(path)["jobs"].items()
        if "permissions" in job
    }
    assert written == {
        ("release.yml", "image"): {"contents": "read", "packages": "write"},
        ("release.yml", "publish"): {"contents": "write", "packages": "write"},
    }


def test_no_run_line_holds_a_value_from_the_event() -> None:
    """Whatever comes from outside reaches a shell through `env:`, never as its text."""
    for path in WORKFLOWS:
        steps = every_step(path)
        assert [step for _, step in steps if "run" in step], path.name
        for job, step in steps:
            if "run" in step:
                assert "${{" not in step["run"], (path.name, job, step["run"])
        # And no shell is given its text some other way.
        for job, step in steps:
            assert "shell" not in step or step["shell"] == "bash", (path.name, job)


def test_no_workflow_is_triggered_by_pull_request_target_or_by_hand_with_inputs() -> None:
    for path in WORKFLOWS:
        on = triggers(path)
        events = set(on) if isinstance(on, dict | list) else {on}
        assert "pull_request_target" not in events, path.name
        assert "workflow_run" not in events, path.name
        assert "workflow_call" not in events, path.name
        if isinstance(on, dict) and "workflow_dispatch" in on:
            assert not (on["workflow_dispatch"] or {}).get("inputs"), path.name
        text = path.read_text()
        assert "${{ inputs." not in text and "github.event.inputs" not in text, path.name


def test_the_release_runs_only_for_a_version_tag() -> None:
    assert triggers(RELEASE) == {"push": {"tags": ["v[0-9]+.[0-9]+.[0-9]+"]}}
    release = workflow(RELEASE)
    # Two pushes of one tag never run at once, and a release is never cut off half-way.
    assert release["concurrency"]["group"] == "release-${{ github.ref }}"
    assert release["concurrency"]["cancel-in-progress"] is False
    assert list(release["jobs"]) == ["check", "image", "publish"]
    assert release["jobs"]["image"]["needs"] == "check"
    assert release["jobs"]["publish"]["needs"] == "image"
    # Nothing is handed from one job to the next but what the registry holds.
    for name, job in release["jobs"].items():
        assert "outputs" not in job, name


def test_ci_cancels_an_older_run_of_the_same_ref() -> None:
    ci = workflow(CI)
    assert ci["concurrency"] == {"group": "ci-${{ github.ref }}", "cancel-in-progress": True}


def test_every_checkout_drops_its_credentials() -> None:
    for path in WORKFLOWS:
        checkouts = [
            step
            for _, step in every_step(path)
            if step.get("uses", "").startswith("actions/checkout@")
        ]
        assert checkouts, path.name
        for step in checkouts:
            assert step.get("with", {}).get("persist-credentials") is False, path.name


def test_every_job_has_a_timeout() -> None:
    for path in WORKFLOWS:
        for name, job in workflow(path)["jobs"].items():
            minutes = job.get("timeout-minutes")
            assert isinstance(minutes, int) and 0 < minutes <= 90, (path.name, name)


def test_ci_runs_the_browser_tests_with_the_stylesheet_built() -> None:
    job = workflow(CI)["jobs"]["browser"]
    # The suite takes about 11 minutes on a laptop.
    assert job["timeout-minutes"] >= 20
    runs = [step["run"] for step in job["steps"] if "run" in step]
    commands = [line.strip() for run in runs for line in run.splitlines() if line.strip()]

    def at(command: str) -> int:
        found = [index for index, line in enumerate(commands) if line.startswith(command)]
        assert found, command
        return found[0]

    order = [
        at("uv sync --frozen"),
        at("scripts/fetch_tailwind.sh"),
        at("bin/tailwindcss -i src/stocker/web/static/css/input.css"),
        at("uv run playwright install --with-deps chromium"),
        at("uv run pytest -m browser"),
    ]
    assert order == sorted(order)
    assert "-o src/stocker/web/static/css/app.css --minify" in " ".join(commands)


def test_every_job_that_runs_the_audit_s_tests_has_gitleaks_on_the_path_first() -> None:
    """Row 3 of the audit is never skipped: tests/test_audit.py fails without gitleaks."""
    hook = re.search(
        r"repo: https://github\.com/gitleaks/gitleaks\n\s+rev: v(\S+)",
        (ROOT / ".pre-commit-config.yaml").read_text(),
    )
    assert hook is not None
    found = []
    for path in WORKFLOWS:
        loaded = workflow(path)
        for name, job in loaded["jobs"].items():
            runs = [step.get("run", "") for step in job["steps"]]
            tests = [
                index
                for index, run in enumerate(runs)
                for line in run.splitlines()
                # The browser tests are those of tests/browser, and none runs the audit.
                if "pytest" in line.split() and "-m browser" not in line
            ]
            if not tests:
                continue
            found.append((path.name, name))
            # The version and its sha256 are written once for the job, the hook's version.
            env = {**loaded.get("env", {}), **job.get("env", {})}
            assert env["GITLEAKS_VERSION"] == hook[1], (path.name, name)
            assert re.fullmatch(r"[0-9a-f]{64}", env["GITLEAKS_SHA256"]), (path.name, name)
            installs = [index for index, run in enumerate(runs) if "gitleaks_" in run]
            assert len(installs) == 1, (path.name, name)
            # The path a step adds to is that of the steps after it.
            assert installs[0] < min(tests), (path.name, name)
            lines = [line.strip() for line in runs[installs[0]].splitlines()]

            def at(start: str, lines: list[str] = lines) -> int:
                (index,) = [index for index, line in enumerate(lines) if line.startswith(start)]
                return index

            order = [
                at("curl --fail "),
                at('echo "${GITLEAKS_SHA256}  $RUNNER_TEMP/$archive" | sha256sum --check --strict'),
                at('tar --extract --gzip --file "$RUNNER_TEMP/$archive" '),
                at('echo "$RUNNER_TEMP/bin" >> "$GITHUB_PATH"'),
            ]
            assert order == sorted(order), (path.name, name)
            assert "releases/download/v${GITLEAKS_VERSION}/$archive" in lines[at("curl") + 1]
            assert lines[at("tar ")].endswith(' --directory "$RUNNER_TEMP/bin" gitleaks')
    assert found == [("ci.yml", "checks"), ("release.yml", "check")]
    # No job runs a gitleaks that was not checked against the sha256: none names another.
    for path in WORKFLOWS:
        versions = set(re.findall(r"GITLEAKS_(?:VERSION|SHA256): (\S+)", path.read_text()))
        assert len(versions) == 2, path.name
        for name, step in every_step(path):
            for line in step.get("run", "").splitlines():
                if line.strip().startswith("gitleaks "):
                    job_runs = [s.get("run", "") for s in workflow(path)["jobs"][name]["steps"]]
                    assert any("sha256sum --check --strict" in run for run in job_runs), name


def test_the_browser_tests_in_ci_do_not_run_the_audit() -> None:
    """So the browser job needs no gitleaks: only tests/browser carries the marker."""
    job = workflow(CI)["jobs"]["browser"]
    tests = [
        line.strip()
        for step in job["steps"]
        for line in step.get("run", "").splitlines()
        if "pytest" in line.split()
    ]
    assert tests == ["uv run pytest -m browser"]
    marked = [
        path.relative_to(ROOT).as_posix()
        for path in sorted((ROOT / "tests").rglob("*.py"))
        if re.search(
            r"^pytestmark = .*\bbrowser\b|^@pytest\.mark\.browser\b", path.read_text(), re.M
        )
    ]
    assert marked, "no browser test was found"
    for name in marked:
        assert name.startswith("tests/browser/"), name
        text = (ROOT / name).read_text()
        assert "gitleaks" not in text and "audit.sh" not in text, name


def test_no_workflow_prints_what_a_failing_test_held() -> None:
    """A test's locals can hold the made-up secrets it signs in with."""
    for path in WORKFLOWS:
        for job, step in every_step(path):
            for line in step.get("run", "").splitlines():
                if "pytest" in line:
                    words = line.split()
                    assert "-l" not in words and "--showlocals" not in words, (path.name, job)


def test_every_translatable_string_is_extracted_with_its_note_for_translators() -> None:
    extracts = [
        line.strip()
        for path in WORKFLOWS
        for _, step in every_step(path)
        for line in step.get("run", "").splitlines()
        if "pybabel extract" in line
    ]
    assert len(extracts) == 2
    for line in extracts:
        assert '-c "Translators:"' in line, line


def test_ci_runs_the_docker_check_and_never_port_8080() -> None:
    job = workflow(CI)["jobs"]["image"]
    runs = "\n".join(step["run"] for step in job["steps"] if "run" in step)
    assert 'DOCKER_CHECK_ROWS="1 2 3 4 5 6 7 8 9" scripts/docker_check.sh stocker:ci 8765' in runs
    for path in WORKFLOWS:
        assert "8080" not in path.read_text(), path.name


# --- the licences, complete --------------------------------------------------------------

# The licence and notice files kept beside what they cover: covered by the entry they are in.
LICENCE_FILE = re.compile(r"(LICEN[CS]E|NOTICE|OFL)")


def test_every_file_stocker_serves_that_it_did_not_write_has_a_licence_entry() -> None:
    tracked = subprocess.run(
        ["git", "ls-files", "src/stocker/web/static/vendor", "src/stocker/web/static/fonts"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    bundled = [
        name
        for name in tracked
        if Path(name).name != "CHECKSUMS" and not LICENCE_FILE.search(Path(name).name)
    ]
    assert {"src/stocker/web/static/vendor/htmx.min.js"} <= set(bundled)
    patterns = [
        line.removeprefix("Files: ").split(" (", 1)[0]
        for entry in bundled_entries().values()
        for line in entry.splitlines()
        if line.startswith("Files: ")
    ]
    for name in bundled:
        assert any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns), name
    # And no entry names a file of this repository that is not there, but the stylesheet
    # the image builds. (The others name a file inside a wheel.)
    for pattern in patterns:
        if pattern.startswith("src/") and pattern != "src/stocker/web/static/css/app.css":
            assert any(fnmatch.fnmatchcase(name, pattern) for name in tracked), pattern


def test_the_design_s_list_of_licences_is_all_there() -> None:
    text = (ROOT / "THIRD_PARTY_LICENSES").read_text()
    licences = {
        name.lower(): licence.strip()
        for name, licence in re.findall(
            r"^Name: (.+)\nVersion: .+\nLicense: (.+)$", text, flags=re.MULTILINE
        )
    }
    expected = {
        "yfinance": "Apache-2.0",
        "exchange-calendars": "Apache-2.0",
        "apache echarts": "Apache-2.0",
        "apprise": "BSD-2-Clause",
        "fastapi": "MIT",
        "sqlalchemy": "MIT",
        "apscheduler": "MIT",
        "alpine.js": "MIT",
        "tailwind css": "MIT",
        "htmx": "0BSD",
        "ibm plex sans": "OFL-1.1",
        "ibm plex sans jp": "OFL-1.1",
    }
    for name, licence in expected.items():
        assert licences.get(name) == licence, name
    # Every bundled entry is in the image: the Dockerfile copies the file whole.
    assert re.search(r"^COPY .*THIRD_PARTY_LICENSES", (ROOT / "Dockerfile").read_text(), re.M)
    # No icon set is bundled, Lucide's included: the icons are drawn here. So no entry for one.
    tracked = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    assert "lucide" not in tracked.lower()
    for path in [*TEMPLATES.rglob("*.html"), *(ROOT / "src/stocker/web/static").rglob("*.js")]:
        assert "lucide" not in path.read_text(encoding="utf-8").lower(), path.name
    assert "lucide" not in text.lower()


def test_contributing_says_how_to_run_every_check_and_what_never_goes_in() -> None:
    contributing = (ROOT / "CONTRIBUTING.md").read_text()
    flat = " ".join(contributing.split())
    full_check = (
        "uv run pytest -q && uv run ruff check . && uv run ruff format --check . "
        "&& uv run mypy && uv run pybabel extract -F babel.cfg "
        '-c "Translators:" -o /tmp/stocker.pot src'
    )
    assert full_check in flat
    assert "uv run pytest -m browser" in flat
    assert "uv run pytest -m live" in flat and "opt-in" in flat
    for words in ("real provider data", "secret", "fake provider", "screenshot", "MIT"):
        assert words in flat, words
    assert "(CONTRIBUTING.md)" in (ROOT / "README.md").read_text()


def without_file_lines(text: str) -> str:
    """The text with its "Files:" lines left out and its whitespace made single spaces.

    A wheel names where it keeps a library it carries, which is not the same place on
    every platform (numpy.libs/ on Linux, numpy/.dylibs/ on macOS); the licence is.
    """
    kept = [line for line in text.splitlines() if not line.startswith("Files:")]
    return " ".join(" ".join(kept).split())


def test_every_licence_file_a_runtime_wheel_ships_is_in_the_list() -> None:
    # The wheels installed here are this machine's, not the image's Linux ones; each
    # ships the same licence files, which scripts/third_party_licenses.py copies in.
    from importlib.metadata import PackageNotFoundError, distribution

    listed = without_file_lines((ROOT / "THIRD_PARTY_LICENSES").read_text())
    checked = 0
    for name, version in locked_runtime_packages().items():
        try:
            installed = distribution(name)
        except PackageNotFoundError:
            continue
        if installed.version != version:
            continue
        for file in installed.files or []:
            if not file.parts[0].endswith(".dist-info") or file.parts[1:2] != ("licenses",):
                continue
            text = Path(str(installed.locate_file(file))).read_text(errors="replace")
            assert without_file_lines(text) in listed, f"{name}: {'/'.join(file.parts[2:])}"
            checked += 1
    # Most of what the image installs is installed here too, extra licence files included.
    assert checked > 60


# The libraries compiled into a runtime wheel that ships no licence text for them: the
# entry's name, its licence, the file of the wheel it is in, and words of its licence text.
COMPILED_IN = (
    (
        "curl-impersonate (inside the curl-cffi package)",
        "MIT",
        "curl_cffi/_wrapper.abi3.so",
        "Permission is hereby granted, free of charge",
    ),
    (
        "curl (inside the curl-cffi package)",
        "curl",
        "curl_cffi/_wrapper.abi3.so",
        "Copyright (c) 1996 - 2026, Daniel Stenberg",
    ),
    (
        "BoringSSL (inside the curl-cffi package)",
        "Apache-2.0",
        "curl_cffi/_wrapper.abi3.so",
        "END OF TERMS AND CONDITIONS",
    ),
    (
        "nghttp2 (inside the curl-cffi package)",
        "MIT",
        "curl_cffi/_wrapper.abi3.so",
        "nghttp2 contributors",
    ),
    (
        "ngtcp2 (inside the curl-cffi package)",
        "MIT",
        "curl_cffi/_wrapper.abi3.so",
        "ngtcp2 contributors",
    ),
    (
        "nghttp3 (inside the curl-cffi package)",
        "MIT",
        "curl_cffi/_wrapper.abi3.so",
        "nghttp3 contributors",
    ),
    (
        "brotli (inside the curl-cffi package)",
        "MIT",
        "curl_cffi/_wrapper.abi3.so",
        "Copyright (c) 2009, 2010, 2013-2016 by the Brotli Authors.",
    ),
    (
        "zstd (inside the curl-cffi package)",
        "BSD-3-Clause",
        "curl_cffi/_wrapper.abi3.so",
        "Copyright (c) Meta Platforms, Inc. and affiliates.",
    ),
    (
        "zlib (inside the curl-cffi package)",
        "Zlib",
        "curl_cffi/_wrapper.abi3.so",
        "Jean-loup Gailly and Mark Adler",
    ),
    (
        "c-ares (inside the curl-cffi package)",
        "MIT",
        "curl_cffi/_wrapper.abi3.so",
        "Daniel Stenberg with many contributors",
    ),
    (
        "libidn2 (inside the curl-cffi package)",
        "LGPL-3.0-or-later OR GPL-2.0-or-later",
        "curl_cffi/_wrapper.abi3.so",
        "GNU LESSER GENERAL PUBLIC LICENSE",
    ),
    (
        "libuv (inside the uvloop package)",
        "MIT",
        "uvloop/loop.cpython-312-*.so",
        "Copyright (c) 2015-present libuv project contributors.",
    ),
    ("libyaml (inside the pyyaml package)", "MIT", "yaml/_yaml.cpython-312-*.so", "Kirill Simonov"),
    (
        "libffi (inside the cffi package)",
        "MIT",
        "_cffi_backend.cpython-312-*.so",
        "Anthony Green, Red Hat, Inc and others.",
    ),
    (
        "OpenSSL (inside the cryptography package)",
        "Apache-2.0",
        "cryptography/hazmat/bindings/_rust.abi3.so",
        "END OF TERMS AND CONDITIONS",
    ),
    (
        "utf8_range (inside the protobuf package)",
        "MIT",
        "google/_upb/_message.abi3.so",
        "Permission is hereby granted, free of charge",
    ),
    (
        "zlib (inside the lxml package)",
        "Zlib",
        "lxml/etree.cpython-312-*.so",
        "Jean-loup Gailly and Mark Adler",
    ),
    (
        "libiconv (inside the lxml package)",
        "LGPL-2.1-or-later",
        "lxml/etree.cpython-312-*.so",
        "GNU LESSER GENERAL PUBLIC LICENSE\n                       Version 2.1, February 1999",
    ),
)


def test_every_library_compiled_into_a_runtime_wheel_has_its_licence_text() -> None:
    entries = bundled_entries()
    for name, licence, file, words in COMPILED_IN:
        assert name in entries, name
        entry = entries[name]
        assert f"License: {licence}\n" in entry, name
        assert f"Files: {file} (" in entry, name
        assert words in entry, name
        # The text itself, not only the address it can be read at.
        assert len(entry.splitlines()) > 20, name
    # libidn2 may be taken under either licence: both texts, and the Unicode data's.
    libidn2 = entries["libidn2 (inside the curl-cffi package)"]
    assert "GNU GENERAL PUBLIC LICENSE\n                       Version 2, June 1991" in libidn2
    assert "UNICODE LICENSE V3" in libidn2.upper() or "Unicode, Inc." in libidn2
    # libuv's parts that came from Joyent's repository.
    assert (
        "Copyright Joyent, Inc. and other Node contributors."
        in entries["libuv (inside the uvloop package)"]
    )


RUST_CRATES = ROOT / "scripts/licences/rust-crates"
RUST_FROM = f"{RULE}\nRust crates\n{RULE}\n"
RUST_STD = "Rust standard library"
APACHE_PRINTED_ONCE = 'is printed once above, under "Rust standard library"'
# The licence names a crate's licence line may be made of, joined by OR.
CRATE_LICENCES = {
    "MIT",
    "Apache-2.0",
    "0BSD",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "ISC",
    "Zlib",
    "Unlicense",
    "CC0-1.0",
    "Unicode-3.0",
    "GPL-2.0-only",
}
# The crates that, as published, put no copyright line above the MIT words in any
# file: their LICENSE-MIT starts at "Permission is hereby granted".
MIT_WITHOUT_A_COPYRIGHT_LINE = {
    "adler2",
    "itoa",
    "lexical-util",
    "once_cell",
    "serde",
    "serde_core",
    "serde_json",
    "zmij",
}
# The packages whose compiled file holds Rust code, and that file.
RUST_PACKAGES = {
    "cryptography": "cryptography/hazmat/bindings/_rust.abi3.so",
    "pydantic-core": "pydantic_core/_pydantic_core.cpython-312-*.so",
    "watchfiles": "watchfiles/_rust_notify.abi3.so",
}


def rust_part() -> str:
    """The part of THIRD_PARTY_LICENSES for the Rust code compiled into Python packages."""
    text = (ROOT / "THIRD_PARTY_LICENSES").read_text()
    assert text.count(RUST_FROM) == 1
    assert text.index(RUST_FROM) < text.index(HAND_WRITTEN_FROM)
    return text.split(RUST_FROM, 1)[1].split(HAND_WRITTEN_FROM, 1)[0]


def rust_entries() -> dict[str, str]:
    entries = re.split(r"^(?=Name: .+\nVersion: )", rust_part(), flags=re.MULTILINE)[1:]
    return {entry.splitlines()[0].removeprefix("Name: "): entry for entry in entries}


def rust_manifest() -> list[dict[str, Any]]:
    packages: list[dict[str, Any]] = tomllib.loads((RUST_CRATES / "crates.toml").read_text())[
        "package"
    ]
    return packages


def licence_blocks(entry: str) -> dict[str, str]:
    """The texts of an entry, each under the name of its file."""
    parts = re.split(r"^--- (.+) ---$", entry, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def rust_std_crates() -> dict[tuple[str, str], tuple[dict[str, str], list[str]]]:
    """Each crate the standard library is built from, and the compilers it is in."""
    found: dict[tuple[str, str], tuple[dict[str, str], list[str]]] = {}
    tables = tomllib.loads((RUST_CRATES / "crates.toml").read_text())["std"]
    for table in tables:
        for crate in table["crates"]:
            found.setdefault((crate["name"], crate["version"]), (crate, []))[1].append(
                table["rustc"]
            )
    return found


def rust_crates_listed() -> list[tuple[str, str, str, dict[str, str]]]:
    """(what it is inside, its folder of texts, its "Files:" line, the crate), each crate."""
    listed = [
        (
            f"the {package['name']} package",
            f"{package['name']}/{crate['name']}-{crate['version']}",
            f"Files: {package['file']} (in the {package['name']} {package['version']} wheel)",
            crate,
        )
        for package in rust_manifest()
        for crate in package["crates"]
    ]
    listed += [
        (
            "the Rust standard library",
            f"rust-std/{name}-{version}",
            f"Files: Rust standard library {', '.join(compilers)}",
            crate,
        )
        for (name, version), (crate, compilers) in rust_std_crates().items()
    ]
    return listed


def test_the_rust_crates_listed_are_those_of_the_locked_packages() -> None:
    locked = locked_runtime_packages()
    manifest = rust_manifest()
    assert {package["name"]: package["file"] for package in manifest} == RUST_PACKAGES
    for package in manifest:
        # A new version of the package has other crates in it: the list is made again.
        assert package["version"] == locked[package["name"]], package["name"]
        assert re.fullmatch(r"\d+\.\d+\.\d+", package["rustc"]), package["name"]
        assert len(package["crates"]) >= 10, package["name"]
    # The standard library's own crates, for each compiler a package was built with.
    std = tomllib.loads((RUST_CRATES / "crates.toml").read_text())["std"]
    assert sorted(table["rustc"] for table in std) == sorted(
        {package["rustc"] for package in manifest}
    )
    for table in std:
        names = {crate["name"] for crate in table["crates"]}
        assert {"hashbrown", "gimli", "addr2line", "object", "miniz_oxide"} <= names
        assert "rustc-demangle" in names and "libc" in names
    listed = rust_crates_listed()
    for _, folder, _, _ in listed:
        assert any(path.is_file() for path in (RUST_CRATES / folder).iterdir()), folder
    # And no folder of texts is kept for a crate the list does not name.
    kept = {f"{path.parent.name}/{path.name}" for path in RUST_CRATES.glob("*/*") if path.is_dir()}
    assert kept == {folder for _, folder, _, _ in listed}


def test_every_rust_crate_has_a_version_a_licence_and_its_licence_text() -> None:
    entries = rust_entries()
    listed = rust_crates_listed()
    for inside, _, files, crate in listed:
        name = f"{crate['name']} (Rust crate, inside {inside})"
        # One crate at two versions has two entries: find this version's.
        found = [
            entry
            for entry in re.split(r"^(?=Name: .+\nVersion: )", rust_part(), flags=re.MULTILINE)
            if entry.startswith(f"Name: {name}\nVersion: {crate['version']}\n")
        ]
        assert len(found) == 1, name
        entry = found[0]
        lines = entry.splitlines()
        assert re.fullmatch(r"\d+\.\d+\.\d+([-+][0-9A-Za-z.+-]+)?", crate["version"]), name
        assert lines[2] == f"License: {crate['license']}", name
        assert set(crate["license"].split(" OR ")) <= CRATE_LICENCES, name
        assert lines[3] == f"URL: https://crates.io/crates/{crate['name']}/{crate['version']}"
        assert lines[4] == files, name
        # A text of the crate's own, whole: not a name, an address or a pointer alone.
        blocks = licence_blocks(entry)
        own = [
            text
            for text in blocks.values()
            if APACHE_PRINTED_ONCE not in text and len(" ".join(text.split())) > 500
        ]
        assert own, name
        if "MIT" in crate["license"].split(" OR "):
            # The MIT notice, with the crate's own copyright line where it has one.
            notices = [
                text.split("Permission is hereby granted, free of charge")[0]
                for text in own
                if "Permission is hereby granted, free of charge" in text
            ]
            assert notices, name
            named = any(re.search(r"(?i)copyright", notice) for notice in notices)
            assert named == (crate["name"] not in MIT_WITHOUT_A_COPYRIGHT_LINE), name
        if "Apache-2.0" in crate["license"].split(" OR "):
            assert any(
                APACHE_PRINTED_ONCE in text
                or ("Apache License" in text and "END OF TERMS AND CONDITIONS" in text)
                for text in blocks.values()
            ), name
    # Every entry but the standard library's own is one of these.
    assert len(listed) == rust_part().count("\nName: ") - 1 >= 110
    assert len(entries) >= 100


def test_the_rust_standard_library_has_its_entry_and_the_apache_text_whole() -> None:
    entries = rust_entries()
    assert next(iter(entries)) == RUST_STD
    entry = entries[RUST_STD]
    assert "License: MIT OR Apache-2.0\n" in entry
    version = re.search(r"^Version: (.+)$", entry, flags=re.MULTILINE)
    assert version
    for package in rust_manifest():
        # The compiler each file was built with, as the file itself says.
        assert f"{package['rustc']} (in {package['name']} {package['version']})" in version[1]
        assert f"Files: {package['file']} (" in entry or package["file"] in entry
    blocks = licence_blocks(entry)
    assert "Copyright (c) The Rust Project Contributors" in blocks["LICENSE-MIT"]
    assert "Permission is hereby granted, free of charge" in blocks["LICENSE-MIT"]
    apache = blocks["LICENSE-APACHE"]
    assert "Apache License Version 2.0, January 2004" in " ".join(apache.split())
    assert "END OF TERMS AND CONDITIONS" in apache
    assert len(apache.splitlines()) > 170
    # The part of the library under other terms than those two files.
    builtins = blocks["LICENSE-compiler-builtins.txt"]
    assert "MIT AND Apache-2.0 WITH LLVM-exception" in " ".join(builtins.split())
    assert "LLVM Exceptions to the Apache 2.0 License" in builtins
    assert "The libm crate is available for use under the MIT license." in builtins
    # It says no more than is so: the library's own crates are listed after it.
    flat = " ".join(rust_part().split())
    assert "the crates it is itself built from" in flat


def test_the_licence_script_writes_the_rust_part_as_it_is_in_the_file() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "third_party_licenses", ROOT / "scripts/third_party_licenses.py"
    )
    assert spec and spec.loader
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    assert script.RUST_FROM == RUST_FROM
    versions = {package["name"]: package["version"] for package in rust_manifest()}
    assert script.rust_part(versions) == rust_part().strip("\n") + "\n"
    # A package at another version stops it: its crates are not these.
    with pytest.raises(SystemExit, match="pydantic-core"):
        script.rust_part(versions | {"pydantic-core": "0.0.1"})


def lgpl_section() -> str:
    text = (ROOT / "THIRD_PARTY_LICENSES").read_text()
    heading = f"{RULE}\nCorresponding source for LGPL components\n{RULE}\n"
    assert text.count(heading) == 1
    assert text.index(heading) > text.index(HAND_WRITTEN_FROM)
    return text.split(heading, 1)[1]


def test_the_lgpl_section_names_both_libraries_their_versions_and_their_source() -> None:
    section = lgpl_section()
    flat = " ".join(section.split())
    locked = locked_runtime_packages()
    entries = bundled_entries()
    for library, package, addresses in (
        (
            "libidn2",
            "curl-cffi",
            (
                "https://ftp.gnu.org/gnu/libidn/libidn2-2.3.7.tar.gz",
                "https://github.com/lexiforest/curl-impersonate/archive/refs/tags/v2.3.1.tar.gz",
            ),
        ),
        (
            "libiconv",
            "lxml",
            ("https://ftp.gnu.org/gnu/libiconv/libiconv-1.18.tar.gz",),
        ),
    ):
        # The version the library's own entry gives, and the locked version of the package.
        entry = entries[f"{library} (inside the {package} package)"]
        version = re.search(r"^Version: (.+)$", entry, flags=re.MULTILINE)
        assert version
        assert f"{library} {version[1]}" in flat, library
        assert f"{package} {locked[package]}" in flat, package
        for address in addresses:
            assert address in section, address
            assert version[1] in address or locked[package] in address or "v2.3.1" in address
        assert f"--no-binary {package}" in flat, package
    assert "libidn2 2.3.7" in flat and "libiconv 1.18" in flat
    assert "unmodified" in flat
    assert "FROM ghcr.io/greatdane/stocker" in section
    # The README sends a reader to it.
    readme = " ".join((ROOT / "README.md").read_text().split())
    assert "Corresponding source for LGPL components" in readme
    assert "libidn2" in readme and "libiconv" in readme


def lgpl_sources() -> dict[str, dict[str, str]]:
    """Each source archive a release attaches, by the name of what it is the source of."""
    listed = tomllib.loads((ROOT / "scripts/licences/lgpl-sources.toml").read_text())["source"]
    assert len({source["file"] for source in listed}) == len(listed) == 5
    return {source["name"]: source for source in listed}


def test_the_sources_a_release_attaches_are_those_of_the_locked_packages() -> None:
    sources = lgpl_sources()
    assert sorted(sources) == ["curl-cffi", "curl-impersonate", "libiconv", "libidn2", "lxml"]
    assert {name: source["library"] for name, source in sources.items()} == {
        "curl-cffi": "libidn2",
        "curl-impersonate": "libidn2",
        "libidn2": "libidn2",
        "libiconv": "libiconv",
        "lxml": "libiconv",
    }
    lock = {
        package["name"]: package
        for package in tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    }
    # The two packages: the source archive uv.lock names, by its address and its sha256.
    for name in ("curl-cffi", "lxml"):
        source, locked = sources[name], lock[name]
        assert source["version"] == locked["version"] == locked_runtime_packages()[name]
        assert source["url"] == locked["sdist"]["url"], name
        assert f"sha256:{source['sha256']}" == locked["sdist"]["hash"], name
        assert source["file"] == locked["sdist"]["url"].rsplit("/", 1)[1], name
    # The libraries, and the build between: the versions their entries give.
    entries = bundled_entries()
    for name, entry in (
        ("libidn2", "libidn2 (inside the curl-cffi package)"),
        ("libiconv", "libiconv (inside the lxml package)"),
        ("curl-impersonate", "curl-impersonate (inside the curl-cffi package)"),
    ):
        version = re.search(r"^Version: (.+)$", entries[entry], flags=re.MULTILINE)
        assert version and sources[name]["version"] == version[1], name
    for name, source in sources.items():
        assert source["version"] in source["url"], name
        assert source["file"].endswith(f"-{source['version']}.tar.gz"), name
        assert source["url"].startswith("https://"), name
        assert re.fullmatch(r"[0-9a-f]{64}", source["sha256"]), name


def test_the_lgpl_section_says_the_sources_are_attached_to_every_release() -> None:
    section = lgpl_section()
    flat = " ".join(section.split())
    assert "attached to every release" in flat
    assert "https://github.com/Greatdane/stocker/releases" in section
    assert "scripts/licences/lgpl-sources.toml" in flat
    for name, source in lgpl_sources().items():
        # Each archive by the name it is attached under, with its sha256 and where it is from.
        assert source["file"] in section, name
        assert source["sha256"] in section, name
        assert source["url"] in section, name
    # A rebuild with lxml's own libiconv names the version, or it would fetch the newest.
    assert f"LIBICONV_VERSION={lgpl_sources()['libiconv']['version']}" in section
    assert "STATIC_DEPS=true" in section
