# vamOS Void Linux Build
# check=error=true

# ################## #
# ###### Base ###### #
# ################## #
FROM scratch AS void-base

# Add Void Linux aarch64 rootfs
ARG VOID_ROOTFS
ADD ${VOID_ROOTFS} /

# Build folder
RUN mkdir -p /tmp/vamos

ARG USERNAME=vamos

# Base system setup
COPY ./userspace/base_setup.sh ./userspace/uv/.python-version /tmp/vamos/
RUN /tmp/vamos/base_setup.sh

# Qualcomm DSP firmware is necessary for audio and board initialization.
# No QNN or FastRPC userspace runtime is installed: programs bring their own DSP code.
COPY ./userspace/audio/QCS6490-Asius-Panda-tplg.bin /tmp/vamos/audio/
COPY ./userspace/install_dsp_firmware.sh ./userspace/dsp_firmware.sh /tmp/vamos/
RUN /tmp/vamos/install_dsp_firmware.sh && rm -rf /tmp/vamos/install_dsp_firmware.sh /tmp/vamos/audio

# ################### #
# ###### vamOS ###### #
# ################### #
FROM void-base

ARG USERNAME=vamos

# Native low-overhead /var/log safety monitor. It replaces a resident
# Python poller while preserving the same last-line-of-defense behavior.
COPY ./userspace/varwatch/varwatch.c /tmp/vamos/varwatch.c
RUN clang -Wall -Wextra -Werror -O2 -o /usr/bin/vamos-varwatch /tmp/vamos/varwatch.c && \
    rm /tmp/vamos/varwatch.c

# Select the external USB port role at run time: host for a USB device, NCM
# device for a PC.
COPY ./userspace/usb-role/usb-role.c /tmp/vamos/usb-role.c
RUN clang -Wall -Wextra -Werror -O2 -o /usr/bin/vamos-usb-role /tmp/vamos/usb-role.c && \
    rm /tmp/vamos/usb-role.c

# Persist a redundant one-shot request for the proven U-Boot EDL command.
COPY ./userspace/reboot-edl/reboot-edl.c /tmp/vamos/reboot-edl.c
RUN clang -Wall -Wextra -Werror -O2 -o /usr/bin/reboot-edl /tmp/vamos/reboot-edl.c && \
    rm /tmp/vamos/reboot-edl.c

# dnsmasq provides DHCP on the USB NCM recovery link.
RUN xbps-install -Sy dnsmasq

# hpatchz applies delta OS updates (HDiffPatch, pinned source, no codecs).
COPY ./tools/build/hdiffpatch.sh /tmp/vamos/hdiffpatch.sh
RUN CC=clang CXX=clang++ sh /tmp/vamos/hdiffpatch.sh /usr/bin hpatchz && rm /tmp/vamos/hdiffpatch.sh && \
    hpatchz -v | grep -q 'v5.1.3'

# Python packages via uv
ARG XDG_DATA_HOME="/usr/local"
ENV PATH="/root/.local/bin:$XDG_DATA_HOME/venv/bin:$PATH"
COPY ./userspace/uv /tmp/vamos/uv
RUN cd /tmp/vamos/uv && \
    MAKEFLAGS="-j$(nproc)" UV_CONCURRENT_BUILDS=4 UV_NO_CACHE=1 UV_PROJECT_ENVIRONMENT=$XDG_DATA_HOME/venv \
    uv sync --frozen --inexact && \
    python -c 'import acados, capnproto, certifi, cryptography, fastcapnp, ffmpeg, json11, libdatachannel, ncurses, PIL, pip, zstd' && \
    python -c 'import setuptools, eigen, nanobind, sympy'

# Install AIC8800 USB WiFi/BT firmware.
COPY ./kernel/firmware/aic8800_fw/USB /lib/firmware/aic8800_fw/USB
RUN ln -sf aic8800_fw/USB/aic8800D80 /lib/firmware/aic8800D80

