#!/usr/bin/env bash
# The audit before a first push: says row by row whether the repository holds anything
# that must not be published. Run it from inside the repository:
#
#   scripts/audit.sh [--allow-author-term N]... [TERMS_FILE]
#
# What is audited is what is committed, never the working folder: the tree of HEAD, and
# every version of every file in every commit of every branch and tag. A fault in a
# file's old version is reported with the commit it is in. Uncommitted changes are not
# audited, and the first lines say so when there are any.
#
# TERMS_FILE is a private list of words kept outside the repository, one to a line: the
# owner's names, employer, the names of home machines. Blank lines and lines starting
# with # are skipped; a file with no term in it is refused. A term is never printed: a
# hit is reported by file and line, or by commit, and the term by its line number in
# the file ("term 3"). Everything the script prints passes through the same mask.
#
# --allow-author-term N accepts, in row 1, an author or committer name that is exactly
# term N of the terms file (N is its line number, as above), besides the GitHub handle:
# the owner chose to keep their own name on the commits [R232]. The name stays in the
# private file only; it is printed as "[term N]", like every term. It may be given more
# than once, needs the terms file, and N must be the line of a term.
#
#    1  every author and committer e-mail is the owner's noreply address (another is
#       never printed in full: its first letters, and a commit that has it); the names
#       are printed for the gate, and a name other than the GitHub handle, or a term
#       allowed by --allow-author-term, fails the row
#    2  no commit message has a Co-Authored-By, a Signed-off-by of anyone else, or a
#       "Generated with"
#    3  gitleaks finds nothing in the history (a mirror of every ref), nor in HEAD's
#       files, under the default rules or the repository's own committed config and
#       .gitleaksignore: nothing in the working folder or the environment changes what
#       it looks for
#    4  nothing that stays untracked on purpose is tracked, or ever was
#    5  no home folder, real e-mail address, Tailscale name or private term in any
#       version of any file or in a commit message (the private terms also in file
#       names, and they, a home folder and a Tailscale name in the bytes of pictures)
#    6  no file but a source file over 100 KB unless it is one known to be large; no
#       data file (JSON, JSON lines, CSV, TSV) but a few named ones unless every stock
#       it names, as a value, a key or a column, is made up; no rows of prices in a
#       text file (.txt, .dat) unless the stocks it names are; no Yahoo answer's shape
#       outside named files; nothing recorded by the live tests
#    7  the README, docs/*.md, the sample CSV and the pictures show made-up stocks or the
#       README's example tickers only
#    8  LICENSE is MIT with the holder Greatdane; pyproject.toml names no author; the
#       README carries its three notices
#    9  nothing names an image's latest tag; nothing in scripts/, .github/ or
#       tests/browser/ binds or connects to host port 8080, or sets a port by name to
#       it; no address under the project's GitHub home that it will not have
#
# Each row prints "row N name: ok" or "row N name: FAILED" on standard output, with what
# it found on the lines under it, indented; the last line is "audit: ok" or
# "audit: FAILED (rows …)". The exit code is 0 only when every row passes, 1 when one
# fails, 2 when the script was not given what it needs or could not read what was
# committed. A check that does not finish fails its row: nothing passes unchecked. Row 3
# needs gitleaks and is never skipped: without it the row fails. The script reads the
# repository and writes only in a folder of its own under TMPDIR, which it removes.

set -uo pipefail

HANDLE="Greatdane"
NOREPLY="5075840+Greatdane@users.noreply.github.com"
PYTHON=${PYTHON:-python3}

usage() {
    echo "audit.sh: $1" >&2
    echo "usage: scripts/audit.sh [--allow-author-term N]... [TERMS_FILE]" >&2
    exit 2
}

ALLOW_NUMBERS=()
while [ "$#" -gt 0 ]; do
    case "$1" in
        --allow-author-term)
            [ "$#" -ge 2 ] || usage "--allow-author-term needs the number of a term"
            [[ "$2" =~ ^[1-9][0-9]*$ ]] || usage "--allow-author-term takes the line number of a term"
            ALLOW_NUMBERS+=("$2")
            shift 2
            ;;
        --) shift; break ;;
        -*) usage "there is no option $1" ;;
        *) break ;;
    esac
done
[ "$#" -le 1 ] || usage "give at most the terms file"
REPO=$(git rev-parse --show-toplevel 2>/dev/null) || usage "run it from inside the repository"
cd "$REPO" || exit 2
git rev-parse --verify --quiet HEAD >/dev/null || usage "there is no commit to audit"

