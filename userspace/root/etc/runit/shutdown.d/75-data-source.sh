# Remember the userdata device for 85-data-readonly.sh: the unmount step removes /data from the mount table.
vamos_data_source="$(findmnt -n -o SOURCE /data 2>/dev/null)"
