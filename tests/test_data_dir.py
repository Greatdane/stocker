"""Who may read the data directory and the files Stocker creates in it."""

import errno
import logging
import os
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest

from stocker import data_dir as data_dir_module
from stocker.config import Settings
from stocker.data_dir import (
    DATABASE_FILES,
    SAID_FILE,
    check_writable,
    create_private_file,
    ensure_data_dir,
)
from stocker.db.session import DATABASE_FILE
from stocker.main import create_app


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture(autouse=True)
def lenient_umask() -> Iterator[None]:
    """The usual umask, which on its own would leave new files readable by everyone."""
    before = os.umask(0o022)
    yield
    os.umask(before)


@pytest.fixture
def enabled(settings: Settings) -> Settings:
    # The scheduler too, for its lock file. An hour between runs: none comes due in a test.
    return settings.model_copy(update={"scheduler_enabled": True, "alert_interval_seconds": 3600})


def loose_dir_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "stocker.data_dir"]


async def test_fresh_data_directory_and_everything_in_it_belong_to_the_owner_alone(
    enabled: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    data_dir = enabled.data_dir
    assert not data_dir.exists()
    app = create_app(enabled)
    async with app.router.lifespan_context(app):
        with app.state.session_factory() as session:
            session.connection().exec_driver_sql("SELECT 1")
        names = {path.name for path in data_dir.iterdir()}
        # The database, SQLite's write-ahead log and shared memory beside it, and the lock.
        assert names == {"stocker.db", "stocker.db-wal", "stocker.db-shm", "scheduler.lock"}
        assert mode(data_dir) == 0o700
        assert {path.name: oct(mode(path)) for path in data_dir.iterdir()} == dict.fromkeys(
            names, oct(0o600)
        )
    assert mode(data_dir / "stocker.db") == 0o600
    assert loose_dir_warnings(caplog) == []


def test_missing_parents_are_created_and_only_the_data_directory_is_closed(tmp_path: Path) -> None:
    data_dir = tmp_path / "some" / "where" / "data"
    ensure_data_dir(data_dir)
    assert mode(data_dir) == 0o700
    assert mode(data_dir.parent) == 0o755


async def test_existing_directory_open_to_others_is_left_alone_with_one_warning(
    enabled: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    data_dir = enabled.data_dir
    data_dir.mkdir(mode=0o755)
    for _ in range(2):
        app = create_app(enabled)
        async with app.router.lifespan_context(app):
            pass
    assert mode(data_dir) == 0o755  # the owner's choice stands
    (warning,) = loose_dir_warnings(caplog)
    assert str(data_dir) in warning and "chmod 700" in warning
    assert caplog.records[0].levelno == logging.WARNING
    # What Stocker creates inside is closed all the same.
    assert mode(data_dir / "stocker.db") == 0o600
    assert mode(data_dir / "scheduler.lock") == 0o600


@pytest.mark.parametrize("loose", [0o750, 0o705, 0o701, 0o770])
def test_any_access_for_group_or_others_is_warned_about(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, loose: int
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    data_dir.chmod(loose)
    ensure_data_dir(data_dir)
    assert len(loose_dir_warnings(caplog)) == 1
    assert mode(data_dir) == loose


def test_existing_private_directory_is_not_warned_about(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700)
    ensure_data_dir(data_dir)
    assert loose_dir_warnings(caplog) == []


def started_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """What one start remembers is gone, as it is when stocker is started again."""
    monkeypatch.setattr(data_dir_module, "_warned", set())


def test_a_directory_open_to_others_is_warned_about_at_one_start_and_not_at_the_next(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o755)
    ensure_data_dir(data_dir)
    (warning,) = loose_dir_warnings(caplog)
    assert "chmod 700" in warning and "not said again" in warning
    for _ in range(3):
        started_again(monkeypatch)
        ensure_data_dir(data_dir)
    assert loose_dir_warnings(caplog) == [warning]
    # What is remembered is kept in the folder, to its owner alone, and nothing else is changed.
    assert mode(data_dir) == 0o755
    assert {path.name: oct(mode(path)) for path in data_dir.iterdir()} == {SAID_FILE: oct(0o600)}


def test_a_directory_opened_another_way_is_warned_about_again(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o750)
    ensure_data_dir(data_dir)
    started_again(monkeypatch)
    data_dir.chmod(0o777)
    ensure_data_dir(data_dir)
    first, second = loose_dir_warnings(caplog)
    assert "mode 750" in first and "mode 777" in second
    started_again(monkeypatch)
    ensure_data_dir(data_dir)
    assert len(loose_dir_warnings(caplog)) == 2


def test_a_directory_closed_and_opened_again_is_warned_about_again(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o755)
    ensure_data_dir(data_dir)
    started_again(monkeypatch)
    data_dir.chmod(0o700)
    ensure_data_dir(data_dir)
    # Closed, it has nothing to remember.
    assert list(data_dir.iterdir()) == []
    started_again(monkeypatch)
    data_dir.chmod(0o755)
    ensure_data_dir(data_dir)
    assert len(loose_dir_warnings(caplog)) == 2


@pytest.mark.parametrize("kept", ["", "rubbish\n", "0755 and more\n"])
def test_what_is_remembered_and_cannot_be_read_is_not_believed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, kept: str
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o755)
    (data_dir / SAID_FILE).write_text(kept)
    ensure_data_dir(data_dir)
    assert len(loose_dir_warnings(caplog)) == 1
    assert (data_dir / SAID_FILE).read_text() == "755\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
def test_a_directory_that_cannot_be_written_in_is_still_warned_about(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    data_dir.chmod(0o555)
    try:
        ensure_data_dir(data_dir)
        started_again(monkeypatch)
        ensure_data_dir(data_dir)
        # Nothing could be remembered, so each start says it.
        assert len(loose_dir_warnings(caplog)) == 2
        assert list(data_dir.iterdir()) == []
    finally:
        data_dir.chmod(0o700)


def test_private_file_is_created_once_and_an_existing_one_is_left_as_it_is(tmp_path: Path) -> None:
    fresh = tmp_path / "fresh"
    create_private_file(fresh)
    assert mode(fresh) == 0o600 and fresh.read_bytes() == b""

    existing = tmp_path / "existing"
    existing.write_text("kept")
    existing.chmod(0o644)
    create_private_file(existing)
    assert existing.read_text() == "kept"
    assert mode(existing) == 0o644


def test_a_folder_that_can_be_written_in_is_said_to_be_so_and_keeps_nothing(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "data"
    assert check_writable(folder) is None
    assert mode(folder) == 0o700
    assert list(folder.iterdir()) == []
    (folder / "stocker.db").write_text("kept")
    assert check_writable(folder) is None
    assert [path.name for path in folder.iterdir()] == ["stocker.db"]


def test_a_folder_that_cannot_be_made_is_said_in_a_sentence(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root writes in any folder")
    parent = tmp_path / "closed"
    parent.mkdir()
    parent.chmod(0o500)
    try:
        said = check_writable(parent / "data")
    finally:
        parent.chmod(0o700)
    assert said is not None and str(parent / "data") in said
    assert f"user number {os.geteuid()}" in said and "\n" not in said


def test_a_path_that_is_a_file_is_said_in_a_sentence(tmp_path: Path) -> None:
    file = tmp_path / "data"
    file.write_text("")
    said = check_writable(file)
    assert said is not None and str(file) in said
    assert "is a file" in said and "\n" not in said
    # Not a matter of who owns it, so no user is told to take it.
    assert "user number" not in said


def test_a_path_below_a_file_is_said_to_be_below_a_file(tmp_path: Path) -> None:
    file = tmp_path / "data"
    file.write_text("")
    said = check_writable(file / "inner")
    assert said is not None and str(file / "inner") in said
    assert "is a file" in said and "user number" not in said


def refusing(monkeypatch: pytest.MonkeyPatch, number: int) -> None:
    """Make creating the check's file fail as the operating system does with ``number``."""

    def refuse(*args: object, **kwargs: object) -> int:
        raise OSError(number, os.strerror(number))

    monkeypatch.setattr(os, "open", refuse)


@pytest.mark.parametrize("number", [errno.EACCES, errno.EPERM])
def test_a_folder_refused_to_this_user_says_whose_it_must_be(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, number: int
) -> None:
    refusing(monkeypatch, number)
    said = check_writable(tmp_path / "data")
    assert said is not None and str(tmp_path / "data") in said
    assert f"user number {os.geteuid()}" in said and "give that user the folder" in said


def test_a_read_only_mount_is_said_to_be_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refusing(monkeypatch, errno.EROFS)
    said = check_writable(tmp_path / "data")
    assert said is not None and str(tmp_path / "data") in said
    assert "read-only" in said and "\n" not in said
    assert "user number" not in said and "give that user" not in said


def test_a_full_disk_is_said_to_be_full(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    refusing(monkeypatch, errno.ENOSPC)
    said = check_writable(tmp_path / "data")
    assert said is not None and str(tmp_path / "data") in said
    assert "no room" in said and "\n" not in said
    assert "quota" not in said
    assert "user number" not in said and "give that user" not in said


def test_a_quota_used_up_is_said_to_be_a_quota_and_not_a_full_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refusing(monkeypatch, errno.EDQUOT)
    said = check_writable(tmp_path / "data")
    assert said is not None and str(tmp_path / "data") in said
    assert "quota" in said and "\n" not in said
    # The disk may have room: it is the share of it stocker may use that is gone.
    assert "no room" not in said
    assert "give that user" not in said


def test_any_other_failure_names_the_folder_and_the_systems_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refusing(monkeypatch, errno.EIO)
    said = check_writable(tmp_path / "data")
    assert said is not None and str(tmp_path / "data") in said
    assert os.strerror(errno.EIO) in said and "\n" not in said
    assert "user number" not in said and "give that user" not in said


# --- the database's own files ------------------------------------------------------


def test_the_database_files_checked_are_the_ones_stocker_opens() -> None:
    assert DATABASE_FILES[0] == DATABASE_FILE
    assert DATABASE_FILES[1:] == (f"{DATABASE_FILE}-wal", f"{DATABASE_FILE}-shm")


@pytest.mark.parametrize("name", ["stocker.db", "stocker.db-wal", "stocker.db-shm"])
def test_a_database_file_this_user_cannot_write_is_said_in_a_sentence(
    tmp_path: Path, name: str
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root writes in any file")
    folder = tmp_path / "data"
    folder.mkdir(mode=0o700)
    for each in DATABASE_FILES:
        (folder / each).write_text("")
    (folder / name).chmod(0o400)
    try:
        said = check_writable(folder)
    finally:
        (folder / name).chmod(0o600)
    assert said is not None and str(folder / name) in said
    assert f"user number {os.geteuid()}" in said and "\n" not in said
    assert sorted(path.name for path in folder.iterdir()) == sorted(DATABASE_FILES)


def test_database_files_this_user_can_write_pass(tmp_path: Path) -> None:
    folder = tmp_path / "data"
    folder.mkdir(mode=0o700)
    (folder / DATABASE_FILE).write_text("")
    assert check_writable(folder) is None
