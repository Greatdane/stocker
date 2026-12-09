import argparse
import os
import stat
from collections.abc import Iterator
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


@pytest.fixture(autouse=True)
def no_address_in_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STOCKER_HOST", raising=False)
    monkeypatch.delenv("STOCKER_PORT", raising=False)


def test_serve_runs_one_worker_on_this_machine_only(
    uvicorn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]],
) -> None:
    cli.main(["serve"])
    assert uvicorn_calls == [
        (
            ("stocker.main:create_app",),
            {"factory": True, "host": "127.0.0.1", "port": 8080, "workers": 1, "reload": False},
        )
    ]


@pytest.mark.parametrize("command", ["serve", "dev"])
def test_host_and_port_come_from_the_settings(
    uvicorn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    monkeypatch.setenv("STOCKER_HOST", "0.0.0.0")
    monkeypatch.setenv("STOCKER_PORT", "9000")
    cli.main([command])
    ((_, kwargs),) = uvicorn_calls
    assert (kwargs["host"], kwargs["port"]) == ("0.0.0.0", 9000)


def test_dev_listens_on_this_machine_only_by_default(
    uvicorn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]],
) -> None:
    cli.main(["dev"])
    ((_, kwargs),) = uvicorn_calls
    assert (kwargs["host"], kwargs["port"]) == ("127.0.0.1", 8080)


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


def test_an_argument_no_command_takes_is_a_usage_error(
    uvicorn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_:
        cli.main(["serve", "--loudly"])
    assert exit_.value.code == 2
    assert "--loudly" in capsys.readouterr().err
    assert uvicorn_calls == []


# What the environment gives as the password. None is one anybody uses.
SHORT = "seven77"
LONG_ENOUGH = "correct horse"


@pytest.fixture
def no_password_in_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STOCKER_PASSWORD", raising=False)
    monkeypatch.delenv("STOCKER_PASSWORD_HASH", raising=False)


@pytest.mark.usefixtures("no_password_in_the_environment")
@pytest.mark.parametrize("command", ["serve", "dev"])
@pytest.mark.parametrize(
    ("variables", "said"),
    [
        ({"STOCKER_PASSWORD": SHORT}, "too short"),
        ({"STOCKER_PASSWORD_HASH": "scrypt:1:2:3"}, "not a hash stocker can read"),
        (
            {"STOCKER_PASSWORD": LONG_ENOUGH, "STOCKER_PASSWORD_HASH": "scrypt:1:2:3"},
            "Both STOCKER_PASSWORD and STOCKER_PASSWORD_HASH are set",
        ),
    ],
)
def test_a_password_that_is_refused_is_said_in_a_sentence_and_nothing_starts(
    uvicorn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]],
    tailwind_calls: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    empty_checkout: Path,
    command: str,
    variables: dict[str, str],
    said: str,
) -> None:
    (empty_checkout / "bin").mkdir()
    (empty_checkout / "bin" / "tailwindcss").touch()
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit) as exit_:
        cli.main([command])
    assert exit_.value.code == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert said in err and len(err.splitlines()) == 1
    assert "Traceback" not in err
    for value in variables.values():
        assert value not in err
    assert uvicorn_calls == [] and tailwind_calls == []


@pytest.mark.usefixtures("no_password_in_the_environment")
@pytest.mark.parametrize("command", ["serve", "dev"])
@pytest.mark.parametrize("password", [LONG_ENOUGH, "", "   "])
def test_a_password_that_is_taken_or_blank_starts_stocker(
    uvicorn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    password: str,
) -> None:
    monkeypatch.setenv("STOCKER_PASSWORD", password)
    cli.main([command])
    assert len(uvicorn_calls) == 1
    assert capsys.readouterr().err == ""


