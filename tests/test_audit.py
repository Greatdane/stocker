"""The audit before a first push, run in a git repository the test makes: no network.

Each fault is planted alone in a repository that passes, and the audit must fail on that
row and on no other. Each exception the repository rightly holds is planted the same way,
and the audit must still pass.
"""

import json
import os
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
# The one line of a test whose ntfy address carries a made-up login [R215].
NTFY_LINE = '        {"server": "https://user:pw' + AT + 'ntfy.sh"},'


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


# --- an author name the owner chose to keep [R232] ------------------------------------------


def owner_named(repo: Path, name: str = "Somebody Private") -> None:
    write(repo, "a.txt", "a\n")
    commit(repo, extra=("-c", f"user.name={name}"))


def test_an_author_name_allowed_by_its_term_passes_row_1_unprinted(repo: Path, terms: Path) -> None:
    owner_named(repo)
    done = audit(repo, "--allow-author-term", "1", str(terms))
    assert_passes(done)
    assert "somebody" not in (done.stdout + done.stderr).lower()
    assert "author or committer name: [term 1] (allowed: term 1 of the terms file)" in done.stdout


def test_an_allowed_term_still_fails_any_other_name(repo: Path, terms: Path) -> None:
    owner_named(repo)
    write(repo, "b.txt", "b\n")
    commit(repo, extra=("-c", "user.name=Someone Else"))
    done = audit(repo, "--allow-author-term", "1", str(terms))
    assert_fails_on(done, 1)
    assert "author or committer name: Someone Else" in done.stdout
    assert "somebody" not in done.stdout.lower()


@pytest.mark.parametrize(
    "name", ["Somebody Private Jr", "somebody private", "Somebody"], ids=["longer", "case", "part"]
)
def test_an_allowed_term_is_matched_whole_and_exactly(repo: Path, terms: Path, name: str) -> None:
    owner_named(repo, name)
    done = audit(repo, "--allow-author-term", "1", str(terms))
    assert_fails_on(done, 1)


def test_another_term_does_not_allow_the_name(repo: Path, terms: Path) -> None:
    owner_named(repo)
    done = audit(repo, "--allow-author-term", "2", str(terms))
    assert_fails_on(done, 1)
    assert "somebody" not in done.stdout.lower()


def test_an_allowed_term_needs_a_terms_file(repo: Path) -> None:
    done = audit(repo, "--allow-author-term", "1")
    assert done.returncode == 2
    assert "terms file" in done.stderr


@pytest.mark.parametrize("number", ["0", "3", "4", "x", "1x", "", "-1"])
def test_an_allowed_term_must_be_a_term_of_the_file(
    repo: Path, tmp_path: Path, number: str
) -> None:
    path = tmp_path / "outside" / "terms.txt"
    path.parent.mkdir()
    # Line 3 is a comment and line 4 blank; neither is a term, nor is a line past the end.
    path.write_text("Somebody Private\nacme-corp\n# a note\n\n")
    owner_named(repo)
    done = audit(repo, "--allow-author-term", number, str(path))
    assert done.returncode == 2
    assert "somebody" not in (done.stdout + done.stderr).lower()


def test_the_option_needs_its_number(repo: Path, terms: Path) -> None:
    done = audit(repo, str(terms), "--allow-author-term")
    assert done.returncode == 2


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
    write(repo, "tests/web/test_notifier_pages.py", NTFY_LINE + "\n")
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


# --- fix round 1: what is committed, every version of it, and nothing passes unchecked ---

# Yahoo's words, in pieces, so the audit of this repository does not find them here.
ADJ_CLOSE = "Adj" + " Close"
MARKET_PRICE = "regularMarket" + "Price"
QUOTE_RESPONSE = "quote" + "Response"
CHART = '{"chart": {"res' + 'ult": '


def test_an_uncommitted_change_does_not_hide_a_committed_fault(repo: Path) -> None:
    write(repo, "src/a.py", f"PLACE = '{USERS}someone/a'\n")
    write(repo, "src/b.py", f"PLACE = '{USERS}someone/b'\n")
    commit(repo)
    write(repo, "src/a.py", "PLACE = 'nowhere'\n")
    (repo / "src/b.py").unlink()
    done = audit(repo)
    assert_fails_on(done, 5)
    assert "src/a.py:1 names a home folder" in done.stdout
    assert "src/b.py:1 names a home folder" in done.stdout
    assert "changes that are not committed" in done.stdout


