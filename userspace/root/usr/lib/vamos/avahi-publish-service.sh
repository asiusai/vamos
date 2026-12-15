#!/bin/bash

# Read the raw device model
RAW_MODEL=$(tr -d '\0' < /sys/firmware/devicetree/base/model)

# Extract the short device type, for example "v0".
MODEL="${RAW_MODEL#Asius }"
MODEL="${MODEL#asius }"
MODEL=$(printf '%s\n' "$MODEL" | awk '{print tolower($1)}')

[ -z "$MODEL" ] && MODEL="unknown"

HOSTNAME=$(hostname)
SERVICE_NAME="VamOS SSH - $MODEL - [$HOSTNAME]"

# The alias is the device name that the user set, or the device model.
ALIAS=$(grep -E '\S' /data/vamos/settings/DeviceName 2>/dev/null | head -n 1 || true)
[ -n "$ALIAS" ] || ALIAS="$RAW_MODEL"

# Publish avahi service
exec avahi-publish -s "$SERVICE_NAME" _ssh._tcp 22 "vendor=asius" "device=vamos" "model=$MODEL" "alias=$ALIAS"