TERMS=${1:-}
if [ -n "$TERMS" ]; then
    [ -f "$TERMS" ] && [ -r "$TERMS" ] || usage "there is no terms file to read where it was given"
    inside=$("$PYTHON" -c '
import os, sys
terms, repo = (os.path.realpath(p) for p in sys.argv[1:3])
print("yes" if terms.startswith(repo + os.sep) else "no")
' "$TERMS" "$REPO") || usage "the terms file's place could not be read"
    [ "$inside" = no ] || usage "the terms file is kept outside the repository, never inside it"
    grep -q -v -E '^[[:space:]]*(#|$)' "$TERMS" ||
        usage "the terms file holds no term, so nothing private would be looked for"
fi
[ "${#ALLOW_NUMBERS[@]}" = 0 ] || [ -n "$TERMS" ] ||
    usage "--allow-author-term names a term of the terms file, and no terms file was given"

WORK=$(mktemp -d "${TMPDIR:-/tmp}/stocker-audit.XXXXXX") || exit 2
trap 'rm -rf "$WORK"' EXIT

# The work the shell does badly, in one program: each command is named by its first
# word. It runs on the python3 of the machine, so it keeps to what Python 3.9 has.
# A command exits 0 when it found nothing, 1 when it printed what it found, and 3 when
# it could not finish; a line it prints that starts "listed: " is a known exception.
read -r -d '' HELPER <<'PY'
import json, os, re, subprocess, sys

sys.stdout.reconfigure(errors="replace")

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

# --- what is committed ---------------------------------------------------------------

def git(*arguments):
    return subprocess.run(["git", *arguments], check=True, capture_output=True).stdout

def tree_of(commit):
    """(path, blob, mode) of every file in a commit's tree; links are blobs as well."""
    files = []
    for entry in git("ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0"):
        if not entry:
            continue
        info, _, path = entry.partition(b"\t")
        mode, kind, sha = info.split(b" ")
        if kind == b"blob":
            files.append((os.fsdecode(path), sha.decode(), mode.decode()))
    return files

def materialise():
    """Write every blob of every commit to WORK/blobs, HEAD's files to WORK/tree as plain
    files (a link as the text it points to), and WORK/index.json listing each version of
    a file once: its path, its blob, the earliest commit that has it, and whether HEAD
    has it."""
    work = sys.argv[2]
    head = git("rev-parse", "HEAD").decode().strip()
    commits = git("rev-list", "--all", "--reverse").decode().split()
    if head not in commits:
        commits.append(head)
    versions = {}
    trees = {}
    for commit in commits:
        tree = git("rev-parse", commit + "^{tree}").decode().strip()
        if tree not in trees:
            trees[tree] = tree_of(tree)
        for path, sha, _ in trees[tree]:
            versions.setdefault((path, sha), commit)
    head_files = tree_of(head)
    in_head = {(path, sha) for path, sha, _ in head_files}
    blobs = sorted({sha for _, sha in versions})
    os.makedirs(os.path.join(work, "blobs"))
    batch = subprocess.run(
        ["git", "cat-file", "--batch"],
        input=("\n".join(blobs) + "\n").encode(),
        check=True,
        capture_output=True,
    ).stdout
    at = 0
    for sha in blobs:
        end = batch.index(b"\n", at)
        header = batch[at:end].split(b" ")
        if header[0].decode() != sha or header[1] != b"blob":
            raise RuntimeError("git cat-file answered out of order")
        size = int(header[2])
        with open(os.path.join(work, "blobs", sha), "wb") as file:
            file.write(batch[end + 1 : end + 1 + size])
        at = end + 1 + size + 1
    tree_dir = os.path.join(work, "tree")
    for path, sha, _ in head_files:
        target = os.path.join(tree_dir, path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(os.path.join(work, "blobs", sha), "rb") as source, open(target, "wb") as out:
            out.write(source.read())
    index = [
        {"path": path, "sha": sha, "commit": commit, "head": (path, sha) in in_head}
        for (path, sha), commit in sorted(versions.items())
    ]
    with open(os.path.join(work, "index.json"), "w", encoding="utf-8") as file:
        json.dump({"head": head, "versions": index}, file)

def load(work):
    with open(os.path.join(work, "index.json"), encoding="utf-8") as file:
        return json.load(file)

def versions(work):
    """Each version of each file, once: (path, its bytes, where) where ``where`` is ""
    for a version HEAD has and " in commit X, no longer in HEAD" for an old one."""
    for version in load(work)["versions"]:
        with open(os.path.join(work, "blobs", version["sha"]), "rb") as file:
            data = file.read()
        where = "" if version["head"] else " in commit %s, no longer in HEAD" % version["commit"][:10]
        yield version["path"], data, where

def head_names(work):
    return {v["path"] for v in load(work)["versions"] if v["head"]}

def is_text(data):
    return b"\0" not in data[:8000]

def lines_of(data):
    return data.decode("utf-8", errors="replace").splitlines()

def finish(found):
    sys.exit(1 if found else 0)

# --- rows 2 and 5: commit messages -----------------------------------------------------

def commits():
    with open(sys.argv[2], "rb") as file:
        records = file.read().decode("utf-8", "replace").split("\0")
    for record in records:
        sha, _, body = record.strip("\n").partition("\n")
        if sha:
            yield sha, body

def messages_2():
    noreply = sys.argv[3]
    found = 0
    for sha, body in commits():
        for line in body.splitlines():
            lower = line.lower()
            if "co-authored-by" in lower:
                print("commit %s has a Co-Authored-By line" % sha)
                found += 1
            if "generated with" in lower:
                print("commit %s says \"Generated with\"" % sha)
                found += 1
            if "signed-off-by" in lower and noreply not in line:
                print("commit %s is signed off by someone else" % sha)
                found += 1
    finish(found)

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
MADE_UP_DOMAIN = re.compile(r"@([A-Za-z0-9-]+\.)*example(\.(com|org|net))?$", re.I)
# Written with a bracket so this file does not hold the words it looks for.
HOME_FOLDER = re.compile(r"/User[s]/[A-Za-z0-9._-]|/hom[e]/[A-Za-z0-9._-]|[A-Za-z]:\\User[s]\\[A-Za-z0-9]")
TAILSCALE = re.compile(r"[A-Za-z0-9-]\.ts\.net([^A-Za-z0-9-]|$)|tailscale\.net", re.I)

def real_address(address, noreply):
    return address != noreply and not MADE_UP_DOMAIN.search(address)

def messages_5():
    noreply = sys.argv[3]
    found = 0
    for sha, body in commits():
        if HOME_FOLDER.search(body):
            print("the message of commit %s names a home folder" % sha)
            found += 1
        if TAILSCALE.search(body):
            print("the message of commit %s names a Tailscale machine" % sha)
            found += 1
        if any(real_address(a, noreply) for a in EMAIL.findall(body)):
            print("the message of commit %s holds an e-mail address that is not made up" % sha)
            found += 1
    finish(found)

# --- row 3 -------------------------------------------------------------------------------

def leaks():
    report, prefix = sys.argv[2], sys.argv[3]
    with open(report, encoding="utf-8") as file:
        findings = json.load(file)
    for finding in findings:
        name = finding.get("File", "")
        if prefix and name.startswith(prefix):
            name = name[len(prefix):].lstrip("/")
        commit = finding.get("Commit", "")[:12]
        where = "%s:%s" % (name, finding.get("StartLine", "?"))
        rule = finding.get("RuleID", "a rule")
        print("%s (%s%s)" % (where, rule, ", commit " + commit if commit else ""))
    finish(findings)

# --- row 5: personal details in files ----------------------------------------------------

# The licence texts carry their authors' addresses word for word [R215].
# Where the fonts and the vendored scripts are, and nowhere else of the same name.
STATIC = "src/stocker/web/static"
LICENCE_TEXTS = re.compile(
    r"^THIRD_PARTY_LICENSES$|^scripts/licences/|^%(s)s/vendor/[^/]*(LICENSE|NOTICE)[^/]*$"
    r"|^%(s)s/fonts/[^/]*\.txt$|^uv\.lock$" % {"s": re.escape(STATIC)}
)
# The userinfo of an ntfy address in a test: a made-up login, not someone's e-mail. Only
# this line, word for word, and only the address at ntfy.sh on it.
AT = "@"
NTFY_LISTED = {
    ("tests/web/test_notifier_pages.py", '        {"server": "https://user:pw%sntfy.sh"},' % AT),
    # The first version of this audit's own test planted that line in a repository.
    (
        "tests/test_audit.py",
        """    write(repo, "tests/web/test_notifier_pages.py", '{"server": "https://user:pw%sntfy.sh"},\\n')"""
        % AT,
    ),
}
# Quoted words that these files look for in a page; they are the check, not a place on
# this machine, and one of them may be a term.
CHECK_STRINGS = {
    "tests/test_docs.py": [b'"/User' + b's/"', b'"/hom' + b'e/"'],
    "scripts/screenshots.py": [b'"/User' + b's/"', b'"/hom' + b'e/"'],
}

def personal():
    work, terms_path, noreply = sys.argv[2], sys.argv[3], sys.argv[4]
    terms = terms_of(terms_path)
    found = 0
    seen_names = set()
    for path, data, where in versions(work):
        if path not in seen_names:
            seen_names.add(path)
            for number, term in terms:
                if term.lower() in path.lower():
                    print("term %d in the name of %s" % (number, path))
                    found += 1
        if is_text(data):
            for number, line in enumerate(lines_of(data), 1):
                at = "%s:%d%s" % (path, number, where)
                if HOME_FOLDER.search(line):
                    print("%s names a home folder" % at)
                    found += 1
                if TAILSCALE.search(line):
                    print("%s names a Tailscale machine" % at)
                    found += 1
                if LICENCE_TEXTS.search(path):
                    continue
                for address in EMAIL.findall(line):
                    if not real_address(address, noreply):
                        continue
                    if (path, line) in NTFY_LISTED and address.lower().endswith("@ntfy.sh"):
                        print("listed: %s (the userinfo of an ntfy address)" % at)
                        continue
                    print("%s holds an e-mail address that is not made up" % at)
                    found += 1
        else:
            # A picture or a font has no lines, and bytes that are no text can seem an
            # e-mail address by chance: these two cannot, and are looked for in them.
            bytes_as_text = data.decode("latin-1")
            if HOME_FOLDER.search(bytes_as_text):
                print("%s%s names a home folder in its bytes" % (path, where))
                found += 1
            if TAILSCALE.search(bytes_as_text):
                print("%s%s names a Tailscale machine in its bytes" % (path, where))
                found += 1
        for skip in CHECK_STRINGS.get(path, []):
            data = data.replace(skip, b"")
        lowered = data.lower()
        for number, term in terms:
            needle = term.lower().encode("utf-8")
            start = lowered.find(needle)
            lines = set()
            while start != -1:
                lines.add(lowered.count(b"\n", 0, start) + 1)
                start = lowered.find(needle, start + 1)
            for line in sorted(lines):
                print("term %d in %s:%d%s" % (number, path, line, where))
                found += 1
    finish(found)

def message_terms():
    terms = terms_of(sys.argv[3])
    found = 0
    for sha, body in commits():
        for number, term in terms:
            if term.lower() in body.lower():
                print("term %d in the message of commit %s" % (number, sha))
                found += 1
    finish(found)

# --- row 6: no source's data -------------------------------------------------------------

LARGE_ALLOWED = re.compile(
    r"\.py$|^uv\.lock$|^THIRD_PARTY_LICENSES$|^%(s)s/fonts/|^%(s)s/vendor/"
    r"|^docs/screenshots/[^/]+\.png$|^unraid/[^/]+\.png$" % {"s": re.escape(STATIC)}
)
DATA_FILE = re.compile(r"\.(json|jsonl|ndjson|csv|tsv)$", re.I)
# Data files that are what they are named, word for word: the chart build's package
# files and the sample of trades (row 7 holds it to the made-up stocks).
DATA_ALLOWED = {
    "scripts/echarts/package.json",
    "scripts/echarts/package-lock.json",
    "src/stocker/web/static/sample-trades.csv",
}
# What only an answer from Yahoo looks like.
# Written with brackets so this file does not hold the words it looks for.
YAHOO_SHAPE = re.compile(
    r'quote[R]esponse|regularMarket[P]rice|"chart"\s*:\s*\{\s*"result"|Adj[ ]Close|quote[S]ummary'
)
# The code that reads Yahoo's answers, and the tests that hand it made-up ones.
YAHOO_SHAPE_ALLOWED = {
    "src/stocker/providers/market/yfinance_provider.py",
    "src/stocker/providers/market/yahoo_history.py",
    "src/stocker/providers/market/yahoo_lookup.py",
    "src/stocker/providers/market/yahoo_numbers.py",
    "src/stocker/providers/market/yahoo_quotes.py",
    "src/stocker/providers/market/yahoo_session.py",
    "tests/live/test_fundamentals_live.py",
    "tests/providers/contract.py",
    "tests/providers/test_fx_providers.py",
    "tests/providers/test_yfinance_history.py",
    "tests/providers/test_yfinance_provider.py",
    "tests/providers/yahoo_stubs.py",
}
SYMBOL = re.compile(r"\b([A-Z]{2,8}):([A-Z0-9][A-Z0-9.^=_-]*[A-Z0-9]|[A-Z0-9])")
# How a stock is written where it stands alone, as a key or the head of a column: in
# capitals, with a letter in it, and perhaps its market or its currency after a sign.
TICKER = re.compile(r"\^?[A-Z0-9]{1,10}(?:[.=-][A-Z0-9]{1,6})?")
# Text files that may be a table under another name.
TABLE_FILE = re.compile(r"\.(txt|dat|data|tab|psv|prn)$", re.I)
DAY = re.compile(
    r"(?:[0-9]{4}[-/.][0-9]{1,2}[-/.][0-9]{1,2}|[0-9]{1,2}[-/.][0-9]{1,2}[-/.][0-9]{4}|(?:19|20)[0-9]{6})"
    r"(?:T[0-9:.+Z-]*)?"
)
TIME = re.compile(r"[0-9]{1,2}:[0-9]{2}(?::[0-9]{2})?(?:\.[0-9]+)?(?:Z|[+-][0-9:]+)?")
# A cell of a table that is a number: a price, whole or not, with or without the sign
# of its currency, or a count such as a volume. A version (1.2.3) is none.
NUMBER = re.compile(r"[-+]?[$\u20ac\u00a3\u00a5]?[0-9]+(?:\.[0-9]+)?%?")
# What a stock may be called at the start of a row, in capitals or not.
ROW_NAME = re.compile(r"\^?[A-Za-z0-9]{1,10}(?:[.=-][A-Za-z0-9]{1,6})?")
CELLS = re.compile(r"[ \t,;|]+")
# Fewer rows of one kind than this are a sentence with numbers in it, not a table.
ROWS_OF_A_TABLE = 3

# ISO 4217: the currencies in use, and the metals and units it lists with them.
CURRENCIES = set(
    "AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB BRL BSD BTN "
    "BWP BYN BZD CAD CDF CHF CLP CNH CNY COP CRC CUP CVE CZK DJF DKK DOP DZD EGP ERN ETB EUR "
    "FJD FKP GBP GEL GHS GIP GMD GNF GTQ GYD HKD HNL HTG HUF IDR ILS INR IQD IRR ISK JMD JOD "
    "JPY KES KGS KHR KMF KPW KRW KWD KYD KZT LAK LBP LKR LRD LSL LYD MAD MDL MGA MKD MMK MNT "
    "MOP MRU MUR MVR MWK MXN MYR MZN NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG "
    "QAR RON RSD RUB RWF SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN SVC SYP SZL THB TJS "
    "TMT TND TOP TRY TTD TWD TZS UAH UGX USD UYU UZS VES VND VUV WST XAF XAG XAU XCD XDR XOF "
    "XPD XPF XPT YER ZAR ZMW ZWG".split()
)

def is_ticker(word):
    return TICKER.fullmatch(word) is not None and re.search(r"[A-Z]", word) is not None

def made_up(ticker):
    return ticker.upper().startswith(("DEMO.", "DEMO-", "ZZZ")) or ticker.upper() == "DEMO"

def data_symbols(path, text):
    """The symbols a data file names: written as EXCH:SYM anywhere, under a key or a column
    called symbol or ticker, or in a row under the header that starts with one of those
    words (how yfinance writes the prices of several tickers)."""
    found = {ticker for _, ticker in SYMBOL.findall(text)}
    found.update(re.findall(r'"(?:symbol|ticker|yahoo)"\s*:\s*"([^"]+)"', text, flags=re.I))
    # A list of them under one key, and a stock that is itself the key its prices are
    # under: {"symbol": "DEMO.A", "AAPL": {...}} names two stocks.
    for listed in re.findall(r'"(?:symbols|tickers)"\s*:\s*\[([^\]]*)\]', text, flags=re.I):
        found.update(re.findall(r'"([^"]+)"', listed))
    # A currency that is the key of one rate ("USD": 1.1) is no stock; one that is the
    # key of rows or of a list is taken for one, as any other key in capitals is.
    for key, value in re.findall(r'"([^"\\]+)"\s*:\s*("?[-+0-9.eE]*"?\s*[,}\n]|)', text):
        if is_ticker(key) and not (key in CURRENCIES and value):
            found.add(key)
    if re.search(r"\.(csv|tsv)$", path, re.I):
        separator = "\t" if path.lower().endswith(".tsv") else ","
        rows = [[c.strip().strip('"') for c in row.split(separator)] for row in text.splitlines()]
        rows = [row for row in rows if any(row)]
        if rows:
            header = [cell.lower() for cell in rows[0]]
            for column in ("symbol", "ticker"):
                if column in header:
                    at = header.index(column)
                    found.update(row[at] for row in rows[1:] if len(row) > at)
            # A column for each stock, headed by it.
            found.update(cell for cell in rows[0] if is_ticker(cell))
        for row in rows[1:]:
            if row[0].lower() in ("symbol", "ticker"):
                found.update(cell for cell in row[1:] if cell)
    return {symbol.split(":", 1)[-1] for symbol in found if symbol}

def table_symbols(text):
    """(rows, symbols): how many lines of a text file are rows of prices, of the kind
    it has most of (by the day, or by the stock), and the stocks such rows start with.

    A row by the day is a day, perhaps a time, and then numbers only, or numbers only and
    then a day. A row by the stock is a stock and then numbers only: one written in
    capitals with any numbers, one in small letters only if a number has a decimal part,
    which a word before a count has not."""
    dated, named, symbols = 0, 0, set()
    for line in text.splitlines():
        cells = [cell.strip("\"'") for cell in CELLS.split(line.strip()) if cell]
        if len(cells) < 2:
            continue
        first, rest = cells[0], cells[1:]
        if DAY.fullmatch(first):
            if len(rest) > 1 and TIME.fullmatch(rest[0]):
                rest = rest[1:]
            if all(NUMBER.fullmatch(cell) for cell in rest):
                dated += 1
            continue
        if not all(NUMBER.fullmatch(cell) for cell in rest):
            if DAY.fullmatch(cells[-1]) and all(NUMBER.fullmatch(c) for c in cells[:-1]):
                dated += 1
            continue
        name = first.split(":", 1)[-1]
        if not re.search(r"[A-Za-z]", name) or not ROW_NAME.fullmatch(name):
            continue
        if is_ticker(name) or made_up(name) or any("." in cell for cell in rest):
            named += 1
            symbols.add(name.upper())
    return max(dated, named), symbols

def source_data():
    work = sys.argv[2]
    found = 0
    for path, data, where in versions(work):
        if len(data) > 102400 and not LARGE_ALLOWED.search(path):
            print("%s%s is %d bytes, over 100 KB" % (path, where, len(data)))
            found += 1
        if path.startswith("tests/live/") and not path.endswith(".py"):
            print("%s%s is tracked, and the live tests record nothing" % (path, where))
            found += 1
        if not is_text(data):
            continue
        text = data.decode("utf-8", errors="replace")
        if YAHOO_SHAPE.search(text) and path not in YAHOO_SHAPE_ALLOWED:
            print("%s%s has the shape of an answer from Yahoo" % (path, where))
            found += 1
        if DATA_FILE.search(path) and path not in DATA_ALLOWED:
            symbols = data_symbols(path, text)
            real = sorted(s for s in symbols if not made_up(s))
            if not symbols:
                print("%s%s is a data file that names none of the made-up stocks" % (path, where))
                found += 1
            elif real:
                print("%s%s names %s, which is not made up" % (path, where, ", ".join(real)))
                found += 1
        elif TABLE_FILE.search(path):
            rows, named = table_symbols(text)
            if rows < ROWS_OF_A_TABLE:
                continue
            symbols = data_symbols(path, text) | named
            real = sorted(s for s in symbols if not made_up(s))
            if not symbols:
                print("%s%s holds rows of prices and names none of the made-up stocks" % (path, where))
                found += 1
            elif real:
                print("%s%s holds rows of prices and names %s, which is not made up" % (path, where, ", ".join(real)))
                found += 1
    finish(found)

# --- row 7: no real portfolio --------------------------------------------------------------

# The tickers the README uses to show how an instrument is written ("An instrument is
# written as …") and in its command examples; nothing else real, and none in the sample.
EXAMPLES = {
    "XTKS:7203", "XLON:VOD", "CRYPTO:BTC-USD", "FX:GBPJPY", "INDEX:FTSE", "FUND:VFIAX",
    "YFINANCE:VOD.L", "XNAS:TSLA", "XNAS:AAPL", "XETR:SAP",
}
SAMPLE = "src/stocker/web/static/sample-trades.csv"

def portfolio():
    work = sys.argv[2]
    found = 0
    for path, data, where in versions(work):
        if not (path == "README.md" or path == SAMPLE or re.fullmatch(r"docs/[^/]+\.md", path)):
            continue
        for number, line in enumerate(lines_of(data), 1):
            for exchange, ticker in SYMBOL.findall(line):
                symbol = "%s:%s" % (exchange, ticker.rstrip("."))
                if not (made_up(ticker) or (path != SAMPLE and symbol in EXAMPLES)):
                    print("%s:%d%s names %s" % (path, number, where, symbol))
                    found += 1
    names = head_names(work)
    tree = os.path.join(work, "tree")
    if any(n.startswith("docs/screenshots/") and n.endswith(".png") for n in names):
        def read(name):
            path = os.path.join(tree, name)
            if not os.path.isfile(path):
                return ""
            with open(path, encoding="utf-8", errors="replace") as file:
                return file.read()
        if "start_stocker" not in read("scripts/screenshots.py"):
            print("the pictures are not taken by scripts/screenshots.py on the harness's stocker")
            found += 1
        if '"STOCKER_PROVIDER": "fake"' not in read("tests/browser/harness.py"):
            print("tests/browser/harness.py does not start its stocker on the made-up prices")
            found += 1
    finish(found)

# --- row 8: licence and notices -------------------------------------------------------------

NOTICES = [
    "Prices come from Yahoo Finance through the unofficial yfinance library. They are for "
    "your personal use, may be delayed or wrong, and you are responsible for how you use "
    "them. stocker ships no market data.",
    "stocker is not financial or tax advice and never places trades.",
    "never expose the port to the internet",
]

def licence():
    tree, handle = os.path.join(sys.argv[2], "tree"), sys.argv[3]
    found = 0
    def read(name):
        path = os.path.join(tree, name)
        if not os.path.isfile(path):
            return None
        with open(path, encoding="utf-8", errors="replace") as file:
            return file.read()
    text = read("LICENSE")
    if text is None or text.splitlines()[:1] != ["MIT License"]:
        print("LICENSE is not the MIT licence")
        found += 1
    if text is not None:
        holders = re.findall(r"^Copyright \(c\) [0-9]{4}(?:-[0-9]{4})? (.+)$", text, flags=re.M)
        if holders != [handle]:
            print("LICENSE does not name %s, and only %s, as the holder" % (handle, handle))
            found += 1
    project = read("pyproject.toml") or ""
    if re.search(r"^\s*(authors|maintainers)\s*=", project, flags=re.M):
        print("pyproject.toml names an author or maintainer")
        found += 1
    if EMAIL.search(project):
        print("pyproject.toml holds an e-mail address")
        found += 1
    readme = " ".join((read("README.md") or "").split())
    for notice in NOTICES:
        if notice not in readme:
            print("the README does not say: %s" % notice)
            found += 1
    finish(found)

# --- row 9: nothing points home ---------------------------------------------------------------

# The tag and the port are written in pieces, so this file does not name them itself.
LATEST = ":" + "latest"
PORT = "80" + "80"
# Lines that name what row 9 looks for and are a test of it, by file and their text.
LISTED_9 = {
    ("tests/test_docs.py", '    assert "%s" not in readme' % LATEST),
    ("tests/test_packaging.py", '        assert "%s" not in (ROOT / name).read_text(), name' % LATEST),
    ("tests/test_release.py", '        {"IMAGE": "127.0.0.1:5055/greatdane/stocker%s"},' % LATEST),
    (
        "tests/browser/test_browser_every_page.py",
        '        next(start_stocker(tmp_path / "data", STOCKER_PORT="%s"))' % PORT,
    ),
}
# The one line that names the port in order to refuse it.
LISTED_9_REFUSED = {("tests/browser/harness.py", "FORBIDDEN_PORT = %s" % PORT)}
# R231: the first CI job (commit 8e58a8b2e1, gone since cadf4e6) ran its container on
# host port 8080 of a GitHub runner, not the owner's machine. Only these lines of that
# file, word for word: any other line there that binds the port still fails.
LISTED_9_R231 = {
    (".github/workflows/ci.yml", line % {"p": PORT})
    for line in (
        "            -p 127.0.0.1:%(p)s:%(p)s stocker:ci",
        "            if curl --fail --silent http://127.0.0.1:%(p)s/healthz; then",
        """          test "$(curl --fail --silent http://127.0.0.1:%(p)s/healthz)" = '{"status":"ok"}'""",
        "          curl --fail --silent --output /dev/null http://127.0.0.1:%(p)s/",
        "          curl --fail --silent --output /dev/null http://127.0.0.1:%(p)s/static/css/app.css",
    )
}
# Host port 8080 bound or asked for: never a header or a container's port.
# A port set by name to that number is one bound, and so is that number as what a port
# is when none is given. The name is a word with "port" as a part of it, as PORT,
# HOST_PORT, port_number, hostPort are, and REPORT and containerPort are not. It is set
# with = or :, with a type between (port: int = N), as a shell default (${PORT:-N},
# ${PORT:=N}) or as the default of a lookup ("PORT", N).
# "$PORT:<the number>" is not, where the number is the container's side of a mapping. An
# address with a scheme asks for it whatever the host is written as: a name, a variable.
PORT_NAME = (
    r"""(?!(?i:container))(?:(?:[A-Za-z0-9_]*_)?(?i:port)(?:_[A-Za-z0-9_]*)?"""
    r"""|[A-Za-z0-9]*[a-z0-9]Port[A-Za-z0-9]*)"""
)
PORT_BOUND = re.compile(
    r"""STOCKER_PORT["']?\s*[=:]\s*["']?%(p)s(?![0-9])|--port[= ]+["']?%(p)s(?![0-9])"""
    r"""|(?:127\.0\.0\.1|localhost|0\.0\.0\.0):%(p)s(?![0-9])|(?:^|[^0-9.:A-Za-z_])%(p)s:[0-9]"""
    r"""|(?<![A-Za-z0-9_${])%(n)s["']?\]?\s*(?:[=:]|:\s*[A-Za-z_][A-Za-z0-9_.\[\], |]*=)\s*"""
    r"""(?:["']?\$\{[A-Za-z0-9_]+:[-=])?["']?%(p)s(?![0-9])"""
    r"""|\$\{%(n)s:[-=]["']?%(p)s(?![0-9])"""
    r"""|["']%(n)s["']\s*,\s*["']?%(p)s(?![0-9])"""
    r"""|(?i:https?|wss?)://[^\s/"'<>]*:%(p)s(?![0-9])"""
    % {"p": PORT, "n": PORT_NAME}
)
HOME = re.compile(r"github\.com/greatdane/stocker([A-Za-z0-9._/~#?=&-]*)", re.I)
RAW = re.compile(r"raw\.githubusercontent\.com/greatdane/stocker/([A-Za-z0-9._/~-]*)", re.I)
ALLOWED_HOME = re.compile(r"(|/|\.git|/(issues|releases)(/[A-Za-z0-9._/~#?=&-]*)?|/pkgs/container/stocker)")

def pointing_home():
    work = sys.argv[2]
    names = head_names(work)
    folders = {n.rsplit("/", i)[0] + "/" for n in names for i in range(1, n.count("/") + 1)}
    found = 0
    for path, data, where in versions(work):
        if not is_text(data):
            continue
        watched = path.startswith(("scripts/", ".github/", "tests/browser/"))
        for number, line in enumerate(lines_of(data), 1):
            at = "%s:%d%s" % (path, number, where)
            if LATEST in line:
                if (path, line) in LISTED_9:
                    print("listed: %s (a test of it)" % at)
                else:
                    print("%s names an image's latest tag" % at)
                    found += 1
            if watched and PORT_BOUND.search(line):
                if (path, line) in LISTED_9:
                    print("listed: %s (a test of it)" % at)
                elif (path, line) in LISTED_9_REFUSED:
                    print("listed: %s (the port the harness refuses)" % at)
                elif (path, line) in LISTED_9_R231:
                    print("listed: %s (R231: a CI runner's port, not this machine's)" % at)
                else:
                    print("%s binds or connects to host port %s" % (at, PORT))
                    found += 1
            for rest in HOME.findall(line):
                rest = rest.rstrip(".")
                blob = re.fullmatch(r"/(blob|tree)/main/(.+)", rest)
                if blob:
                    ok = blob.group(2) in names or blob.group(2).rstrip("/") + "/" in folders
                else:
                    ok = ALLOWED_HOME.fullmatch(rest) is not None
                if not ok:
                    print("%s names an address the repository will not have" % at)
                    found += 1
            for raw in RAW.findall(line):
                raw = raw.rstrip(".")
                file_path = raw[len("main/"):] if raw.startswith("main/") else None
                if file_path is None or not (file_path in names or file_path in folders):
                    print("%s names a raw file the repository will not have" % at)
                    found += 1
    finish(found)

def author_term():
    """Write term N of the terms file to a file of the audit's own, never to the screen:
    exit 3 when line N is not a term."""
    number, out = int(sys.argv[3]), sys.argv[4]
    terms = dict(terms_of(sys.argv[2]))
    if number not in terms:
        sys.exit(3)
    with open(out, "w", encoding="utf-8") as file:
        file.write(terms[number])

COMMANDS = {
    "mask": mask, "author-term": author_term, "materialise": materialise, "leaks": leaks, "messages-2": messages_2,
    "messages-5": messages_5, "message-terms": message_terms, "personal": personal,
    "source-data": source_data, "portfolio": portfolio, "licence": licence,
    "pointing-home": pointing_home,
}
try:
    COMMANDS[sys.argv[1]]()
except SystemExit:
    raise
except BaseException as error:
    sys.stderr.write("%s\n" % type(error).__name__)
    sys.exit(3)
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

# Each line a check printed: a finding, or a known exception when it starts "listed: ".
bad_lines() {
    local line
    while IFS= read -r line; do
        case "$line" in
            '') ;;
            'listed: '*) say "$line" ;;
            *) bad "$line" ;;
        esac
    done
}