@pytest.fixture
def closed_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A data folder that is there and that stocker may read but not write in."""
    if os.geteuid() == 0:
        pytest.skip("root writes in any folder")
    folder = tmp_path / "closed"
    folder.mkdir()
    folder.chmod(0o500)
    monkeypatch.setenv("STOCKER_DATA_DIR", str(folder))
    yield folder
    folder.chmod(0o700)


@pytest.mark.usefixtures("no_password_in_the_environment")
@pytest.mark.parametrize("command", ["serve", "dev"])
def test_serve_refuses_a_data_folder_it_cannot_write_in_one_sentence(
    uvicorn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]],
    capsys: pytest.CaptureFixture[str],
    closed_folder: Path,
    command: str,
) -> None:
    with pytest.raises(SystemExit) as exit_:
        cli.main([command])
    assert exit_.value.code == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert len(err.splitlines()) == 1 and "Traceback" not in err
    assert str(closed_folder) in err
    assert f"user number {os.geteuid()}" in err
    assert list(closed_folder.iterdir()) == []


@pytest.mark.usefixtures("no_password_in_the_environment")
@pytest.mark.parametrize("command", ["serve", "dev"])
def test_serve_starts_nothing_when_the_folder_is_refused(
    uvicorn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]],
    tailwind_calls: list[list[str]],
    empty_checkout: Path,
    closed_folder: Path,
    command: str,
) -> None:
    (empty_checkout / "bin").mkdir()
    (empty_checkout / "bin" / "tailwindcss").touch()
    with pytest.raises(SystemExit):
        cli.main([command])
    assert uvicorn_calls == [] and tailwind_calls == []


@pytest.mark.usefixtures("no_password_in_the_environment")
def test_serve_makes_a_missing_data_folder_and_leaves_no_probe_in_it(
    uvicorn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "not" / "there"
    monkeypatch.setenv("STOCKER_DATA_DIR", str(folder))
    cli.main(["serve"])
    assert len(uvicorn_calls) == 1
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert list(folder.iterdir()) == []


@pytest.mark.usefixtures("no_password_in_the_environment")
def test_serve_refuses_a_database_file_it_cannot_write_in_one_sentence(
    uvicorn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]],
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A folder handed to this user without the database in it: the migration would fail
    # inside the application, with a traceback, and a container would restart for ever.
    if os.geteuid() == 0:
        pytest.skip("root writes in any file")
    folder = tmp_path / "data"
    folder.mkdir(mode=0o700)
    database = folder / "stocker.db"
    database.write_text("")
    database.chmod(0o400)
    monkeypatch.setenv("STOCKER_DATA_DIR", str(folder))
    try:
        with pytest.raises(SystemExit) as exit_:
            cli.main(["serve"])
    finally:
        database.chmod(0o600)
    assert exit_.value.code == 1 and uvicorn_calls == []
    out, err = capsys.readouterr()
    assert out == ""
    assert len(err.splitlines()) == 1 and "Traceback" not in err
    assert str(database) in err and f"user number {os.geteuid()}" in err


@pytest.mark.parametrize(
    "written", ["\uff11\uff12", "1_0", "+3", " 3", "3 ", "-1", "0", "00", "1.0", "", "x", "٣", "²"]
)
def test_a_count_or_a_number_of_a_row_is_written_in_plain_digits(written: str) -> None:
    # T4-M1: what `int()` reads besides (other scripts' digits, an underline, a sign,
    # a space) is no number here.
    with pytest.raises(argparse.ArgumentTypeError) as error:
        cli._at_least_one(written)
    assert str(error.value) == f"{written} is not a whole number of at least 1."


def test_a_count_in_plain_digits_is_read() -> None:
    assert cli._at_least_one("1") == 1
    assert cli._at_least_one("012") == 12
    assert cli._at_least_one("9" * 30) == int("9" * 30)


def test_a_command_refuses_a_number_not_in_plain_digits(capsys: pytest.CaptureFixture[str]) -> None:
    for argv in (["trade", "delete", "1_0"], ["search", "made", "--limit", "\uff11\uff12"]):
        with pytest.raises(SystemExit) as stopped:
            cli.main(argv)
        assert stopped.value.code == 2
        assert f"{argv[-1]} is not a whole number of at least 1." in capsys.readouterr().err
