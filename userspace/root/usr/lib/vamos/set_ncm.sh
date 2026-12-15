#!/bin/sh
set -eu

# The external port starts as a USB device. Bind NCM, then hand the port to
# vamos-usb-role, which finds the attached side and selects the role.
controller=a600000.usb
role="/sys/class/usb_role/$controller-role-switch/role"

configfs=/sys/kernel/config
gadget="$configfs/usb_gadget/vamos"

mountpoint -q "$configfs" || mount -t configfs configfs "$configfs"
mkdir -p "$gadget/strings/0x409" "$gadget/configs/c.1/strings/0x409"

printf '0x1d6b' > "$gadget/idVendor"
printf '0x0103' > "$gadget/idProduct"
printf '0x0320' > "$gadget/bcdUSB"
printf '0x0100' > "$gadget/bcdDevice"
printf '%s' "$(/usr/lib/vamos/get-serial.sh)" > "$gadget/strings/0x409/serialnumber"
printf '%s' 'Asius' > "$gadget/strings/0x409/manufacturer"
printf '%s' 'Dragon Q6A NCM' > "$gadget/strings/0x409/product"
printf '%s' 'NCM' > "$gadget/configs/c.1/strings/0x409/configuration"
printf '250' > "$gadget/configs/c.1/MaxPower"

mkdir -p "$gadget/functions/ncm.usb0"
ln -s "$gadget/functions/ncm.usb0" "$gadget/configs/c.1/ncm.usb0" 2>/dev/null || true

# Use the external controller only. The internal controller is a host.
attempt=0
while [ "$attempt" -lt 50 ] && [ ! -e "/sys/class/udc/$controller" ]; do
  attempt=$((attempt + 1))
  sleep 0.1
done
[ -e "/sys/class/udc/$controller" ] || { echo 'NCM: no USB device controller appeared' >&2; exit 1; }

# The gadget stays bound when the port changes its role.
if [ -z "$(cat "$gadget/UDC")" ]; then
  printf '%s' "$controller" > "$gadget/UDC"
fi

attempt=0
while [ "$attempt" -lt 30 ] && ! ip link show usb0 >/dev/null 2>&1; do
  attempt=$((attempt + 1))
  sleep 0.1
done
ip address replace 192.168.42.2/24 dev usb0
ip link set usb0 up

# Start the first host probe now. A Chestnut bridge then reaches SuperSpeed
# before a program looks for it. vamos-usb-role continues from this role.
if [ -w "$role" ]; then
  printf 'host' > "$role"
fi
