#!/usr/bin/env bash
set -euo pipefail

# Build Panda H7 bootstub and signed application firmware from the vamos/panda
# and vamos/opendbc submodules into vamos/build/panda/ without dirtying either submodule.
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." >/dev/null && pwd)"
PANDA_DIR="$DIR/panda"
OPENDBC_DIR="$DIR/opendbc"
OUT_DIR="${VAMOS_PANDA_OUT:-$DIR/build/panda}"
TMP_DIR="$DIR/build/tmp-panda"

if [ ! -f "$PANDA_DIR/board/main.c" ] || [ ! -f "$OPENDBC_DIR/opendbc/safety/safety.h" ]; then
  echo "ERROR: panda/ or opendbc/ submodule missing; run git -C vamos submodule update --init" >&2
  exit 1
fi

# Locate arm-none-eabi-gcc on PATH or in the monorepo openpilot venv.
if ! command -v arm-none-eabi-gcc >/dev/null 2>&1; then
  MONO_VENV="$DIR/../openpilot/.venv/bin"
  if [ -x "$MONO_VENV/arm-none-eabi-gcc" ]; then
    export PATH="$MONO_VENV:$PATH"
  else
    echo "ERROR: arm-none-eabi-gcc not found on PATH (or in $MONO_VENV)" >&2
    exit 1
  fi
fi

mkdir -p "$OUT_DIR" "$TMP_DIR/obj"

RELEASE="${VAMOS_PANDA_RELEASE:-}"
CERT="${VAMOS_PANDA_CERT:-}"
if [ -n "$RELEASE" ]; then
  BUILD_TYPE="RELEASE"
  if [ -z "$CERT" ] || [ ! -f "$CERT" ]; then
    echo "ERROR: VAMOS_PANDA_RELEASE requires VAMOS_PANDA_CERT pointing to the signing key" >&2
    exit 1
  fi
  EXTRA_DEF=()
else
  BUILD_TYPE="DEBUG"
  CERT="$PANDA_DIR/board/crypto/certs/debug"
  EXTRA_DEF=("-DALLOW_DEBUG")
fi

GIT_REV="$(git -C "$PANDA_DIR" rev-parse --short=8 HEAD 2>/dev/null || echo unknown)"
GITVERSION="DEV-${GIT_REV}-${BUILD_TYPE}"

# Generate cert.h and packet version hashes into TMP_DIR (matches panda/SConscript).
python3 - "$PANDA_DIR" "$OPENDBC_DIR" "$TMP_DIR" <<'PY'
import base64, hashlib, os, sys

panda_dir, opendbc_dir, tmp_dir = sys.argv[1:4]

def to_c_uint32(x: int) -> str:
  nums = []
  for _ in range(0x20):
    nums.append(x % (2**32))
    x //= (2**32)
  return "{" + "U,".join(map(str, nums)) + "U}"

def get_key_header(name: str) -> list[str]:
  pub = os.path.join(panda_dir, "board", "crypto", "certs", f"{name}.pub")
  with open(pub, "rb") as f:
    key = base64.b64decode(f.read().split()[1])
  values = []
  for _ in range(3):
    length = int.from_bytes(key[:4], "big")
    values.append(key[4:4 + length])
    key = key[4 + length:]
  _, e, n = values
  e, n = int.from_bytes(e, "big"), int.from_bytes(n, "big")
  assert n.bit_length() == 1024
  rr = pow(2**1024, 2, n)
  n0inv = 2**32 - pow(n, -1, 2**32)
  return [
    f"RSAPublicKey {name}_rsa_key = {{",
    "  .len = 0x20,",
    f"  .n0inv = {n0inv}U,",
    f"  .n = {to_c_uint32(n)},",
    f"  .rr = {to_c_uint32(rr)},",
    f"  .exponent = {e},",
    "};",
  ]

def version_hash(path: str) -> int:
  with open(path, "rb") as f:
    return int.from_bytes(hashlib.sha256(f.read().replace(b"\r", b"")).digest()[:4], "little")

