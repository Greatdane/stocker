#!/usr/bin/env bash
# Remakes src/stocker/web/static/vendor/echarts.custom.min.js: Apache ECharts
# with only the chart types and components the pages draw (see entry.js).
#
# Needs Node.js 18 or newer and npm, and the network to fetch the two packages
# pinned in package.json (echarts, and esbuild to bundle it). Node is needed
# only to remake this file, never to build, test or run stocker.
#
#   scripts/echarts/build.sh
#
# The packages are installed in a temporary directory, exactly as
# package-lock.json names them (npm checks each against its integrity hash),
# so nothing is left in the repository but the built file.
#
# To move to a newer release:
#   1. change the version of echarts (or esbuild) in package.json;
#   2. in this directory run `npm install --package-lock-only --ignore-scripts`;
#   3. run this script, and put the sha256 it prints in
#      src/stocker/web/static/vendor/CHECKSUMS;
#   4. bring the echarts, zrender, tslib and d3 entries of THIRD_PARTY_LICENSES,
#      and the echarts.LICENSE* and echarts.NOTICE files beside the built file,
#      up to date from the new packages: echarts/LICENSE, echarts/NOTICE,
#      echarts/licenses/LICENSE-d3, zrender/LICENSE and tslib/LICENSE.txt.
#      echarts/LICENSE lists the code ECharts copied from elsewhere, file by
#      file; check which of those files the build now takes in (esbuild's
#      --metafile shows them). Today it is util/number and scale/Time, from d3.
# tests/test_packaging.py checks the checksum, the versions and the entries.

set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
out="$here/../../src/stocker/web/static/vendor/echarts.custom.min.js"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
cp "$here/package.json" "$here/package-lock.json" "$here/entry.js" "$work/"

cd "$work"
npm ci --ignore-scripts --no-audit --no-fund

version_of() {
    node -p "require('./package-lock.json').packages['node_modules/$1'].version"
}
banner="/*! Apache ECharts $(version_of echarts) (Apache-2.0), a custom build for stocker: \
see scripts/echarts/. Contains zrender $(version_of zrender) (BSD-3-Clause), \
tslib $(version_of tslib) (0BSD) and code from d3 (BSD-3-Clause). Licences: the \
echarts.LICENSE* and echarts.NOTICE files beside this file, and THIRD_PARTY_LICENSES. */"

node_modules/.bin/esbuild entry.js \
    --bundle --minify --format=iife --global-name=echarts \
    --legal-comments=inline \
    --banner:js="$banner" \
    --outfile="$out"

echo "Built $(wc -c <"$out" | tr -d ' ') bytes. The line for CHECKSUMS:"
(cd "$(dirname "$out")" && shasum -a 256 echarts.custom.min.js)
