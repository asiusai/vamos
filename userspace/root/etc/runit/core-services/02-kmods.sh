#!/bin/sh
# vim: set ts=4 sw=4 et:

[ -n "$IS_CONTAINER" ] && exit 0

# Do not try to load modules if kernel does not support them.
[ ! -e /proc/modules ] && exit 0

# Load Bluetooth in parallel with Wi-Fi firmware download (independent USB interfaces).
modprobe -q btusb &
bt_pid=$!
modules-load -v | tr '\n' ' ' | sed 's:insmod [^ ]*/::g; s:\.ko\(\.gz\)\? ::g'
wait "$bt_pid" 2>/dev/null || true
echo
