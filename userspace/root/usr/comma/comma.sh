#!/usr/bin/env bash
# Void Linux version - uses sv instead of systemctl

# openpilot/run already runs under bash -l; source /etc/profile only when not yet loaded.
[ -n "${VIRTUAL_ENV:-}" ] || source /etc/profile

# Add venv to PATH for Void
export PATH="/usr/local/venv/bin:$PATH"

SETUP="/usr/comma/setup"
RESET="/usr/comma/reset"
CONTINUE="/data/continue.sh"
RESET_TRIGGER="/data/__system_reset__"

[ "$(stat -c %U /data 2>/dev/null)" = "comma" ] || sudo chown comma: /data
[ "$(stat -c %U /data/media 2>/dev/null)" = "comma" ] || sudo chown comma: /data/media

handle_setup_access () {
  # Keep SSH available during setup, but do not install static setup keys.
  if [[ ! -e /data/continue.sh ]]; then
    if [ ! -e /data/params/d ]; then
      mkdir -p /data/params/d_tmp
      ln -s /data/params/d_tmp /data/params/d
    fi

    echo -n 1 > /data/params/d/SshEnabled
  fi
}

# factory reset handling
if [ ! -f /tmp/booted ]; then
  touch /tmp/booted
  if [ -f "$RESET_TRIGGER" ]; then
    echo "launching system reset, reset trigger present"
    $RESET
  fi
fi

# setup /data/tmp
rm -rf /data/tmp
mkdir -p /data/tmp

# symlink vscode to userdata
mkdir -p /data/tmp/vscode-server
ln -sfn /data/tmp/vscode-server ~/.vscode-server
ln -sfn /data/tmp/vscode-server ~/.cursor-server
ln -sfn /data/tmp/vscode-server ~/.windsurf-server

while true; do
  pkill -f "$SETUP" || true
  handle_setup_access

  if [ -f $CONTINUE ] && git -C /data/openpilot rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    mkdir -p /data/params/d
    rm -f /data/params/d/AthenadPairingUntil
    for key in AlphaLongitudinalEnabled ExperimentalMode ExperimentalModeConfirmed; do
      [[ -e "/data/params/d/$key" ]] || echo -n 1 > "/data/params/d/$key"
    done

    exec "$CONTINUE"
  fi

  if [[ ! -e $CONTINUE ]]; then
    echo "No openpilot workload configured; leaving vamOS services running"
    exit 0
  fi
  if ! "$SETUP"; then
    echo "headless setup is waiting for recovery conditions"
    sleep 30
  fi
done
