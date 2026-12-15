#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CBMC="${CBMC:-$(command -v cbmc || echo "$HOME/.local/bin/cbmc")}"

if [[ ! -x "$CBMC" ]]; then
  echo "error: cbmc binary not found (set CBMC=/path/to/cbmc)" >&2
  exit 1
fi

FLAGS=(
  --bounds-check
  --pointer-check
  --div-by-zero-check
  --signed-overflow-check
  --undefined-shift-check
  --pointer-overflow-check
  --float-div-by-zero-check
  --unwinding-assertions
  --unwind 60
  --sat-solver cadical
  --verbosity 4
)

PASS=0
FAIL=0

run_proof() {
  local file="$1" fn="$2"
  printf "%-44s " "$fn"
  local t0 t1 out rc
  t0=$(date +%s%3N)
  set +e
  out=$("$CBMC" "${FLAGS[@]}" --function "$fn" "$DIR/$file" 2>&1)
  rc=$?
  set -e
  t1=$(date +%s%3N)
  if [ "$rc" -eq 0 ]; then
    PASS=$((PASS + 1))
    printf "PASS (%5d ms)\n" "$((t1 - t0))"
  else
    FAIL=$((FAIL + 1))
    printf "FAIL rc=%d (%5d ms)\n" "$rc" "$((t1 - t0))"
    echo "$out" | grep -E "FAILURE|error:|VERIFICATION" | head -n 15
  fi
}

echo "CBMC: $("$CBMC" --version)"
echo "== VamOS varwatch =="
run_proof proof_varwatch.c proof_varwatch_parse_uint
run_proof proof_varwatch.c proof_varwatch_threshold_math
run_proof proof_varwatch.c proof_varwatch_extreme_values
run_proof proof_varwatch.c proof_varwatch_dot_filter

echo "== VamOS power-monitor =="
run_proof proof_power_monitor.c proof_power_monitor_max2
run_proof proof_power_monitor.c proof_power_monitor_valid_config
run_proof proof_power_monitor.c proof_power_monitor_shutdown_logic
run_proof proof_power_monitor.c proof_power_monitor_ssh_port_match

echo "== VamOS usb-role =="
run_proof proof_usb_role.c proof_usb_role_is_usb_device
run_proof proof_usb_role.c proof_usb_role_netlink_match
run_proof proof_usb_role.c proof_usb_role_state_machine

echo ""
echo "Summary: $PASS passed, $FAIL failed"
exit "$FAIL"
