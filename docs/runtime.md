# VamOS runtime contract

VamOS is a generic, screenless robotics OS for Asius v0 (Radxa Dragon Q6A).
It contains no program. The user installs one program from the app.

## Users and access

- User `vamos` (UID and GID 1000) has passwordless sudo. Root SSH login is disabled.
- Default USB NCM and UART password: `vamos`. The setting `PhysicalPasswordLogin` turns it off.
- `passwd` changes persist across OS updates (`/data/etc/vamos-shadow`).
- Remote SSH needs a key in the setting `GithubSshKeys`. The setting `SshEnabled` (`0`) limits SSH to USB NCM.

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
| Session | tmux session `main` as user `vamos`, working directory `/data`. `tmux a -t main` attaches. |
| Resources | cgroup `/sys/fs/cgroup/main`: all CPUs, CPU weight 100, best-effort I/O 4, OOM score -500, no memory limit. |
| Stop | `sv down main` kills the complete cgroup. |
| Start-up | `/usr/lib/vamos/main-prepare` runs first: it empties `/data/tmp`. |
| Busy lock | `/run/vamos/agent/busy` exists while a program holds the lock through the agent socket. Boot firmware installation waits. |
| Stay awake | `vamos-power-monitor` turns the device off after 1 h without activity: a heartbeat in `/var/tmp/power_watchdog` (CLOCK_MONOTONIC seconds), the busy lock, or an SSH connection. It runs only while `/data/launch.sh` exists at boot. |
| Agent socket | `/run/vamos/agent.sock`. See [the agent](agent.md). |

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