# Run one of the helper's checks and take what it found. A check that stops with
# anything but "found nothing" (0) or "found something and said what" (1), or that
# writes an error, fails the row: nothing passes because it was not looked at.
CHECKS=0
check() {
    local name=$1 out err status prefix=${CHECK_PREFIX:-}
    CHECKS=$((CHECKS + 1))
    out="$WORK/check-$CHECKS.out"
    err="$WORK/check-$CHECKS.err"
    helper "$@" >"$out" 2>"$err"
    status=$?
    if [ -n "$prefix" ]; then
        bad_lines < <(sed "s/^/$prefix/" "$out")
    else
        bad_lines <"$out"
    fi
    if [ "$status" -gt 1 ] || [ -s "$err" ]; then
        bad "the check \"$name\" did not finish ($(head -c 200 "$err" | tr '\n' ' ')status $status)"
    elif [ "$status" = 1 ] && ! grep -q -v '^listed: ' "$out"; then
        bad "the check \"$name\" failed without saying why"
    fi
}

# What is committed, written out: every blob, and HEAD's files as a folder.
if ! helper materialise "$WORK" 2>"$WORK/materialise.err"; then
    echo "audit: what is committed could not be read ($(head -c 200 "$WORK/materialise.err" | tr '\n' ' '))" >&2
    exit 2