# Qualcomm GENI (qupv3fw.elf) and Venus (venus.mbn) firmware are built into the
# kernel via CONFIG_EXTRA_FIRMWARE; keep their license notices on the rootfs.
COPY ./kernel/firmware/LICENSES/LICENSE.qcom ./kernel/firmware/LICENSES/NOTICE.qcom /usr/share/licenses/linux-firmware/

# Kernel modules are installed after Docker export in build_system.sh
# (in-tree and AIC8800 modules built together in build/modules_install)

# Root filesystem overlay — all userspace files at their final paths
COPY ./userspace/root/ /
# Native static Rust hardware and platform daemons + VamOS-built Panda firmware
COPY ./build/daemons/ /usr/bin/
RUN ln -sfn /usr/bin/vamos-sys /usr/bin/vamos-clock && \
    ln -sfn /usr/bin/vamos-sys /usr/bin/vamos-resources && \
    ln -sfn /usr/bin/vamos-sys /usr/bin/vamos-hardware && \
    ln -sfn /usr/bin/vamos-sys /usr/bin/vamos-identity && \
    ln -sfn /usr/bin/vamos-sys /usr/bin/vamos-stack-overlay && \
    ln -sfn /usr/bin/vamos-sys /usr/bin/vamos-local-video && \
    ln -sfn /usr/bin/vamos-sys /usr/bin/journalctl && \
    ln -sfn /usr/bin/vamos-sys /usr/bin/vamos-boot-watchdog && \
    ln -sfn /usr/bin/vamos-sys /usr/lib/vamos/boot-setup && \
    ln -sfn /usr/bin/vamos-sys /usr/lib/vamos/persist-password && \
    ln -sfn /usr/bin/vamos-sys /usr/lib/vamos/physical-login && \
    ln -sfn /usr/bin/vamos-sys /usr/lib/vamos/stack-remove && \
    ln -sfn /usr/bin/vamos-sys /usr/lib/vamos/usb-performance
COPY ./build/panda/ /usr/share/vamos/panda/
COPY ./userspace/install_resource_policy.sh /tmp/vamos/
RUN sh /tmp/vamos/install_resource_policy.sh && rm /tmp/vamos/install_resource_policy.sh

# Boot firmware: the signed public U-Boot recipe. The device installs it after a healthy boot.
# The flash tool and the device use the same recipe code.
COPY ./bootloader/release/ /usr/share/vamos/boot-firmware/
COPY ./tools/flash/uboot_recipe.py /usr/lib/vamos/uboot_recipe.py

COPY ./build/BOOTAA64.EFI /usr/share/vamos/BOOTAA64.EFI
COPY ./build/EDLAA64.EFI /usr/share/vamos/EDLAA64.EFI

