#!/usr/bin/env bash
# Builds, pushes and joins the release's images, one platform at a time. The release
# workflow runs it on each platform's own runner; it is rehearsed on this machine
# against a registry on 127.0.0.1 in exactly the same way.
#
#   scripts/release_image.sh build ARCH   # ARCH is amd64 or arm64
#   scripts/release_image.sh push ARCH
#   scripts/release_image.sh join
#
# It is told what to make, and has no default for any of it: a missing one stops it.
#
#   IMAGE     the image without a tag, e.g. 127.0.0.1:5055/greatdane/stocker
#   VERSION   the version, e.g. 0.1.0
#   MINOR     its major.minor, e.g. 0.1
#   REVISION  the commit it is built from, as hex
#
# build  builds IMAGE:VERSION-ARCH for linux/ARCH, checks that it is that platform's,
#        and runs rows 1 to 4 of scripts/docker_check.sh on it.
# push   pushes IMAGE:VERSION-ARCH, and prints its digest as the registry has it.
# join   makes IMAGE:VERSION and IMAGE:MINOR name both platforms' images, reads them
#        back from the registry, and prints one line per platform:
#          linux/amd64 sha256:…
#          linux/arm64 sha256:…
#
# push and join send nothing anywhere unless IMAGE is on a registry on this machine
# (127.0.0.1:<port> or localhost:<port>), or this is the release workflow running for
# a tag (GITHUB_ACTIONS=true and GITHUB_REF_TYPE=tag). Otherwise they refuse before
# any Docker command. Logging in is the workflow's business, not this script's.
# Nor do they replace a version already published: see not_yet_published below.
#
# What it was asked to do goes to standard error; push and join print their digests
# on standard output and nothing else there. The exit code is 0 when it all worked,
# 1 when a step failed, 2 when it was not given what it needs or may not push.

set -euo pipefail

refuse() {
    echo "release_image: $1" >&2
    exit 2
}

usage="usage: IMAGE=… VERSION=… MINOR=… REVISION=… scripts/release_image.sh build|push ARCH | join"

[ "$#" -ge 1 ] || refuse "$usage"
COMMAND=$1
ARCH=""
case "$COMMAND" in
    build | push)
        [ "$#" -eq 2 ] || refuse "$usage"
        ARCH=$2
        case "$ARCH" in
            amd64 | arm64) ;;
            *) refuse "there is no platform \"$ARCH\": it is amd64 or arm64." ;;
        esac
        ;;
    join)
        [ "$#" -eq 1 ] || refuse "$usage"
        ;;
    *) refuse "$usage" ;;
esac

for name in IMAGE VERSION MINOR REVISION; do
    [ -n "${!name:-}" ] || refuse "$name is not set, and there is no default for it."
done

matches() {
    printf '%s' "$1" | grep --quiet --extended-regexp --line-regexp -- "$2" &&
        [ "$(printf '%s' "$1" | wc -l | tr -d ' ')" = 0 ]
}

component='[a-z0-9]+([._-][a-z0-9]+)*'
matches "$IMAGE" "$component(:[0-9]+)?(/$component)+" ||
    refuse "IMAGE is not the name of an image without a tag."
matches "$VERSION" '[0-9]+\.[0-9]+\.[0-9]+' || refuse "VERSION is not a version of the form 1.2.3."
[ "$MINOR" = "${VERSION%.*}" ] || refuse "MINOR is not the major.minor of VERSION $VERSION."
matches "$REVISION" '[0-9a-f]{7,40}' || refuse "REVISION is not a commit."

# Pushing is for a registry on this machine, or for the release itself.
may_send() {
    if matches "$IMAGE" '(127\.0\.0\.1|localhost):[0-9]+/.*'; then
        return 0
    fi
    if [ "${GITHUB_ACTIONS:-}" = true ] && [ "${GITHUB_REF_TYPE:-}" = tag ]; then
        return 0
    fi
    refuse "$IMAGE is not on a registry on this machine, and this is not a release: nothing is pushed."
}