fi
TREE="$WORK/tree"

# The names --allow-author-term accepts, by term number; read before anything is printed.
ALLOWED_NAMES=()
ALLOWED_NUMBERS=()
for number in ${ALLOW_NUMBERS[@]+"${ALLOW_NUMBERS[@]}"}; do
    helper author-term "$TERMS" "$number" "$WORK/allowed" 2>/dev/null ||
        usage "--allow-author-term $number: line $number of the terms file is not a term"
    ALLOWED_NAMES+=("$(cat "$WORK/allowed")")
    ALLOWED_NUMBERS+=("$number")
    rm -f "$WORK/allowed"
done
git log --all --format='%h%n%B%x00' >"$WORK/messages" || {
    echo "audit: the commit messages could not be read" >&2
    exit 2
}

# An e-mail address by its first letters only: "j…@g…". What it is in full is in the
# commit named beside it, for the owner to read there; it is never printed here.
shortened() {
    case "$1" in
        *@*) printf '%s…@%s…' "$(printf '%s' "${1%%@*}" | cut -c1)" "$(printf '%s' "${1#*@}" | cut -c1)" ;;
        *) printf '%s…' "$(printf '%s' "$1" | cut -c1)" ;;
    esac
}

row1() {
    begin "1 authors"
    local name email commit
    # Each address once, with the newest commit that has it.
    while IFS=$'\t' read -r commit email; do
        [ "$email" = "$NOREPLY" ] ||
            bad "an author or committer e-mail is not the noreply address: $(shortened "$email") (as in commit $commit)"
    done < <(git log --all --format='%h%x09%ae%n%h%x09%ce' | awk -F '\t' '!seen[$2]++')
    local i allowed
    while IFS= read -r name; do
        allowed=""
        for i in ${ALLOWED_NAMES[@]+"${!ALLOWED_NAMES[@]}"}; do
            [ "$name" = "${ALLOWED_NAMES[$i]}" ] && allowed=${ALLOWED_NUMBERS[$i]} && break
        done
        if [ -n "$allowed" ]; then
            say "author or committer name: $name (allowed: term $allowed of the terms file)"
        else
            say "author or committer name: $name"
            [ "$name" = "$HANDLE" ] || bad "the name above is not the GitHub handle $HANDLE (open question 1)"
        fi
    done < <(git log --all --format='%an%n%cn' | sort -u)
    end
}

