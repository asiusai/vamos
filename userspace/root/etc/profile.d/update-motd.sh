#!/bin/sh
# Generate /run/motd from update-motd.d scripts on interactive login shells only
case "$-" in
  *i*) run-parts /etc/update-motd.d >/run/motd 2>/dev/null ;;
esac
