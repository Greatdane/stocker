#!/usr/bin/env bash
# Refuses a commit whose staged additions contain a private term.
#
# Terms are read one per line from $STOCKER_PRIVATE_TERMS, or from
# ~/.config/stocker/private-terms.txt when that is unset. Blank lines and
# lines starting with '#' are ignored. Each term is matched as a fixed
# string, case-insensitively, against the added lines of the staged diff.
#
# A missing terms file, or one with no terms in it, refuses the commit: the
# check must not pass because it had nothing to look for. Under CI, where the
# private terms are not available, both are a warning instead.
#
# Only the file name and the term are printed, never the matching line.

set -euo pipefail

terms_file="${STOCKER_PRIVATE_TERMS:-$HOME/.config/stocker/private-terms.txt}"

if [[ ! -f "$terms_file" ]]; then
    if [[ -n "${CI:-}" ]]; then
        echo "private-terms: no terms file, skipping the scan (CI)." >&2
        exit 0
    fi
    {
        echo "private-terms: terms file not found."
        echo "Create ~/.config/stocker/private-terms.txt with one private term per line"
        echo "(blank lines and lines starting with # are ignored), or point"
        echo "STOCKER_PRIVATE_TERMS at an existing file."
    } >&2
    exit 1
fi

terms=()
while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    line="${line#"${line%%[![:space:]]*}"}"
    line="${line%"${line##*[![:space:]]}"}"
    [[ -z "$line" || "$line" == \#* ]] && continue
    terms+=("$line")
done < "$terms_file"

if [[ ${#terms[@]} -eq 0 ]]; then
    # A terms file with nothing to look for would let every commit through unchecked.
    if [[ -n "${CI:-}" ]]; then
        echo "private-terms: the terms file holds no terms, skipping the scan (CI)." >&2
        exit 0
    fi
    {
        echo "private-terms: the terms file holds no terms, so nothing would be checked."
        echo "Put one private term per line in it (blank lines and lines starting"
        echo "with # do not count), or point STOCKER_PRIVATE_TERMS at a file that has some."
    } >&2
    exit 1
fi

found=0
while IFS= read -r -d '' file; do
    # Added lines only: inside a hunk, the lines that start with '+'.
    added="$(git diff --cached -U0 --no-color --no-ext-diff -- "$file" |
        awk '/^@@/ { in_hunk = 1; next } in_hunk && /^\+/ { print substr($0, 2) }')"
    [[ -z "$added" ]] && continue
    for term in "${terms[@]}"; do
        if grep -qiF -- "$term" <<< "$added"; then
            echo "private-terms: $file contains the private term \"$term\"" >&2
            found=1
        fi
    done
done < <(git diff --cached --name-only --diff-filter=ACMR -z)

if [[ $found -ne 0 ]]; then
    echo "private-terms: commit refused. Remove the terms above and stage again." >&2
    exit 1
fi
