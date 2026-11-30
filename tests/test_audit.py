"""The audit before a first push, run in a git repository the test makes: no network.

Each fault is planted alone in a repository that passes, and the audit must fail on that
row and on no other. Each exception the repository rightly holds is planted the same way,
and the audit must still pass.
"""

import re
import secrets
import shutil
import string
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
AUDIT = ROOT / "scripts/audit.sh"

HANDLE = "Greatdane"
NOREPLY = "5075840+Greatdane@users.noreply.github.com"

# The owner's identity, with nothing of this machine's git settings, hooks or signing.
GIT = [
    "git",
    "-c",
    f"user.name={HANDLE}",
    "-c",
    f"user.email={NOREPLY}",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "init.defaultBranch=main",
]

HAS_GITLEAKS = shutil.which("gitleaks") is not None

README = """\
# stocker

Prices come from Yahoo Finance through the unofficial yfinance library. They are for
your personal use, may be delayed or wrong, and you are responsible for how you use
them. stocker ships no market data.

stocker is not financial or tax advice and never places trades.

Keep it on your own network or behind a VPN, and never expose the port to the
internet.

Add a trade: `stocker trade add "Broker A" XLON:VOD buy 2026-11-06 100 0.7256`.
The made-up stocks are `DEMO.A` and `XLON:ZZZA`.

Issues: https://github.com/Greatdane/stocker/issues
Template: https://raw.githubusercontent.com/Greatdane/stocker/main/unraid/stocker.xml
"""

LICENSE = """\
MIT License

Copyright (c) 2026 Greatdane

Permission is hereby granted, free of charge, to any person obtaining a copy
"""

PYPROJECT = """\
[project]
name = "stocker"
version = "0.1.0"
license = "MIT"
"""

SAMPLE = "symbol,date,side,quantity,price\nXLON:ZZZA,2026-01-05,buy,20,50.00\n"

PROOF = '_share("XNAS:AAPL", "AAPL", "USD")\n'

TERMS = "Somebody Private\nacme-corp\n"

# Written in pieces, so the audit of this repository does not find them in this file.
AT = "@"
USERS = "/Users" + "/"
HOME = "/home" + "/"
LATEST = ":" + "latest"
TAILNET = ".ts" + ".net"
GITHUB = "https://github.com/Greatdane" + "/stocker"
RAW = "https://raw.githubusercontent.com/Greatdane" + "/stocker/main/"


def made_up_token() -> str:
    """A value gitleaks takes for a GitHub token, made here so no file of ours holds one."""
    alphabet = string.ascii_letters + string.digits
    return "ghp_" + "".join(secrets.choice(alphabet) for _ in range(36))


def write(repo: Path, name: str, text: str | bytes) -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text)


def git(repo: Path, *arguments: str, extra: tuple[str, ...] = ()) -> None:
    subprocess.run([*GIT, *extra, *arguments], cwd=repo, check=True, capture_output=True)