def removed_later(repo: Path, name: str, text: str) -> None:
    """Commit ``text`` as ``name``, then take it out again in the next commit."""
    before = (repo / name).read_text() if (repo / name).exists() else None
    write(repo, name, text)
    commit(repo, "Put it in")
    if before is None:
        (repo / name).unlink()
    else:
        write(repo, name, before)
    commit(repo, "Take it out")


HISTORY_ONLY: list[tuple[int, str, str]] = [
    (5, "docs/run.md", f"Run it from {USERS}someone/stocker.\n"),
    (5, "docs/contact.md", f"Write to someone{AT}gmail.com.\n"),
    (
        6,
        "tests/fixtures/vod.csv",
        f"Date,Open,High,Low,Close,{ADJ_CLOSE},Volume\n2026-11-02,1,1,1,1,1,1\n",
    ),
    (6, "docs/big.txt", "x" * 150_000),
    (7, "README.md", README + "\nI hold 120 XNAS:MSFT.\n"),
    (9, "docs/run.md", f"docker run ghcr.io/greatdane/stocker{LATEST}\n"),
    (9, "scripts/run.sh", "STOCKER_PORT=8080 stocker serve\n"),
]


@pytest.mark.parametrize(
    ("row", "name", "text"), HISTORY_ONLY, ids=[f"row {r} {n}" for r, n, _ in HISTORY_ONLY]
)
def test_a_fault_in_an_old_version_only_fails_its_row(
    repo: Path, row: int, name: str, text: str
) -> None:
    removed_later(repo, name, text)
    done = audit(repo)
    assert_fails_on(done, row)
    assert "no longer in HEAD" in done.stdout


def test_a_term_in_an_old_version_only_fails_row_5(repo: Path, terms: Path) -> None:
    removed_later(repo, "docs/notes.md", "Made for acme-corp.\n")
    done = audit(repo, str(terms))
    assert_fails_on(done, 5)
    assert "term 2 in docs/notes.md:1 in commit" in done.stdout
    assert "acme" not in done.stdout.lower()


def broken_python(tmp_path: Path, how: str) -> str:
    """A python3 that runs the audit's own plumbing but breaks every check, ``how``."""
    real = subprocess.run(
        ["python3", "-c", "import sys; print(sys.executable)"], capture_output=True, text=True
    ).stdout.strip()
    broken = {
        "crashes": 'echo "Traceback: KeyError" >&2; exit 3',
        "says nothing": "exit 1",
        "writes an error": 'echo "something went wrong" >&2; exit 0',
    }[how]
    wrapper = tmp_path / "python3"
    wrapper.write_text(
        f'#!/bin/sh\ncase "$3" in mask|materialise) exec "{real}" "$@" ;; esac\n{broken}\n'
    )
    wrapper.chmod(0o755)
    return str(wrapper)


@pytest.mark.parametrize("how", ["crashes", "says nothing", "writes an error"])
def test_a_check_that_does_not_finish_fails_its_row(repo: Path, tmp_path: Path, how: str) -> None:
    done = subprocess.run(
        ["bash", str(AUDIT)],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHON": broken_python(tmp_path, how)},
    )
    assert failed_rows(done.stdout) >= {2, 3, 5, 6, 7, 8, 9}, done.stdout + done.stderr
    assert 1 not in failed_rows(done.stdout) and 4 not in failed_rows(done.stdout)
    assert done.returncode == 1


def test_what_is_committed_that_cannot_be_read_stops_the_audit(repo: Path, tmp_path: Path) -> None:
    wrapper = tmp_path / "python3"
    wrapper.write_text('#!/bin/sh\necho "no" >&2\nexit 3\n')
    wrapper.chmod(0o755)
    done = subprocess.run(
        ["bash", str(AUDIT)],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHON": str(wrapper)},
    )
    assert done.returncode == 2
    assert "could not be read" in done.stderr


def test_a_byte_that_is_not_utf_8_does_not_skip_a_file(repo: Path) -> None:
    write(repo, "LICENSE", LICENSE.replace("Greatdane", "Someone Else").encode() + b"\xff\n")
    write(repo, "README.md", README.encode() + b"\xff\nI hold 120 XNAS:MSFT.\n")
    commit(repo)
    done = audit(repo)
    assert failed_rows(done.stdout) == {7, 8}, done.stdout + done.stderr


