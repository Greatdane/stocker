"""Who may read the data directory and the files Stocker creates in it."""

import logging
import os
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest

from stocker.config import Settings
from stocker.data_dir import check_writable, create_private_file, ensure_data_dir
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
