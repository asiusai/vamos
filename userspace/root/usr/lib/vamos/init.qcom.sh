#!/bin/bash

start_remoteprocs() {
  local expected_name remoteproc state
  local pending=()
  local pids=()

  for expected_name in "$@"; do
    local found=0
    for remoteproc in /sys/class/remoteproc/remoteproc*; do
      [ -e "$remoteproc/name" ] || continue
      [ "$(cat "$remoteproc/name")" = "$expected_name" ] || continue
      found=1
      state=$(cat "$remoteproc/state")
      case "$state" in
        running|attached)
          echo "$expected_name remote processor already $state"
          ;;
        offline)
          echo "starting $expected_name remote processor"
          (echo start > "$remoteproc/state" || echo "failed to trigger $expected_name remote processor" >&2) &
          pids+=("$!")
          pending+=("$expected_name:$remoteproc")
          ;;
        *)
          echo "waiting for $expected_name remote processor (state: $state)"
          pending+=("$expected_name:$remoteproc")
          ;;
      esac
      break
    done
    if [ "$found" -eq 0 ]; then
      echo "$expected_name remote processor not found" >&2
    fi
  done

  local pid
  for pid in "${pids[@]}"; do
    wait "$pid" || true
  done

  local item
  for item in "${pending[@]}"; do
    expected_name=${item%%:*}
    remoteproc=${item#*:}
    state=""
    for _ in {1..500}; do
      state=$(cat "$remoteproc/state")
      case "$state" in
        running|attached)
          echo "$expected_name remote processor $state"
          break
          ;;
      esac
      sleep 0.02
    done
    case "$state" in
      running|attached) ;;
      *) echo "failed to start $expected_name remote processor (state: $state)" >&2 ;;
    esac
  done
}

# The remoteproc drivers probe before the real root filesystem is mounted, so
# their first firmware request can fail with ENOENT. Retry after runit starts,
# when the pinned ADSP and CDSP firmware is available under /lib/firmware.
start_remoteprocs adsp cdsp || true

if [ "${1:-}" = "--remoteprocs-only" ]; then
  exit 0
fi

# bring all CPU cores online
for i in {0..7}; do
  p="/sys/devices/system/cpu/cpu${i}/online"
  [ -w "$p" ] && [ "$(cat "$p" 2>/dev/null || true)" != "1" ] && echo 1 > "$p" 2>/dev/null || true
done

# set all CPU policies to performance governor at max frequency
for p in 0 4 7; do
  g="/sys/devices/system/cpu/cpufreq/policy${p}/scaling_governor"
  [ -w "$g" ] && [ "$(cat "$g" 2>/dev/null || true)" != "performance" ] && echo performance > "$g" 2>/dev/null || true
done

# set GPU to max frequency (userspace governor, Adreno 643L max = 812MHz)
[ -w /sys/class/devfreq/3d00000.gpu/governor ] && echo userspace > /sys/class/devfreq/3d00000.gpu/governor 2>/dev/null || true
[ -w /sys/class/devfreq/3d00000.gpu/userspace/set_freq ] && echo 812000000 > /sys/class/devfreq/3d00000.gpu/userspace/set_freq 2>/dev/null || true

# Let the external USB-C controller and PHYs runtime-suspend when unplugged (also without a stack).
[ -w /sys/devices/platform/soc@0/a600000.usb/power/autosuspend_delay_ms ] && \
  echo 1000 > /sys/devices/platform/soc@0/a600000.usb/power/autosuspend_delay_ms 2>/dev/null || true
for dev in a600000.usb 88e3000.phy 88e8000.phy; do
  [ -w "/sys/devices/platform/soc@0/${dev}/power/control" ] && \
    echo auto > "/sys/devices/platform/soc@0/${dev}/power/control" 2>/dev/null || true
done