def commit(repo: Path, message: str = "A change", extra: tuple[str, ...] = ()) -> None:
    git(repo, "add", "--all")
    git(repo, "commit", "--quiet", "--allow-empty", "--message", message, extra=extra)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository the audit passes, one commit deep."""
    room = tmp_path / "repo"
    room.mkdir()
    git(room, "init", "--quiet")
    write(room, "README.md", README)
    write(room, "LICENSE", LICENSE)
    write(room, "pyproject.toml", PYPROJECT)
    write(room, ".gitignore", ".superpowers/\n.playwright-mcp/\n/data/\n")
    write(room, "src/stocker/web/static/sample-trades.csv", SAMPLE)
    write(room, "tests/live/proof_tickers.py", PROOF)
    write(room, "unraid/stocker.xml", "<Container/>\n")
    commit(room, "The first commit")
    return room


@pytest.fixture
def terms(tmp_path: Path) -> Path:
    path = tmp_path / "outside" / "terms.txt"
    path.parent.mkdir()
    path.write_text(TERMS)
    return path


def audit(repo: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(AUDIT), *arguments],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def failed_rows(output: str) -> set[int]:
    rows = set()
    for line in output.splitlines():
        if line.startswith("row ") and line.endswith(": FAILED"):
            rows.add(int(line.split()[1]))
    return rows


def assert_passes(done: subprocess.CompletedProcess[str]) -> None:
    assert failed_rows(done.stdout) == set(), done.stdout + done.stderr
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.rstrip().endswith("audit: ok")


def assert_fails_on(done: subprocess.CompletedProcess[str], row: int) -> None:
    assert failed_rows(done.stdout) == {row}, done.stdout + done.stderr
    assert done.returncode == 1


# --- a clean repository --------------------------------------------------------------------


def test_a_clean_repository_passes_every_row(repo: Path, terms: Path) -> None:
    done = audit(repo, str(terms))
    assert_passes(done)
    for row in range(1, 10):
        assert f"row {row} " in done.stdout


@pytest.mark.skipif(not HAS_GITLEAKS, reason="gitleaks is not on the path")
def test_every_row_is_printed_ok(repo: Path) -> None:
    done = audit(repo)
    oks = [line for line in done.stdout.splitlines() if re.fullmatch(r"row \d .+: ok", line)]
    assert len(oks) == 9, done.stdout


def test_without_a_terms_file_it_says_so(repo: Path) -> None:
    assert "no terms file" in audit(repo).stdout


def test_a_terms_file_that_is_not_there_is_refused(repo: Path, tmp_path: Path) -> None:
    done = audit(repo, str(tmp_path / "missing.txt"))
    assert done.returncode == 2


def test_a_terms_file_inside_the_repository_is_refused(repo: Path) -> None:
    write(repo, "terms.txt", TERMS)
    done = audit(repo, str(repo / "terms.txt"))
    assert done.returncode == 2
    assert "outside" in done.stderr


def test_the_audit_changes_nothing(repo: Path, terms: Path) -> None:
    write(repo, "PLAN.md", "untracked\n")
    before = subprocess.run(
        ["git", "status", "--porcelain", "--ignored"], cwd=repo, capture_output=True, text=True
    ).stdout
    audit(repo, str(terms))
    after = subprocess.run(
        ["git", "status", "--porcelain", "--ignored"], cwd=repo, capture_output=True, text=True
    ).stdout
    assert before == after


def test_the_names_of_authors_are_printed_for_the_gate(repo: Path) -> None:
    done = audit(repo)
    assert f"author or committer name: {HANDLE}" in done.stdout


# --- each fault, alone -----------------------------------------------------------------------


def second_author_email(repo: Path) -> None:
    write(repo, "a.txt", "a\n")
    commit(repo, extra=("-c", "user.email=someone@example.org"))


def another_author_name(repo: Path) -> None:
    write(repo, "a.txt", "a\n")
    commit(repo, extra=("-c", "user.name=Someone Else"))


def co_author_line(repo: Path) -> None:
    commit(repo, "A change\n\nCo-Authored-By: Someone <someone@example.org>")


def signed_off_by_another(repo: Path) -> None:
    commit(repo, "A change\n\nSigned-off-by: Someone <someone@example.org>")


def generated_with(repo: Path) -> None:
    commit(repo, "A change\n\nGenerated with a tool")


def tracked_secret(repo: Path) -> None:
    write(repo, "config.txt", f"token = {made_up_token()}\n")
    commit(repo)


def tracked_plan(repo: Path) -> None:
    write(repo, "PLAN.md", "the plan\n")
    commit(repo)


def plan_in_history_only(repo: Path) -> None:
    write(repo, "docs/superpowers/notes.md", "notes\n")
    commit(repo)
    (repo / "docs/superpowers/notes.md").unlink()
    commit(repo, "Take the notes out")


def tracked_database(repo: Path) -> None:
    write(repo, "stocker.db", b"SQLite format 3\x00")
    commit(repo)


def home_path(repo: Path) -> None:
    write(repo, "docs/run.md", f"Run it from {USERS}someone/stocker.\n")
    commit(repo)


def home_path_in_a_message(repo: Path) -> None:
    commit(repo, f"A change made in {HOME}someone/stocker")


def real_email(repo: Path) -> None:
    write(repo, "docs/contact.md", f"Write to someone{AT}gmail.com.\n")
    commit(repo)


def tailscale_name(repo: Path) -> None:
    write(repo, "docs/run.md", f"Open http://nas.tail1234{TAILNET}:8765.\n")
    commit(repo)


def large_file(repo: Path) -> None:
    write(repo, "docs/big.txt", "x" * 150_000)
    commit(repo)


def real_prices_fixture(repo: Path) -> None:
    write(repo, "tests/fixtures/prices.csv", "symbol,close\nXNAS:MSFT,412.50\n")
    commit(repo)


def recorded_live_answer(repo: Path) -> None:
    write(repo, "tests/live/answer.json", '{"symbol": "AAPL"}\n')
    commit(repo)


def real_ticker_in_readme(repo: Path) -> None:
    write(repo, "README.md", README + "\nI hold 120 XNAS:MSFT.\n")
    commit(repo)


def real_ticker_in_the_sample(repo: Path) -> None:
    sample = SAMPLE + "XNAS:VOD,2026-01-05,buy,1,1\n"
    write(repo, "src/stocker/web/static/sample-trades.csv", sample)
    commit(repo)


def licence_of_another_holder(repo: Path) -> None:
    write(repo, "LICENSE", LICENSE.replace("Greatdane", "Someone Else"))
    commit(repo)


def author_in_pyproject(repo: Path) -> None:
    write(repo, "pyproject.toml", PYPROJECT + 'authors = [{name = "Someone"}]\n')
    commit(repo)


def readme_without_the_port_sentence(repo: Path) -> None:
    write(repo, "README.md", README.replace("never expose the port to the\ninternet", "no"))
    commit(repo)


def latest_tag(repo: Path) -> None:
    write(repo, "docs/run.md", f"docker run ghcr.io/greatdane/stocker{LATEST}\n")
    commit(repo)


def port_8080_in_a_script(repo: Path) -> None:
    write(repo, "scripts/run.sh", "STOCKER_PORT=8080 stocker serve\n")
    commit(repo)


def port_8080_published_in_a_workflow(repo: Path) -> None:
    write(repo, ".github/workflows/ci.yml", "run: docker run -p 127.0.0.1:8080:8080 stocker\n")
    commit(repo)


def request_to_8080_in_a_browser_test(repo: Path) -> None:
    write(repo, "tests/browser/test_x.py", 'page.goto("http://127.0.0.1:8080/")\n')
    commit(repo)


def address_the_repository_will_not_have(repo: Path) -> None:
    write(repo, "docs/run.md", f"See {GITHUB}/wiki/Setup.\n")
    commit(repo)


def raw_address_of_a_file_not_there(repo: Path) -> None:
    write(
        repo,
        "docs/run.md",
        f"{RAW}unraid/missing.xml\n",
    )
    commit(repo)


FAULTS: list[tuple[int, Callable[[Path], None]]] = [
    (1, second_author_email),
    (1, another_author_name),
    (2, co_author_line),
    (2, signed_off_by_another),
    (2, generated_with),
    (4, tracked_plan),
    (4, plan_in_history_only),
    (4, tracked_database),
    (5, home_path),
    (5, home_path_in_a_message),
    (5, real_email),
    (5, tailscale_name),
    (6, large_file),
    (6, real_prices_fixture),
    (6, recorded_live_answer),
    (7, real_ticker_in_readme),
    (7, real_ticker_in_the_sample),
    (8, licence_of_another_holder),
    (8, author_in_pyproject),
    (8, readme_without_the_port_sentence),
    (9, latest_tag),
    (9, port_8080_in_a_script),
    (9, port_8080_published_in_a_workflow),
    (9, request_to_8080_in_a_browser_test),
    (9, address_the_repository_will_not_have),
    (9, raw_address_of_a_file_not_there),
]


@pytest.mark.parametrize(("row", "plant"), FAULTS, ids=[plant.__name__ for _, plant in FAULTS])
def test_each_fault_fails_its_row_and_no_other(
    repo: Path, row: int, plant: Callable[[Path], None]
) -> None:
    plant(repo)
    assert_fails_on(audit(repo), row)


@pytest.mark.skipif(not HAS_GITLEAKS, reason="gitleaks is not on the path")
def test_a_tracked_secret_fails_row_3_without_being_printed(repo: Path) -> None:
    tracked_secret(repo)
    done = audit(repo)
    assert_fails_on(done, 3)
    assert "ghp_" not in done.stdout + done.stderr
    assert "config.txt" in done.stdout


@pytest.mark.skipif(not HAS_GITLEAKS, reason="gitleaks is not on the path")
def test_a_secret_in_history_only_fails_row_3(repo: Path) -> None:
    tracked_secret(repo)
    (repo / "config.txt").unlink()
    commit(repo, "Take it out")
    assert_fails_on(audit(repo), 3)


def test_without_gitleaks_row_3_fails_rather_than_being_skipped(repo: Path) -> None:
    done = subprocess.run(
        ["bash", str(AUDIT)],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin", "HOME": str(repo)},
    )
    assert 3 in failed_rows(done.stdout), done.stdout + done.stderr
    assert done.returncode == 1


@pytest.mark.parametrize(
    "plant",
    [
        lambda repo: write(repo, "docs/notes.md", "Somebody Private wrote this.\n"),
        lambda repo: write(repo, "docs/shot.png", b"\x89PNG\r\n\x1a\n..ACME-CORP.."),
        lambda repo: write(repo, "data/nas-acme-corp.local.txt", "x"),
    ],
    ids=["in a file", "in a picture's bytes", "in a file name"],
)
def test_a_term_fails_row_5_and_is_never_printed(
    repo: Path, terms: Path, plant: Callable[[Path], None]
) -> None:
    plant(repo)
    git(repo, "add", "--all", "--force")
    git(repo, "commit", "--quiet", "--message", "A change")
    done = audit(repo, str(terms))
    assert 5 in failed_rows(done.stdout), done.stdout
    output = (done.stdout + done.stderr).lower()
    for term in TERMS.split("\n"):
        if term:
            assert term.lower() not in output


def test_a_term_in_a_commit_message_fails_row_5(repo: Path, terms: Path) -> None:
    commit(repo, "Made for acme-corp")
    done = audit(repo, str(terms))
    assert_fails_on(done, 5)
    assert "acme" not in done.stdout.lower()


def test_an_author_name_that_is_a_term_is_flagged_by_its_number(repo: Path, terms: Path) -> None:
    write(repo, "a.txt", "a\n")
    commit(repo, extra=("-c", "user.name=Somebody Private"))
    done = audit(repo, str(terms))
    assert_fails_on(done, 1)
    assert "somebody" not in done.stdout.lower()
    assert "term 1" in done.stdout


# --- each exception, alone: these pass [R215] --------------------------------------------------


def licence_email(repo: Path) -> None:
    write(repo, "THIRD_PARTY_LICENSES", f"Copyright (c) Jane Author <jane{AT}gmail.com>\n")
    write(repo, "scripts/licences/lib/license.txt", f"(c) Joe <joe{AT}yahoo.com>\n")
    write(repo, "src/stocker/web/static/vendor/lib.LICENSE", f"(c) Ann <ann{AT}hotmail.com>\n")
    write(repo, "src/stocker/web/static/fonts/OFL.txt", f"(c) Bob <bob{AT}fonts.org>\n")
    write(repo, "uv.lock", f'maintainer = "x{AT}pypi.org"\n')
    commit(repo)


def made_up_addresses(repo: Path) -> None:
    write(
        repo,
        "tests/test_x.py",
        'TO = ["me@mail.example", "a@ha.example", "b@example.com", "c@example",\n'
        ' "d@x.example.org"]\n',
    )
    commit(repo)


def ntfy_userinfo(repo: Path) -> None:
    write(repo, "tests/web/test_notifier_pages.py", '{"server": "https://user:pw@ntfy.sh"},\n')
    commit(repo)


def generic_host_names(repo: Path) -> None:
    write(repo, "docs/hosts.md", "Reach it at nas.local, box.lan, a.home.arpa or b.internal.\n")
    commit(repo)


def large_python_test(repo: Path) -> None:
    write(repo, "tests/test_big.py", "# a long test\n" * 11_000)
    commit(repo)


def host_header_in_a_test(repo: Path) -> None:
    write(
        repo,
        "tests/browser/test_x.py",
        'headers = {"Host": "nas.local:8080"}\nassert settings.port == 8080\n',
    )
    write(repo, "tests/web/test_security.py", 'headers = {"Host": "127.0.0.1:8080"}\n')
    commit(repo)


def published_on_another_host_port(repo: Path) -> None:
    write(repo, "scripts/check.sh", 'docker run -p "127.0.0.1:$PORT:8080" stocker\n')
    commit(repo)


def finding_only_in_an_ignored_folder(repo: Path) -> None:
    write(repo, ".superpowers/notes.txt", f"token = {made_up_token()}\n")
    write(repo, ".playwright-mcp/log.txt", f"{USERS}someone and someone{AT}gmail.com\n")
    write(repo, "PLAN.md", "untracked\n")


def check_strings(repo: Path) -> None:
    write(repo, "tests/test_docs.py", f'for private in ("{USERS}", "{HOME}", "C:\\\\"):\n')
    write(repo, "scripts/screenshots.py", f'        "{USERS}",\n        "{HOME}",\n')
    commit(repo)


def allowed_addresses(repo: Path) -> None:
    write(
        repo,
        "docs/links.md",
        f"{GITHUB}\n{GITHUB}.git\n{GITHUB}/issues\n{GITHUB}/releases\n"
        f"{GITHUB}/pkgs/container/stocker\n{RAW}unraid/\n",
    )
    commit(repo)


EXCEPTIONS: list[Callable[[Path], None]] = [
    licence_email,
    made_up_addresses,
    ntfy_userinfo,
    generic_host_names,
    large_python_test,
    host_header_in_a_test,
    published_on_another_host_port,
    finding_only_in_an_ignored_folder,
    check_strings,
    allowed_addresses,
]


@pytest.mark.parametrize("plant", EXCEPTIONS, ids=[plant.__name__ for plant in EXCEPTIONS])
def test_each_exception_passes(repo: Path, terms: Path, plant: Callable[[Path], None]) -> None:
    plant(repo)
    assert_passes(audit(repo, str(terms)))


def test_the_ntfy_userinfo_is_listed_by_file_and_line(repo: Path) -> None:
    ntfy_userinfo(repo)
    done = audit(repo)
    assert "listed: tests/web/test_notifier_pages.py:1" in done.stdout


def test_the_script_never_names_latest_or_binds_8080_itself() -> None:
    text = AUDIT.read_text()
    assert ":" + "latest" not in text
    assert "127.0.0.1:" + "8080" not in text
