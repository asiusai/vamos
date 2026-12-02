# The root overlay keeps its upper directory on userdata. The unmount step before
# this one removes /data from the mount table, but the overlay keeps the
# filesystem writable, and each boot then replayed the ext4 journal.
# The root is read-only now: mount userdata again and make it read-only.
if [ -z "$IS_CONTAINER" ] && [ -b "$vamos_data_source" ]; then
    mountpoint -q /data || mount "$vamos_data_source" /data
    mount -o remount,ro /data || echo "WARN: userdata is still writable at shutdown"
    sync
fi