YAHOO_DATA: list[tuple[str, str]] = [
    (
        "tests/fixtures/vod.csv",
        f"Date,Open,High,Low,Close,{ADJ_CLOSE},Volume\n2026-11-02,72.1,73.0,71.9,72.5,72.5,100\n",
    ),
    (
        "tests/fixtures/many.csv",
        "Price,Close,Close\nTicker,AAPL,MSFT\nDate,,\n2026-11-02,230.1,410.2\n",
    ),
    (
        "tests/fixtures/chart.json",
        CHART + '[{"meta": {"symbol": "VOD.L", "' + MARKET_PRICE + '": 72.5}}]}}\n',
    ),
    (
        "src/data/chart.json",
        CHART + '[{"meta": {"symbol": "VOD.L", "' + MARKET_PRICE + '": 72.5}}]}}\n',
    ),
    (
        "tests/fixtures/quotes.jsonl",
        '{"' + QUOTE_RESPONSE + '": {"result": [{"symbol": "AAPL", "price": 230.1}]}}\n',
    ),
    ("tests/fixtures/prices.json", '{"symbol": "AAPL", "close": "230.10"}\n'),
    ("data.tsv", "date\tclose\n2026-11-02\t230.10\n"),
    ("tests/test_x.py", f'ANSWER = {{"{MARKET_PRICE}": 230.1}}\n'),
]


@pytest.mark.parametrize(("name", "text"), YAHOO_DATA, ids=[name for name, _ in YAHOO_DATA])
def test_real_prices_in_any_shape_fail_row_6(repo: Path, name: str, text: str) -> None:
    write(repo, name, text)
    commit(repo)
    assert_fails_on(audit(repo), 6)


def test_made_up_prices_in_a_fixture_pass(repo: Path) -> None:
    write(repo, "tests/fixtures/prices.json", '{"symbol": "DEMO.A", "close": "100.00"}\n')
    write(repo, "tests/fixtures/trades.csv", "symbol,price\nXLON:ZZZA,50.00\n")
    commit(repo)
    assert_passes(audit(repo))


@pytest.mark.parametrize("text", ["", "# only a comment\n\n"], ids=["empty", "comments only"])
def test_a_terms_file_with_no_term_is_refused(repo: Path, tmp_path: Path, text: str) -> None:
    path = tmp_path / "empty-terms.txt"
    path.write_text(text)
    done = audit(repo, str(path))
    assert done.returncode == 2
    assert "holds no term" in done.stderr


GITLEAKS_ALLOW_ALL = "[extend]\nuseDefault = true\n\n[allowlist]\npaths = ['''.*''']\n"


@pytest.mark.skipif(not HAS_GITLEAKS, reason="gitleaks is not on the path")
@pytest.mark.parametrize("where", ["a file in the working folder", "GITLEAKS_CONFIG"])
def test_nothing_outside_what_is_committed_quiets_row_3(
    repo: Path, tmp_path: Path, where: str
) -> None:
    tracked_secret(repo)
    (repo / "config.txt").unlink()
    commit(repo, "Take it out")
    environment = dict(os.environ)
    if where == "GITLEAKS_CONFIG":
        config = tmp_path / "allow-all.toml"
        config.write_text(GITLEAKS_ALLOW_ALL)
        environment["GITLEAKS_CONFIG"] = str(config)
    else:
        write(repo, ".gitleaks.toml", GITLEAKS_ALLOW_ALL)
        write(repo, ".gitleaksignore", "")
    done = subprocess.run(
        ["bash", str(AUDIT)], cwd=repo, capture_output=True, text=True, check=False, env=environment
    )
    assert_fails_on(done, 3)


def test_another_address_beside_an_ntfy_login_is_not_excused(repo: Path) -> None:
    write(
        repo,
        "tests/x/t.py",
        f'SERVER = "https://u:pw{AT}ntfy.sh/t"  # ask someone{AT}gmail.com\n',
    )
    commit(repo)
    done = audit(repo)
    assert_fails_on(done, 5)
    assert "listed" not in done.stdout


