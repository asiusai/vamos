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
Programs may read `ApiHost` and `ApiEnabled` (defaults `https://api.asius.ai` and `1` when the file is missing). Only the agent writes settings. The agent owns `ApiHost` and `ApiEnabled`; a program keeps no copy.
VamOS settings and program parameters are separate: apps use `getSettings`/`setSettings` for settings and `getParams`/`saveParams` (program methods) for program parameters.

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

Rules for every method: a success returns a plain result (`null` for actions without data). A failure is a JSON-RPC error with a code from the table below; it never is a result object. Keys are camelCase. Enumerations are strings.

Agent methods:

| Method | Result |
| --- | --- |
| `echo(s)` | `s` |
| `getCapabilities` | `{"os":{"version","methods":[…]}, "program":{"name","version","methods"} \| null, "software":<software.json> \| null}`. `os.methods` lists the agent methods. |
| `getDeviceName` / `setDeviceName(name)` | name / `{"name"}` |
| `getSettings(names?)` | `{<key>: value}`. Readable keys: `ApiEnabled`, `ApiHost`, `AppTerminalEnabled`, `DeviceName`, `GithubSshKeys`, `GithubUsername`, `PhysicalPasswordLogin`, `SshEnabled`. Without `names`: all of them. |
| `setSettings(settings)` | `{<key>: new value}`. Writable keys: `SshEnabled`, `PhysicalPasswordLogin`, `ApiEnabled`. `null` restores the default. All keys or none: an unknown key fails with `-32602`, a wrong type with `-32000`. `SshEnabled` and `PhysicalPasswordLogin` need an idle device. |
| `getAuthorizedPeers` / `removeAuthorizedPeer(publicKey)` / `getPairingUrl` | `{"peers":[{"publicKey","label","createdAt"}]}` / `{"removed": bool}` / URL |
| `setGithubUsername(username)` | `{"username": name \| null}`. An empty name removes the keys. |
| `getTailscaleState` / `configureTailscale(disconnect?)` | state / login URL or `null` |
| `getNetworkState`, `refreshNetworks` | See network state below |
| `connectNetwork(ssid, password?, hidden?)`, `disconnectNetwork(ssid?)`, `forgetNetwork(ssid)` | `null`. The change runs in the background; `operation` in the network state reports it. |
| `setNetworkMetered(metered)` | `null`. `metered`: `"metered"`, `"unmetered"`, or `"default"` (NetworkManager decides). Applies to the active Wi-Fi connection. |
| `getTimeChallenge`, `syncTime(challenge, unixTimeMs)` | |
| `checkOsUpdate` | `{"current": <VamOS version>, "available": {"version"} \| null, "state": <OS update state> \| null}`. Reads the signed release manifest. |
| `installOsUpdate` | `null`. Starts `vamos-update install … --reboot`. |
| `getSoftware` | `{"installed": <software.json> \| null, "install": <install state>}` |
| `installSoftware(url, branch?)` / `uninstallSoftware` | `<software.json>` / `{"removed": path \| null}`. See install flow. |
| `getSoftwareBranches(url)` | `{"url", "default", "branches"}`: the branches of a repository (`git ls-remote`, default branch first, at most 500). `url` is an https Git URL or `owner/repository` (GitHub). |
| `factoryReset` | `null`. Wipes `/data` on the next boot. |
| `getServiceRegistration(challenge, terms)` | Signed device proof for Asius service registration: device key, challenge, Asius terms version (`2026-12-15`), hardware serial |
| `setServiceHosts(api, storage)` | `{"api", "storage"}`. The agent sets `ApiHost`/`ApiEnabled` and sends `setServiceHosts(storage)` to the program (when it provides the method). `storage` is the program's reply, or `null`. |

All other methods go to the program that registered them, unchanged (for example `getVersion`, `getParams(names)`, `saveParams(params)`). Without one, the agent returns error `-32601`.

OS update state (`checkOsUpdate.state` and live state `osUpdate`): `{"state", "phase", "progress", "version", "error"}` from `vamos-update`. `state` is `writing`, `verified`, `ready`, or `failed`.

