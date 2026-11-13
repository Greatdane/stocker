#!/usr/bin/env bash
# Downloads the Tailwind CSS standalone CLI into bin/tailwindcss.
#
# The version is pinned here, and the download is checked against the sha256
# published with that release (sha256sums.txt on its GitHub release page).
# To move to a newer release, change VERSION and copy the four values from
# the new release's sha256sums.txt.
#
# Build the stylesheet afterwards with:
#   bin/tailwindcss -i src/stocker/web/static/css/input.css \
#                   -o src/stocker/web/static/css/app.css --minify

set -euo pipefail

VERSION="v4.3.5"

case "$(uname -s)-$(uname -m)" in
    Darwin-arm64)
        asset="tailwindcss-macos-arm64"
        expected="f3f4f5d1727e2b693b8f1c9a1492b5dd87008c86ea286bee1589cb458e6235fc"
        ;;
    Darwin-x86_64)
        asset="tailwindcss-macos-x64"
        expected="a63702686a3ed048b3135d84a73be49ea9d47f880c9b20e54b3ef60934ad8cdf"
        ;;
    Linux-aarch64 | Linux-arm64)
        asset="tailwindcss-linux-arm64"
        expected="ffcd0d21dbd7c605dc12743ff0c0b47debc963c86b399674084c1c8f2c96ecad"
        ;;
    Linux-x86_64)
        asset="tailwindcss-linux-x64"
        expected="e47695cee3f0d90623a91f3939b08bdee610eb5ad99340adff9d4145b284d6cc"
        ;;
    *)
        echo "fetch_tailwind: no Tailwind build is pinned for $(uname -s) $(uname -m)." >&2
        exit 1
        ;;
esac

sha256_of() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | cut -d ' ' -f 1
    else
        shasum -a 256 "$1" | cut -d ' ' -f 1
    fi
}

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
target="$repo_root/bin/tailwindcss"

if [[ -x "$target" && "$(sha256_of "$target")" == "$expected" ]]; then
    echo "fetch_tailwind: bin/tailwindcss is already Tailwind $VERSION."
    exit 0
fi

mkdir -p "$repo_root/bin"
download="$(mktemp "$repo_root/bin/tailwindcss.XXXXXX")"
trap 'rm -f "$download"' EXIT

url="https://github.com/tailwindlabs/tailwindcss/releases/download/$VERSION/$asset"
echo "fetch_tailwind: downloading $url"
curl --fail --silent --show-error --location --output "$download" "$url"

actual="$(sha256_of "$download")"
if [[ "$actual" != "$expected" ]]; then
    {
        echo "fetch_tailwind: the download does not match the pinned sha256, so it was not kept."
        echo "  expected $expected"
        echo "  got      $actual"
    } >&2
    exit 1
fi

chmod +x "$download"
mv "$download" "$target"
echo "fetch_tailwind: installed Tailwind $VERSION at bin/tailwindcss."