# Fix ownership on home directory (overlay COPY runs as root)
RUN chown -R $USERNAME:$USERNAME /home/$USERNAME
# The build context gives copied folders and files group write access. System files are writable by root
# only: sshd (StrictModes, AuthorizedKeysCommand) and sudo check every parent folder.
RUN find /usr /etc -xdev -user root ! -type l -perm /022 -exec chmod go-w {} +
# Sudo rules of the owner and vamosd. A syntax error fails the build.
RUN chown root:root /etc/sudoers.d/* && chmod 0440 /etc/sudoers.d/* && visudo -c
# Void's default .bashrc doesn't source .bash_aliases
RUN printf '\nif [ -f ~/.bash_aliases ]; then\n    . ~/.bash_aliases\nfi\n' >> /home/$USERNAME/.bashrc
RUN mkdir -p /root/.config

# Enable the minimal Dragon services.
RUN for svc in \
  sshd rsyslogd chronyd vamos-clock nftables dnsmasq vamos-usb-role vamos-boot-firmware vamos-wifi-scan vamos-ethernet \
  avahi-ssh-publish vamos-ssh-settings varwatch \
  mcud powerd lightd audiod gnssd imud camd encd \
  bluetoothd \
  github-runner \
  stack vamosd init-qcom vamos-boot-commit vamos-hypervisor-reboot \
  agetty-ttyMSM0 agetty-ttyAMA0; do \
    ln -sf /etc/sv/$svc /etc/runit/runsvdir/default/; \
  done

# Remove udevd (started in stage 1) and unused cronie services.
RUN rm -f /etc/runit/runsvdir/default/udevd /etc/runit/runsvdir/default/cronie

# Set executable permissions
RUN chmod +x /usr/lib/vamos/stack-prepare /usr/lib/vamos/factory-reset /usr/lib/vamos/rotate-log /etc/sv/stack/run /usr/lib/vamos/get-serial.sh /usr/lib/vamos/set_ssh.sh /usr/lib/vamos/set_ncm.sh /usr/bin/vamos-update /usr/bin/vamos-boot /usr/bin/vamos-hypervisor /usr/bin/vamos-wifi /usr/bin/vamos-wifi-scan /usr/bin/vamos-sys /etc/sv/NetworkManager/run /etc/sv/wpa_supplicant/run /etc/sv/avahi-daemon/run /etc/sv/avahi-ssh-publish/run /etc/sv/bluetoothd/run /etc/sv/dnsmasq/run /etc/sv/vamos-boot-commit/run /etc/sv/vamos-hypervisor-reboot/run /etc/sv/vamos-usb-role/run /etc/sv/vamos-wifi-scan/run /etc/sv/vamos-ethernet/run /etc/sv/vamos-boot-firmware/run /usr/bin/vamos-boot-firmware /etc/sv/mcud/run /etc/sv/powerd/run /etc/sv/lightd/run /etc/sv/audiod/run /etc/sv/gnssd/run /etc/sv/imud/run /etc/sv/camd/run /etc/sv/encd/run /usr/bin/mcud /usr/bin/powerd /usr/bin/lightd /usr/bin/audiod /usr/bin/gnssd /usr/bin/imud /usr/bin/camd /usr/bin/encd /usr/bin/vamosd
RUN chmod +x /etc/runit/1 /etc/runit/2 /etc/runit/3
RUN chmod +x /usr/lib/vamos/root-init && \
    ln -sfn /usr/lib/vamos/root-init /usr/bin/init

# Shutdown wrappers - send wall broadcast like systemd does on Ubuntu
# Only poweroff and reboot: halt/shutdown must NOT be wrapped because Void's
# /usr/bin/shutdown script calls halt/reboot internally, causing cascading walls
RUN chmod +x /usr/local/sbin/poweroff && \
    ln -sf poweroff /usr/local/sbin/reboot

# MOTD - profile.d runs update-motd.d scripts into /run/motd, pam_motd displays it
RUN sed -i 's|motd=/etc/motd|motd=/run/motd|' /etc/pam.d/system-login

# Prefer ipv4 over ipv6
RUN echo "precedence ::ffff:0:0/96 100" >> /etc/gai.conf

# ldconfig
RUN ldconfig

# Read-only rootfs setup
COPY ./userspace/readonly_setup.sh /tmp/vamos/
RUN /tmp/vamos/readonly_setup.sh

# Drop non-English locales, locale sources, man/doc/info, sanitizer/static/TclTk bloat, and caches
RUN find /usr/share/locale -maxdepth 1 -mindepth 1 ! -name en_US ! -name en -exec rm -rf {} + && \
    rm -rf /usr/share/i18n /usr/share/man /usr/share/doc /usr/share/info && \
    find /usr/lib/llvm/*/lib/clang/*/lib/linux -type f ! -name 'clang_rt.crt*' ! -name 'libclang_rt.builtins*' -delete 2>/dev/null || true && \
    rm -f /usr/lib/llvm/*/bin/c-index-test \
          /usr/lib/llvm/*/bin/clang-tblgen \
          /usr/lib/llvm/*/bin/diagtool \
          /usr/lib/llvm/*/bin/clang-refactor \
          /usr/lib/llvm/*/bin/clang-repl \
          /usr/lib/llvm/*/bin/clang-check \
          /usr/lib/llvm/*/bin/clang-extdef-mapping \
          /usr/lib/llvm/*/lib/LLVMPolly.so \
          /usr/lib/llvm/*/lib/libclang.so* \
          /usr/lib/llvm/*/lib/clang/*/include/opencl-c-base.h \
          /usr/lib/llvm/*/lib/clang/*/include/opencl-c.h \
          /usr/lib/llvm/*/lib/clang/*/lib/*/libflang_rt.runtime.a \
          /usr/local/venv/lib/python*/site-packages/ffmpeg/install/include/libavutil/hwcontext_opencl.h \
          /usr/lib/libstdc++.a /usr/lib/libc.a /usr/lib/libm.a /usr/lib/libm-*.a \
          /usr/lib/libstdc++exp.a /usr/lib/libstdc++fs.a /usr/lib/libmvec.a /usr/lib/libresolv.a \
          /usr/lib/gcc/*/*/libgcov.a \
          /usr/bin/run /usr/bin/lto-dump /usr/bin/nghttpx \
          /usr/bin/git-shell \
          /usr/libexec/git-core/git-imap-send \
          /usr/libexec/git-core/git-http-backend \
          /usr/libexec/git-core/git-daemon \
          /usr/libexec/git-core/git-http-push \
          /usr/libexec/git-core/git-shell \
          /usr/libexec/git-core/git-p4 \
          /usr/libexec/git-core/git-send-email && \
    rm -rf /usr/share/gitweb \
           /usr/lib/xbps-db/https___* \
           /usr/bin/gprofng* /usr/bin/gp-* /usr/lib/gprofng /usr/lib/libgprofng* /etc/gprofng.rc \
           /usr/lib/udev/hwdb.d \
           /usr/libexec/nss/* \
           /usr/share/alsa/ucm2 && \
    find /usr/lib/gconv -maxdepth 1 -type f \
      ! -name 'gconv-modules*' \
      ! -name 'UTF-*' \
      ! -name 'UNICODE*' \
      ! -name 'ISO8859-1.so' \
      ! -name 'ISO8859-15.so' \
      ! -name 'CP1252.so' \
      -delete && \
    find /usr/lib/ldscripts -maxdepth 1 -type f ! -name 'aarch64*' -delete && \
    find /usr/lib/llvm/*/lib/clang/*/include -maxdepth 1 -type f \( \
      -name '*intrin*.h' ! -name 'intrin*.h' ! -name 'arm*' ! -name 'hexagon_*' ! -name 'hvx_*' \
      -o -name 'altivec.h' -o -name 'arm_mve.h' -o -name 'arm_sme.h' -o -name 'arm_cde.h' -o -name 'arm_cmse.h' \
      -o -name 'andes_vector.h' -o -name 'amo.h' -o -name 'cpuid.h' \
      -o -name 'mm3dnow.h' -o -name 'mm_malloc.h' -o -name 'msa.h' \
      -o -name 'riscv_*.h' -o -name 'sifive_vector.h' -o -name 'wasm_simd128.h' \
      -o -name '__clang_cuda_*.h' -o -name '__clang_hip_*.h' -o -name '__clang_spirv_*.h' \
    \) -delete && \
    rm -rf /usr/lib/llvm/*/lib/clang/*/include/cuda_wrappers \
           /usr/lib/llvm/*/lib/clang/*/include/ppc_wrappers \
           /usr/lib/llvm/*/lib/clang/*/include/zos_wrappers && \
    rm -rf /usr/local/uv/python/*/lib/libpython3.12.so* \
           /usr/local/uv/python/*/lib/libtcl* \
           /usr/local/uv/python/*/lib/libtk* \
           /usr/local/uv/python/*/lib/tcl* \
           /usr/local/uv/python/*/lib/tk* \
           /usr/local/uv/python/*/share/terminfo \
           /usr/local/uv/python/*/lib/python3.12/site-packages/pip \
           /usr/local/uv/python/*/lib/python3.12/site-packages/pip-*.dist-info && \
    for py in /usr/lib/python3.14 /usr/local/uv/python/*/lib/python3.12; do \
      rm -rf "$py/ensurepip" "$py/idlelib" "$py/pydoc_data" "$py/tkinter" "$py/lib2to3" "$py/turtle.py" "$py/turtledemo"; \
    done && \
    find /usr/lib/python3.14 -type d -name '__pycache__' -exec rm -rf {} + && \
    rm -f /usr/lib/python3.14/lib-dynload/_test*.so /usr/lib/python3.14/lib-dynload/_ctypes_test*.so && \
    find /usr/local/venv -type d -name CMakeFiles -exec rm -rf {} + && \
    rm -rf /usr/local/venv/lib/python*/site-packages/SCons/Tool/docbook/docbook-xsl-* && \
    rm -rf /var/cache/xbps /root/.cache /tmp/vamos

