# VamOS runtime contract

VamOS is a generic, screenless robotics OS for Asius v0 (Radxa Dragon Q6A).
It contains no program. The user installs one program from the app.

## Users and access

| User | UID | Runs | Privileges |
| --- | --- | --- | --- |
| `vamos` | 1000 | SSH, USB NCM and UART login, app terminal, tmux server of `main` | The owner. Passwordless sudo (`/etc/sudoers.d/vamos`). |
| `vamos-agent` | 1020 | `vamos-agent` | Reads the device root secret. Sudo allowlist `/etc/sudoers.d/vamos-agent`. |
| `program` | 1010 | The installed program (service `main`) | Groups `video`, `audio`, `dialout`, `gpio`, `gpu`. No capabilities. Sudo allowlist `/etc/sudoers.d/program`. |

- The program never reads `/persist/asius/identity.seed` (owner `vamos-agent`, `0400`, directory `0700`). It asks the agent for signatures ([agent](agent.md#device-keys)).
- The program has no general sudo and no capabilities. It is not in `wheel`, `disk`, or `bluetooth`. Only `wheel` members may use `su`.
- The owner keeps full sudo. The owner never runs program files as `vamos`: use `sudo -iu program` or `tmux a -t main`.
- Root SSH login is disabled. Only `vamos` may log in over SSH.
- Default USB NCM and UART password: `vamos`. The setting `PhysicalPasswordLogin` turns it off. Password login needs a USB host address (`192.168.42.0/24`, not the device itself).
- `passwd` changes persist across OS updates (`/data/etc/vamos-shadow`).
- Remote SSH needs a key in the setting `GithubSshKeys`. The setting `SshEnabled` (`0`) limits SSH to USB NCM.
- Shared folders (`/data`, `/tmp`): the kernel blocks link, FIFO, and file planting (`fs.protected_*`) and terminal input injection (`dev.tty.legacy_tiocsti = 0`).

### Program helpers

The program may run only these commands with `sudo -n`:

| Command | Effect |
| --- | --- |
| `vamos-hardware initialize` | IRQ placement, kernel log write access, GPU clock, thermal limits. |
| `vamos-hardware panda-reset [--bootloader]` | Reset the Panda (optionally into its ROM bootloader). |
| `vamos-hardware power-save on\|off` | Offroad power save: CPUs 4-7, governors, idle latency, DSP and camera IRQs. |
| `vamos-clock sync --source gps --unix-ms <ms> --sample-mono <s>` | GPS time. |
| `vamos-update install /data/<path> --defer-activation`, `vamos-update activate` | Stage a signed VamOS image (18.18 or newer), then activate it. |
| `vamos-local-video` | Local Wi-Fi hotspot lease (JSON on standard input). |
| `vamos-program-overlay mount <folder>\|unmount\|clean` | Update staging: OverlayFS `/data/safe_staging/merged` over `/data/<folder>`, upper `upper`, work `metadata`. All paths must belong to `program`. |
| `reboot`, `poweroff` | |

Never add a helper that runs program files or reads a program-chosen path without verification.

## Data folder

- Root owns `/data` (group `program`, mode `1775`). The program may add entries. The sticky bit stops it from renaming or deleting other entries.
- VamOS folders on `/data` (`etc`, `home`, `vamos`, `vamos-*`, `tailscale`, `bluetooth`, `chrony`, `ssh`, `github-runner`) never belong to the program.
  Stage 1 moves a link or a program-owned entry with such a name to `/data/.vamos-quarantine/` and creates the folder again.
- Program files belong to `program`. The agent clones, installs, and removes them as `program`.
- The owner is not in group `program`: create entries in `/data` with `sudo`.
- Existing installs from before VamOS 18.18 belong to `vamos`. Reinstall the program, or run `sudo chown -R program:program` on its folders (for example `/data/openpilot`, `/data/params`, `/data/media`).

## Settings

The VamOS agent keeps settings in `/data/vamos/settings/<Key>`, one file per key.
OS services read these keys:

| Key | Reader |
| --- | --- |
| `DeviceName` | `set-hostname.sh` (hostname at boot), `avahi-publish-service.sh` (alias) |
| `SshEnabled` | `set_ssh.sh` through `vamos-ssh-settings` |
| `PhysicalPasswordLogin` | `physical_login.py` through `vamos-ssh-settings` |
| `GithubSshKeys` | `sshd` (`AuthorizedKeysFile`) |

VamOS has no `/data/params`.

## Programs

| Item | Contract |
| --- | --- |
| Entry point | `/data/launch.sh`, executable. The agent copies it from the repository root at install. |
| Service | runit service `main`. Without `/data/launch.sh` it waits and polls every 2 s. |
| Session | tmux session `main` (server: user `vamos`); the pane runs as user `program`, working directory `/data`. `tmux a -t main` attaches. |
| Resources | cgroup `/sys/fs/cgroup/main`: all CPUs, CPU weight 100, best-effort I/O 4, OOM score -500, no memory limit. |
| Stop | `sv down main` kills the complete cgroup. |
| Start-up | `/usr/lib/vamos/main-prepare` runs first: it empties `/data/tmp`. |
| Busy lock | `/run/vamos/agent/busy` exists while a program holds the lock through the agent socket. Boot firmware installation waits. |
| Stay awake | `vamos-power-monitor` turns the device off after 1 h without activity: a heartbeat in `/var/tmp/power_watchdog` (CLOCK_MONOTONIC seconds), the busy lock, or an SSH connection. It runs only while `/data/launch.sh` exists at boot. |
| Agent socket | `/run/vamos/agent/agent.sock`, protocol 1. See [the agent](agent.md). |

VamOS never uses the cameras or the Panda.

## Factory reset

1. The agent (or `sudo /usr/lib/vamos/factory-reset`) writes `/data/__system_reset__` and reboots.
2. `root-init` moves the old image layers out of `/data/vamos-root`. Stage 2 starts only the serial consoles while the marker exists.
3. Stage 1 runs `factory-reset --early`. It checks the marker and the userdata device, then erases `/data`.
   It keeps the running image layer (`vamos-root`) and the A/B storage markers. It removes the marker last.
4. After a power loss, the next boot erases again.

The device identity in `/persist` stays. After the reset no program is installed.

## Resource policy

`vamos-resources` configures the cgroup v2 hierarchy before runit starts normal services.

| Group | CPU and I/O | Memory and tasks |
| --- | --- | --- |
| Background services together | CPUs 0-1, CPU weight 6, idle I/O | 512 MiB, no swap, 512 tasks |
| Each background service or logger | Background CPU policy | 128 MiB, 128 tasks, group killed on OOM |
| `main` | All CPUs, weight 100, best-effort I/O 4, OOM score -500 | No limit |
| SSH and login sessions, exempt services | All CPUs, weight 100, best-effort I/O 4 | No limit |

Exempt services: `main`, `github-runner`, serial gettys, boot commit, hypervisor reboot, and boot firmware.
A resource setup failure blocks `main` and the boot-health commit. Recovery access stays available.

## Release validation

An image build alone is not a test. Before a release:

- Build the complete system image. Check tinygrad MSM loading, compilers, log rotation, service links, and library dependencies.
- On a bench Dragon, check Wi-Fi, Bluetooth, NCM and SSH, time sync, Avahi, clean boot logs, A/B trial and rollback, and recovery.
- Install a program from the app, start and stop `main`, uninstall it, and run a factory reset on a recoverable test device.
