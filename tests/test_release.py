"""The release's scripts, each run in a git repository the test makes: no Docker, no network."""

import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
SCRIPTS = ROOT / "scripts"
RELEASE_CHECK = "scripts/release_check.sh"
RELEASE_IMAGE = SCRIPTS / "release_image.sh"
RELEASE_NOTES = SCRIPTS / "release_notes.py"
WORKFLOW = ROOT / ".github/workflows/release.yml"

# CI has no git identity, and a signing setting of this machine must not reach the test.
GIT = [
    "git",
    "-c",
    "user.name=Test",
    "-c",
    "user.email=test@example.org",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "tag.gpgsign=false",
]

CHANGELOG = """\
# Changelog

## 0.2.0 — 2027-03-01

### Added

- Something of the second release.

## 0.1.0 — 2026-12-01

The first release.

### Added

- Something of the first release.

### Known limits

- Something it does not do yet.
"""

README = """\
# stocker

```bash
docker run -d --name stocker --restart unless-stopped \\
  -p 7865:7865 -v "$PWD/data":/data ghcr.io/greatdane/stocker:{tag}
```

On one machine:

```bash
docker run -d --name stocker --restart unless-stopped \\
  -p 127.0.0.1:7865:7865 -v "$PWD/data":/data ghcr.io/greatdane/stocker:{tag}
```
"""

COMPOSE = """\
services:
  stocker:
    image: ${{STOCKER_IMAGE:-ghcr.io/greatdane/stocker:{tag}}}
"""

TEMPLATE = """\
<?xml version="1.0"?>
<Container version="2">
  <Name>stocker</Name>
  <Repository>ghcr.io/greatdane/stocker:{tag}</Repository>
</Container>
"""


def git(repository: Path, *arguments: str) -> str:
    done = subprocess.run(
        [*GIT, *arguments], cwd=repository, capture_output=True, text=True, check=True
    )
    return done.stdout


def commit_all(repository: Path, message: str) -> None:
    git(repository, "add", "--all")
    git(repository, "commit", "--quiet", "-m", message)


def make_repository(
    tmp_path: Path,
    *,
    version: str = "0.1.0",
    changelog: str = CHANGELOG,
    readme_tag: str = "0.1.0",
    compose_tag: str = "0.1.0",
    template_tag: str | None = "0.1",
) -> Path:
    """A repository shaped like stocker's, as far as the release check reads it, on `main`."""
    repository = tmp_path / "repository"
    (repository / "scripts").mkdir(parents=True)
    shutil.copy2(ROOT / RELEASE_CHECK, repository / RELEASE_CHECK)
    shutil.copy2(RELEASE_NOTES, repository / "scripts/release_notes.py")
    (repository / "pyproject.toml").write_text(
        f'[project]\nname = "stocker"\nversion = "{version}"\n'
    )
    (repository / "CHANGELOG.md").write_text(changelog)
    (repository / "README.md").write_text(README.format(tag=readme_tag))
    (repository / "docker-compose.yml").write_text(COMPOSE.format(tag=compose_tag))
    if template_tag is not None:
        (repository / "unraid").mkdir()
        (repository / "unraid/stocker.xml").write_text(TEMPLATE.format(tag=template_tag))
    git(repository, "init", "--quiet", "--initial-branch=main")
    commit_all(repository, "the first commit")
    return repository