os.makedirs(os.path.join(tmp_dir, "board", "obj"), exist_ok=True)
with open(os.path.join(tmp_dir, "board", "obj", "cert.h"), "w") as f:
  f.write("#pragma once\n\n")
  for name in ("debug", "release"):
    f.write("\n".join(get_key_header(name)) + "\n")

hh = version_hash(os.path.join(panda_dir, "board", "health.h"))
ch = version_hash(os.path.join(opendbc_dir, "opendbc", "safety", "can.h"))
with open(os.path.join(tmp_dir, "version_defs.txt"), "w") as f:
  f.write(f"-DHEALTH_PACKET_VERSION=0x{hh:08X}U\n-DCAN_PACKET_VERSION_HASH=0x{ch:08X}U\n")
PY

mapfile -t VER_DEFS < "$TMP_DIR/version_defs.txt"

LINKER="board/stm32h7/stm32h7x5_flash.ld"
STARTUP="board/stm32h7/startup_stm32h7x5xx.s"

(
  cd "$PANDA_DIR"
  COMMON_FLAGS=(
    -mcpu=cortex-m7 -mhard-float -mfpu=fpv5-d16
    -DSTM32H7 -DSTM32H725xx
    -Wall -Wextra -Wstrict-prototypes -Werror
    -mlittle-endian -mthumb -nostdlib -fno-builtin -std=gnu11 -fmax-errors=1
    "-T$LINKER"
    -fsingle-precision-constant -fdata-sections -Os -g
    "-DGITVERSION=\"$GITVERSION\""
    "${VER_DEFS[@]}"
    "${EXTRA_DEF[@]}"
    "-I$TMP_DIR"
    -I.
    -Iboard/stm32h7/inc
    "-I$OPENDBC_DIR"
  )

  arm-none-eabi-gcc "${COMMON_FLAGS[@]}" -c "$STARTUP" -o "$TMP_DIR/obj/startup.o"
  arm-none-eabi-gcc "${COMMON_FLAGS[@]}" -c board/stm32h7/self_test.s -o "$TMP_DIR/obj/self_test.o"

  # Bootstub
  BS_FLAGS=("${COMMON_FLAGS[@]}" -DBOOTSTUB)
  arm-none-eabi-gcc "${BS_FLAGS[@]}" -c board/crypto/rsa.c -o "$TMP_DIR/obj/rsa.o"
  arm-none-eabi-gcc "${BS_FLAGS[@]}" -c board/crypto/sha.c -o "$TMP_DIR/obj/sha.o"
  arm-none-eabi-gcc "${BS_FLAGS[@]}" -c board/bootstub.c -o "$TMP_DIR/obj/bootstub.o"
  arm-none-eabi-gcc "${BS_FLAGS[@]}" \
    "$TMP_DIR/obj/startup.o" "$TMP_DIR/obj/rsa.o" "$TMP_DIR/obj/sha.o" "$TMP_DIR/obj/bootstub.o" \
    -o "$TMP_DIR/obj/bootstub.elf"
  arm-none-eabi-objcopy -O binary "$TMP_DIR/obj/bootstub.elf" "$OUT_DIR/bootstub.panda_h7.bin"

  # Main app + signature
  arm-none-eabi-gcc "${COMMON_FLAGS[@]}" -c board/main.c -o "$TMP_DIR/obj/main.o"
  arm-none-eabi-gcc -Wl,--section-start,.isr_vector=0x8020000 "${COMMON_FLAGS[@]}" \
    "$TMP_DIR/obj/startup.o" "$TMP_DIR/obj/self_test.o" "$TMP_DIR/obj/main.o" \
    -o "$TMP_DIR/obj/main.elf"
  arm-none-eabi-objcopy -O binary "$TMP_DIR/obj/main.elf" "$TMP_DIR/obj/main.bin"
)
SETLEN=1 python3 "$PANDA_DIR/board/crypto/sign.py" "$TMP_DIR/obj/main.bin" "$OUT_DIR/panda_h7.bin.signed" "$CERT"

printf '%s\n' "$GITVERSION" > "$OUT_DIR/version"
sha256sum "$OUT_DIR/bootstub.panda_h7.bin" "$OUT_DIR/panda_h7.bin.signed"
