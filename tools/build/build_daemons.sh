#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." >/dev/null && pwd)"
OUT="$DIR/build/daemons"
mkdir -p "$OUT"

echo "Building VamOS native Rust daemons (aarch64-unknown-linux-musl)..."
(
  cd "$DIR/daemons"
  CC_aarch64_unknown_linux_musl="${CC_aarch64_unknown_linux_musl:-aarch64-linux-gnu-gcc}" \
    cargo build --locked --release --target aarch64-unknown-linux-musl
)

BINS=(mcud powerd lightd audiod gnssd imud camd encd vamosd vamos-wifi-scan vamos-sys)
for bin in "${BINS[@]}"; do
  install -m 0755 "$DIR/daemons/target/aarch64-unknown-linux-musl/release/$bin" "$OUT/$bin"
done

ls -lh "$OUT"
