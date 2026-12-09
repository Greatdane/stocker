#!/usr/bin/env bash
# Fetches the source archives a release attaches: the complete corresponding source of
# the libraries under the GNU LGPL that are inside the image, and of the builds that
# link them. scripts/licences/lgpl-sources.toml names each archive, where it is fetched
# from and its sha256. The release workflow runs this and hands the files to the GitHub
# release; it runs the same way on a laptop.
#
#   scripts/release_sources.sh DIRECTORY
#
# DIRECTORY is where the archives go. There is no default for it, and it has to be
# empty or not there yet, so that everything in it afterwards is one of the archives.
#
# Each archive is fetched over https, checked against its sha256, and only then given
# its name. One that is not the archive the list names stops the script, and is not
# kept. The files' paths go to standard output, one a line, and nothing else there;
# what was done goes to standard error. The exit code is 0 when every archive is there
# and checked, 1 when one could not be fetched or is not the one named, 2 when the
# script was not given what it needs or the list is not one it can trust.
#
# PYTHON names the Python that reads the list (3.11 or newer); python3 if it is not set.

set -euo pipefail

refuse() {
    echo "release_sources: $1" >&2
    exit 2
}

fail() {
    echo "release_sources: $1" >&2
    exit 1
}

[ "$#" -eq 1 ] && [ -n "$1" ] || refuse "usage: scripts/release_sources.sh DIRECTORY"
INTO=$1
PYTHON=${PYTHON:-python3}

scripts="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
list="$scripts/licences/lgpl-sources.toml"
[ -f "$list" ] || refuse "scripts/licences/lgpl-sources.toml is not there."

if [ -e "$INTO" ]; then
    [ -d "$INTO" ] || refuse "$INTO is not a folder."
    [ -z "$(ls -A "$INTO")" ] || refuse "$INTO is not empty."
fi

# The list, one archive a line: its file name, its sha256, its address. Nothing in it
# is taken on trust: a name is a plain file name, an address is https with no space.
if ! sources="$(
    "$PYTHON" -I - "$list" <<'END_OF_PYTHON'
import re
import sys
import tomllib


def no(reason):
    # The reason alone on standard output, for the one sentence the script says.
    print(reason)
    sys.exit(3)


with open(sys.argv[1], "rb") as file:
    sources = tomllib.load(file).get("source", [])
if not sources:
    no("it names no archive.")
lines = []
for source in sources:
    name, url, sha256 = (source.get(key, "") for key in ("file", "url", "sha256"))
    if not all(isinstance(value, str) for value in (name, url, sha256)):
        no("a value in it is not text.")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        no("a file name in it is not a plain file name.")
    if any(line.startswith(name + " ") for line in lines):
        no(f"it names {name} twice.")
    if not re.fullmatch(r"https://[A-Za-z0-9.-]+/[A-Za-z0-9._~/%+-]+", url):
        no(f"the address of {name} is not a plain https address.")
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        no(f"the sha256 of {name} is not 64 hex digits.")
    lines.append(f"{name} {sha256} {url}")
print("\n".join(lines))
END_OF_PYTHON
)"; then
    refuse "scripts/licences/lgpl-sources.toml cannot be used: $(printf '%s' "$sources" | head -n 1)"
fi

sha256_of() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | cut -d ' ' -f 1
    else
        shasum -a 256 "$1" | cut -d ' ' -f 1
    fi
}

mkdir -p "$INTO"
fetched=()
while read -r name expected url; do
    part="$INTO/.fetching"
    echo "release_sources: fetching $name from $url" >&2
    if ! curl --fail --silent --show-error --location --retry 3 \
        --proto =https --proto-redir =https --output "$part" "$url" >&2; then
        rm -f "$part"
        fail "$name could not be fetched from $url."
    fi
    found="$(sha256_of "$part")"
    if [ "$found" != "$expected" ]; then
        rm -f "$part"
        fail "$name from $url has the sha256 $found, not $expected: it is not kept."
    fi
    mv "$part" "$INTO/$name"
    fetched+=("$INTO/$name")
done <<<"$sources"

printf '%s\n' "${fetched[@]}"