row2() {
    begin "2 commit messages"
    check messages-2 "$WORK/messages" "$NOREPLY"
    end
}

row3() {
    begin "3 secrets"
    if ! command -v gitleaks >/dev/null 2>&1; then
        bad "gitleaks is not on the path, and this row is never skipped"
        end
        return
    fi
    # The rules are gitleaks' own, or the repository's committed config: never a file in
    # the working folder or a setting of this shell.
    local config="$WORK/gitleaks.toml" ignore="$WORK/gitleaksignore"
    printf '[extend]\nuseDefault = true\n' >"$config"
    : >"$ignore"
    [ -f "$TREE/.gitleaks.toml" ] && config="$TREE/.gitleaks.toml"
    [ -f "$TREE/.gitleaksignore" ] && ignore="$TREE/.gitleaksignore"
    # gitleaks reads a .gitleaksignore from the folder it scans whatever it is told, so
    # it scans a mirror of every ref and HEAD's committed files, both in a folder of the
    # audit's own, from there: nothing in the working folder is ever beside it.
    if ! git clone --quiet --mirror "$REPO" "$WORK/mirror.git" 2>/dev/null; then
        bad "the history could not be copied for gitleaks"
        end
        return
    fi
    (cd "$WORK" && env -u GITLEAKS_CONFIG -u GITLEAKS_CONFIG_TOML gitleaks git --no-banner \
        --redact --log-level error --exit-code 0 --config "$config" \
        --gitleaks-ignore-path "$ignore" --report-format json \
        --report-path "$WORK/history.json" "$WORK/mirror.git" >/dev/null 2>&1)
    CHECK_PREFIX="in the history: " check leaks "$WORK/history.json" ""
    (cd "$WORK" && env -u GITLEAKS_CONFIG -u GITLEAKS_CONFIG_TOML gitleaks dir --no-banner \
        --redact --log-level error --exit-code 0 --config "$config" \
        --gitleaks-ignore-path "$ignore" --report-format json \
        --report-path "$WORK/tree.json" "$TREE" >/dev/null 2>&1)
    CHECK_PREFIX="in HEAD's files: " check leaks "$WORK/tree.json" "$TREE"
    say "gitleaks scanned the history and HEAD's files with $([ "$config" = "$WORK/gitleaks.toml" ] && echo "its default rules" || echo "the committed .gitleaks.toml")"
    end
}

