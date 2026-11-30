#!/usr/bin/env bash
# The audit before a first push: says row by row whether the repository holds anything
# that must not be published. Run it from inside the repository:
#
#   scripts/audit.sh [TERMS_FILE]
#
# TERMS_FILE is a private list of words kept outside the repository, one to a line: the
# owner's names, employer, the names of home machines. Blank lines and lines starting
# with # are skipped. A term is never printed: a hit is reported by file and line, or by
# commit, and the term by its line number in the file ("term 3"). Everything the script
# prints passes through the same mask.
#
#    1  every author and committer e-mail is the owner's noreply address; the names are
#       printed for the gate, and a name other than the GitHub handle fails the row
#    2  no commit message has a Co-Authored-By, a Signed-off-by of anyone else, or a
#       "Generated with"
#    3  gitleaks finds nothing in the history, nor in a copy of the tracked files only
#       (folders git ignores are never scanned)
#    4  nothing that stays untracked on purpose is tracked, or ever was
#    5  no home folder, real e-mail address, Tailscale name or private term in a tracked
#       file or a commit message (the private terms also in file names and pictures)
#    6  no file but a test's source over 100 KB unless it is one known to be large; no
#       test fixture with a real ticker; nothing recorded by the live tests is tracked
#    7  the README, docs/*.md, the sample CSV and the pictures show made-up stocks or the
#       README's example tickers only
#    8  LICENSE is MIT with the holder Greatdane; pyproject.toml names no author; the
#       README carries its three notices
#    9  nothing names an image's latest tag; nothing in scripts/, .github/ or
#       tests/browser/ binds or connects to host port 8080; no address under the
#       project's GitHub home that it will not have
#
# Each row prints "row N name: ok" or "row N name: FAILED" on standard output, with what
# it found on the lines under it, indented; the last line is "audit: ok" or
# "audit: FAILED (rows …)". The exit code is 0 only when every row passes, 1 when one
# fails, 2 when the script was not given what it needs. Row 3 needs gitleaks and is
# never skipped: without it the row fails. The script reads the repository and writes
# only in a folder of its own under TMPDIR, which it removes.

set -uo pipefail

HANDLE="Greatdane"
NOREPLY="5075840+Greatdane@users.noreply.github.com"
PYTHON=${PYTHON:-python3}

usage() {
    echo "audit.sh: $1" >&2
    echo "usage: scripts/audit.sh [TERMS_FILE]" >&2
    exit 2
}

[ "$#" -le 1 ] || usage "give at most the terms file"
REPO=$(git rev-parse --show-toplevel 2>/dev/null) || usage "run it from inside the repository"
cd "$REPO" || exit 2

