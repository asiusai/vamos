#!/bin/sh

[ -f /ASIUS ] || exit 0

# Linux at EL2 needs no change. Do not start Python for that answer.
if [ -e /dev/kvm ]; then
  echo "active: /dev/kvm is available; no UEFI change needed"
  exit 0
fi

if [ ! -d /sys/firmware/efi ]; then
  echo "WARN: U-Boot did not complete the Dragon Gunyah EL2 takeover"
  exit 0
fi
echo "=> EL2 is unavailable; arming the Dragon UEFI Hypervisor Override"
/usr/bin/vamos-hypervisor auto
