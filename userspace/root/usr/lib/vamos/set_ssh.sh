#!/bin/bash
# USB maintenance remains available when the app disables remote SSH.
set -eu
exec 9>/run/asius-ssh.lock
flock 9
SSH_WANT="0"
SSH_REMOTE_RULE='tcp dport 22 iifname != "usb0" drop'
if [ "$(cat /data/vamos/settings/SshEnabled 2>/dev/null || true)" = "1" ]; then
  SSH_WANT="1"
  SSH_REMOTE_RULE=""
fi
if [ "$(cat /run/asius-ssh.applied 2>/dev/null || true)" = "$SSH_WANT" ] && nft list table inet asius_ssh >/dev/null 2>&1; then
  exit 0
fi
nft list table inet asius_ssh >/dev/null 2>&1 || nft add table inet asius_ssh
# One nftables transaction replaces both guards without an unprotected interval.
nft -f - <<RULES
flush table inet asius_ssh
add chain inet asius_ssh input { type filter hook input priority -10; policy accept; }
add rule inet asius_ssh input ip daddr 192.168.42.2 tcp dport 22 iifname != "usb0" drop
${SSH_REMOTE_RULE:+add rule inet asius_ssh input $SSH_REMOTE_RULE}
RULES
printf '%s\n' "$SSH_WANT" > /run/asius-ssh.applied
