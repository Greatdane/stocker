#!/usr/bin/env bash
# Says whether the commit checked out here may be released under a tag, before
# anything is built or pushed. The release workflow runs it first; run it here the
# same way before making a tag:
#
#   RELEASE_BRANCH=main scripts/release_check.sh v0.1.0
#
# The tag is taken as a word: it does not have to exist yet. The check passes only if
#
#   - the tag is v<the version in pyproject.toml>;
#   - CHANGELOG.md has a section "## <version> — <YYYY-MM-DD>";
#   - docker-compose.yml and every `docker run` of the README that runs the published
#     image name ghcr.io/greatdane/stocker:<version>;
#   - unraid/stocker.xml is there and names ghcr.io/greatdane/stocker:<major.minor>;
#   - this commit is on the branch named by RELEASE_BRANCH (origin/main unless told),
#     and, if the tag is already there, it is the commit the tag names;
#   - nothing is changed, added or left out of a commit;
#   - a patch release (v1.2.3 with a last number above 0) has the migrations of its
#     minor release, the tag v1.2.0, with none added, removed or changed, and the
#     file that runs them, env.py, as it was. The image tag <major.minor> moves to
#     each patch release, and must never bring a change of the database with it.
#     Nothing else is compared: not the models, and not the code that opens the
#     database.
#
# Each failure is one sentence on standard error. The exit code is 0 when all pass,
# 1 when one fails, 2 when it was not given a tag. It reads the repository it is in,
# wherever it is run from, and changes nothing.

set -euo pipefail

PUBLISHED="ghcr.io/greatdane/stocker"
MIGRATIONS="src/stocker/db/migrations/versions"
# What runs them: how a migration is applied is part of what it does to a database.
MIGRATIONS_ENV="src/stocker/db/migrations/env.py"

[ "$#" -eq 1 ] || {
    echo "usage: [RELEASE_BRANCH=origin/main] scripts/release_check.sh TAG" >&2
    exit 2
}
TAG=$1
BRANCH=${RELEASE_BRANCH:-origin/main}
PYTHON=${PYTHON:-python3}

cd "$(dirname "$0")/.."

FAILED=0
refuse() {
    echo "release_check: $1" >&2
    FAILED=1
}

# A version as a regular expression: its dots are dots.
pattern_of() {
    printf '%s' "$1" | sed 's/\./\\./g'
}

