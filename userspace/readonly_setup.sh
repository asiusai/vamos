#!/bin/bash
set -e

# Setup symlinks to preserve non-volatile state on userdata

# /etc
rm -rf /etc/timezone /etc/localtime
ln -s /data/vamos/etc/timezone /etc/timezone
ln -s /data/vamos/etc/localtime /etc/localtime
rm -f /etc/machine-id
ln -s /data/vamos/etc/machine-id /etc/machine-id

rm -f /etc/ssh/ssh_host*

rm -rf /etc/NetworkManager/system-connections
ln -s /data/vamos/etc/NetworkManager/system-connections /etc/NetworkManager/system-connections

# setup /usr/default for defaults
mkdir -p /usr/default/
# Keep shadow as a normal file. PAM replaces it atomically during passwd.
# Its vamos entry is saved on userdata after each password change.

rm -rf /var/cache/*
mv /var /usr/default && mkdir /var
# /var is tmpfs at runtime, so keep the xbps database on the rootfs.
mv /usr/default/var/db/xbps /usr/lib/xbps-db

mv /home /usr/default && mkdir /home

# setup mount points
rm -rf /tmp && mkdir /tmp
mkdir -p /rwtmp

# Factory images must not clone host entropy state.
rm -f /usr/default/var/lib/random-seed /usr/default/var/lib/urandom/random-seed