def test_a_file_moved_into_an_untracked_folder_fails_row_4(repo: Path) -> None:
    write(repo, "notes.md", "notes\n")
    commit(repo)
    (repo / ".superpowers").mkdir()
    git(repo, "mv", "-f", "notes.md", ".superpowers/notes.md")
    commit(repo, "Move it")
    git(repo, "rm", "--quiet", "-r", "--cached", ".superpowers")
    commit(repo, "Untrack it")
    assert_fails_on(audit(repo), 4)


# R231: the first CI job's lines, word for word, as commit 8e58a8b2e1 had them.
OLD_CI = (
    "            -p 127.0.0.1:{p}:{p} stocker:ci\n"
    "            if curl --fail --silent http://127.0.0.1:{p}/healthz; then\n"
    '          test "$(curl --fail --silent http://127.0.0.1:{p}/healthz)" = '
    """'{{"status":"ok"}}'\n"""
    "          curl --fail --silent --output /dev/null http://127.0.0.1:{p}/\n"
    "          curl --fail --silent --output /dev/null http://127.0.0.1:{p}/static/css/app.css\n"
).format(p="80" + "80")


def test_the_first_ci_jobs_port_lines_are_listed(repo: Path) -> None:
    removed_later(repo, ".github/workflows/ci.yml", OLD_CI)
    done = audit(repo)
    assert_passes(done)
    assert done.stdout.count("(R231: ") == 5


@pytest.mark.parametrize("where", ["in HEAD", "in history only"])
def test_any_other_port_line_in_ci_still_fails(repo: Path, where: str) -> None:
    text = OLD_CI + "          curl --fail http://127.0.0.1:" + "80" + "80/alerts\n"
    if where == "in HEAD":
        write(repo, ".github/workflows/ci.yml", text)
        commit(repo)
    else:
        removed_later(repo, ".github/workflows/ci.yml", text)
    done = audit(repo)
    assert_fails_on(done, 9)
    assert "ci.yml:6" in done.stdout


