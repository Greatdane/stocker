from pathlib import Path
from typing import Any

import pytest

from stocker import cli


@pytest.fixture(autouse=True)
def empty_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run from an empty directory, so no test finds (and runs) a real Tailwind CLI."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def tailwind_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(command: list[str], *, check: bool) -> None:
        assert check
        calls.append(command)

    monkeypatch.setattr(cli.subprocess, "run", run)
    return calls


@pytest.fixture
def uvicorn_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(cli.uvicorn, "run", lambda *args, **kwargs: calls.append((args, kwargs)))
    return calls


def test_serve_runs_one_worker_on_all_interfaces(
    uvicorn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]],
) -> None:
    cli.main(["serve"])
    assert uvicorn_calls == [
        (
            ("stocker.main:create_app",),
            {"factory": True, "host": "0.0.0.0", "port": 8080, "workers": 1, "reload": False},
        )
    ]


def test_dev_adds_reload(uvicorn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]]) -> None:
    cli.main(["dev"])
    ((_, kwargs),) = uvicorn_calls
    assert kwargs["reload"] is True
    assert kwargs["workers"] == 1


def test_a_command_is_required(uvicorn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]]) -> None:
    with pytest.raises(SystemExit):
        cli.main([])
    assert uvicorn_calls == []


def test_dev_builds_the_stylesheet_first(
    uvicorn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]],
    tailwind_calls: list[list[str]],
    empty_checkout: Path,
) -> None:
    (empty_checkout / "bin").mkdir()
    (empty_checkout / "bin" / "tailwindcss").touch()
    cli.main(["dev"])
    ((binary, *arguments),) = tailwind_calls
    assert binary == str(Path("bin") / "tailwindcss")
    assert arguments[0] == "-i" and arguments[1].endswith("static/css/input.css")
    assert arguments[2] == "-o" and arguments[3].endswith("static/css/app.css")
    assert Path(arguments[1]).is_file()
    assert len(uvicorn_calls) == 1


def test_dev_without_tailwind_says_how_to_get_it_and_still_starts(
    uvicorn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]],
    tailwind_calls: list[list[str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli.main(["dev"])
    assert tailwind_calls == []
    output = capsys.readouterr().out
    assert "scripts/fetch_tailwind.sh" in output
    assert len(output.splitlines()) == 1
    assert len(uvicorn_calls) == 1


def test_serve_does_not_build_the_stylesheet(
    uvicorn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]],
    tailwind_calls: list[list[str]],
    empty_checkout: Path,
) -> None:
    (empty_checkout / "bin").mkdir()
    (empty_checkout / "bin" / "tailwindcss").touch()
    cli.main(["serve"])
    assert tailwind_calls == []
