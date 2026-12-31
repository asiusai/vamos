# Fallback when vamos-clock was not running to checkpoint on SIGTERM during 10-sv-stop.sh.
if [ ! -f /run/vamos-clock-checkpointed ]; then
  /usr/bin/vamos-clock checkpoint || echo "WARN: failed to save clock at shutdown"
fi