def fingerprints_of(repo: Path, tmp_path: Path) -> list[str]:
    """What gitleaks calls each finding of the history, as a .gitleaksignore line takes it."""
    report = tmp_path / "found.json"
    subprocess.run(
        [
            *("gitleaks", "git", "--no-banner", "--redact", "--exit-code", "0"),
            *("--log-level", "error", "--report-format", "json"),
            *("--report-path", str(report), "."),
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    found = [finding["Fingerprint"] for finding in json.loads(report.read_text())]
    assert found
    return found


@pytest.mark.skipif(not HAS_GITLEAKS, reason="gitleaks is not on the path")
@pytest.mark.parametrize("where", ["in history only", "in HEAD"])
def test_an_untracked_gitleaksignore_with_the_findings_does_not_quiet_row_3(
    repo: Path, tmp_path: Path, where: str
) -> None:
    tracked_secret(repo)
    if where == "in history only":
        (repo / "config.txt").unlink()
        commit(repo, "Take it out")
    ignored = fingerprints_of(repo, tmp_path)
    # The same findings as a scan of the files alone names them.
    ignored += [line.split(":", 1)[1] for line in ignored]
    write(repo, ".gitleaksignore", "\n".join(ignored) + "\n")
    done = audit(repo)
    assert_fails_on(done, 3)
    assert "in the history: " in done.stdout
    if where == "in HEAD":
        assert "in HEAD's files: " in done.stdout


# --- what the reviews left for later: T16-M6 to M9, and row 6's two shapes ------------------


@pytest.mark.parametrize(
    ("address", "shown"),
    [
        (f"first.last{AT}box.example.org", f"f…{AT}b…"),
        (f"x{AT}example.org", f"x…{AT}e…"),
        ("no-at-sign", "n…"),
        (f"acme-corp{AT}acme-corp.example", f"a…{AT}a…"),
    ],
    ids=["an address", "one letter", "no at sign", "a term"],
)
def test_an_email_that_is_not_the_noreply_address_is_never_printed_in_full(
    repo: Path, terms: Path, address: str, shown: str
) -> None:
    write(repo, "a.txt", "a\n")
    commit(repo, extra=("-c", f"user.email={address}"))
    sha = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"], cwd=repo, capture_output=True, text=True
    ).stdout.strip()
    done = audit(repo, str(terms))
    assert_fails_on(done, 1)
    said = done.stdout + done.stderr
    assert f"is not the noreply address: {shown} (as in commit {sha})" in said
    assert address not in said
    for part in re.split("[@.]", address):
        assert len(part) == 1 or part not in said.replace("noreply", ""), part


def test_each_email_that_is_not_the_noreply_address_is_said_once(repo: Path) -> None:
    for name in ("a.txt", "b.txt"):
        write(repo, name, "a\n")
        commit(repo, extra=("-c", f"user.email=first.last{AT}example.org"))
    write(repo, "c.txt", "a\n")
    commit(repo, extra=("-c", f"user.email=other{AT}example.org"))
    done = audit(repo)
    assert_fails_on(done, 1)
    assert done.stdout.count("is not the noreply address: ") == 2
    assert done.stdout.count(f"f…{AT}e… (as in commit ") == 1
    assert done.stdout.count(f"o…{AT}e… (as in commit ") == 1


def licence_text_in_a_vendor_folder_elsewhere(repo: Path) -> None:
    write(repo, "docs/static/vendor/lib.LICENSE", f"(c) Ann <ann{AT}hotmail.com>\n")
    commit(repo)


def licence_text_in_a_fonts_folder_elsewhere(repo: Path) -> None:
    write(repo, "tests/static/fonts/OFL.txt", f"(c) Bob <bob{AT}fonts.org>\n")
    commit(repo)


def large_file_in_a_fonts_folder_elsewhere(repo: Path) -> None:
    write(repo, "docs/static/fonts/Big.woff2", b"wOF2\x00" + b"x" * 150_000)
    commit(repo)


def large_file_in_a_vendor_folder_elsewhere(repo: Path) -> None:
    write(repo, "src/other/static/vendor/big.min.js", "x" * 150_000)
    commit(repo)


def port_assigned_in_a_script(repo: Path) -> None:
    write(repo, "scripts/run.sh", "PORT=8080 stocker serve\n")
    commit(repo)


def port_exported_under_a_longer_name(repo: Path) -> None:
    write(repo, "scripts/run.sh", 'export HOST_PORT="8080"\n')
    commit(repo)


def port_set_in_a_workflow(repo: Path) -> None:
    write(repo, ".github/workflows/ci.yml", "        env:\n          PORT: 8080\n")
    commit(repo)


def port_given_by_name_in_a_browser_test(repo: Path) -> None:
    write(repo, "tests/browser/test_x.py", "stocker = serve(host, port=8080)\n")
    commit(repo)


def address_with_the_port_and_a_host_from_a_variable(repo: Path) -> None:
    write(repo, "tests/browser/test_x.py", 'page.goto(f"http://{host}:8080/")\n')
    commit(repo)


def address_with_the_port_and_a_shell_variable(repo: Path) -> None:
    write(repo, "scripts/check.sh", 'curl --fail "https://$HOST:8080/healthz"\n')
    commit(repo)


def address_with_the_port_on_a_named_machine(repo: Path) -> None:
    write(repo, "scripts/check.sh", "curl --fail http://nas.local:8080\n")
    commit(repo)


def the_refused_port_named_in_another_file(repo: Path) -> None:
    write(repo, "tests/browser/other.py", "FORBIDDEN_PORT = 8080\n")
    commit(repo)


def real_prices_under_another_key(repo: Path) -> None:
    write(
        repo,
        "tests/fixtures/prices.json",
        '{"symbol": "DEMO.A", "AAPL": {"close": [230.1, 231.4]}}\n',
    )
    commit(repo)


def real_prices_under_another_key_on_a_later_line(repo: Path) -> None:
    write(repo, "tests/fixtures/prices.jsonl", '{"symbol": "DEMO.A"}\n{"VOD.L": [72.5, 72.9]}\n')
    commit(repo)


def real_stocks_in_a_list_beside_a_made_up_one(repo: Path) -> None:
    write(
        repo,
        "tests/fixtures/prices.json",
        '{"symbol": "DEMO.A", "tickers": ["DEMO.B", "MSFT"], "close": [[1.5], [410.2]]}\n',
    )
    commit(repo)


def real_prices_in_a_column_beside_a_made_up_one(repo: Path) -> None:
    write(
        repo,
        "tests/fixtures/closes.csv",
        "date,XLON:ZZZA,MSFT\n2026-11-02,50.00,410.20\n2026-11-03,51.00,411.00\n",
    )
    commit(repo)


def dated_prices_in_a_text_file(repo: Path) -> None:
    write(
        repo,
        "tests/fixtures/prices.txt",
        "2026-11-02 230.10\n2026-11-03 231.40\n2026-11-04 229.80\n",
    )
    commit(repo)


def dated_rows_in_a_dat_file(repo: Path) -> None:
    write(
        repo,
        "tests/fixtures/close.dat",
        "02/11/2026;72.1;73.0;71.9;72.5\n03/11/2026;72.5;73.4;72.0;73.1\n"
        "04/11/2026;73.1;73.2;72.2;72.4\n",
    )
    commit(repo)


def named_prices_in_a_text_file(repo: Path) -> None:
    write(repo, "notes.txt", "AAPL 230.10\nMSFT 410.20\nVOD.L 72.50\n")
    commit(repo)


def named_prices_in_a_text_file_beside_made_up_ones(repo: Path) -> None:
    write(repo, "notes.txt", "DEMO.A,100.00\nDEMO.B,2.00\n7203.T,2950.50\n")
    commit(repo)


def home_folder_in_the_bytes_of_a_picture(repo: Path) -> None:
    write(repo, "docs/shot.png", b"\x89PNG\r\n\x1a\n\x00\x00tEXt" + f"{USERS}someone/x".encode())
    commit(repo)


def planted(name: str, text: str) -> Callable[[Path], None]:
    """A fault that is one file, by what the file is called and holds."""

    def plant(repo: Path) -> None:
        write(repo, name, text)
        commit(repo)

    return plant


# Fix round 1 of G6: the port given as what is used when none is said, or under a name
# written another way.
PORT_BY_DEFAULT: list[tuple[str, str, str]] = [
    ("a shell default", "scripts/run.sh", "PORT=${PORT:-8080}\n"),
    ("a shell default, quoted", "scripts/run.sh", 'PORT="${PORT:-8080}"\n'),
    ("a default that assigns", "scripts/run.sh", ': "${STOCKER_PORT:=8080}"\n'),
    ("a default in a mapping", "scripts/run.sh", 'docker run -p "${HOST_PORT:-8080}:18080" x\n'),
    ("an annotated constant", "tests/browser/x.py", "PORT: int = 8080\n"),
    ("a default argument", "tests/browser/x.py", "def serve(port: int = 8080) -> None:\n"),
    ("an optional argument", "tests/browser/x.py", "def serve(port: int | None = 8080):\n"),
    ("an environment default", "tests/browser/x.py", 'int(os.environ.get("PORT", 8080))\n'),
    ("a getenv default", "tests/browser/x.py", "os.getenv('STOCKER_PORT', '8080')\n"),
    ("the environment set", "tests/browser/x.py", 'os.environ["PORT"] = "8080"\n'),
    ("a camel-case key", ".github/workflows/ci.yml", '"HostPort": "8080"\n'),
    ("a camel-case name", ".github/workflows/ci.yml", "    hostPort: 8080\n"),
    ("the word first", "scripts/run.sh", "port_number=8080\n"),
    ("an attribute", "tests/browser/x.py", "settings.port = 8080\n"),
]


@pytest.mark.parametrize(
    ("name", "text"),
    [(name, text) for _, name, text in PORT_BY_DEFAULT],
    ids=[what for what, _, _ in PORT_BY_DEFAULT],
)
def test_the_port_as_a_default_or_under_another_name_fails_row_9(
    repo: Path, name: str, text: str
) -> None:
    planted(name, text)(repo)
    assert_fails_on(audit(repo), 9)


OPEN, VOLUME = "230.10 231.00 229.50 230.40", "51234567"
# The usual tables of prices, each in a text file: fix round 1 of G6.
PRICE_TABLES: list[tuple[str, str]] = [
    (
        "with a volume",
        "Date Open High Low Close Volume\n"
        + "".join(f"2026-11-0{day} {OPEN} {VOLUME}\n" for day in (2, 3, 4)),
    ),
    ("with a time", "".join(f"2026-11-0{d}T16:00:00Z,{OPEN},{VOLUME}\n" for d in (2, 3, 4))),
    ("whole prices by the day", "2026-11-02 2950\n2026-11-03 2961\n2026-11-04 2948\n"),
    ("a price and a volume", f"AAPL 230.10 {VOLUME}\nMSFT 410.20 {VOLUME}\nVOD.L 72.50 9\n"),
    ("whole prices", "7203.T 2950\n6758.T 13105\n9984.T 8770\n"),
    ("a currency sign", "AAPL $230.10\nMSFT $410.20\nVOD.L £72.50\n"),
    ("small letters", "aapl 230.10\nmsft 410.20\nvod.l 72.50\n"),
    ("small letters beside made-up ones", "demo.a 1.00\ndemo.b 2.00\nmsft 410.20\n"),
]


@pytest.mark.parametrize(
    "text", [text for _, text in PRICE_TABLES], ids=[n for n, _ in PRICE_TABLES]
)
@pytest.mark.parametrize("name", ["tests/fixtures/prices.txt", "notes.dat"])
def test_the_usual_tables_of_prices_in_a_text_file_fail_row_6(
    repo: Path, name: str, text: str
) -> None:
    planted(name, text)(repo)
    assert_fails_on(audit(repo), 6)


def test_two_rows_of_prices_in_a_text_file_are_still_no_table(repo: Path) -> None:
    planted("notes.txt", f"AAPL 230.10 {VOLUME}\n2026-11-02 {OPEN} {VOLUME}\nMSFT 410\n")(repo)
    assert_passes(audit(repo))


def test_made_up_tables_in_the_usual_shapes_pass(repo: Path) -> None:
    write(
        repo, "a.txt", "".join(f"2026-11-0{d} {OPEN} {VOLUME}\n" for d in (2, 3, 4)) + "XLON:ZZZA\n"
    )
    write(repo, "b.dat", f"demo.a $100.00 {VOLUME}\nDEMO.B 2\nXLON:ZZZA 50\n")
    commit(repo)
    assert_passes(audit(repo))


def test_exchange_rates_by_currency_are_no_stocks(repo: Path) -> None:
    write(
        repo,
        "tests/fixtures/rates.json",
        '{"symbol": "DEMO.A", "base": "EUR", "rates": {"USD": 1.1, "GBP": "0.85", "JPY": 163}}\n',
    )
    commit(repo)
    assert_passes(audit(repo))


@pytest.mark.parametrize(
    "text",
    [
        '{"symbol": "DEMO.A", "USD": {"close": [1.1, 1.2]}}\n',
        '{"symbol": "DEMO.A", "GBP": [0.85, 0.86]}\n',
        '{"symbol": "DEMO.A", "rates": {"USD": 1.1, "AAPL": 230.1}}\n',
        '{"symbol": "DEMO.A", "rates": {"XYZ": 1.1}}\n',
    ],
    ids=["rows under a currency", "a list under a currency", "a stock among them", "no currency"],
)
def test_a_currency_is_let_by_only_as_the_key_of_one_rate(repo: Path, text: str) -> None:
    planted("tests/fixtures/rates.json", text)(repo)
    assert_fails_on(audit(repo), 6)


LEFT_FOR_LATER: list[tuple[int, Callable[[Path], None]]] = [
    (5, licence_text_in_a_vendor_folder_elsewhere),
    (5, licence_text_in_a_fonts_folder_elsewhere),
    (5, home_folder_in_the_bytes_of_a_picture),
    (6, large_file_in_a_fonts_folder_elsewhere),
    (6, large_file_in_a_vendor_folder_elsewhere),
    (6, real_prices_under_another_key),
    (6, real_prices_under_another_key_on_a_later_line),
    (6, real_stocks_in_a_list_beside_a_made_up_one),
    (6, real_prices_in_a_column_beside_a_made_up_one),
    (6, dated_prices_in_a_text_file),
    (6, dated_rows_in_a_dat_file),
    (6, named_prices_in_a_text_file),
    (6, named_prices_in_a_text_file_beside_made_up_ones),
    (9, port_assigned_in_a_script),
    (9, port_exported_under_a_longer_name),
    (9, port_set_in_a_workflow),
    (9, port_given_by_name_in_a_browser_test),
    (9, address_with_the_port_and_a_host_from_a_variable),
    (9, address_with_the_port_and_a_shell_variable),
    (9, address_with_the_port_on_a_named_machine),
    (9, the_refused_port_named_in_another_file),
]


@pytest.mark.parametrize(
    ("row", "plant"), LEFT_FOR_LATER, ids=[plant.__name__ for _, plant in LEFT_FOR_LATER]
)
def test_each_fault_left_for_later_fails_its_row_and_no_other(
    repo: Path, row: int, plant: Callable[[Path], None]
) -> None:
    plant(repo)
    assert_fails_on(audit(repo), row)


def large_files_where_the_fonts_and_the_vendored_scripts_are(repo: Path) -> None:
    write(repo, "src/stocker/web/static/fonts/Big.woff2", b"wOF2\x00" + b"x" * 150_000)
    write(repo, "src/stocker/web/static/vendor/big.min.js", "x" * 150_000)
    commit(repo)


def the_port_named_to_be_refused_or_as_a_containers(repo: Path) -> None:
    write(
        repo,
        "scripts/check.sh",
        '[ "$PORT" -ne 8080 ] || refuse "port 8080 is refused: give another."\n'
        '    ports: !override ["127.0.0.1:$PORT:8080"]\n'
        '    [ "$(compose port stocker 8080)" = "127.0.0.1:$PORT" ] || exit 1\n'
        '    docker run -p "127.0.0.1:${HOST_PORT}:8080" -p "$PORT:8080" stocker\n'
        "    PORT=18080 REPORT=8080 stocker serve --port 18080\n",
    )
    write(
        repo,
        "tests/browser/harness.py",
        '"""On a port of its own that is never 8080."""\n'
        "FORBIDDEN_PORT = 8080\n"
        "    offered = iter([8080, 8080, 49200])\n"
        "    assert free_port() != 8080\n"
        "    # http://127.0.0.1:<port>, never 8080.\n"
        '    assert address == "http://127.0.0.1:18080/"\n',
    )
    commit(repo)


def made_up_prices_in_every_shape(repo: Path) -> None:
    write(
        repo,
        "tests/fixtures/prices.json",
        '{"symbol": "DEMO.A", "DEMO.B": {"close": [2.0]}, "tickers": ["DEMO-USD", "ZZZA"],\n'
        ' "currency": "GBP", "close": [100.0]}\n',
    )
    write(repo, "tests/fixtures/closes.csv", "date,XLON:ZZZA,DEMO.B\n2026-11-02,50.00,2.00\n")
    write(
        repo,
        "tests/fixtures/prices.txt",
        "XLON:ZZZA\n2026-11-02 50.00\n2026-11-03 51.00\n2026-11-04 52.00\n",
    )
    write(repo, "tests/fixtures/named.dat", "DEMO.A 100.00\nDEMO.B 2.00\nDEMO-USD 3.00\n")
    commit(repo)


def a_text_file_that_is_no_table_of_prices(repo: Path) -> None:
    write(
        repo,
        "scripts/licences/lib/license.txt",
        "Version 2.0, January 2004\n\n2026-11-02 released 0.1.0\n2026-11-03 released 0.1.1\n"
        "2026-11-04 released 0.2.0\n\nSection 1.1 says so. Section 1.2 says more.\n"
        "MIT 1.0\nTwo rows of numbers are not three:\n2026-11-02 1.5\n2026-11-03 2.5\n",
    )
    commit(repo)


LEFT_FOR_LATER_PASSES: list[Callable[[Path], None]] = [
    large_files_where_the_fonts_and_the_vendored_scripts_are,
    the_port_named_to_be_refused_or_as_a_containers,
    made_up_prices_in_every_shape,
    a_text_file_that_is_no_table_of_prices,
]


@pytest.mark.parametrize(
    "plant", LEFT_FOR_LATER_PASSES, ids=[plant.__name__ for plant in LEFT_FOR_LATER_PASSES]
)
def test_each_exception_left_for_later_still_passes(
    repo: Path, terms: Path, plant: Callable[[Path], None]
) -> None:
    plant(repo)
    assert_passes(audit(repo, str(terms)))


def test_the_port_the_harness_refuses_is_listed_by_file_and_line(repo: Path) -> None:
    write(repo, "tests/browser/harness.py", "HOST = 1\nFORBIDDEN_PORT = 8080\n")
    commit(repo)
    done = audit(repo)
    assert_passes(done)
    assert "listed: tests/browser/harness.py:2 (the port the harness refuses)" in done.stdout


def test_the_real_harness_names_the_refused_port_in_the_line_that_is_listed() -> None:
    assert "\nFORBIDDEN_PORT = 8080\n" in (ROOT / "tests/browser/harness.py").read_text()