def release_check(repository: Path, tag: str) -> subprocess.CompletedProcess[str]:
    environment = {
        "PATH": os.environ["PATH"],
        "HOME": str(repository.parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        "RELEASE_BRANCH": "main",
        "PYTHON": sys.executable,
    }
    return subprocess.run(
        ["/bin/bash", RELEASE_CHECK, tag],
        cwd=repository,
        capture_output=True,
        text=True,
        env=environment,
        timeout=60,
        check=False,
    )


def test_the_tag_of_the_version_on_main_with_a_changelog_section_passes(tmp_path: Path) -> None:
    repository = make_repository(tmp_path)
    done = release_check(repository, "v0.1.0")
    assert done.returncode == 0, done.stderr
    assert done.stderr == ""


def test_the_check_reads_the_repository_it_is_in_wherever_it_is_run_from(tmp_path: Path) -> None:
    repository = make_repository(tmp_path)
    done = subprocess.run(
        ["/bin/bash", str(repository / RELEASE_CHECK), "v0.1.0"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={**os.environ, "RELEASE_BRANCH": "main", "PYTHON": sys.executable},
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr


def test_a_tag_that_is_not_the_version_is_refused(tmp_path: Path) -> None:
    repository = make_repository(tmp_path)
    done = release_check(repository, "v0.1.1")
    assert done.returncode == 1
    assert "v0.1.1" in done.stderr and "0.1.0" in done.stderr


@pytest.mark.parametrize("tag", ["0.1.0", "v0.1", "v0.1.0-rc1", "release", "v0.1.0\nv0.1.0"])
def test_a_tag_that_is_not_a_version_tag_is_refused(tmp_path: Path, tag: str) -> None:
    repository = make_repository(tmp_path)
    done = release_check(repository, tag)
    assert done.returncode == 1
    assert done.stderr.strip()


def test_a_tag_on_a_commit_that_is_not_on_main_is_refused(tmp_path: Path) -> None:
    repository = make_repository(tmp_path)
    git(repository, "switch", "--quiet", "--create", "elsewhere")
    (repository / "another.txt").write_text("a change main does not have\n")
    commit_all(repository, "a commit off main")
    done = release_check(repository, "v0.1.0")
    assert done.returncode == 1
    assert "main" in done.stderr


def test_a_branch_to_release_from_that_is_not_there_is_refused(tmp_path: Path) -> None:
    repository = make_repository(tmp_path)
    done = subprocess.run(
        ["/bin/bash", RELEASE_CHECK, "v0.1.0"],
        cwd=repository,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHON": sys.executable},  # origin/main, which is not there
        timeout=60,
        check=False,
    )
    assert done.returncode == 1
    assert "origin/main" in done.stderr


def test_a_tag_that_names_another_commit_is_refused(tmp_path: Path) -> None:
    repository = make_repository(tmp_path)
    git(repository, "tag", "--annotate", "--message", "stocker 0.1.0", "v0.1.0")
    (repository / "another.txt").write_text("a later commit\n")
    commit_all(repository, "a later commit")
    done = release_check(repository, "v0.1.0")
    assert done.returncode == 1
    assert "v0.1.0" in done.stderr


def test_a_version_with_no_changelog_section_is_refused(tmp_path: Path) -> None:
    repository = make_repository(tmp_path, version="0.3.0", readme_tag="0.3.0", compose_tag="0.3.0")
    done = release_check(repository, "v0.3.0")
    assert done.returncode == 1
    assert "CHANGELOG.md" in done.stderr and "0.3.0" in done.stderr


def test_a_changelog_section_with_no_date_is_refused(tmp_path: Path) -> None:
    changelog = CHANGELOG.replace("## 0.1.0 — 2026-12-01", "## 0.1.0 — unreleased")
    repository = make_repository(tmp_path, changelog=changelog)
    done = release_check(repository, "v0.1.0")
    assert done.returncode == 1
    assert "CHANGELOG.md" in done.stderr and "date" in done.stderr


def test_a_tree_with_uncommitted_changes_is_refused(tmp_path: Path) -> None:
    repository = make_repository(tmp_path)
    with (repository / "README.md").open("a") as readme:
        readme.write("A line not committed.\n")
    done = release_check(repository, "v0.1.0")
    assert done.returncode == 1
    assert "commit" in done.stderr


def test_a_file_not_committed_is_refused(tmp_path: Path) -> None:
    repository = make_repository(tmp_path)
    (repository / "stray.txt").write_text("never added\n")
    done = release_check(repository, "v0.1.0")
    assert done.returncode == 1


@pytest.mark.parametrize(
    ("readme_tag", "compose_tag"), [("0.0.9", "0.1.0"), ("0.1.0", "0.0.9"), ("0.1", "0.1.0")]
)
def test_the_readme_and_the_compose_file_must_name_the_version(
    tmp_path: Path, readme_tag: str, compose_tag: str
) -> None:
    repository = make_repository(tmp_path, readme_tag=readme_tag, compose_tag=compose_tag)
    done = release_check(repository, "v0.1.0")
    assert done.returncode == 1
    named = "README.md" if readme_tag != "0.1.0" else "docker-compose.yml"
    assert named in done.stderr


def test_every_failure_is_said_once_in_one_sentence(tmp_path: Path) -> None:
    repository = make_repository(tmp_path, readme_tag="0.0.9", compose_tag="0.0.9")
    (repository / "stray.txt").write_text("never added\n")
    done = release_check(repository, "v0.1.1")
    assert done.returncode == 1
    lines = done.stderr.strip().splitlines()
    assert len(lines) == 4, lines
    for line in lines:
        assert line.startswith("release_check: ") and line.endswith("."), line


@pytest.mark.parametrize(
    ("template_tag", "passes"), [("0.1", True), ("0.1.0", False), ("0.2", False)]
)
def test_the_template_is_checked_for_its_minor_tag(
    tmp_path: Path, template_tag: str, passes: bool
) -> None:
    repository = make_repository(tmp_path, template_tag=template_tag)
    done = release_check(repository, "v0.1.0")
    if passes:
        assert done.returncode == 0, done.stderr
    else:
        assert done.returncode == 1
        assert "unraid/stocker.xml" in done.stderr and "0.1" in done.stderr


def test_a_release_without_the_template_is_refused(tmp_path: Path) -> None:
    repository = make_repository(tmp_path, template_tag=None)
    done = release_check(repository, "v0.1.0")
    assert done.returncode == 1
    assert "unraid/stocker.xml" in done.stderr and "0.1" in done.stderr


# --- a patch release leaves the database alone -------------------------------------

MIGRATIONS = "src/stocker/db/migrations/versions"
FIRST_MIGRATION = f"{MIGRATIONS}/0001_first_tables.py"
# What runs the migrations: beside the folder, and as much a part of what they do.
MIGRATIONS_ENV = "src/stocker/db/migrations/env.py"
PATCH_CHANGELOG = CHANGELOG.replace(
    "## 0.1.0 — 2026-12-01", "## 0.1.1 — 2026-12-20\n\nA fix.\n\n## 0.1.0 — 2026-12-01"
)


def set_version(repository: Path, version: str) -> None:
    """Write the version wherever the release check reads it, and commit that."""
    (repository / "pyproject.toml").write_text(
        f'[project]\nname = "stocker"\nversion = "{version}"\n'
    )
    (repository / "CHANGELOG.md").write_text(
        PATCH_CHANGELOG.replace("## 0.1.1 — ", f"## {version} — ")
    )
    (repository / "README.md").write_text(README.format(tag=version))
    (repository / "docker-compose.yml").write_text(COMPOSE.format(tag=version))
    minor = version.rpartition(".")[0]
    (repository / "unraid/stocker.xml").write_text(TEMPLATE.format(tag=minor))
    commit_all(repository, f"version {version}")


def make_patch_repository(
    tmp_path: Path, *, tagged: bool = True, first: str = "0.1.0", patch: str = "0.1.1"
) -> Path:
    """A repository with one migration and how migrations are run, released as ``first``
    (0.1.0) and now at ``patch`` (0.1.1)."""
    repository = make_repository(tmp_path)
    (repository / MIGRATIONS).mkdir(parents=True)
    (repository / FIRST_MIGRATION).write_text('revision = "0001"\n')
    (repository / MIGRATIONS_ENV).write_text("# how the migrations are run\n")
    commit_all(repository, "the first migration")
    if tagged:
        git(repository, "tag", "--annotate", "--message", f"stocker {first}", f"v{first}")
    (repository / "fix.txt").write_text("a fix that leaves the database alone\n")
    set_version(repository, patch)
    return repository


def test_the_check_names_the_folder_the_migrations_are_in() -> None:
    assert list((ROOT / MIGRATIONS).glob("0*.py"))
    assert f'MIGRATIONS="{MIGRATIONS}"' in (ROOT / RELEASE_CHECK).read_text()


def test_the_check_names_the_file_that_runs_the_migrations() -> None:
    assert (ROOT / MIGRATIONS_ENV).is_file()
    assert f'MIGRATIONS_ENV="{MIGRATIONS_ENV}"' in (ROOT / RELEASE_CHECK).read_text()


def test_a_patch_release_that_changes_how_migrations_are_run_is_refused(tmp_path: Path) -> None:
    repository = make_patch_repository(tmp_path)
    (repository / MIGRATIONS_ENV).write_text("# run another way\n")
    commit_all(repository, "env.py changed in a patch")
    done = release_check(repository, "v0.1.1")
    assert done.returncode == 1
    lines = done.stderr.strip().splitlines()
    assert len(lines) == 1, lines
    assert MIGRATIONS_ENV in lines[0] and FIRST_MIGRATION not in lines[0]
    assert "v0.1.0" in lines[0] and "0.2.0" in lines[0] and "minor release" in lines[0]


def test_a_patch_release_that_changes_other_code_beside_the_migrations_passes(
    tmp_path: Path,
) -> None:
    """Only the migrations and what runs them are compared: CONTRIBUTING.md says so."""
    repository = make_patch_repository(tmp_path)
    (repository / "src/stocker/db/models.py").write_text("# the tables, as code\n")
    (repository / "src/stocker/db/migrations/script.py.mako").write_text("# a template\n")
    commit_all(repository, "code beside the migrations")
    done = release_check(repository, "v0.1.1")
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize(
    ("first", "patch", "minor_after"),
    [
        ("0.1.0", "0.1.10", "0.2.0"),
        ("0.1.0", "0.1.08", "0.2.0"),
        ("1.0.0", "1.0.1", "1.1.0"),
        ("1.9.0", "1.9.3", "1.10.0"),
        ("12.34.0", "12.34.56", "12.35.0"),
    ],
)
def test_a_patch_release_of_any_number_is_held_to_its_own_minor_release(
    tmp_path: Path, first: str, patch: str, minor_after: str
) -> None:
    repository = make_patch_repository(tmp_path, first=first, patch=patch)
    # Another minor release's tag, at a commit whose migrations differ: never the one read.
    git(repository, "tag", "v0.0.0" if first != "0.0.0" else "v9.9.0", "HEAD~2")
    done = release_check(repository, f"v{patch}")
    assert done.returncode == 0, done.stderr
    assert done.stderr == ""

    (repository / MIGRATIONS / "0002_more.py").write_text("revision = 1\n")
    commit_all(repository, "a migration in a patch")
    done = release_check(repository, f"v{patch}")
    assert done.returncode == 1
    lines = done.stderr.strip().splitlines()
    assert len(lines) == 1, lines
    assert f"v{patch} is a patch release" in lines[0]
    assert f"those of v{first} (" in lines[0]
    assert lines[0].endswith(f"needs a minor release, {minor_after}.")


@pytest.mark.parametrize(
    "tag", ["v0.1.1-rc1", "v0.1.1rc1", "v0.1.1.dev0", "v0.1.1+build", "v0.1.1-0", "v0.1.1 "]
)
def test_a_tag_that_seems_a_pre_release_is_refused_for_its_form_alone(
    tmp_path: Path, tag: str
) -> None:
    """With a migration added too: the one thing said is that the tag is no version tag."""
    repository = make_patch_repository(tmp_path)
    (repository / MIGRATIONS / "0002_more.py").write_text("revision = 1\n")
    commit_all(repository, "a migration in a patch")
    done = release_check(repository, tag)
    assert done.returncode == 1
    lines = done.stderr.strip().splitlines()
    assert lines == [
        "release_check: the tag is not of the form v1.2.3, so it is not v0.1.1, the version "
        "in pyproject.toml."
    ]


def test_contributing_says_what_of_the_database_a_patch_release_is_checked_for() -> None:
    said = " ".join((ROOT / "CONTRIBUTING.md").read_text().split())
    assert f"`{MIGRATIONS}`" in said and f"`{MIGRATIONS_ENV}`" in said
    assert "`src/stocker/db/models.py`" in said and "`src/stocker/db/session.py`" in said
    assert "are not compared" in said


def test_a_patch_release_that_leaves_the_migrations_alone_passes(tmp_path: Path) -> None:
    repository = make_patch_repository(tmp_path)
    done = release_check(repository, "v0.1.1")
    assert done.returncode == 0, done.stderr
    assert done.stderr == ""


def test_a_patch_release_that_adds_a_migration_is_refused(tmp_path: Path) -> None:
    repository = make_patch_repository(tmp_path)
    for name in ("0002_more.py", "0003_more_still.py"):
        (repository / MIGRATIONS / name).write_text("revision = 1\n")
    commit_all(repository, "two migrations in a patch")
    done = release_check(repository, "v0.1.1")
    assert done.returncode == 1
    lines = done.stderr.strip().splitlines()
    assert len(lines) == 1, lines
    assert lines[0].startswith("release_check: ") and lines[0].endswith(".")
    assert f"{MIGRATIONS}/0002_more.py" in lines[0]
    assert f"{MIGRATIONS}/0003_more_still.py" in lines[0]
    assert FIRST_MIGRATION not in lines[0]
    assert "v0.1.0" in lines[0] and "0.2.0" in lines[0] and "minor release" in lines[0]


def test_a_patch_release_that_changes_a_migration_is_refused(tmp_path: Path) -> None:
    repository = make_patch_repository(tmp_path)
    (repository / FIRST_MIGRATION).write_text('revision = "0001"\n# changed\n')
    commit_all(repository, "a migration changed in a patch")
    done = release_check(repository, "v0.1.1")
    assert done.returncode == 1
    assert FIRST_MIGRATION in done.stderr and "0.2.0" in done.stderr


def test_a_patch_release_that_removes_or_renames_a_migration_is_refused(tmp_path: Path) -> None:
    repository = make_patch_repository(tmp_path)
    git(repository, "mv", FIRST_MIGRATION, f"{MIGRATIONS}/0001_renamed.py")
    commit_all(repository, "a migration renamed in a patch")
    done = release_check(repository, "v0.1.1")
    assert done.returncode == 1
    assert FIRST_MIGRATION in done.stderr and f"{MIGRATIONS}/0001_renamed.py" in done.stderr


def test_a_migration_changed_and_put_back_in_a_patch_release_passes(tmp_path: Path) -> None:
    repository = make_patch_repository(tmp_path)
    (repository / FIRST_MIGRATION).write_text("revision = 2\n")
    commit_all(repository, "a migration changed")
    (repository / FIRST_MIGRATION).write_text('revision = "0001"\n')
    commit_all(repository, "and put back")
    done = release_check(repository, "v0.1.1")
    assert done.returncode == 0, done.stderr


def test_a_patch_release_with_no_tag_of_its_minor_release_is_refused(tmp_path: Path) -> None:
    repository = make_patch_repository(tmp_path, tagged=False)
    done = release_check(repository, "v0.1.1")
    assert done.returncode == 1
    lines = done.stderr.strip().splitlines()
    assert len(lines) == 1, lines
    assert lines[0].startswith("release_check: ") and lines[0].endswith(".")
    assert "v0.1.0" in lines[0] and "v0.1.1" in lines[0]


def test_a_minor_release_may_change_the_migrations(tmp_path: Path) -> None:
    repository = make_patch_repository(tmp_path)
    (repository / FIRST_MIGRATION).write_text("revision = 2\n")
    (repository / MIGRATIONS / "0002_more.py").write_text("revision = 1\n")
    set_version(repository, "0.2.0")
    done = release_check(repository, "v0.2.0")
    assert done.returncode == 0, done.stderr
    assert done.stderr == ""


def test_the_first_release_of_a_minor_version_needs_no_earlier_tag(tmp_path: Path) -> None:
    repository = make_repository(tmp_path)
    (repository / MIGRATIONS).mkdir(parents=True)
    (repository / FIRST_MIGRATION).write_text('revision = "0001"\n')
    commit_all(repository, "the first migration")
    done = release_check(repository, "v0.1.0")
    assert done.returncode == 0, done.stderr


# --- the notes -------------------------------------------------------------------


def release_notes(directory: Path, version: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(RELEASE_NOTES), version],
        cwd=directory,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_the_notes_are_that_versions_section_and_no_other(tmp_path: Path) -> None:
    (tmp_path / "CHANGELOG.md").write_text(CHANGELOG)
    done = release_notes(tmp_path, "0.1.0")
    assert done.returncode == 0, done.stderr
    assert done.stdout == (
        "The first release.\n"
        "\n"
        "### Added\n"
        "\n"
        "- Something of the first release.\n"
        "\n"
        "### Known limits\n"
        "\n"
        "- Something it does not do yet.\n"
    )
    later = release_notes(tmp_path, "0.2.0")
    assert later.stdout == "### Added\n\n- Something of the second release.\n"


@pytest.mark.parametrize("version", ["0.3.0", "0.1", "0.1.0.1", "", "0.1.0 — 2026-12-01"])
def test_a_version_the_changelog_does_not_have_has_no_notes(tmp_path: Path, version: str) -> None:
    (tmp_path / "CHANGELOG.md").write_text(CHANGELOG)
    done = release_notes(tmp_path, version)
    assert done.returncode == 1
    assert done.stdout == ""


def test_the_changelog_has_the_first_release_and_its_known_limits() -> None:
    changelog = (ROOT / "CHANGELOG.md").read_text()
    headings = re.findall(r"^## (.*)$", changelog, flags=re.MULTILINE)
    assert len(headings) == 1 and headings[0].startswith("0.1.0 — ")
    notes = release_notes(ROOT, "0.1.0")
    assert notes.returncode == 0
    limits = " ".join(notes.stdout.split("### Known limits", 1)[1].split())
    # A stock with thousands of trades by average cost opens on Holdings in a second or
    # two (ruling 221's limit, since gone), and is no limit.
    assert "average cost" not in limits and "Holdings" not in limits
    for exchange in ("Bombay", "NSE", "Singapore", "Shanghai", "Shenzhen", "Dubai"):
        assert exchange in limits, exchange
    assert "2026-12-31" in limits and "exchange-calendars" in limits and "4.13.4" in limits
    assert "opening hours unknown" in limits
    # A calendar that is wrong in 4.13.4, said so. Bucharest's 6 and 7 January are closed
    # by the exchange table, and are no limit.
    assert "6 and 7 January" not in limits
    # A day closes early by the usual close of its day of the week, so a Friday that is
    # short every week is no limit either.
    assert "is shown as closing early" not in limits and "every friday" not in limits.lower()
    # Dubai is left out for its calendar, not for how its symbols are written.
    assert "symbol" not in limits.lower()


# --- the image -------------------------------------------------------------------

IMAGE_ENVIRONMENT = {
    "IMAGE": "127.0.0.1:5055/greatdane/stocker",
    "VERSION": "0.1.0",
    "MINOR": "0.1",
    "REVISION": "0123456789abcdef0123456789abcdef01234567",
}


# What the fake registry says when asked for an image by `docker buildx imagetools inspect`.
INSPECT_SAYS = {
    "absent": 'echo "ERROR: $5: not found" >&2; exit 1',
    "published": "echo '{}'; exit 0",
    "unreachable": 'echo "ERROR: dial tcp: connection refused" >&2; exit 1',
    # The registry's own two ways of saying that it has no such manifest.
    "unknown": 'echo "ERROR: $5: unexpected status: 404 Not Found: manifest unknown" >&2; exit 1',
    "unknown code": 'echo "ERROR: $5: MANIFEST_UNKNOWN: manifest unknown" >&2; exit 1',
    # The same two said of nothing, or of another image: not an answer about this one.
    "unknown, of nothing": 'echo "ERROR: 404 Not Found: manifest unknown" >&2; exit 1',
    "unknown code, of nothing": 'echo "ERROR: MANIFEST_UNKNOWN: manifest unknown" >&2; exit 1',
    "unknown, of another": 'echo "ERROR: $5-arm64: MANIFEST_UNKNOWN: manifest unknown" >&2; exit 1',
    # Something was not found, and it was not this image in the registry.
    "no docker": 'echo "bash: line 1: docker: command not found" >&2; exit 127',
    "no buildx": "echo \"docker: 'buildx' is not a docker command: not found\" >&2; exit 1",
    "no host": 'echo "ERROR: lookup registry.invalid: host not found" >&2; exit 1',
    "another image": 'echo "ERROR: $5-arm64: not found" >&2; exit 1',
    "another registry": 'echo "ERROR: mirror.invalid/$5: not found" >&2; exit 1',
    "not found, and more": 'echo "ERROR: $5: not found in the cache" >&2; exit 1',
}


def release_image(
    tmp_path: Path, *arguments: str, registry: str = "absent", **environment: str | None
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the script with a ``docker`` first on PATH that only writes down what it is asked.

    It answers `imagetools inspect` as the registry is told to, and fails everything else.
    """
    shims = tmp_path / "shims"
    shims.mkdir(exist_ok=True)
    calls = tmp_path / "calls"
    calls.write_text("")
    shim = shims / "docker"
    shim.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{calls}"\n'
        'case "$1 $2 $3" in\n'
        f'    "buildx imagetools inspect") {INSPECT_SAYS[registry]} ;;\n'
        "esac\n"
        "exit 1\n"
    )
    shim.chmod(0o755)
    given = {"PATH": f"{shims}:/usr/bin:/bin", "HOME": str(tmp_path), **IMAGE_ENVIRONMENT}
    for name, value in environment.items():
        if value is None:
            given.pop(name, None)
        else:
            given[name] = value
    done = subprocess.run(
        ["/bin/bash", str(RELEASE_IMAGE), *arguments],
        capture_output=True,
        text=True,
        env=given,
        cwd=tmp_path,
        timeout=60,
        check=False,
    )
    return done, calls.read_text().splitlines()


@pytest.mark.parametrize("command", [("push", "amd64"), ("push", "arm64"), ("join",)])
@pytest.mark.parametrize(
    "outside",
    [
        {"IMAGE": "ghcr.io/greatdane/stocker"},
        {"IMAGE": "docker.io/greatdane/stocker"},
        {"IMAGE": "greatdane/stocker"},
        {"IMAGE": "127.0.0.1.example.org:5055/greatdane/stocker"},
        {"IMAGE": "localhost.example.org/greatdane/stocker"},
        {"IMAGE": "127.0.0.1/greatdane/stocker"},
        {"IMAGE": "ghcr.io/greatdane/stocker", "GITHUB_ACTIONS": "true"},
        {"IMAGE": "ghcr.io/greatdane/stocker", "GITHUB_REF_TYPE": "tag"},
        {
            "IMAGE": "ghcr.io/greatdane/stocker",
            "GITHUB_ACTIONS": "true",
            "GITHUB_REF_TYPE": "branch",
        },
    ],
)
def test_the_image_script_pushes_nowhere_but_this_machine_outside_a_release(
    tmp_path: Path, command: tuple[str, ...], outside: dict[str, str]
) -> None:
    done, calls = release_image(tmp_path, *command, **outside)
    assert done.returncode == 2
    assert calls == []
    assert "push" in done.stderr or "registry" in done.stderr


@pytest.mark.parametrize("command", [("push", "amd64"), ("join",)])
def test_the_image_script_may_push_to_a_registry_on_this_machine(
    tmp_path: Path, command: tuple[str, ...]
) -> None:
    for image in ("127.0.0.1:5055/greatdane/stocker", "localhost:5055/greatdane/stocker"):
        done, calls = release_image(tmp_path, *command, IMAGE=image)
        # The shim refuses everything, so the script stops at its first Docker command.
        assert done.returncode != 2, done.stderr
        assert calls and image in calls[0], calls


def test_the_image_script_pushes_inside_a_release(tmp_path: Path) -> None:
    done, calls = release_image(
        tmp_path,
        "push",
        "arm64",
        IMAGE="ghcr.io/greatdane/stocker",
        GITHUB_ACTIONS="true",
        GITHUB_REF_TYPE="tag",
    )
    assert done.returncode != 2, done.stderr
    assert calls == [
        "buildx imagetools inspect --raw ghcr.io/greatdane/stocker:0.1.0",
        "push ghcr.io/greatdane/stocker:0.1.0-arm64",
    ]


@pytest.mark.parametrize("command", [("push", "amd64"), ("push", "arm64"), ("join",)])
def test_a_version_already_published_is_never_pushed_again(
    tmp_path: Path, command: tuple[str, ...]
) -> None:
    """A re-run of a release, or a tag pushed twice, must not replace what was published."""
    done, calls = release_image(tmp_path, *command, registry="published")
    assert done.returncode == 1
    assert calls == ["buildx imagetools inspect --raw 127.0.0.1:5055/greatdane/stocker:0.1.0"]
    lines = done.stderr.strip().splitlines()
    assert len(lines) == 1 and "127.0.0.1:5055/greatdane/stocker:0.1.0" in lines[0]
    assert "already published" in lines[0]


@pytest.mark.parametrize("command", [("push", "amd64"), ("join",)])
def test_a_version_not_yet_published_goes_on(tmp_path: Path, command: tuple[str, ...]) -> None:
    done, calls = release_image(tmp_path, *command, registry="absent")
    assert calls[0] == "buildx imagetools inspect --raw 127.0.0.1:5055/greatdane/stocker:0.1.0"
    # The shim fails what comes next, so the script stops there, having tried it.
    assert len(calls) == 2
    if command[0] == "push":
        assert calls[1] == "push 127.0.0.1:5055/greatdane/stocker:0.1.0-amd64"
    else:
        assert calls[1].startswith("buildx imagetools create --tag ")
    assert "already published" not in done.stderr


def test_a_platform_tag_left_by_a_failed_run_does_not_stop_a_retry(tmp_path: Path) -> None:
    """Only the joined version is asked about: a lone :0.1.0-arm64 is published nowhere."""
    done, calls = release_image(tmp_path, "push", "arm64", registry="absent")
    assert "already published" not in done.stderr
    assert [call for call in calls if "inspect" in call] == [
        "buildx imagetools inspect --raw 127.0.0.1:5055/greatdane/stocker:0.1.0"
    ]
    assert "push 127.0.0.1:5055/greatdane/stocker:0.1.0-arm64" in calls


@pytest.mark.parametrize("command", [("push", "arm64"), ("join",)])
def test_a_registry_that_cannot_say_stops_the_push(
    tmp_path: Path, command: tuple[str, ...]
) -> None:
    done, calls = release_image(tmp_path, *command, registry="unreachable")
    assert done.returncode == 1
    assert len(calls) == 1 and "inspect" in calls[0]
    assert "could not say" in done.stderr


@pytest.mark.parametrize("registry", ["unknown", "unknown code"])
def test_a_registry_that_says_the_manifest_is_unknown_lets_the_push_go_on(
    tmp_path: Path, registry: str
) -> None:
    done, calls = release_image(tmp_path, "push", "amd64", registry=registry)
    assert calls[1:] == ["push 127.0.0.1:5055/greatdane/stocker:0.1.0-amd64"]
    assert "could not say" not in done.stderr


@pytest.mark.parametrize(
    "registry",
    [
        "no docker",
        "no buildx",
        "no host",
        "another image",
        "another registry",
        "not found, and more",
        "unknown, of nothing",
        "unknown code, of nothing",
        "unknown, of another",
    ],
)
@pytest.mark.parametrize("command", [("push", "arm64"), ("join",)])
def test_only_the_registry_saying_this_image_is_not_found_lets_the_push_go_on(
    tmp_path: Path, command: tuple[str, ...], registry: str
) -> None:
    """Something else that was "not found" is not the registry saying the version is new."""
    done, calls = release_image(tmp_path, *command, registry=registry)
    assert done.returncode == 1
    assert len(calls) == 1 and "inspect" in calls[0]
    assert "could not say" in done.stderr


@pytest.mark.parametrize("missing", ["IMAGE", "VERSION", "MINOR", "REVISION"])
@pytest.mark.parametrize("command", [("build", "arm64"), ("push", "arm64"), ("join",)])
def test_the_image_script_has_no_default_image(
    tmp_path: Path, missing: str, command: tuple[str, ...]
) -> None:
    for value in (None, ""):
        done, calls = release_image(tmp_path, *command, **{missing: value})
        assert done.returncode == 2
        assert missing in done.stderr
        assert calls == []


@pytest.mark.parametrize(
    "arguments",
    [
        (),
        ("build",),
        ("build", "386"),
        ("build", "linux/amd64"),
        ("push", "x"),
        ("tag", "amd64"),
        ("join", "amd64"),
        ("build", "amd64", "more"),
    ],
)
def test_the_image_script_refuses_what_it_does_not_know(
    tmp_path: Path, arguments: tuple[str, ...]
) -> None:
    done, calls = release_image(tmp_path, *arguments)
    assert done.returncode == 2 and calls == []


@pytest.mark.parametrize(
    "wrong",
    [
        {"VERSION": "v0.1.0"},
        {"VERSION": "latest"},
        {"MINOR": "0.2"},
        {"MINOR": "latest"},
        {"IMAGE": "127.0.0.1:5055/greatdane/stocker:latest"},
        {"IMAGE": "127.0.0.1:5055/greatdane/stocker@sha256:00"},
        {"IMAGE": "127.0.0.1:5055/Greatdane/stocker"},
        {"REVISION": "main"},
    ],
)
def test_the_image_script_refuses_a_name_that_is_not_a_version(
    tmp_path: Path, wrong: dict[str, str]
) -> None:
    done, calls = release_image(tmp_path, "build", "arm64", **wrong)
    assert done.returncode == 2 and calls == []


def test_the_image_script_builds_for_the_platform_it_is_asked_for(tmp_path: Path) -> None:
    done, calls = release_image(tmp_path, "build", "amd64")
    assert done.returncode == 1
    assert len(calls) == 1
    build = calls[0].split()
    assert build[:3] == ["build", "--platform", "linux/amd64"]
    assert "--provenance=false" in build and "--sbom=false" in build
    assert "VERSION=0.1.0" in build and f"REVISION={IMAGE_ENVIRONMENT['REVISION']}" in build
    assert build[build.index("--tag") + 1] == "127.0.0.1:5055/greatdane/stocker:0.1.0-amd64"
    assert build[-1] == str(ROOT)


def test_the_image_script_never_names_latest_and_never_prints_a_token() -> None:
    script = RELEASE_IMAGE.read_text()
    assert "latest" not in script
    for word in ("docker login", "TOKEN", "password", "set -x", "xtrace"):
        assert word not in script, word
    # The only login is the release's, and it reads its token from standard input.
    logins = [
        line
        for path in (ROOT / ".github/workflows").iterdir()
        for line in path.read_text().splitlines()
        if "docker login" in line
    ]
    assert len(logins) == 2
    for line in logins:
        assert "--password-stdin" in line and "--password " not in line and " -p " not in line
    assert all(line in WORKFLOW.read_text() for line in logins)


def test_the_image_script_joins_with_imagetools_and_checks_both_platforms() -> None:
    script = RELEASE_IMAGE.read_text()
    code = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
    assert "docker manifest" not in code
    assert re.search(
        r'docker buildx imagetools create\s+(\\\s+)?--tag "\$IMAGE:\$VERSION"\s+(\\\s+)?'
        r'--tag "\$IMAGE:\$MINOR"\s+(\\\s+)?"\$IMAGE:\$VERSION-amd64"\s+(\\\s+)?'
        r'"\$IMAGE:\$VERSION-arm64"',
        code,
    ), "join"
    assert 'DOCKER_CHECK_ROWS="1 2 3 4"' in code


# --- the source of the LGPL libraries, attached to the release ---------------------------

RELEASE_SOURCES = SCRIPTS / "release_sources.sh"
SOURCES_FILE = "scripts/licences/lgpl-sources.toml"


def source_table(*sources: tuple[str, str, str]) -> str:
    """A sources file of (file, url, what the archive holds)."""
    return "".join(
        f'[[source]]\nname = "made-up"\nversion = "1.0"\nlibrary = "made-up"\n'
        f'file = "{file}"\nurl = "{url}"\n'
        f'sha256 = "{hashlib.sha256(holds.encode()).hexdigest()}"\n\n'
        for file, url, holds in sources
    )


def release_sources(
    tmp_path: Path, table: str, *arguments: str, served: str = "what $url holds"
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run a copy of the script beside ``table``, with a ``curl`` that fetches nothing.

    The ``curl`` writes down what it is asked and puts ``served`` in the file it is told
    to write: by default "what <the address> holds".
    """
    repository = tmp_path / "repository"
    (repository / "scripts/licences").mkdir(parents=True, exist_ok=True)
    shutil.copy2(RELEASE_SOURCES, repository / "scripts/release_sources.sh")
    (repository / SOURCES_FILE).write_text(table)
    shims = tmp_path / "shims"
    shims.mkdir(exist_ok=True)
    calls = tmp_path / "calls"
    calls.write_text("")
    shim = shims / "curl"
    shim.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{calls}"\n'
        'for last; do :; done; url=$last; output=""\n'
        'while [ "$#" -gt 0 ]; do\n'
        '    if [ "$1" = "--output" ]; then output=$2; fi\n'
        "    shift\n"
        "done\n"
        f'printf \'%s\' "{served}" > "$output"\n'
    )
    shim.chmod(0o755)
    done = subprocess.run(
        ["/bin/bash", str(repository / "scripts/release_sources.sh"), *arguments],
        capture_output=True,
        text=True,
        env={"PATH": f"{shims}:/usr/bin:/bin", "HOME": str(tmp_path), "PYTHON": sys.executable},
        cwd=tmp_path,
        timeout=60,
        check=False,
    )
    return done, calls.read_text().splitlines()


TWO_SOURCES = (
    ("one-1.0.tar.gz", "https://example.org/one/one-1.0.tar.gz"),
    ("two-2.0.tar.gz", "https://example.org/archive/v2.0.tar.gz"),
)


def test_the_sources_script_fetches_each_archive_and_checks_it(tmp_path: Path) -> None:
    table = source_table(*((file, url, f"what {url} holds") for file, url in TWO_SOURCES))
    into = tmp_path / "sources"
    done, calls = release_sources(tmp_path, table, str(into))
    assert done.returncode == 0, done.stderr
    assert sorted(path.name for path in into.iterdir()) == ["one-1.0.tar.gz", "two-2.0.tar.gz"]
    for file, url in TWO_SOURCES:
        assert (into / file).read_text() == f"what {url} holds"
    # One line for each archive on standard output: the file, whole path.
    assert done.stdout.splitlines() == [str(into / file) for file, _ in TWO_SOURCES]
    assert len(calls) == 2
    for call, (_, url) in zip(calls, TWO_SOURCES, strict=True):
        assert call.endswith(url)
        assert "--fail" in call and "--proto =https" in call and "--proto-redir =https" in call


def test_an_archive_that_is_not_the_one_named_stops_the_sources_script(tmp_path: Path) -> None:
    table = source_table(*((file, url, f"what {url} holds") for file, url in TWO_SOURCES))
    into = tmp_path / "sources"
    done, calls = release_sources(tmp_path, table, str(into), served="something else")
    assert done.returncode == 1
    said = done.stderr.splitlines()[-1]
    assert said.startswith("release_sources: one-1.0.tar.gz") and "sha256" in said
    # It stops at the first, and leaves nothing that could be taken for the archive.
    assert len(calls) == 1
    assert list(into.iterdir()) == []
    assert done.stdout == ""


@pytest.mark.parametrize(
    ("file", "url"),
    [
        ("one-1.0.tar.gz", "http://example.org/one-1.0.tar.gz"),
        ("one-1.0.tar.gz", "https://example.org/one 1.0.tar.gz"),
        ("../one-1.0.tar.gz", "https://example.org/one-1.0.tar.gz"),
        ("sub/one-1.0.tar.gz", "https://example.org/one-1.0.tar.gz"),
        (".hidden", "https://example.org/one-1.0.tar.gz"),
        ("-o", "https://example.org/one-1.0.tar.gz"),
    ],
)
def test_the_sources_script_refuses_a_list_it_cannot_trust(
    tmp_path: Path, file: str, url: str
) -> None:
    done, calls = release_sources(
        tmp_path, source_table((file, url, "x")), str(tmp_path / "sources")
    )
    assert done.returncode == 2
    assert calls == []
    assert done.stderr.startswith("release_sources: ") and done.stderr.count("\n") == 1


def test_the_sources_script_refuses_an_empty_list_and_a_folder_with_files_in_it(
    tmp_path: Path,
) -> None:
    done, calls = release_sources(tmp_path, "", str(tmp_path / "sources"))
    assert done.returncode == 2 and calls == []
    table = source_table(("one-1.0.tar.gz", "https://example.org/one-1.0.tar.gz", "x"))
    into = tmp_path / "used"
    into.mkdir()
    (into / "already").write_text("here")
    done, calls = release_sources(tmp_path, table, str(into))
    assert done.returncode == 2 and calls == []
    assert "empty" in done.stderr
    # And it is told where to put them, with no default.
    done, calls = release_sources(tmp_path, table)
    assert done.returncode == 2 and calls == []
    # Two archives under one name would be one file.
    twice = source_table(
        ("one-1.0.tar.gz", "https://example.org/a.tar.gz", "x"),
        ("one-1.0.tar.gz", "https://example.org/b.tar.gz", "x"),
    )
    done, calls = release_sources(tmp_path, twice, str(tmp_path / "sources"))
    assert done.returncode == 2 and calls == []


def test_the_release_attaches_the_sources_it_fetched_before_anything_is_published() -> None:
    import yaml

    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["publish"]["steps"]
    runs = [step.get("run", "") for step in steps]

    def at(words: str) -> int:
        found = [index for index, run in enumerate(runs) if words in run]
        assert len(found) == 1, words
        return found[0]

    fetch = at('scripts/release_sources.sh "$RUNNER_TEMP/sources"')
    # A source that cannot be fetched stops the release before the version is published.
    assert fetch < at("scripts/release_image.sh join") < at("gh release create")
    create = runs[at("gh release create")]
    assert create.rstrip().endswith('"$RUNNER_TEMP"/sources/*')
    assert "Corresponding source for LGPL components" in runs[at("release_notes.py")]
    script = RELEASE_SOURCES.read_text()
    assert "set -euo pipefail" in script
    for word in ("TOKEN", "set -x", "xtrace", "eval", "gh "):
        assert word not in script, word


def test_the_sources_are_fetched_and_checked_before_any_image_is_pushed() -> None:
    """A dead address or a changed archive stops the release with nothing published."""
    import yaml

    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    runs = [step.get("run", "") for step in jobs["check"]["steps"]]
    (fetch,) = [run for run in runs if "release_sources.sh" in run]
    assert fetch == 'scripts/release_sources.sh "$RUNNER_TEMP/sources-checked"'
    # Both jobs that push wait for it, and the check job can write nowhere.
    assert jobs["image"]["needs"] == "check" and jobs["publish"]["needs"] == "image"
    assert "permissions" not in jobs["check"]
    for run in runs:
        assert "docker login" not in run and "docker push" not in run, run