UNTRACKED='^(docs/superpowers|\.superpowers|\.claude|\.playwright-mcp|data)/|(^|/)PLAN\.md$|(^|/)\.env[^/]*$|\.db$'

row4() {
    begin "4 untracked on purpose"
    bad_lines < <(git -c core.quotepath=off ls-tree -r --name-only --full-tree HEAD |
        grep -E "$UNTRACKED" | sed 's/^/in HEAD: /')
    bad_lines < <(git -c core.quotepath=off log --all --no-renames --diff-filter=A \
        --name-only --format= | sort -u | grep -E "$UNTRACKED" | sed 's/^/added in the history: /')
    end
}

row5() {
    begin "5 personal details"
    check personal "$WORK" "$TERMS" "$NOREPLY"
    check messages-5 "$WORK/messages" "$NOREPLY"
    if [ -n "$TERMS" ]; then
        check message-terms "$WORK/messages" "$TERMS"
    else
        say "no terms file was given, so no private term was looked for"
    fi
    end
}

row6() {
    begin "6 no source's data"
    check source-data "$WORK"
    end
}

row7() {
    begin "7 no real portfolio"
    check portfolio "$WORK"
    end
}

row8() {
    begin "8 licence and notices"
    check licence "$WORK" "$HANDLE"
    end
}

row9() {
    begin "9 nothing points home"
    check pointing-home "$WORK"
    end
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

main() {
    echo "audit: what is committed, HEAD $(git rev-parse --short HEAD) and every commit of every branch and tag"
    if [ -n "$(git status --porcelain --untracked-files=no 2>/dev/null)" ]; then
        echo "audit: the working folder has changes that are not committed; they are not audited"
    fi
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