VERSION=$("$PYTHON" -c '
import tomllib
with open("pyproject.toml", "rb") as file:
    print(tomllib.load(file)["project"]["version"])
' 2>/dev/null) || VERSION=""

if ! printf '%s' "$VERSION" | grep --quiet --extended-regexp --line-regexp '[0-9]+\.[0-9]+\.[0-9]+'; then
    echo "release_check: pyproject.toml does not give a version of the form 1.2.3." >&2
    exit 1
fi
MINOR=${VERSION%.*}
V=$(pattern_of "$VERSION")
M=$(pattern_of "$MINOR")

# The tag. Its text is printed only once it is known to be a plain version tag.
if [ "$(printf '%s' "$TAG" | wc -l | tr -d ' ')" != 0 ] ||
    ! printf '%s' "$TAG" | grep --quiet --extended-regexp --line-regexp 'v[0-9]+\.[0-9]+\.[0-9]+'; then
    refuse "the tag is not of the form v1.2.3, so it is not v$VERSION, the version in pyproject.toml."
elif [ "$TAG" != "v$VERSION" ]; then
    refuse "the tag $TAG is not v$VERSION, the version in pyproject.toml."
fi

# The changelog's section, with the day of the release.
if ! grep --quiet --extended-regexp "^## \[?$V\]?( |$)" CHANGELOG.md 2>/dev/null; then
    refuse "CHANGELOG.md has no section \"## $VERSION\"."
elif ! grep --quiet --extended-regexp "^## \[?$V\]? (—|-) [0-9]{4}-[0-9]{2}-[0-9]{2}$" CHANGELOG.md; then
    refuse "CHANGELOG.md's section \"## $VERSION\" has no date of the form \"## $VERSION — 2026-12-31\"."
fi

# The compose file runs the version.
if ! grep --quiet --extended-regexp "^[[:space:]]*image:.*$PUBLISHED:$V([^0-9.]|$)" docker-compose.yml 2>/dev/null; then
    refuse "docker-compose.yml does not run $PUBLISHED:$VERSION."
fi

# Each `docker run` of the README that runs the published image runs the version.
RUNS=$(awk '{ if (sub(/\\$/, "")) { line = line $0; next } print line $0; line = "" }' README.md 2>/dev/null |
    grep --extended-regexp '^[[:space:]]*docker run ' | grep --fixed-strings "$PUBLISHED" || true)
if [ -z "$RUNS" ]; then
    refuse "README.md has no \`docker run\` of $PUBLISHED:$VERSION."
elif printf '%s\n' "$RUNS" | grep --quiet --invert-match --extended-regexp "$PUBLISHED:$V([[:space:]]|$)"; then
    refuse "a \`docker run\` in README.md runs an image other than $PUBLISHED:$VERSION."
fi

# The Unraid template follows the minor version, so it takes patch releases.
if [ ! -e unraid/stocker.xml ]; then
    refuse "unraid/stocker.xml is not there to name $PUBLISHED:$MINOR."
else
    NAMED=$(grep --only-matching --extended-regexp "$PUBLISHED[^<\"'[:space:]]*" unraid/stocker.xml || true)
    if [ -z "$NAMED" ] ||
        printf '%s\n' "$NAMED" | grep --quiet --invert-match --line-regexp --extended-regexp "$PUBLISHED:$M"; then
        refuse "unraid/stocker.xml does not name $PUBLISHED:$MINOR, and only that."
    fi
fi

# The commit is on the branch releases are made from.
if ! git rev-parse --quiet --verify "$BRANCH^{commit}" >/dev/null; then
    refuse "there is no branch $BRANCH here to check this commit against."
elif ! git merge-base --is-ancestor HEAD "$BRANCH"; then
    refuse "this commit is not on $BRANCH."
fi

# A tag that is already there names this commit.
if [ "$TAG" = "v$VERSION" ] && git rev-parse --quiet --verify "refs/tags/$TAG" >/dev/null; then
    if [ "$(git rev-parse "refs/tags/$TAG^{commit}")" != "$(git rev-parse HEAD)" ]; then
        refuse "the tag $TAG names another commit than the one checked out."
    fi
fi

# Nothing that is not in the commit.
if [ -n "$(git status --porcelain --untracked-files=normal)" ]; then
    refuse "there are changes or new files that are not in a commit."
fi

# A patch release has the migrations of its minor release, and no others, run as they were.
PATCH=$((10#${VERSION##*.}))
if [ "$TAG" = "v$VERSION" ] && [ "$PATCH" -gt 0 ]; then
    FIRST="v$MINOR.0"
    NEXT="${MINOR%.*}.$((10#${MINOR#*.} + 1)).0"
    if ! git rev-parse --quiet --verify "refs/tags/$FIRST^{commit}" >/dev/null; then
        refuse "there is no tag $FIRST here, so the migrations of $TAG cannot be compared with it."
    elif ! CHANGED=$(git diff --name-only --no-renames "refs/tags/$FIRST" HEAD -- "$MIGRATIONS" "$MIGRATIONS_ENV"); then
        refuse "the migrations of $TAG could not be compared with those of $FIRST."
    elif [ -n "$CHANGED" ]; then
        NAMES=$(printf '%s\n' "$CHANGED" | paste -s -d , - | sed 's/,/, /g')
        refuse "$TAG is a patch release whose migrations differ from those of $FIRST ($NAMES), and a change of the database needs a minor release, $NEXT."
    fi
fi

exit "$FAILED"
