# VamOS runtime contract

VamOS is a generic, screenless robotics OS for Asius v0 (Radxa Dragon Q6A).
It contains no stack. The user installs a stack from the app.

## Users and access

| User | UID | Runs | Privileges |
| --- | --- | --- | --- |
| `vamos` | 1000 | SSH, USB NCM and UART login, app terminal, installed stack (service `stack` and tmux session `stack`) | The owner. Hardware groups `wheel`, `video`, `audio`, `disk`, `dialout`, `gpio`, `gpu`, `bluetooth`. Passwordless sudo (`/etc/sudoers.d/vamos`). |
| `vamosd` | 1020 | `vamosd` | Reads the device root secret. Sudo allowlist `/etc/sudoers.d/vamosd`. |

- `/persist/asius/identity.seed` is owned by `vamosd` (`0400`, directory `0700`). Programs normally ask `vamosd` for purpose-bound signatures ([`vamosd`](vamosd.md#device-keys)).
- The installed stack runs as `vamos` (the owner), with full sudo and hardware access. Only install stacks you trust.
- Root SSH login is disabled. Only `vamos` may log in over SSH.
- Default USB NCM and UART password: `vamos`. The setting `PhysicalPasswordLogin` turns it off. Password login needs a USB host address (`192.168.42.0/24`, not the device itself).
- `passwd` changes persist across OS updates (`/data/vamos/etc/shadow`).
- SSH needs a key in the setting `GithubSshKeys`. `SshEnabled` off (the default) limits SSH to USB NCM. With it on, SSH also works over the network and through the relay ([vamosd.md](vamosd.md), "Remote SSH").
- Shared folders (`/data`, `/tmp`): the kernel blocks link, FIFO, and file planting (`fs.protected_*`) and terminal input injection (`dev.tty.legacy_tiocsti = 0`).

### Hardware daemons

VamOS runs eight native static Rust musl hardware daemons under runit, each exposing a framed binary Unix domain socket in `/run/vamos/`:

| Daemon | Socket | Hardware owned |
| --- | --- | --- |
| `mcud` | `/run/vamos/mcud.sock` | `/dev/spidev0.0`, `GPIO28`/`GPIO31`, bundled Panda H7 firmware (`/usr/share/vamos/panda/`), `BOOT_BOOTKICK` clear, fan mediation, safety-mode access (flash/reset blocked) |
| `powerd` | `/run/vamos/powerd.sock` | Boot hardware init, CPU frequency/hotplug profiles (`offroad`, `onroad`, `build`), thermal/voltage/fan telemetry, 1 h idle shutdown watchdog |
| `lightd` | `/run/vamos/lightd.sock` | AW21024 RGB/IR sysfs, startup comet, system overrides, thermal RGB derating, 500 mA CN1 current cap |
| `audiod` | `/run/vamos/audiod.sock` | Single ALSA MI2S playback/capture stream, 8 kHz A-weighted SPL, chime/speech DSP shaping, pairing speech |
| `gnssd` | `/run/vamos/gnssd.sock` | `GPIO56` (`GNSS_PWR_EN`), `/dev/gnss` (UBX-M10050 115200 baud), `/data/gnss/onboard*.ubx`, AssistNow ephemeris, `vamos-clock` GPS sync |
| `imud` | `/run/vamos/imud.sock` | `/dev/i2c-1` `0x6a` LSM6DS3TR-C 16-byte `I2C_RDWR` burst reads, `GPIO0`/`GPIO1` DRDY timestamps |
| `camd` | `/run/vamos/camd.sock` | `/dev/media0`, CAMSS V4L2, OS04C10 I2C, 20 Hz software frame-clock lock, AE histogram, zero-copy DMA-BUF ring export |
| `encd` | `/run/vamos/encd.sock` | Qualcomm Venus V4L2 M2M H.264/HEVC encoding, sticky DMA-BUF input import, 8-byte-aligned `memfd` output ring |

### VamOS helpers

Stacks invoke these VamOS helpers (no `sudo` needed for `vamos-hardware`; `sudo -n` for system maintenance helpers):

| Command | Effect |
| --- | --- |
| `vamos-hardware status` | Print JSON hardware state from `powerd.sock` (thermals, Panda voltage/current/fan, profile, serial). |
| `vamos-hardware power-save on\|off\|full` | Request offroad power save (`on`), onroad performance (`off`, capped at 1.69 GHz), or uncapped build speed (`full`) from `powerd.sock`. |
| `vamos-clock sync --source gps --unix-ms <ms> --sample-mono <s>` | GPS time. |
| `vamos-update install /data/<path> --defer-activation`, `vamos-update activate` | Stage a signed VamOS image (18.18 or newer), then activate it. |
| `vamos-local-video` | Local Wi-Fi hotspot lease (JSON on standard input). |
| `vamos-stack-overlay mount <folder>\|unmount\|clean` | Update staging: OverlayFS `/data/safe_staging/merged` over `/data/<folder>`, upper `upper`, work `metadata`. All paths must belong to `vamos`. |
| `reboot`, `poweroff` | |

## Data folder

- Root owns `/data` (group `vamos`, mode `1775`). `vamos` and the installed stack may add and manage their own entries. The sticky bit stops non-root code from renaming or deleting root-owned OS folders.
- All VamOS OS and agent state lives under `/data/vamos/` (`root:vamosd 1775`): root-owned OS folders (`root`, `etc`, `bluetooth`, `chrony`, `update`, `boot`, `boot-firmware`, `clock`, `hypervisor`, `wifi`, `power-monitor.log`, `.userdata`, `.ab-ready`, `.userdata-geometry`) plus `vamosd`-owned `settings/` (`vamosd:vamos 2750`) and `authorized-apps.json` (`0644`).
- `/home` is an ephemeral OverlayFS over `/usr/default/home` in `/rwtmp` (reset on reboot; only `/data` persists). Client SSH keys and `known_hosts` persist in `/data/ssh`, and remote editor servers persist in `/data/tmp/vscode-server`.
- Stack files belong to `vamos`. `vamosd` clones, installs, and removes them as `vamos`.
- Upgrades from VamOS 18.18-18.21 automatically migrate legacy `/data/vamos-*`, `/data/etc`, `/data/bluetooth`, `/data/chrony`, `/data/vamos/stack.json`, and UID 1010 (`stack`) files during `root-init` and stage 1.

## Settings

The VamOS agent keeps settings in `/data/vamos/settings/<Key>`, one file per key.
OS services read these keys:

| Key | Reader |
| --- | --- |
| `DeviceName` | `boot-setup hostname` (hostname at boot), `avahi-publish-service.sh` (alias) |
| `SshEnabled` | `set_ssh.sh` through `vamos-ssh-settings` |
| `PhysicalPasswordLogin` | `physical-login` through `vamos-ssh-settings` |
| `GithubSshKeys` | `sshd` (`AuthorizedKeysCommand`) |

VamOS has no `/data/params`.

## Stack

| Item | Contract |
| --- | --- |
| Entry point | `/data/launch.sh`, relative symlink to `<repo>/launch.sh` (mode `0755`), created by `vamosd` at install. If `/data/launch.sh` is absent and one valid `/data/<name>/launch.sh` exists, stage 1, service `stack`, and `vamosd` link it automatically. |
| Service | runit service `stack`. Without an executable `/data/launch.sh` it waits and polls every 2 s. |
| Session | tmux session `stack` (user `vamos`), working directory `/data`. `tmux a -t stack` attaches. |
| Resources | cgroup `/sys/fs/cgroup/stack`: all CPUs, CPU weight 100, best-effort I/O 4, OOM score -500, no memory limit. |
| Stop | `sv down stack` kills the complete cgroup. |
| Start-up | `/usr/lib/vamos/stack-prepare` runs first: it empties `/data/tmp`. |
| Busy lock | `/run/vamos/vamosd/busy` exists while the stack holds the lock through the `vamosd` socket. Boot firmware installation waits. |
| Stay awake | `powerd` turns the device off after 1 h without activity: a heartbeat in `/var/tmp/power_watchdog` (CLOCK_MONOTONIC seconds), the busy lock, or an SSH connection. It enforces the timeout only while `/data/launch.sh` exists at boot. |
| `vamosd` socket | `/run/vamos/vamosd/vamosd.sock`, protocol 1. See [`vamosd`](vamosd.md). |

## Factory reset

1. The agent (or `sudo /usr/lib/vamos/factory-reset`) writes `/data/__system_reset__` and reboots.
2. `root-init` moves the old image layers out of `/data/vamos/root`. Stage 2 starts only the serial consoles while the marker exists.
3. Stage 1 runs `factory-reset --early`. It checks the marker and the userdata device, then erases `/data`.
   It keeps the running image layer (`/data/vamos/root`) and the A/B storage markers (`/data/vamos/.userdata`, `/data/vamos/.ab-ready`). It removes the marker last.
4. After a power loss, the next boot erases again.

The device identity in `/persist` stays. After the reset no program is installed.

## Resource policy

`vamos-resources` configures the cgroup v2 hierarchy before runit starts normal services.

| Group | CPU and I/O | Memory and tasks |
| --- | --- | --- |
| Background services together | CPUs 0-1, CPU weight 6, idle I/O | 512 MiB, no swap, 512 tasks |
| Each background service or logger | Background CPU policy | 128 MiB, 128 tasks, group killed on OOM |
| `stack` | All CPUs, weight 100, best-effort I/O 4, OOM score -500 | No limit |
| SSH and login sessions, exempt services | All CPUs, weight 100, best-effort I/O 4 | No limit |

Exempt services: `stack`, `github-runner`, serial gettys, boot commit, hypervisor reboot, and boot firmware.
A resource setup failure blocks `stack` and the boot-health commit. Recovery access stays available.

## Release validation

An image build alone is not a test. Before a release:

- Build the complete system image. Check tinygrad MSM loading, compilers, log rotation, service links, and library dependencies.
- On a bench Dragon, check Wi-Fi, Bluetooth, NCM and SSH, time sync, Avahi, clean boot logs, A/B trial and rollback, and recovery.
- Install a stack from the app, start and stop `stack`, uninstall it, and run a factory reset on a recoverable test device.
