#!/bin/bash

start_remoteproc() {
  local expected_name=$1
  local remoteproc state

  for remoteproc in /sys/class/remoteproc/remoteproc*; do
    [ -e "$remoteproc/name" ] || continue
    [ "$(cat "$remoteproc/name")" = "$expected_name" ] || continue

    state=$(cat "$remoteproc/state")
    case "$state" in
      running|attached)
        echo "$expected_name remote processor already $state"
        return 0
        ;;
      offline)
        echo "starting $expected_name remote processor"
        echo start > "$remoteproc/state" || return 1
        ;;
      *)
        echo "waiting for $expected_name remote processor (state: $state)"
        ;;
    esac

    for _ in {1..100}; do
      state=$(cat "$remoteproc/state")
      case "$state" in
        running|attached)
          echo "$expected_name remote processor $state"
          return 0
          ;;
      esac
      sleep 0.1
    done
    echo "failed to start $expected_name remote processor (state: $state)" >&2
    return 1
  done

  echo "$expected_name remote processor not found" >&2
  return 1
}

# The remoteproc drivers probe before the real root filesystem is mounted, so
# their first firmware request can fail with ENOENT. Retry after runit starts,
# when the pinned ADSP and CDSP firmware is available under /lib/firmware.
start_remoteproc adsp || true
start_remoteproc cdsp || true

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
