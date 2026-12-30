msg "Sending TERM signal to processes..."
pkill --inverse -s0,1 -TERM 2>/dev/null || true
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    pgrep --inverse -s0,1 >/dev/null 2>&1 || break
    sleep 0.05
done
if pgrep --inverse -s0,1 >/dev/null 2>&1; then
    msg "Sending KILL signal to processes..."
    pkill --inverse -s0,1 -KILL 2>/dev/null || true
fi
