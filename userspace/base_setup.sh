#!/bin/bash
set -e

USERNAME=vamos
PASSWD=vamos

mkdir -p /etc/xbps.d
cp /usr/share/xbps.d/*-repository-*.conf /etc/xbps.d/

# Hold base-files: buildkit's qemu-user sandbox cannot replace /etc/mtab during
# a base-files upgrade (`Operation not permitted` on the symlink overwrite).
# The tarball's base-files is good enough for our purposes; skip the upgrade.
xbps-pkgdb -m hold base-files

# Never install packages that only unused features need: git pulls perl through
# its send-email modules, and base-container pulls the nvi editor.
cat > /etc/xbps.d/vamos-ignore.conf <<'EOF'
ignorepkg=perl-Authen-SASL
ignorepkg=perl-MIME-tools
ignorepkg=perl-Net-SMTP-SSL
ignorepkg=nvi
EOF

# Update xbps first, then full system upgrade (base-files held)
xbps-install -Syu xbps -y
xbps-install -Syu -y

# Install only the runtime, operator, debug, and clang-based build packages.
# Unwrap base-container-full so unused filesystems/docs (btrfs/xfs/f2fs/kbd/man-pages/dhcpcd/nvi)
# are removed cleanly while preserving the essential base tools.
xbps-install -y \
  base-minimal \
  runit-void \
  bash \
  coreutils \
  glibc-locales \
  ncurses \
  file \
  less \
  e2fsprogs \
  dosfstools \
  eudev \
  openssh \
  pciutils \
  sudo \
  shadow \
  curl \
  ca-certificates \
  alsa-utils \
  avahi \
  avahi-utils \
  bc \
  busybox \
  bluez \
  clang22 \
  make \
  pkg-config \
  patch \
  xz \
  unzip \
  chrony \
  gdb \
  git \
  hostapd \
  htop \
  inotify-tools \
  iproute2 \
  iputils \
  jq \
  kmod \
  libcurl \
  logrotate \
  nano \
  NetworkManager \
  nftables \
  portaudio \
  rsync \
  rsyslog \
  sqlite \
  tmux \
  usbutils \
  iw \
  wpa_supplicant \
  cronie \
  alacritty-terminfo \
  contour-terminfo \
  foot-terminfo \
  ghostty-terminfo \
  kitty-terminfo \
  ncurses-term

# Mark kept packages from base-container-full as manual, then remove base-container-full.
# xbps-remove -O does not see its old dependencies as orphans, so remove them by name.
xbps-pkgdb -m manual \
  base-minimal runit-void bash coreutils glibc-locales ncurses file less \
  e2fsprogs dosfstools eudev openssh pciutils sudo shadow iproute2 iputils iw kmod
xbps-remove -y base-container-full
unused=""
for package in btrfs-progs xfsprogs f2fs-tools kbd man-pages mdocml dhcpcd traceroute nvi \
  perl perl-Authen-SASL perl-MIME-tools perl-Net-SMTP-SSL; do
  if xbps-query "$package" >/dev/null 2>&1; then
    unused="$unused $package"
  fi
done
if [ -n "$unused" ]; then
  # -F: base-container and git still name nvi and the perl modules (ignored above).
  xbps-remove -Fy $unused
fi
xbps-remove -Oy
for package in btrfs-progs xfsprogs kbd man-pages nvi perl; do
  if xbps-query "$package" >/dev/null 2>&1; then
    echo "ERROR: unused package $package is still installed" >&2
    exit 1
  fi
done

# Use clang/clang++ as the system C/C++ compiler (no gcc/base-devel installed).
ln -sf clang /usr/bin/cc
ln -sf clang++ /usr/bin/c++

# Let runtime compilers discover the single LLVM library without development headers.
libllvm=$(cd /usr/lib && echo llvm/22/lib/libLLVM.so.22* | awk '{print $1}')
test -e "/usr/lib/$libllvm"
ln -sf "$libllvm" /usr/lib/libLLVM.so

# Create privileged user (use /usr/bin/bash - Void Linux path). Keep UID and GID
# 1000: files on /data stay accessible after an OS update.
useradd -m -u 1000 -U -s /usr/bin/bash $USERNAME
test "$(id -u "$USERNAME"):$(id -g "$USERNAME")" = 1000:1000
# Void's chpasswd PAM policy uses pam_permit and leaves new accounts locked.
# Select the hash method explicitly so the physical recovery password is set.
echo "$USERNAME:$PASSWD" | chpasswd -c SHA512
test "$(passwd -S "$USERNAME" | awk '{print $2}')" = P
groupadd -f gpio
groupadd -f gpu
usermod -aG wheel,video,audio,disk,dialout,gpio,gpu $USERNAME
if getent group bluetooth >/dev/null; then
  usermod -aG bluetooth $USERNAME
fi

# The installed program runs as user program: hardware groups, no sudo except
# /etc/sudoers.d/program. It can never read the device root secret.
useradd -m -u 1010 -U -s /usr/bin/bash program
test "$(id -u program):$(id -g program)" = 1010:1010
usermod -aG video,audio,dialout,gpio,gpu program
# vamos-agent runs the agent. Only it (and root) reads /persist/asius/identity.seed.
useradd -M -u 1020 -U -d /var/lib/vamos-agent -s /usr/bin/nologin vamos-agent
test "$(id -u vamos-agent):$(id -g vamos-agent)" = 1020:1020
install -d -o vamos-agent -g vamos-agent -m 0700 /var/lib/vamos-agent
usermod -aG audio,gpio vamos-agent
if getent group bluetooth >/dev/null; then
  usermod -aG bluetooth vamos-agent
fi

# Set kernel params
echo "net.ipv4.conf.all.rp_filter = 2" >> /etc/sysctl.conf
echo "vm.dirty_expire_centisecs = 200" >> /etc/sysctl.conf
# Several users share /data and /tmp: no link, FIFO, or file planting, and no
# keystroke injection into another user's terminal.
cat >> /etc/sysctl.conf <<'SYSCTL'
fs.protected_symlinks = 1
fs.protected_hardlinks = 1
fs.protected_fifos = 2
fs.protected_regular = 2
dev.tty.legacy_tiocsti = 0
SYSCTL

# Raise the process priority limits of the user
echo "$USERNAME - rtprio 100" >> /etc/security/limits.conf
echo "$USERNAME - nice -10" >> /etc/security/limits.conf
echo "program - rtprio 100" >> /etc/security/limits.conf
echo "program - nice -10" >> /etc/security/limits.conf

# Locale setup
echo "en_US.UTF-8 UTF-8" >> /etc/default/libc-locales
xbps-reconfigure -f glibc-locales

# Create dirs
mkdir -p /data /persist /config /system
chown $USERNAME:$USERNAME /data
chown $USERNAME:$USERNAME /persist
chown root:root /config

# Sudo rules: /etc/sudoers.d/ in the root overlay (owner, agent, and program).
# Only wheel members (the owner) may use su: the program must not log in as the owner with its password.
sed -i 's/^auth\s\+sufficient\s\+pam_rootok.so$/&\nauth\t\trequired\tpam_wheel.so use_uid/' /etc/pam.d/su
grep -q '^auth.*pam_wheel.so use_uid' /etc/pam.d/su

# Setup /bin/sh symlink to bash
ln -sf /usr/bin/bash /bin/sh

# Enable essential services
ln -sf /etc/sv/dbus /etc/runit/runsvdir/default/
ln -sf /etc/sv/wpa_supplicant /etc/runit/runsvdir/default/
ln -sf /etc/sv/NetworkManager /etc/runit/runsvdir/default/
ln -sf /etc/sv/sshd /etc/runit/runsvdir/default/
ln -sf /etc/sv/avahi-daemon /etc/runit/runsvdir/default/
ln -sf /etc/sv/cronie /etc/runit/runsvdir/default/

# Disable all virtual ttys (only serial console needed)
rm -f /etc/runit/runsvdir/default/agetty-tty1
rm -f /etc/runit/runsvdir/default/agetty-tty2
rm -f /etc/runit/runsvdir/default/agetty-tty3
rm -f /etc/runit/runsvdir/default/agetty-tty4
rm -f /etc/runit/runsvdir/default/agetty-tty5
rm -f /etc/runit/runsvdir/default/agetty-tty6

# Enable serial console (ttyMSM0 for hardware, ttyAMA0 for QEMU)
ln -sf /etc/sv/agetty-ttyMSM0 /etc/runit/runsvdir/default/ 2>/dev/null
ln -sf /etc/sv/agetty-ttyAMA0 /etc/runit/runsvdir/default/ 2>/dev/null

# Install uv (Python package manager)
export XDG_DATA_HOME="/usr/local"
curl -LfsS https://github.com/astral-sh/uv/releases/download/0.13.4/uv-aarch64-unknown-linux-gnu.tar.gz -o /tmp/uv.tar.gz
echo '1ae72b4718729e2ccc4f1ae2c6d1e531ca8467800e0546e9130b3886023a60ab  /tmp/uv.tar.gz' | sha256sum -c -
tar -xzf /tmp/uv.tar.gz -C /tmp
install -m 755 /tmp/uv-aarch64-unknown-linux-gnu/uv /tmp/uv-aarch64-unknown-linux-gnu/uvx /usr/local/bin/
rm -rf /tmp/uv.tar.gz /tmp/uv-aarch64-unknown-linux-gnu

python_version=$(cat /tmp/vamos/.python-version)
uv python install "$python_version"
uv venv "$XDG_DATA_HOME/venv" --seed --python "$python_version"

echo "base_setup.sh complete"
