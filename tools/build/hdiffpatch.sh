#!/bin/sh
# Build the pinned HDiffPatch tools for delta OS updates.
# Usage: hdiffpatch.sh OUTPUT_DIR TARGET...   (TARGET: hpatchz for the device, hdiffz for packaging)
# Only uncompressed diffs are used: the update manifest compresses each diff with xz.
set -eu

VERSION=5.1.3
SHA256=435c46447e7a1ace0327b67da2ec50a06e7f02d19960a182b493ff2e3f91c2b0
URL="https://github.com/sisong/HDiffPatch/archive/refs/tags/v${VERSION}.tar.gz"

output=$1
shift
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
curl -LfsS "$URL" -o "$work/src.tar.gz"
echo "$SHA256  $work/src.tar.gz" | sha256sum -c - >/dev/null
tar -xzf "$work/src.tar.gz" -C "$work"
make -C "$work/HDiffPatch-$VERSION" -j"$(nproc)" "CC=${CC:-cc}" "CXX=${CXX:-c++}" \
  DIR_DIFF=0 MT=1 LDEF=0 LZMA=0 ZSTD=0 MD5=0 XXH=0 VCD=0 BSD=0 BZIP2=0 ZLIB=0 "$@" >/dev/null
mkdir -p "$output"
for target in "$@"; do
  install -m 755 "$work/HDiffPatch-$VERSION/$target" "$output/$target"
done