# ################# #
# #### Cleanup #### #
# ################# #

# DEBUG: allow root login
RUN echo ttyS0 >> /etc/securetty
RUN echo ttyMSM0 >> /etc/securetty

# Save successful local password changes without changing sudo policy.
RUN chmod +x /usr/lib/vamos/persist-password && \
    printf '\npassword required pam_exec.so seteuid /usr/lib/vamos/persist-password\n' >> /etc/pam.d/passwd && \
    printf '\npassword required pam_exec.so seteuid /usr/lib/vamos/persist-password\n' >> /etc/pam.d/system-auth

# DEBUG: SSH setup - sshd_config expects keys in /data/vamos/etc/ssh/
# The /data partition is mounted at runtime from /dev/sda12
# We need to create the ssh directory structure on first boot
RUN mkdir -p /var/chroot/ssh

# The repository-owned service installs the USB ingress guard before listening.
RUN chmod +x /etc/sv/sshd/run

RUN ldconfig

# Note: /data mount is handled in runit stage 1 (/etc/runit/1)

# Bytecode for the read-only image. mkfs.erofs -T0 sets every file time to 0, so bytecode that
# checks the source time is always stale, and nothing can store new bytecode in the image:
# each Python start compiled about 200 modules again (4.2 s instead of 2.3 s for ledd's imports
# on a small core). Hash-based bytecode without a check fits an image that cannot change.
# A file that does not compile (for example Python 2 test data) stays source only.
# Build and developer tools (sympy and mpmath for code generation, Cython, pip, setuptools,
# the IDE and REPL) stay source only: no device process imports them at run time.
# Time-based bytecode left by build steps is removed: in the image it can never be valid.
RUN python=/usr/local/venv/bin/python3 && \
    dirs=$($python -c 'import sysconfig; print(*sorted({sysconfig.get_path(k) for k in ("stdlib", "purelib", "platlib")}))') && \
    { $python -m compileall -f -q -j0 --invalidation-mode unchecked-hash -x '/(tests?|sympy|mpmath|Cython|pip|setuptools|idlelib|pydoc_data|_pyrepl|lib2to3|ensurepip|tkinter|turtledemo)/' $dirs /usr/lib/vamos > /tmp/compileall.log 2>&1 || true; } && \
    echo "$python: $(grep -c '^\*\*\*' /tmp/compileall.log) files stay source only" && \
    $python -c 'import importlib.util, os; cached = importlib.util.find_spec("json.decoder").cached; assert os.path.exists(cached), cached; assert int.from_bytes(open(cached, "rb").read(8)[4:8], "little") == 1, "not unchecked-hash bytecode"' && \
    rm -f /tmp/compileall.log && \
    $python -c 'import os; removed = 0; [(os.remove(path), removed := removed + 1) for top in ("/usr/local", "/usr/lib") for root, _, files in os.walk(top) for name in files if name.endswith(".pyc") and os.path.basename(root) == "__pycache__" for path in [os.path.join(root, name)] if open(path, "rb").read(8)[4:8] != (1).to_bytes(4, "little")]; print(removed, "time-based bytecode files removed: always stale in the image")'
