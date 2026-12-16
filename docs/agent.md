# VamOS agent

`vamos-agent` is an always-on VamOS service. It keeps the device reachable and owned with or without an installed program. It runs as user `vamos` and uses `sudo -n` for system changes.

## Responsibilities

- App transports: relay room (`wss://` relay, post-quantum session) and Bluetooth LE (BlueZ GATT).
- Device identity (`/persist/asius/identity.seed`), pairing, pairing confirmation with the device button, authorized apps.
- Device RPC methods (table below), the live-state stream, terminal sessions.
- Button and LEDs (`/dev/input/event*`, `/sys/class/leds`).
- Software install and uninstall (`/data/launch.sh`).
- Program hooks over a local socket.

The agent never uses the cameras or the Panda.

## State

Directory `/data/vamos/`, owned by `vamos`, mode `0700`.

| Path | Content |
| --- | --- |
| `/data/vamos/settings/<Key>` | One file per setting. UTF-8 text; JSON for structured values; `0`/`1` for booleans. |
| `/data/vamos/authorized-apps.json` | `{ "<app public key>": { "publicKey", "storagePublicKey", "label", "createdAt" } }`. Programs may read it to encrypt data for paired apps. |
| `/data/vamos/software.json` | `{ "url", "branch", "path", "installedAt" }` of the installed program, or absent. |

Settings keys: `DeviceName`, `GithubUsername`, `GithubSshKeys`, `SshEnabled`, `PhysicalPasswordLogin`, `AppTerminalEnabled`, `BluetoothPairingUntil`, `ApiHost`, `ApiEnabled`.
Programs may read `ApiHost` and `ApiEnabled` (defaults `https://api.asius.ai` and `1` when the file is missing). Only the agent writes settings.

## Program socket

Unix stream socket `/run/vamos/agent/agent.sock` (directory owned by `vamos`), mode `0660`. One JSON object per line (UTF-8, `\n`). A program may open several connections (for example one per process). The registrations of a connection end when it closes. Methods, state, and button subscriptions combine over all connections; the busy lock holds while any connection sets it; the LEDs follow the connection that set them last.

Program to agent:

| Message | Meaning |
| --- | --- |
| `{"type":"hello","name":"openpilot","version":"…","methods":["getMessage", …]}` | Register app methods that the agent forwards to the program. Agent methods win on name clashes. |
| `{"type":"result","id":7,"result":…}` / `{"type":"result","id":7,"error":{"code":-32000,"message":"…"}}` | Reply to a `call`. |
| `{"type":"state","state":{…}}` | Program part of the live state. The agent merges these top-level keys into each snapshot until the next `state` message. Send at most 5 times a second. |
| `{"type":"send","to":"<app public key>","body":{…}}` | Send a payload to one connected app. |
| `{"type":"busy","busy":true,"reason":"engaged"}` | Busy lock. While set, the agent refuses pairing, OS update install, reboot, factory reset, uninstall, terminal sessions, and SSH changes. Closing the connection clears it. |
| `{"type":"leds","colors":[[r,g,b], …]}` | Take the 8 RGB LEDs (LED 1 first): values 0-255, written as given. `{"type":"leds","colors":null}` releases them. System states (pairing, OS update, error) override the program. |
| `{"type":"subscribe","events":["button", "pairing-speech"]}` | `button`: receive button events. `pairing-speech`: the program speaks the pairing outcomes and the comparison code itself (it owns the speaker); the agent stays quiet. Without it the agent plays them with `aplay`. Clips: `/usr/share/vamos/sounds/pairing/pairing_<key>.wav` (keys `0`-`9`, `compare`, `confirm_button`, `started`, `success`, `failed`, `busy`). The speaker has one playback stream: do not play while a program owns it. |

Agent to program:

| Message | Meaning |
| --- | --- |
| `{"type":"call","id":7,"sender":"<app public key>","transport":"relay"\|"bluetooth","method":"…","params":{…}}` | Forwarded app RPC. Reply with `result` within 60 s. |
| `{"type":"button","action":"press"\|"hold"\|"release","started":<monotonic s>}` | Button event. The agent handles the 3 s hold for pairing itself. |

## App methods

Agent methods:

| Method | Notes |
| --- | --- |
| `echo`, `getCapabilities` | `getCapabilities` → `{"os":{"version"}, "program":{"name","version","methods"} \| null, "software":<software.json> \| null}` |
| `getDeviceName`, `setDeviceName` | |
| `getAuthorizedPeers`, `removeAuthorizedPeer`, `getPairingUrl` | |
| `setGithubUsername`, `getTailscaleState`, `configureTailscale` | |
| `getNetworkState`, `refreshNetworks`, `connectNetwork`, `disconnectNetwork`, `forgetNetwork`, `setTethering`, `setTetheringPassword`, `setCurrentNetworkMetered` | |
| `getTimeChallenge`, `syncTime` | |
| `checkOsUpdate`, `installOsUpdate` | `vamos-update` |
| `getSoftware`, `installSoftware(url, branch?)`, `uninstallSoftware` | See install flow |
| `getSoftwareBranches(url)` | `{"url", "default", "branches"}`: the branches of a repository (`git ls-remote`, default branch first, at most 500). `url` is an https Git URL or `owner/repository` (GitHub). |
| `factoryReset` | Wipes `/data` on the next boot |
| `getVersion` | `{"os": <VamOS version>}` plus the program's `getVersion` result |
| `getServiceRegistration(challenge, terms)` | Signed device proof for Asius service registration: device key, challenge, Asius terms version (`2026-12-15`), hardware serial |
| `setServiceHosts(api, storage)` | The agent sets `ApiHost`/`ApiEnabled`, then forwards to the program (storage host) |
| `getParams(names)`, `saveParams(params_to_update)` | The agent serves the VamOS settings keys above and forwards the other keys to the program (when it registered the method). Results are merged. |

All other methods go to the program that registered them. Without one, the agent returns error `-32601` "Method not available: no program provides it".

Busy errors use code `-32001` and message `Device is busy: <reason>`.

## Live state

The agent publishes one snapshot per subscriber interval (0.2 s). Agent keys: `bootId`, `ts`, `deviceName`, `os` (`{"version"}`), `osUpdate` (`vamos-update` state or null), `software` (installed software record or null), `softwareInstall` (`{"state":"idle"|"installing"|"installed"|"failed", "url", "branch", "error"}`), `program` (`{"name","version"}` or null), `busy` (reason or null). The program's `state` keys come first; agent keys win. The agent adds the VamOS settings `SshEnabled`, `PhysicalPasswordLogin`, and `AppTerminalEnabled` to the program's `params` object (or creates it). The openpilot program sends its updater state as `softwareUpdate`.

## Install flow

1. No `/data/launch.sh`: service `main` waits. The app calls `installSoftware`.
2. The agent clones `git clone --depth 1 --recurse-submodules --shallow-submodules [-b <branch>] <url> /data/<repo name>` as `vamos`.
3. No `launch.sh` in the clone root: the agent deletes the clone and returns an error.
4. The agent copies `launch.sh` to `/data/launch.sh` (mode `0755`), writes `software.json`, and starts `main`.
5. `uninstallSoftware` stops `main`, deletes `/data/<repo name>`, `/data/launch.sh`, and `software.json`.