# A version, once published, never changes: its digests are in the release notes, and
# the README says so. push and join stop if IMAGE:VERSION is already in the registry,
# as after a release that went through and is run again, or a tag pushed a second
# time. The per-platform tags (:VERSION-amd64, :VERSION-arm64) do not stop them: one
# left by a run that failed before the join is published nowhere, and a retry pushes
# it again. A registry that cannot say whether the version is there stops them too,
# and so does an answer that is not the registry's own for a manifest it has not got.
not_yet_published() {
    local said
    if said=$(docker buildx imagetools inspect --raw "$IMAGE:$VERSION" 2>&1 >/dev/null); then
        echo "release_image: $IMAGE:$VERSION is already published, and a published version is never replaced: release a new version instead." >&2
        exit 1
    fi
    # Only the registry's own answers for a manifest it does not have: a line that ends
    # with this very name and ": not found", as buildx writes a 404 for it, or the
    # registry's error for it, by its words or its code, on a line that says it of this
    # very name. Anything else that was "not found" or unknown (docker itself, buildx, a
    # host, another image) is not that answer.
    local line
    while IFS= read -r line; do
        case "$line" in
            *" $IMAGE:$VERSION: not found") return 0 ;;
            *" $IMAGE:$VERSION: "*": manifest unknown" | *" $IMAGE:$VERSION: "*"MANIFEST_UNKNOWN"*) return 0 ;;
        esac
    done <<<"$said"
    echo "release_image: the registry could not say whether $IMAGE:$VERSION is already published, so nothing is pushed." >&2
    printf '%s\n' "$said" | tail -n 3 >&2
    exit 1
}

ROOT=$(cd "$(dirname "$0")/.." && pwd)
PYTHON=${PYTHON:-python3}

# The digest of what the registry holds under a name: the sha256 of its manifest.
digest_of() {
    docker buildx imagetools inspect --raw "$1" |
        "$PYTHON" -I -c 'import hashlib, sys; print("sha256:" + hashlib.sha256(sys.stdin.buffer.read()).hexdigest())'
}

case "$COMMAND" in
    build)
        echo "release_image: building $IMAGE:$VERSION-$ARCH for linux/$ARCH" >&2
        docker build --platform "linux/$ARCH" --provenance=false --sbom=false \
            --build-arg "VERSION=$VERSION" --build-arg "REVISION=$REVISION" \
            --tag "$IMAGE:$VERSION-$ARCH" "$ROOT"
        built=$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$IMAGE:$VERSION-$ARCH")
        if [ "$built" != "linux/$ARCH" ]; then
            echo "release_image: the image built is for $built, not linux/$ARCH." >&2
            exit 1
        fi
        DOCKER_CHECK_ROWS="1 2 3 4" "$ROOT/scripts/docker_check.sh" "$IMAGE:$VERSION-$ARCH"
        ;;
    push)
        may_send
        not_yet_published
        docker push "$IMAGE:$VERSION-$ARCH" >&2
        digest_of "$IMAGE:$VERSION-$ARCH"
        ;;
    join)
        may_send
        not_yet_published
        docker buildx imagetools create --tag "$IMAGE:$VERSION" --tag "$IMAGE:$MINOR" \
            "$IMAGE:$VERSION-amd64" "$IMAGE:$VERSION-arm64" >&2
        # Read back from the registry: both names are one index, of these two platforms.
        version_digest=$(digest_of "$IMAGE:$VERSION")
        minor_digest=$(digest_of "$IMAGE:$MINOR")
        if [ "$version_digest" != "$minor_digest" ]; then
            echo "release_image: $IMAGE:$MINOR is not the same image as $IMAGE:$VERSION." >&2
            exit 1
        fi
        echo "release_image: $IMAGE:$VERSION and :$MINOR are $version_digest" >&2
        docker buildx imagetools inspect --raw "$IMAGE:$VERSION" | "$PYTHON" -I -c '
import json
import sys

index = json.load(sys.stdin)
found = {}
for manifest in index.get("manifests", []):
    platform = manifest.get("platform", {})
    name = platform.get("os", "?") + "/" + platform.get("architecture", "?")
    variant = platform.get("variant")
    if variant and (name, variant) != ("linux/arm64", "v8"):
        name += "/" + variant
    if name in found:
        sys.exit("release_image: " + name + " is in the index twice.")
    found[name] = manifest.get("digest", "")
if sorted(found) != ["linux/amd64", "linux/arm64"]:
    sys.exit("release_image: the index holds " + ", ".join(sorted(found)) + ", not linux/amd64 and linux/arm64.")
for name in ("linux/amd64", "linux/arm64"):
    if not found[name].startswith("sha256:"):
        sys.exit("release_image: " + name + " has no digest.")
    print(name, found[name])
'
        ;;
esac