Network state: `{"networkType": "wifi"|"ethernet"|"none", "metered": "metered"|"unmetered"|"default", "wifi": {"ssid", "status": "connected"|"connecting"|"disconnected"}, "networks": [{"ssid", "strength", "secured", "saved", "connected", "connecting", "passwordRequired"}], "operation": {"action", "ssid", "state": "idle"|"running"|"succeeded"|"failed", "error", "updatedAt"}, "localIp", "localIps": [{"interface", "address"}]}`.

## Errors

JSON-RPC error codes. Apps match on the code, never on the message. Messages are for people and can change.

| Code | Meaning | `data` |
| --- | --- | --- |
| `-32700` | Parse error | |
| `-32600` | Invalid request | |
| `-32601` | Method not available: no agent method, and no program provides it | |
| `-32602` | Invalid params | |
| `-32000` | The method failed. Show the message. | |
| `-32001` | Busy lock is set | `{"reason"}` (for example `engaged`) |
| `-32002` | The app is not paired with the device | |
| `-32003` | Bluetooth pairing needs pairing mode (hold the button for 3 s) | |
| `-32004` | Bluetooth is bonded, but the device did not confirm the pairing. Forget the device in the phone's Bluetooth settings and pair again. | |

Program errors pass through with their `code`, `message`, and `data`. Bluetooth pairing failures (`ble-pair-request`) arrive as `{"type":"ble-error","id","error":{"code","message","data"?}}`.

## Protocol registry

The current versions are final for 1.0. Each codebase has one named constant per protocol.

| Protocol | Version | Owner (VamOS) | Other implementations |
| --- | --- | --- | --- |
| App session (`v` in session messages) | 7 | `agent/session.py` `SESSION_PROTOCOL` | app `src/device/session.ts`, Android/iOS session, openpilot `system/asius/session.py` |
| Bluetooth wire (frame header, status characteristic, plain `hello`) | 1 | `agent/bluetooth_wire.py` `BLUETOOTH_PROTOCOL` | app `src/bluetooth-wire.ts`, Android/iOS `BleLink` |
| Live-state status stream (`v` in status packets) | 1 | `agent/status_stream.py` `STATUS_PROTOCOL` | app `src/device/status.ts`, Android/iOS status |
| Storage (route data, key grants) | 2 | openpilot `system/loggerd/storage_api.py` `PROTOCOL_VERSION` | `api/storage`, app `src/storage` |
| Flash manifest | 3 | `tools/build/package_flash.py` `MANIFEST_VERSION` | `tools/flash/prepare_rawprogram.py`, `flash/src/lib/manifest.ts` |

The device type in Bluetooth `hello` and `pair-response` (`deviceType`) is `asius-` plus the output of `device-type` (for example `asius-v0`). Apps accept every `asius-` type.

## Live state

The agent publishes one snapshot per subscriber interval (0.2 s). Agent keys: `bootId`, `ts`, `sampledAt` (monotonic seconds; apps drop a snapshot without `bootId` and `sampledAt`), `deviceName`, `os` (`{"version"}`), `osUpdate` (OS update state or null), `settings` (`SshEnabled`, `PhysicalPasswordLogin`, `AppTerminalEnabled`, `ApiEnabled`, `ApiHost`), `software` (installed software record or null), `softwareInstall` (`{"state":"idle"|"installing"|"installed"|"failed", "url", "branch", "error"}`), `program` (`{"name","version"}` or null), `busy` (reason or null). The program's `state` keys come first; agent keys win. The agent does not change the program's keys (for example its `params`). The openpilot program sends its updater state as `softwareUpdate`.

## Install flow

1. No `/data/launch.sh`: service `main` waits. The app calls `installSoftware`.
2. The agent clones `git clone --depth 1 --recurse-submodules --shallow-submodules [-b <branch>] <url> /data/<repo name>` as `vamos`.
3. No `launch.sh` in the clone root: the agent deletes the clone and returns an error.
4. The agent copies `launch.sh` to `/data/launch.sh` (mode `0755`), writes `software.json`, and starts `main`.
5. `uninstallSoftware` stops `main`, deletes `/data/<repo name>`, `/data/launch.sh`, and `software.json`.