TERMS=${1:-}
if [ -n "$TERMS" ]; then
    [ -f "$TERMS" ] && [ -r "$TERMS" ] || usage "there is no terms file to read where it was given"
    inside=$("$PYTHON" -c '
import os, sys
terms, repo = (os.path.realpath(p) for p in sys.argv[1:3])
print("yes" if terms.startswith(repo + os.sep) else "no")
' "$TERMS" "$REPO")
    [ "$inside" = no ] || usage "the terms file is kept outside the repository, never inside it"
fi

WORK=$(mktemp -d "${TMPDIR:-/tmp}/stocker-audit.XXXXXX") || exit 2
trap 'rm -rf "$WORK"' EXIT
TREE="$WORK/tree"
mkdir "$TREE"

# The work the shell does badly, in one program: each command is named by its first
# word. It runs on the python3 of the machine, so it keeps to what Python 3.9 has.
read -r -d '' HELPER <<'PY'
import json, os, re, sys

def terms_of(path):
    """(number, term) for each line that is a term; the number is its line in the file."""
    found = []
    if not path:
        return found
    with open(path, encoding="utf-8", errors="replace") as file:
        for number, line in enumerate(file, 1):
            term = line.strip()
            if term and not term.startswith("#"):
                found.append((number, term))
    return found

def mask():
    terms = sorted(terms_of(sys.argv[2]), key=lambda pair: -len(pair[1]))
    for line in sys.stdin.buffer:
        text = line.decode("utf-8", errors="replace")
        for number, term in terms:
            text = re.sub(re.escape(term), "[term %d]" % number, text, flags=re.IGNORECASE)
        sys.stdout.write(text)
        sys.stdout.flush()

def tracked(tree, listing):
    with open(listing, "rb") as file:
        names = [n.decode("utf-8", "surrogateescape") for n in file.read().split(b"\0") if n]
    return [n for n in names if os.path.isfile(os.path.join(tree, n))]

# Quoted words that tests/test_docs.py and scripts/screenshots.py look for in a page;
# they are the check, not a place on this machine.
CHECK_STRINGS = {
    "tests/test_docs.py": [b'"/User' + b's/"', b'"/hom' + b'e/"'],
    "scripts/screenshots.py": [b'"/User' + b's/"', b'"/hom' + b'e/"'],
}

def term_hits():
    _, _, terms_path, tree, listing, messages = sys.argv
    terms = terms_of(terms_path)
    hits = 0
    for name in tracked(tree, listing):
        lowered_name = name.lower()
        for number, term in terms:
            if term.lower() in lowered_name:
                print("term %d in the name of %s" % (number, name))
                hits += 1
        with open(os.path.join(tree, name), "rb") as file:
            data = file.read()
        for skip in CHECK_STRINGS.get(name, []):
            data = data.replace(skip, b"")
        lowered = data.lower()
        for number, term in terms:
            needle = term.lower().encode("utf-8")
            start = lowered.find(needle)
            lines = []
            while start != -1:
                lines.append(lowered.count(b"\n", 0, start) + 1)
                start = lowered.find(needle, start + 1)
            for line in sorted(set(lines)):
                print("term %d in %s:%d" % (number, name, line))
                hits += 1
    with open(messages, "rb") as file:
        commits = file.read().decode("utf-8", "replace").split("\0")
    for entry in commits:
        if not entry.strip():
            continue
        sha, _, body = entry.strip("\n").partition("\n")
        for number, term in terms:
            if term.lower() in body.lower():
                print("term %d in the message of commit %s" % (number, sha))
                hits += 1
    sys.exit(1 if hits else 0)

def leaks():
    report, prefix = sys.argv[2], sys.argv[3]
    try:
        with open(report, encoding="utf-8") as file:
            findings = json.load(file)
    except (OSError, ValueError):
        print("gitleaks wrote no report it could be read from")
        sys.exit(1)
    for finding in findings:
        name = finding.get("File", "")
        if prefix and name.startswith(prefix):
            name = name[len(prefix):].lstrip("/")
        commit = finding.get("Commit", "")[:12]
        where = "%s:%s" % (name, finding.get("StartLine", "?"))
        rule = finding.get("RuleID", "a rule")
        print("%s (%s%s)" % (where, rule, ", commit " + commit if commit else ""))
    sys.exit(1 if findings else 0)

def commits():
    with open(sys.argv[2], "rb") as file:
        records = file.read().decode("utf-8", "replace").split("\0")
    for record in records:
        sha, _, body = record.strip("\n").partition("\n")
        if sha:
            yield sha, body

def messages_2():
    noreply = sys.argv[3]
    for sha, body in commits():
        for line in body.splitlines():
            lower = line.lower()
            if "co-authored-by" in lower:
                print("commit %s has a Co-Authored-By line" % sha)
            if "generated with" in lower:
                print("commit %s says \"Generated with\"" % sha)
            if "signed-off-by" in lower and noreply not in line:
                print("commit %s is signed off by someone else" % sha)

def messages_5():
    noreply, home, tail, email, made_up_domain = sys.argv[3:8]
    for sha, body in commits():
        if re.search(home, body):
            print("the message of commit %s names a home folder" % sha)
        if re.search(tail, body, flags=re.I):
            print("the message of commit %s names a Tailscale machine" % sha)
        for address in re.findall(email, body):
            if address != noreply and not re.search(made_up_domain, address, flags=re.I):
                print("the message of commit %s holds an e-mail address that is not made up" % sha)
                break

SYMBOL = re.compile(r"\b([A-Z]{2,8}):([A-Z0-9][A-Z0-9.^=_-]*[A-Z0-9]|[A-Z0-9])")

def made_up(ticker):
    return ticker.startswith(("DEMO.", "DEMO-", "ZZZ")) or ticker in ("DEMO",)

def proof_tickers(tree):
    path = os.path.join(tree, "tests/live/proof_tickers.py")
    known = set()
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as file:
            text = file.read()
        for canonical, yahoo in re.findall(r'(?:_share|ProofTicker)\(\s*"([^"]+)",\s*"([^"]+)"', text):
            known.update({canonical, canonical.split(":", 1)[-1], yahoo})
    return known

def fixture_symbols(path):
    with open(path, encoding="utf-8", errors="replace") as file:
        text = file.read()
    found = {"%s:%s" % pair for pair in SYMBOL.findall(text)}
    found.update(re.findall(r'"(?:symbol|ticker|yahoo)"\s*:\s*"([^"]+)"', text, flags=re.I))
    if path.endswith(".csv"):
        rows = [row.split(",") for row in text.splitlines() if row.strip()]
        if rows:
            header = [cell.strip().lower() for cell in rows[0]]
            for column in ("symbol", "ticker"):
                if column in header:
                    at = header.index(column)
                    found.update(row[at].strip() for row in rows[1:] if len(row) > at)
    return {symbol for symbol in found if symbol}

def fixtures():
    _, _, tree, listing = sys.argv
    known = proof_tickers(tree)
    bad = 0
    for name in tracked(tree, listing):
        if not (name.startswith("tests/") and name.endswith((".json", ".csv"))):
            continue
        for symbol in sorted(fixture_symbols(os.path.join(tree, name))):
            ticker = symbol.split(":", 1)[-1]
            if not (made_up(ticker) or symbol in known or ticker in known):
                print("%s names %s, which is neither made up nor in the proof's list" % (name, symbol))
                bad += 1
    sys.exit(1 if bad else 0)

# The tickers the README uses to show how an instrument is written ("An instrument is
# written as …") and in its command examples; nothing else real, and none in the sample.
EXAMPLES = {
    "XTKS:7203", "XLON:VOD", "CRYPTO:BTC-USD", "FX:GBPJPY", "INDEX:FTSE", "FUND:VFIAX",
    "YFINANCE:VOD.L", "XNAS:TSLA", "XNAS:AAPL", "XETR:SAP",
}

def portfolio():
    _, _, tree, listing = sys.argv
    names = tracked(tree, listing)
    bad = 0
    sample = "src/stocker/web/static/sample-trades.csv"
    shown = [n for n in names if n == "README.md" or re.fullmatch(r"docs/[^/]+\.md", n)]
    for name in shown + ([sample] if sample in names else []):
        with open(os.path.join(tree, name), encoding="utf-8", errors="replace") as file:
            for number, line in enumerate(file, 1):
                for exchange, ticker in SYMBOL.findall(line):
                    symbol = "%s:%s" % (exchange, ticker.rstrip("."))
                    allowed = made_up(ticker) or (name != sample and symbol in EXAMPLES)
                    if not allowed:
                        print("%s:%d names %s" % (name, number, symbol))
                        bad += 1
    pictures = [n for n in names if n.startswith("docs/screenshots/") and n.endswith(".png")]
    if pictures:
        def read(name):
            path = os.path.join(tree, name)
            return open(path, encoding="utf-8").read() if os.path.isfile(path) else ""
        if "start_stocker" not in read("scripts/screenshots.py"):
            print("the pictures are not taken by scripts/screenshots.py on the harness's stocker")
            bad += 1
        if '"STOCKER_PROVIDER": "fake"' not in read("tests/browser/harness.py"):
            print("tests/browser/harness.py does not start its stocker on the made-up prices")
            bad += 1
    sys.exit(1 if bad else 0)

NOTICES = [
    "Prices come from Yahoo Finance through the unofficial yfinance library. They are for "
    "your personal use, may be delayed or wrong, and you are responsible for how you use "
    "them. stocker ships no market data.",
    "stocker is not financial or tax advice and never places trades.",
    "never expose the port to the internet",
]

def licence():
    _, _, tree, handle = sys.argv
    bad = 0
    def read(name):
        path = os.path.join(tree, name)
        return open(path, encoding="utf-8").read() if os.path.isfile(path) else None
    text = read("LICENSE")
    if text is None or text.splitlines()[:1] != ["MIT License"]:
        print("LICENSE is not the MIT licence")
        bad += 1
    if text is not None:
        holders = re.findall(r"^Copyright \(c\) [0-9]{4}(?:-[0-9]{4})? (.+)$", text, flags=re.M)
        if holders != [handle]:
            print("LICENSE does not name %s, and only %s, as the holder" % (handle, handle))
            bad += 1
    project = read("pyproject.toml") or ""
    if re.search(r"^\s*(authors|maintainers)\s*=", project, flags=re.M):
        print("pyproject.toml names an author or maintainer")
        bad += 1
    if re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", project):
        print("pyproject.toml holds an e-mail address")
        bad += 1
    readme = " ".join((read("README.md") or "").split())
    for notice in NOTICES:
        if notice not in readme:
            print("the README does not say: %s" % notice)
            bad += 1
    sys.exit(1 if bad else 0)

def addresses():
    _, _, tree, listing = sys.argv
    names = tracked(tree, listing)
    folders = {n.rsplit("/", i)[0] + "/" for n in names for i in range(1, n.count("/") + 1)}
    home = re.compile(r"github\.com/greatdane/stocker([A-Za-z0-9._/~#?=&-]*)", re.I)
    raw = re.compile(r"raw\.githubusercontent\.com/greatdane/stocker/([A-Za-z0-9._/~-]*)", re.I)
    allowed = re.compile(r"(|/|\.git|/(issues|releases)(/[A-Za-z0-9._/~#?=&-]*)?|/pkgs/container/stocker)")
    bad = 0
    for name in names:
        with open(os.path.join(tree, name), "rb") as file:
            data = file.read()
        if b"\0" in data[:8000]:
            continue
        for number, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
            for rest in home.findall(line):
                rest = rest.rstrip(".")
                blob = re.fullmatch(r"/(blob|tree)/main/(.+)", rest)
                if blob:
                    ok = blob.group(2) in names or blob.group(2).rstrip("/") + "/" in folders
                else:
                    ok = allowed.fullmatch(rest) is not None
                if not ok:
                    print("%s:%d names an address the repository will not have" % (name, number))
                    bad += 1
            for path in raw.findall(line):
                path = path.rstrip(".")
                file_path = path[len("main/"):] if path.startswith("main/") else None
                ok = file_path is not None and (file_path in names or file_path in folders)
                if not ok:
                    print("%s:%d names a raw file the repository will not have" % (name, number))
                    bad += 1
    sys.exit(1 if bad else 0)

COMMANDS = {
    "mask": mask, "terms": term_hits, "leaks": leaks, "fixtures": fixtures,
    "portfolio": portfolio, "licence": licence, "addresses": addresses,
    "messages-2": messages_2, "messages-5": messages_5,
}
COMMANDS[sys.argv[1]]()
PY

helper() {
    "$PYTHON" -c "$HELPER" "$@"
}

# --- rows -----------------------------------------------------------------------------

ROW_NAME=""
ROW_BAD=0
ROW_LINES=()
FAILED_ROWS=()

begin() {
    ROW_NAME=$1
    ROW_BAD=0
    ROW_LINES=()
}

bad() {
    ROW_BAD=1
    ROW_LINES+=("  $1")
}

say() {
    ROW_LINES+=("  $1")
}

# Each line a command printed, as a finding.
bad_lines() {
    local line
    while IFS= read -r line; do
        [ -n "$line" ] && bad "$line"
    done
}

end() {
    if [ "$ROW_BAD" = 0 ]; then
        echo "row $ROW_NAME: ok"
    else
        echo "row $ROW_NAME: FAILED"
        FAILED_ROWS+=("${ROW_NAME%% *}")
    fi
    [ "${#ROW_LINES[@]}" = 0 ] || printf '%s\n' "${ROW_LINES[@]}"
}

# grep over the tracked files, as "path:line:match" with -o, from the copy of the tree.
grep_tracked() {
    (cd "$TREE" && xargs -0 grep -H -n "$@" /dev/null <"$WORK/files" 2>/dev/null) || true
}

# The tracked files, copied as they are now: the tree rows 3 and 5 to 9 read.
git ls-files -z >"$WORK/files"
rsync -a --from0 --ignore-missing-args --files-from="$WORK/files" ./ "$TREE/" 2>/dev/null ||
    echo "audit: the tracked files could not all be copied" >&2
git log --all --format='%h%n%B%x00' >"$WORK/messages"

row1() {
    begin "1 authors"
    local name email
    while IFS=$'\t' read -r name email; do
        [ "$email" = "$NOREPLY" ] || bad "an author or committer e-mail is not the noreply address: $email"
    done < <(git log --all --format='%an%x09%ae%n%cn%x09%ce' | sort -u)
    while IFS= read -r name; do
        say "author or committer name: $name"
        [ "$name" = "$HANDLE" ] || bad "the name above is not the GitHub handle $HANDLE (open question 1)"
    done < <(git log --all --format='%an%n%cn' | sort -u)
    end
}

row2() {
    begin "2 commit messages"
    bad_lines < <(helper messages-2 "$WORK/messages" "$NOREPLY")
    end
}

row3() {
    begin "3 secrets"
    if ! command -v gitleaks >/dev/null 2>&1; then
        bad "gitleaks is not on the path, and this row is never skipped"
    else
        gitleaks git --no-banner --redact --log-level error --exit-code 0 \
            --report-format json --report-path "$WORK/history.json" . >/dev/null 2>&1
        bad_lines < <(helper leaks "$WORK/history.json" "" | sed 's/^/in the history: /')
        gitleaks dir --no-banner --redact --log-level error --exit-code 0 \
            --report-format json --report-path "$WORK/tree.json" "$TREE" >/dev/null 2>&1
        bad_lines < <(helper leaks "$WORK/tree.json" "$TREE" | sed 's/^/in the tracked files: /')
        say "gitleaks scanned the history and the tracked files; ignored folders are not scanned"
    fi
    end
}

UNTRACKED='^(docs/superpowers|\.superpowers|\.claude|\.playwright-mcp|data)/|(^|/)PLAN\.md$|(^|/)\.env[^/]*$|\.db$'

row4() {
    begin "4 untracked on purpose"
    bad_lines < <(git -c core.quotepath=off ls-files | grep -E "$UNTRACKED" | sed 's/^/tracked: /')
    bad_lines < <(git -c core.quotepath=off log --all --diff-filter=A --name-only --format= |
        sort -u | grep -E "$UNTRACKED" | sed 's/^/added in the history: /')
    end
}

EMAIL='[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}'
MADE_UP='@([A-Za-z0-9-]+\.)*example(\.(com|org|net))?$'
# Written with a bracket so this file does not hold the words it looks for.
HOME_FOLDER='/User[s]/[A-Za-z0-9._-]|/hom[e]/[A-Za-z0-9._-]|[A-Za-z]:\\User[s]\\[A-Za-z0-9]'
TAILSCALE='[A-Za-z0-9-]\.ts\.net([^A-Za-z0-9-]|$)|tailscale\.net'
LICENCE_TEXTS='^THIRD_PARTY_LICENSES$|^scripts/licences/|(^|/)static/vendor/[^/]*(LICENSE|NOTICE)[^/]*$|(^|/)static/fonts/[^/]*\.txt$|^uv\.lock$'

# The addresses found in what is passed on standard input as "where:match", less the
# made-up ones and the owner's own.
real_addresses() {
    local where match
    while IFS= read -r line; do
        match=${line##*:}
        where=${line%:*}
        printf '%s\n' "$match" | grep -q -i -E "$MADE_UP" && continue
        [ "$match" = "$NOREPLY" ] && continue
        printf '%s\n' "$where"
    done
}

row5() {
    begin "5 personal details"
    bad_lines < <(grep_tracked -I -E "$HOME_FOLDER" | cut -d: -f1,2 | sed 's/$/ names a home folder/')
    bad_lines < <(grep_tracked -I -i -E "$TAILSCALE" | cut -d: -f1,2 |
        sed 's/$/ names a Tailscale machine/')

    local line path number
    grep_tracked -I -o -E "$EMAIL" >"$WORK/addresses"
    : >"$WORK/kept"
    while IFS= read -r line; do
        path=${line%%:*}
        number=$(printf '%s' "$line" | cut -d: -f2)
        printf '%s\n' "$path" | grep -q -E "$LICENCE_TEXTS" && continue
        # The userinfo of an ntfy address in a test is a made-up login, not someone's e-mail.
        if [ "${path#tests/}" != "$path" ] &&
            sed -n "${number}p" "$TREE/$path" | grep -q -E '://[^/@ ]+:[^/@ ]+@ntfy\.sh'; then
            say "listed: $path:$number (the userinfo of an ntfy address)"
            continue
        fi
        printf '%s\n' "$line" >>"$WORK/kept"
    done <"$WORK/addresses"
    bad_lines < <(real_addresses <"$WORK/kept" | sort -u |
        sed 's/$/ holds an e-mail address that is not made up/')

    bad_lines < <(helper messages-5 "$WORK/messages" "$NOREPLY" "$HOME_FOLDER" "$TAILSCALE" \
        "$EMAIL" "$MADE_UP")

    if [ -n "$TERMS" ]; then
        bad_lines < <(helper terms "$TERMS" "$TREE" "$WORK/files" "$WORK/messages")
    else
        say "no terms file was given, so no private term was looked for"
    fi
    end
}

LARGE_ALLOWED='\.py$|^uv\.lock$|^THIRD_PARTY_LICENSES$|(^|/)static/fonts/|(^|/)static/vendor/|^docs/screenshots/[^/]+\.png$|^unraid/[^/]+\.png$'

row6() {
    begin "6 no source's data"
    local path size
    while IFS= read -r -d '' path; do
        [ -f "$TREE/$path" ] || continue
        printf '%s\n' "$path" | grep -q -E "$LARGE_ALLOWED" && continue
        size=$(wc -c <"$TREE/$path" | tr -d ' ')
        [ "$size" -le 102400 ] || bad "$path is $size bytes, over 100 KB"
    done <"$WORK/files"
    bad_lines < <(helper fixtures "$TREE" "$WORK/files")
    bad_lines < <(git -c core.quotepath=off ls-files tests/live | grep -v -E '\.py$' |
        sed 's/$/ is tracked, and the live tests record nothing/')
    end
}

row7() {
    begin "7 no real portfolio"
    bad_lines < <(helper portfolio "$TREE" "$WORK/files")
    end
}

row8() {
    begin "8 licence and notices"
    bad_lines < <(helper licence "$TREE" "$HANDLE")
    end
}

# Lines that name what row 9 looks for and are a test of it, by file and their text.
# The tag and the port are written in pieces, so this file does not name them itself.
LATEST=":""latest"
LISTED_9='tests/test_docs.py:    assert "@LATEST@" not in readme
tests/test_packaging.py:        assert "@LATEST@" not in (ROOT / name).read_text(), name
tests/test_release.py:        {"IMAGE": "127.0.0.1:5055/greatdane/stocker@LATEST@"},
tests/browser/test_browser_every_page.py:        next(start_stocker(tmp_path / "data", STOCKER_PORT="80@80"))'
LISTED_9=${LISTED_9//@LATEST@/$LATEST}
LISTED_9=${LISTED_9//80@80/8080}

# Host port 8080 bound or asked for: never a header, a default or a container's port.
PORT_8080='STOCKER_PORT["'"'"']?[[:space:]]*[=:][[:space:]]*["'"'"']?8080([^0-9]|$)|--port[= ]+["'"'"']?8080([^0-9]|$)|(127\.0\.0\.1|localhost|0\.0\.0\.0):8080([^0-9]|$)|(^|[^0-9.:A-Za-z_])8080:[0-9]'

# Whether "path:line:text" is one of LISTED_9; says so when it is.
listed_9() {
    local path=${1%%:*} rest=${1#*:}
    local text=${rest#*:}
    printf '%s\n' "$LISTED_9" | grep -q -x -F "$path:$text"
}

row9() {
    begin "9 nothing points home"
    local line
    while IFS= read -r line; do
        if listed_9 "$line"; then
            say "listed: $(printf '%s' "$line" | cut -d: -f1,2) (a test of it)"
        else
            bad "$(printf '%s' "$line" | cut -d: -f1,2) names an image's latest tag"
        fi
    done < <(grep_tracked -I -F "$LATEST")
    while IFS= read -r line; do
        case "$line" in scripts/* | .github/* | tests/browser/*) ;; *) continue ;; esac
        if listed_9 "$line"; then
            say "listed: $(printf '%s' "$line" | cut -d: -f1,2) (a test of it)"
        else
            bad "$(printf '%s' "$line" | cut -d: -f1,2) binds or connects to host port 8080"
        fi
    done < <(grep_tracked -I -E "$PORT_8080")
    bad_lines < <(helper addresses "$TREE" "$WORK/files")
    end
}

main() {
    if [ -z "$TERMS" ]; then
        echo "audit: no terms file given; row 5 looks for no private term"
    fi
    row1
    row2
    row3
    row4
    row5
    row6
    row7
    row8
    row9
    if [ "${#FAILED_ROWS[@]}" = 0 ]; then
        echo "audit: ok"
        return 0
    fi
    echo "audit: FAILED (rows ${FAILED_ROWS[*]})"
    return 1
}

main 2>&1 | helper mask "$TERMS"
exit "${PIPESTATUS[0]}"
