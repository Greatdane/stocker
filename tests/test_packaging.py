"""The files that ship beside the code: the licence list and the README."""

import re
import shutil
import subprocess
import tomllib
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).parent.parent
PROJECT = "stocker"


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
