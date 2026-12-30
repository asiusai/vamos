# VamOS

VamOS is a generic, screenless robotics OS for Asius v0 (Radxa Dragon Q6A).
The user installs a stack from the app. VamOS runs it as service `stack`.
See [the runtime contract](docs/runtime.md) for services, stacks, resource limits,
factory reset, and the release checklist.

[![fast](docs/fast.png)](https://discord.com/channels/469524606043160576/1262118077017882715/1482214461740683385)

## Usage

```bash
./vamos setup              # init submodules and udev rules
./vamos build kernel       # build Image and Dragon device tree
./vamos build system       # build the compressed EROFS system.img
./vamos build esp          # build the 256 MiB boot ESP
./vamos build ota          # build ESP and package an OTA release
./vamos build disk         # build the factory disk with blank userdata
./vamos build disk --storage ufs  # build the 4 KiB-sector UFS factory disk
./vamos devices            # list connected Dragons and USB speeds
./vamos flash              # prepared local factory bundle
./vamos flash --remote 18.11 # a specific published release
./vamos flash --remote     # latest published factory image
./vamos uboot              # published U-Boot only; preserve OS and data
./vamos profile diff A B   # diff two rootfs profiles
```

Factory builds and EDL flashing support UFS modules with 4096-byte logical sectors.
UFS is the only flash target. Builds accept `--storage ufs` explicitly.
The signed QCS6490 programmer cannot safely probe unsupported storage backends.
CLI transfers default to conservative 64 KiB USB payloads; override that with
`VAMOS_EDL_MAX_PAYLOAD` when benchmarking a known-stable link.
Factory flashing, U-Boot installation, and `dragon.py normal` each reuse one Firehose connection.
Writes retain full readback verification. Failed operations stop the session
without automatic retries. See [the host tool](tools/flash/edl-ng/README.md).
Factory disks use a 64 GB minimum geometry and a UFS GPT;
`VAMOS_STORAGE_BYTES` remains available for builds that intentionally target a
different minimum capacity. On first boot,
the backup GPT, userdata partition, and ext4 filesystem expand to use the
remaining capacity of larger UFS media.

The sixth GPT entry reserves 64 MiB before userdata for `/persist`. Factory
flashing preserves this region. First boot generates `/persist/asius/identity.seed`
and mounts the filesystem read-only. The VamOS agent and programs read the key.
A missing or damaged identity stops service `stack`, while local recovery access remains available.

Use `sudo vamos-identity status` to check identity storage. To import or replace
an identity, run `sudo vamos-identity replace --from-file /path/to/key --confirm-identity-change`
and reboot at once. Omit `--from-file` to generate a new identity. This changes device
identity and recording recovery access. Retain the old key privately when needed.
Normal writes remain blocked by the read-only mount; root can deliberately
unlock it. This is not a hardware fuse or protection against physical EDL access.
Older five-partition installations need factory provisioning and explicit key
import once. OTA manifests require updater version 3, so earlier updaters refuse
the release before changing a slot. Never write a raw full-disk image over an existing identity.

Factory OS flashing preserves the connected SOM's boot firmware.
Run `vamos uboot` separately when U-Boot installation is needed.
It verifies the published recipe, saves a complete NOR backup, and rejects unknown firmware revisions before writing.
Only XBL changes. The complete NOR is verified before reset.

`build disk` also packages and verifies the reusable Firehose inputs for that
storage target. This work happens once per image build; `flash` reuses
the prepared chunks for every device. Set `VAMOS_SKIP_FLASH_BUNDLE=1` only when
building a disk artifact that will not be flashed locally.

### Standalone flashing

The `Flash CLI` GitHub Actions workflow builds `vamos-cli-linux-x86_64`.
Its archive contains one executable. Extract it and run `./vamos devices` or `./vamos flash --remote`.
It includes Python, release signature verification, libusb, and the native Firehose backend.
Users do not need the source checkout, source submodules, Docker, compilers, or Python package installation.
The current build targets Linux x86-64 on Ubuntu 24.04 or a compatible system.
Windows, macOS, and ARM hosts are not supported by this build.
USB permissions can require one sudo prompt.

`flash --remote` selects the latest signed factory image (`https://dist.asius.ai/vamos/flash-ufs.json`).
Specify a version to select that factory release.
It downloads and caches verified image chunks and the matching programmer.
`flash` uses a prepared local factory manifest and its adjacent chunks. Use `--manifest PATH` to select another local manifest.
It does not rebuild images or require the original full-disk image.
The standalone executable defaults to `build/flash-ufs/flash.json` in the current directory.
The source wrapper defaults to that path in this repository.
Use `--yes` to confirm an unattended installation.

Flashing VamOS replaces recordings and settings. Device identity is preserved.
`uboot` preserves the installed OS, recordings, settings, and identity.
Downloads and NOR backups are stored under `$XDG_CACHE_HOME/vamos`, or `~/.cache/vamos` by default.
The final line shows elapsed time, average download speed, average write speed, and the USB link generation.
Write speed excludes verification. Elapsed time includes verification and reset, but not Linux startup.

For source development, use Python 3.12 or newer with `cryptography==50.0.2`.
Set `VAMOS_PYTHON` to that environment's Python executable.
The `devices` command and command help need no additional Python packages.
Build a standalone executable with `bash tools/build/build_cli.sh` after installing `tools/flash/requirements-build.txt` in a virtual environment.

Fresh devices accept `vamos/vamos` through physical USB NCM at `192.168.42.2` and UART.
The app provides a **Default USB/UART passwords** toggle (setting `PhysicalPasswordLogin`), enabled by default.
Pairing and claiming do not change it.
Remote SSH requires an individual authorized key. There is no shared bootstrap key.
Users can change their password with `passwd`. Normal OS updates preserve this change.
The external USB port changes its role without a restart: see [External USB role](#external-usb-role).
Host tools use `~/.ssh/asius_operator_ed25519` by default. Set `DRAGON_SSH_KEY` to select another operator key.
Add its public key through local access or the app. Authorized keys are stored in `/data/vamos/settings/GithubSshKeys`.

A running Dragon can enter Qualcomm EDL without the hardware button:

```bash
sudo reboot-edl
```

The command writes a one-shot request to both redundant A/B boot-control
records, syncs them, and reboots. U-Boot or the stock-UEFI selector consumes
and clears the request before loading Linux, then invokes the stock Qualcomm
EDL secure-call sequence. This keeps the request power-loss safe, preserves any
OTA trial state, and does not rely on secure calls that the Dragon firmware
rejects from Linux EL1.

On the Dragon development bench, `dragon.py` automates recovery over USB and
UART. It can also control a dock with real ganged VBUS switching:

```bash
./dragon.py edl                 # request reboot-edl over NCM
./dragon.py edl --rts           # cold-start in hardware EDL using a wired FTDI adapter
./dragon.py normal              # leave EDL over USB (UFS module)
./dragon.py normal --storage ufs # same command for a Dragon with UFS
./dragon.py dock status
./dragon.py dock on|off|cycle
```

For `edl --rts`, connect the Dragon and adapter grounds. Wire a BAT85S Schottky diode between Q6A SW1 pad 2 and the adapter's RTS# output.
Connect the banded end to RTS#. The diode lets RTS pull EDL low while the Dragon supplies its own 1.8 V pull-up.
The command selects a single FT232R adapter and releases RTS after EDL appears or the wait expires.
Set `DRAGON_UART` to the wired adapter's device path to select it explicitly.

The Dragon U-Boot also detects an upstream USB host at power-on and enters EDL
without the button wire. A connected PC triggers this through USB requests;
VBUS alone does not. `dragon.py normal` uses Firehose to set and verify a
one-shot normal request in both boot-control records, then resets over the
same USB cable. U-Boot consumes the request and boots Linux with the PC still
attached. UART, dock power switching, and the EDL wire are not needed. This
requires the updated Dragon U-Boot and readable A/B boot records. See
[bootloader recovery](bootloader/README.md) for the probe timeout and manual
recovery commands.

The Dragon U-Boot starts a hardware watchdog that Linux and the early userspace
supervisor take over. Stable boots and OTA trials must reach the common OS
health checks before it is disarmed. Failed trials roll back on the next normal
boot. `sudo vamos-boot status` shows the current and previous boot stages plus
available reset evidence; `/data/vamos/boot/` retains a bounded boot history.
See [boot supervision](bootloader/README.md#boot-watchdog-and-diagnostics) for
timeouts and coverage limits.

The default dock locations are `1-1` (USB 2) and `2-1` (USB 3). Override them
with `DRAGON_DOCK_USB2_HUB` and `DRAGON_DOCK_USB3_HUB`. The host tool assigns
`192.168.42.50/24` directly when a new random NCM MAC prevents the network
manager from reusing its previous connection.

## Service restart backoff

Service finish handlers retain a five-second backoff before automatic restart.
A deliberate stop or supervisor exit skips that delay. A stop during backoff cancels it within approximately one second.
This changes shutdown timing, not cold startup. Other service cleanup actions remain in their own finish handlers.
Run `python3 -m unittest tools.test_service_finish` with runit installed to test the real supervisor behavior.

## Start-up time

Asius v0 boots from UFS only. The kernel has no NVMe driver, and the device tree disables PCIe1, the M.2 slot.
The wait for the absent PCIe1 link delayed the root filesystem by 0.3 to 0.7 s.

`vamos-ethernet` turns Ethernet off when no cable is connected 30 s after the start. This saves about 0.1 W.
Connect the cable before the start.
The three OS04C10 sensors probe asynchronously, so the UFS host does not wait for them.

The four small cores run boot work about three times slower than the four big cores.
`root-init` and stage 1 run on the big cores (`taskset`). Processes that stay after stage 1 get all CPUs again: `udevd`, the boot watchdog, and the async non-trial boot-state child.

A Python start costs 0.07 s on Dragon, and an import of `vamos.update` 0.3 s more. Keep both out of the boot path:

- One helper, `/usr/lib/vamos/stage1.py` (`python3 -IS`), runs all Python steps of stage 1: watchdog takeover, resource groups, clock,
  boot state, `/data` layout and one-time legacy UID migration, password restore, identity, login policy, hostname, and stage 2 service preparation (`vamos.boot_setup`).
  Stage 1 starts the helper before mounts and background launches so its interpreter cold-start overlaps shell work.
  Stage 1 writes a step name to the helper and reads `ok` or `fail`. The helper loads the next steps while stage 1 runs shell work.
  A new Python step in stage 1 belongs in `STEPS` of that file. Without the helper, a step runs its own command.
- The helper forks the boot watchdog and (on non-trial boots) the `stage1-state` boot-diagnostics step, so importing `vamos.update` and syncing ESP/userdata boot logs do not stall stage 1. `vamos-boot commit` waits for `stage1-state` before recording `healthy`.
- Boot commands do not import the HTTP client. `tools.update.test_vamos_update` tests this.
- Stage 1 skips `vamos-update expand` while `/data/vamos/.userdata-geometry` matches the disk and userdata sizes.
- `vamos-identity` reads the persist partition via sysfs and verifies its ext4 superblock magic and label in Python before falling back to `blkid`, and skips the redundant `remount,ro` when `/persist` was never remounted read-write.
- `vamos-clock restore` skips checkpointing `/data/vamos/clock/state.json` when it already matches the restored floor.
- `03-hypervisor.sh` is skipped in shell when `/dev/kvm` exists.
- Each service enters its resource group through a shell wrapper that `vamos-resources prepare` writes. Service `stack` uses the same shell check to enter `/sys/fs/cgroup/stack` directly on boot without `sudo`, `bash -l`, or a Python start (falling back to `vamos-resources stack` if an existing tmux server runs or policy checks fail). Python handles failures only.

Other rules:

- A subshell of the wrapper moves the service into its group. A process that moves itself keeps the cgroup lock while it changes CPUs.
- Stage 1 mounts cgroup v2 with `favordynmods`. About 40 services move at the same time; without the option every exec waits for them.
- Stage 1 pre-stages `/run/runit/service` and runs `vamos.resources.prepare()` inside `stage1.py`, then sets the directory mtime to `@1` (`runsvdir` sleeps one second when the directory changed in the current second) and touches `/run/vamos-services-prepared` so stage 2 execs `runsvdir` directly without starting Python. Stage 2 retains the full fallback when restarted standalone.
- A one-shot service calls `sv down`. A `down` marker alone lets `runsv` restart it each second.
- Stage 1 loads the radio modules (`02-kmods.sh`) and remoteprocs in the background at the start of stage 1.
- Stage 1 does not walk the data tree except for a one-time legacy UID 1010 migration on upgrades from VamOS 18.18-18.21 (guarded by `/data/vamos/.uid-migrated`).
- The kernel has drivers for the Qualcomm family only. `kernel/configs/vamos.config` turns the other 50 SoC families off:
  the image is 10 MB smaller, loads 0.07 s faster in U-Boot, and init starts 0.17 s earlier.
- Shutdown makes userdata read-only after the root overlay. The next boot then mounts it without a journal replay.
- `vamos-clock serve` waits on a `threading.Event` so `SIGTERM` wakes it immediately at shutdown (avoiding PEP 475 `time.sleep` retries), and `shutdown.d/70-pkill.sh` polls `pgrep` every 50 ms instead of sleeping a fixed 1 s.

Find the next cost with a command trace: add `exec 9>/dev/kmsg; BASH_XTRACEFD=9; PS4='+s1 '; set -x` to a stage script and set
`/proc/sys/kernel/printk_devkmsg` to `on`. The kernel log then gives a time for each command.

Measured on one board with cameras and a Panda, 2026-12-02, seconds after kernel start: root filesystem 1.37 to 0.75,
runit stage 2 4.1 to 2.6.
Measured on bench (`3344627245`), 2026-12-30, seconds after kernel start: root filesystem 0.56-0.59,
runit stage 2 (`runsvdir`) 0.95-1.00, tmux stack 1.02-1.07 (2.51 s from SoC reset to `Starting kernel ...`, 3.64 s to stage 2).

## External USB role

The external port serves a USB device (Chestnut) as a host and a PC as an NCM device, in the same boot.
The USB-C board has a Type-C controller, but no signal from it reaches the Dragon. `vamos-usb-role` finds the attached side:

- The port starts as a device and `set_ncm.sh` binds NCM. The script then selects the host role for the first probe.
- Host role, device found: keep the host role until the device is gone for 3 s. A Chestnut restart takes about 1 s.
- Device role, host active (`addressed` or `configured`): keep the device role.
- Nothing found: stay a device and try the host role for 1 s, first after 5 s, then after 10, 20, 40, and each 60 s.
- `sudo sv 1 /var/service/vamos-usb-role` (USR1) starts a host probe at once.

The NCM gadget and the address `192.168.42.2` stay configured while the port is a host.
Kernel patches 0120 and 0121 keep the controller dual-role. Older boot firmware wrote a fixed role for the saved USB mode;
the kernel ignores it on this port. The saved `usb_mode` value has no function for Linux.

Limits:

- A probe needs kernel events: a Chestnut at USB 2 is on the bus for only 70 ms before it restarts for SuperSpeed.
- A USB 2 host that suspends the link and an unplugged USB 2 host look the same. Probes then run each 60 s:
  a sleeping PC sees a 1 s disconnect.
- A hot-plugged Chestnut waits for the next probe, up to 60 s. A PC is found at once.
- A PC that takes the device role on a USB-C to USB-C cable gets no NCM link. Use a USB-A port or a host-only port.
- Not tested with a PC: the bench has no USB link to the test computer. The host-role part ran 3 role changes and
  3 detached-bridge tests with a Chestnut at 5000 Mbps.

## Device name

At boot, the console hostname comes from the setting `/data/vamos/settings/DeviceName`, normalized
to lowercase ASCII letters, digits and hyphens (maximum 63 characters). Missing
or entirely non-ASCII/punctuation names use `asius-v0`. The original display
name remains unchanged in the app and Bluetooth.

## Dragon hardware policy

`vamos-clock` restores the later of the image build time and the timestamp in
`/data/vamos/clock/state.json` before workloads start. Asius v0 does not depend
on an RTC or GPS. Board-supplied boot time is ignored, and no RTC is read or
written. The service checkpoints every 30 seconds and at shutdown. An abrupt
power cut can lose roughly the last checkpoint interval of running time.
While switched off, elapsed time is unknown. Chrony uses public NTS services to recover authenticated internet time.
An authorized app can also supply time through Bluetooth or the network.
NTS bootstrap skips certificate dates until the first clock update. It still checks certificate chains, signatures and hostnames.
Normal TLS connections always check certificate dates. Runtime
corrections step forward or slow the clock when it is ahead; they never step
backward. A recent NTS fix takes precedence over phone time.
`sudo vamos-clock status` shows the last source, correction and saved timestamp.
The runit service retains its `busybox-ntpd` name but runs `vamos-clock serve`.
Validate the policy with `python3 -m unittest discover -s tools -p test_time_sync.py`.

`vamos-hardware` owns Dragon-specific IRQ routing, GPU clocks and runtime power,
thermal trip overrides, and diagnostic device permissions. A program calls
`sudo vamos-hardware initialize` at its start and
`sudo vamos-hardware gpu-power-save on|off` when its power state changes.
Initialization does not run a second time from a boot service. The program
decides when to enter power save.

The external USB host uses a receiver-detection suspend sequencing and
stuck-port recovery adapted to Linux 7.2 in patch 0090 and the board DTS.
Dragon's external port selects TX mode 0 and QMP v4 tap 31; receiver calibration
and the internal USB controller retain their existing settings. See
[kernel/README.md](kernel/README.md) for the comparison and validation limits.
Chestnut runs the firmware from [asiusai/asm2464pd-firmware](https://github.com/asiusai/asm2464pd-firmware), which the program installs.
Dragon cannot switch USB VBUS: the port follows `VCC_5V_PERI`, which the PMIC supply `VREG_L18B_1P8` enables.
Every PMIC hard reset turns that supply off briefly. The dip either resets the Chestnut bridge or stops its CPU without a reset.
VamOS therefore avoids hard resets. Stage 1 selects kernel reboot mode `warm`, and kernel patch 0118 then releases PS_HOLD directly.
The PMIC makes a warm reset and VBUS stays on. A PSCI reset stays a hard reset; it remains for restarts with a command and for recovery.

VamOS sends no request to the bridge. The firmware reaches SuperSpeed by itself:

- A bridge that gets power before the host is ready falls back to USB2. When the host configures it there, the firmware restarts
  once and tries SuperSpeed again. The SuperSpeed device appears about 1.7 seconds after kernel start.
- The firmware selects USB3 mode at each start. Upstream firmware up to `aa25d202` kept the USB2 mode across a CPU restart.
  The bridge then held a SuperSpeed link and answered nothing, in about one restart in twenty.
- After a warm reset the bridge loses its host, falls back to USB2, and retries in the same way.

Limits:

- After about 3 percent of supply cycles with five seconds without power, the bridge does not start until the next VBUS drop.
  VamOS does not detect this state.
- The kernel selects DWC3 TX de-emphasis mode 0 for the USB-C board. A bare USB-A port counted about 2.5 link errors per second
  with it. VamOS has no selection for each board.

## Programs and builds

VamOS never uses the cameras or the Panda. A program brings its own camera, model, and DSP code.
tinygrad's Qualcomm GPU backend (`QCOM`, MSM interface) remains available.
The image has no AMD GPU firmware: a program that uses a Chestnut (`USB+AMD:LLVM`) brings its own.
The image does not include QNN, QAIRT, ONNX Runtime, or the FastRPC userspace libraries.
The pinned ADSP and CDSP firmware is necessary for board initialization and audio.
The image has the CDSP process shell for FastRPC programs from the same package: `/usr/share/qcom/qcs6490/radxa/dragon-q6a/dsp/cdsp/fastrpc_shell_unsigned_3`.

Clang (`cc`/`c++`) builds programs on the device, and LLVM compiles GPU and CPU kernels.
Development headers, GDB, SCons, and the ARM cross-compiler remain available; host GCC, CMake, and `git-lfs` are omitted.

VamOS pins its Python interpreter, packages, and firmware in this repository.
System builds do not check out a program.

Factory builds produce a VamOS disk with blank userdata. The user installs a stack from the app:
`vamosd` clones the repository to `/data/<repository name>` and copies its `launch.sh` to `/data/launch.sh`.
Service `stack` runs `/data/launch.sh` as user `stack` in the tmux session `stack`. Interactive shells start in `/data`.
OTA packages use `system.img`, which contains no userdata payload and cannot add,
replace, or remove the stack or other persistent files.

`system.img` is an EROFS filesystem. The 10 GiB OS partition layout stays
unchanged, but updates write and verify only the image bytes. EROFS payloads
transfer without another compression layer. Local update manifests reuse the
host's image hashes; the device checks them during writing and from storage.
The default uses Zstandard level 9, 64 KiB clusters and tail packing: mkfs.erofs then uses all CPUs (1 minute in place of 6).
Release builds set `VAMOS_EROFS_COMPRESSION=zstd,19`: about 5 % smaller, slower to compress.
Deduplication and fragments save 4 to 13 % more, but make mkfs.erofs single-threaded (17 to 22 minutes at level 15).
For compression experiments, set `VAMOS_EROFS_COMPRESSION=lz4hc,12` or
`VAMOS_EROFS_COMPRESSION=lzma,6` when running `./vamos build system`.
LZMA makes smaller images but increases cold-read and startup times.

EROFS requires the U-Boot firmware-loading change described in
[`bootloader/README.md`](bootloader/README.md). The old ext4-only U-Boot cannot
start an EROFS slot.
The first conversion requires a kernel with Zstandard support.
EDL can install the new kernel and OS together.

Before runit starts, OverlayFS adds a writable layer under `/data/vamos/root`.
Each EROFS image UUID selects its own layer. Reboot keeps local OS changes;
an OS update gets a new layer, and rollback restores the previous layer.
Shared `/data` files, identity, and Wi-Fi settings remain independent of these
layers; `/home` is an ephemeral tmpfs OverlayFS over `/usr/default/home`. Build
and debug tools remain usable.

Image builds remove selected dependency tests and debug sections after the final
Python dependency installation. Runtime testing helpers, headers, compilers and
debuggers remain available. Kernel modules retain their full symbols in
`build/kernel-out`; installed copies omit debug sections.

VamOS locks only its own Python packages. A program supplies its own dependencies and lock file.

Screenless VamOS omits Mesa DRI and the raylib package. `userspace/trim.py` strips debug sections from shared libraries and removes unused compiler, locale, and runtime payloads.

The onboard hub driver loads before AIC8800 firmware. This prevents a late hub
reset from restarting the radio firmware download.

## Dragon Hardware Video Encoding

Dragon Q6A uses the mainline Qualcomm Venus V4L2 memory-to-memory driver. The
kernel embeds `qcom/vpu-2.0/venus.mbn`; a program can pass the VFE's
NV12 DMA buffers directly to Venus without a CPU copy.

Venus also requires Linux to boot at EL2. vamOS checks for `/dev/kvm` during
boot and, when EL2 is unavailable, writes the Dragon UEFI one-shot
`HypervisorOverride` variable. It reboots only after any A/B trial has been
committed, and records the BIOS version so a failed override cannot cause a
reboot loop. The built-in Venus driver skips probing a Dragon that booted at
EL1: stock firmware can otherwise reset the board before userspace reaches
this recovery step. Venus initializes normally after the EL2 reboot, including
when booting through stock UEFI. `vamos-hypervisor status` reports the current
state, while `vamos-hypervisor enable` explicitly retries the override. The tested firmware
makes EFI variables unavailable after Linux has booted at EL2; the helper exits
before mounting efivarfs in that state. Dragon updates use the disk-resident
selector described below and never require `BootNext`.

## Dragon OTA Updates

Dragon installations use two complete boot slots and a shared userdata
partition:

| Partition | Size | Purpose |
| --- | ---: | --- |
| `esp_a` | 256 MiB | Slot A kernel and device tree |
| `rootfs_a` | 10 GiB | Slot A vamOS |
| `esp_b` | 256 MiB | Slot B kernel and device tree |
| `rootfs_b` | 10 GiB | Slot B vamOS |
| `userdata` | remainder | Persistent `/data` |

`vamos-update` always writes the inactive slot. It verifies raw SHA-256 hashes,
filesystems, OS version, rollback tooling, ARM64 EFI headers, and the device
tree before creating a one-shot trial boot. A fixed ARM64 selector exists at
both `\\Image` and `\\EFI\\BOOT\\BOOTAA64.EFI`; the slot kernel is stored at
`\\EFI\\vamos\\Image`. Redundant 1 KiB state blocks on both ESPs record the
stable slot, pending slot, generation, and immutable rootfs PARTUUIDs.

The selector marks a trial attempted before starting its kernel. Userspace
commits it only after the OS health checks pass and disarms the hardware
watchdog. The installed program does not change the commit. A failed or interrupted trial rolls back on the next boot. Because
all selection state is on the boot storage, EL2 mode, missing EFI variables,
firmware resets, and moving the media to another Dragon do not affect the
selected slot.

Install a signed HTTP manifest:

```bash
sudo vamos-update install https://dist.asius.ai/vamos/releases/<version>/vamos.json --reboot
```

Install local recovery files without a manifest:

```bash
# Directory contains esp.img[.xz], system.img[.xz], and optional VERSION.
sudo vamos-update local /data/vamos-local --reboot
```

A program can stage the OS and activate it later (two-phase flow). Manual tooling uses the same commands:

```bash
sudo vamos-update install ./vamos.json --defer-activation
sudo vamos-update verify
sudo vamos-update activate --reboot
```

The system image entry can list deltas: xz-compressed HDiffPatch diffs from an earlier image.
The ESP is always written in full (15 MB): the installer customizes the installed ESP, so it never equals a published image.
The updater uses a delta only when the active slot starts with the exact source image (SHA-256 of `from_size` bytes).
It downloads the diff to `/data/vamos/update`, applies it with `hpatchz` from the active slot to the inactive slot,
and verifies the result. A missing, failed, or corrupt delta falls back to the full image.
`state.json` records the method per image (`methods`).

All manifests require an adjacent 3309-byte ML-DSA-65 signature at
`<manifest>.sig` by default, and remote URLs must use HTTPS. Unsigned local
manifests require `--allow-unsigned` for physical recovery.

New factory flashes already contain this final five-partition layout. Existing
compact or legacy two-partition Dragon installations still migrate it
restartably on first boot. They can also be migrated manually after backing up
persistent data:

```bash
sudo vamos-update initialize --yes
sudo reboot
```

## OTA Publishing

Signed OTA manifests and content-addressed images use `https://dist.asius.ai`.
Versioned OTA manifests live at `vamos/releases/<version>/vamos.json`; the stable factory manifest is `vamos/flash-ufs.json`.
Programs (such as openpilot) pin their required VamOS release manifest in their own repository.
Devices with the retired signing key need an explicit trust-key update or a factory flash.

Releases are built and published from a clean operator checkout on the release workstation (not GitHub Actions).
Increment `userspace/root/VERSION` before each new release. Existing `vamos-v<version>` tags must match the exact source commit.
A release checks Git cleanliness and Git LFS integrity, builds the kernel, system image (`VAMOS_EROFS_COMPRESSION=zstd,19`), ESP, and (unless OTA-only) one UFS factory image with blank userdata.
It adds a system-image delta from the previous release (`--delta-from`, pinned HDiffPatch from `tools/build/hdiffpatch.sh`).
A delta larger than 70 % of the full image is not published.
It signs `vamos.json` (and `flash-ufs.json` for full releases) with ML-DSA-65, uploads referenced content-addressed objects to R2 (`asius-vamos`), uploads the versioned manifests under `vamos/releases/<version>/`, updates the stable `vamos/flash-ufs.json` (and `.sig`) last, and attaches the signed manifests to the matching `vamos-v<version>` GitHub release.

## Kernel Patches

Linux 7.2.7, driver sources, retained patches and the upgrade audit are
documented in [kernel/README.md](kernel/README.md).

Patches in `kernel/patches/` are applied in order to the Linux kernel tree. They follow this naming convention:

```
NNNN-SUBSYSTEM-description.patch
```

- `NNNN` — sequential number, zero-padded (0001, 0002, …)
- `SUBSYSTEM` — the area of the kernel being modified:
  - `defconfig` — kernel configuration files
  - `dts` — device tree sources
  - `driver` — driver changes
  - `core` — core kernel subsystem changes
- `description` — short kebab-case summary of the change

Example: `0001-defconfig-add-vamos.patch`
