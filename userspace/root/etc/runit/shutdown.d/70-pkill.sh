# Never SIGKILL an in-progress SPI NOR boot firmware write; cap wait so shutdown cannot hang.
if [ -e /run/lock/vamos-boot-firmware.lock ]; then
    msg "Waiting for boot firmware update to finish..."
    flock -s -w 60 /run/lock/vamos-boot-firmware.lock true 2>/dev/null || true
fi

msg "Sending TERM signal to processes..."
pkill --inverse -s0,1 -TERM 2>/dev/null || true

# Note: procps pgrep/pkill translates -s0 to its own SID, so `pgrep --inverse -s0,1`
# matches kernel threads (SID 0) and never exits early. Check /proc directly instead.
vamos_self_sid=1
if read -r _tail < /proc/self/stat 2>/dev/null; then
    _tail=${_tail##*) }
    set -- $_tail
    vamos_self_sid=$4
fi
vamos_has_user_procs() {
    for _p in /proc/[0-9]*; do
        _pid=${_p#/proc/}
        [ "$_pid" = "1" ] && continue
        { read -r _tail < "$_p/stat"; } 2>/dev/null || continue
        _tail=${_tail##*) }
        set -- $_tail
        # $1=state $4=session (SID 0 = kernel thread)
        [ "$1" = "Z" ] || [ "$4" = "0" ] || [ "$4" = "1" ] || [ "$4" = "$vamos_self_sid" ] && continue
        return 0
    done
    return 1
}

for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    vamos_has_user_procs || break
    sleep 0.05
done
if vamos_has_user_procs; then
    msg "Sending KILL signal to processes..."
    pkill --inverse -s0,1 -KILL 2>/dev/null || true
fi
