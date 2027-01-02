# `vamosd`

`vamosd` is an always-on native Rust VamOS service (`/usr/bin/vamosd`, `vamos/daemons/crates/vamosd`). It keeps the device reachable and owned with or without an installed program. It runs as user `vamosd`. Only it (and root) can read the device root secret. Its system changes use `sudo -n` with the allowlist in `/etc/sudoers.d/vamosd`.

## Responsibilities

- App transports: relay room (`wss://` relay, post-quantum session) and Bluetooth LE (BlueZ GATT via `zbus`).
- Device identity (`/persist/asius/identity.seed`), pairing, pairing confirmation with the device button, authorized apps.
- Device RPC methods (table below), the live-state stream, terminal sessions, remote SSH over the relay.
- Button input (`/dev/input/event*`), LED overrides via `lightd` (`/run/vamos/lightd.sock`), pairing speech via `audiod` (`/run/vamos/audiod.sock`), and power/thermal status via `powerd` (`/run/vamos/powerd.sock`).
- Stack install and uninstall (`/data/launch.sh`).
- Program hooks over a local socket.

`vamosd` never accesses cameras, Panda SPI, ALSA, or AW21024 sysfs directly; those belong to the VamOS hardware daemons (`camd`, `mcud`, `audiod`, `lightd`).

## State

Directory `/data/vamos/` holds all VamOS OS and agent state (owner `root`, group `vamosd`, mode `1775`). Agent files live alongside root-owned OS subdirectories: `settings/` is `vamosd:vamos 2750` (files `0640`), and `authorized-apps.json` is `vamosd:vamos 0644`. `vamos` and the stack read them; only `vamosd` writes them.

| Path | Content |
| --- | --- |
| `/data/vamos/settings/<Key>` | One file per setting. UTF-8 text; JSON for structured values; `0`/`1` for booleans. |
| `/data/vamos/authorized-apps.json` | `{ "<app public key>": { "publicKey", "storagePublicKey", "label", "createdAt", "permissions": { "storage", "read", "write" } } }`. Programs read it to wrap recording keys for every peer with `storage: true`. |

Settings keys: `DeviceName`, `GithubUsername`, `GithubSshKeys`, `SshEnabled`, `PhysicalPasswordLogin`, `AppTerminalEnabled`, `BluetoothPairingUntil`, `ApiHost`.
Programs may read `ApiHost` (default `https://api.asius.ai` when the file is missing; empty string disables the API). Only `vamosd` writes settings. `vamosd` owns `ApiHost`; a program keeps no copy.
VamOS settings and stack parameters are separate: apps use `getSettings`/`setSettings` for settings and `getParams`/`setParams` (stack methods) for stack parameters.

## Stack socket

Unix stream socket `/run/vamos/vamosd/vamosd.sock` (directory: owner `vamosd`, group `vamos`, mode `2750`), mode `0660`. Only `vamos` (and root) can connect. One JSON object per line (UTF-8, `\n`).

Protocol version: 1. The first message on each connection is `hello`. The agent answers `hello` with its own `hello`. A missing or unknown `protocol`, or another message before `hello`, gets `{"type":"error","error":{"code":-32600,"message":"…"}}` and the agent closes the connection. A program may open several connections (for example one per process). The registrations of a connection end when it closes. Methods, state, and button subscriptions combine over all connections; the busy lock holds while any connection sets it; the LEDs follow the connection that set them last.

Program to agent:

| Message | Meaning |
| --- | --- |
| `{"type":"hello","protocol":1,"name":"openpilot","version":"…","methods":["getMessage", …],"readMethods":["getMessage", …]}` | First message. Register app methods that the agent forwards to the program (`[]` for none). Agent methods win on name clashes. `readMethods` (a subset of `methods`) lists the methods that apps with the read role may call; without it, read apps call no program method. |
| `{"type":"request","id":3,"method":"sign","params":{…}}` | Device key or system request (`sign`, `unwrapRecordingKey`, `reboot`, `poweroff`, `localVideo`, `osUpdate`). See [Device keys](#device-keys) and [System requests](#system-requests). The agent answers with optional `progress` messages and a final `reply` with the same `id`. |
| `{"type":"result","id":7,"result":…}` / `{"type":"result","id":7,"error":{"code":-32000,"message":"…"}}` | Reply to a `call`. |
| `{"type":"state","state":{…}}` | Program part of the live state. The agent merges these top-level keys into each snapshot until the next `state` message. Send at most 5 times a second. |
| `{"type":"send","to":"<app public key>","body":{…}}` | Send a payload to one connected app. The agent refuses its own frame types (`hello`, `pair-response`, `status-key`, `ble-error`, `ble-session`, `ble-pong`) and the events `terminal`, `ssh`, and `liveState`. |
| `{"type":"busy","busy":true,"reason":"engaged"}` | Busy lock (for example while engaged). While set, the agent refuses pairing, OS update install, reboot, factory reset, stack install/uninstall, terminal sessions, and SSH/access changes, and closes any open pairing window or terminal. Closing the connection clears it. |
| `{"type":"leds","colors":[[r,g,b], …]}` | Legacy LED hook forwarded to `lightd` (LED 1 first, values 0-255); `{"type":"leds","colors":null}` releases them. Programs with high-rate LED updates talk directly to `/run/vamos/lightd.sock`. System states (pairing, OS update, error) override the program. |
| `{"type":"subscribe","events":["button"]}` | `button`: receive button events. `vamosd` speaks pairing outcomes and comparison codes directly through `audiod` (`OP_PLAY_PAIRING`, clips in `/usr/share/vamos/sounds/pairing/pairing_<key>.wav`). |

Agent to program:

| Message | Meaning |
| --- | --- |
| `{"type":"hello","protocol":1,"device":{"identity","signingKey","storageKey"} \| null}` | Answer to `hello`. `signingKey` (ML-DSA-65) and `storageKey` (X-Wing) are base64url public keys. `null`: the identity is missing or damaged. |
| `{"type":"progress","id":3,"line":"…"}` | Streaming progress line for a long-running `request` (such as `osUpdate` `install`). |
| `{"type":"reply","id":3,"result":{…}}` / `{"type":"reply","id":3,"error":{"code":-32602,"message":"…"}}` | Answer to a `request`. |
| `{"type":"call","id":7,"sender":"<app public key>","role":"write"\|"read","transport":"relay"\|"bluetooth","method":"…","params":{…}}` | Forwarded app RPC. Reply with `result` within 60 s. The agent already checked `role` against `readMethods`; the program can refuse parts of a call for the read role (for example messages into the car). |
| `{"type":"button","action":"press"\|"hold"\|"release","started":<monotonic s>}` | Button event. The agent handles the 3 s hold for pairing itself. |

## Device keys

The program never reads the root secret (`/persist/asius/identity.seed`, mode `0400`, owner `vamosd`). It asks `vamosd` for the operations below.
The agent builds or checks every signed message. It never signs agent messages for the program (relay authentication, sessions, pairing invitations) and never exports a key.
A compromised program can use these operations while it runs. It cannot copy the identity.

| Request | Params | Result |
| --- | --- | --- |
| `sign` | `{"purpose":"request","request":{"aud","method","path","bodyHash"}}` | `{"authorization"}`: `Asius <token>`, the Asius request signature (API `schema/request-proof.ts`): scope `asius-request-v1`, this device, 60 s, random nonce. `aud` is a canonical https origin. For the API origin (`ApiHost`) only `GET /v1/nav/…`, `POST /v1/turn/credentials`, `PUT /v1/devices/<this device>/storage`, and `POST /v1/devices/<this device>/registration`; for any other origin only paths under `/v1/<this device>/` (storage). |
| `sign` | `{"purpose":"storage-access"\|"storage-index","document":{…}}` | `{"signature"}` over the canonical JSON of `document`. Storage protocol 2: the document names this device and its signing key. `storage-access` has exactly `v`, `owner`, `signingKey`, `version`, `updatedAt`, `activeKey`, `authorizedApps`, `keys`. `storage-index` has required `alg`, `owner`, `path`, `signingKey`, `storedLength`, `fragments` and only optional `v`, `codec`, `contentType`, `startOffsetMs`, `plaintextLength`, `discardedBytes`, `checksumSha256`, `keyId`, `kid`. |
| `unwrapRecordingKey` | `{"keyId","grant"}` | `{"key"}`: the recording folder key of a grant from this device to itself (`XWING-HKDF-SHA384-A256GCM`). |

Errors: `-32602` for a request that the rules above refuse, `-32601` for an unknown request, `-32000` when the identity is unavailable.

## System requests

Programs run without runtime `sudo` and ask `vamosd` over `/run/vamos/vamosd/vamosd.sock` for privileged OS actions:

| Request | Params | Result |
| --- | --- | --- |
| `reboot` | `{}` | `{"ok": true}`. Refused with `-32001` while `busy` is set. |
| `poweroff` | `{}` | `{"ok": true}`. Refused with `-32001` while `busy` is set. |
| `localVideo` | `{"owner","action":"start"\|"renew"\|"stop"\|"check","lease"?}` | JSON lease reply from `vamos-local-video` (starts/renews/stops/checks `asiusap0`). |
| `osUpdate` | `{"action":"install","manifest":"/data/…/vamos.json"}` or `{"action":"activate"}` | `{"output"}`. Streams `{"type":"progress","id","line"}` during `install`. Validates that the canonical manifest resides under `/data/` and is named `vamos.json`. Refused with `-32001` while `busy` is set. |

## Permissions

Each authorized peer has three boolean permissions: `storage`, `read`, and `write`. `write` implies `read`. At least one permission must be true. `vamosd` enforces `read` and `write` on relay and Bluetooth; storage uploaders enforce `storage`.

| Permission | Gets | Granted by |
| --- | --- | --- |
| `storage` | Recording keys in `access.json`. Without `read`, the key never opens a session. | Bluetooth pairing, invitation, or `setAuthorizedPeer` (for example "Share with Asius" or an MCP agent). |
| `read` | Agent methods `echo`, `getCapabilities`, `getSettings`, `getNetworkState`; the program's `readMethods` (Live, navigation, read-only params); live state. No terminal, files, or writes. | Bluetooth pairing, invitation, or `setAuthorizedPeer`. |
| `write` | Everything (implies `read`): all settings/params, stack management, peer management, terminal, `execCommand`/`startCommand`, and file RPCs. With `storage`, also grants recording publication/deletion in `access.json`. | Bluetooth pairing (default), invitation, or `setAuthorizedPeer`. |

- Only `write` peers manage access: `getPairingUrl(permissions, expiresAt?)`, `setAuthorizedPeer`, `removeAuthorizedPeer`.
- Peers may have an optional `expiresAt` (Unix epoch seconds; absent/`null` means never). Expired peers are rejected on relay, Bluetooth, RPC, and storage uploads, and pruned on the next write.
- The invitation token holds `permissions` and optional `expiresAt`. The device saves the peer with those settings after consuming the invitation.
- Legacy records with `"role"` on disk map on load (`write` -> all true, `read` -> `storage` + `read`, `storage` -> `storage` only).
- `setAuthorizedPeer` refuses a change that leaves no permanent (`expiresAt: null`) `write` peer.
- `getCapabilities` returns the caller's `permissions` and only the methods that it may call.

## App methods

Rules for every method: a success returns a plain result (`null` for actions without data). A failure is a JSON-RPC error with a code from the table below; it never is a result object. Keys are camelCase. Enumerations are strings.

Agent methods:

| Method | Result |
| --- | --- |
| `echo(message)` | `message` |
| `getCapabilities` | `{"permissions": {"storage","read","write"}, "os":{"version","methods":[…]}, "stack":{"url"?,"branch"?,"path"?,"installedAt"?,"name","version","methods"} \| null}`. `os.methods` lists the `vamosd` methods and `stack.methods` the stack methods that this peer may call. |
| `setDeviceName(name)` | `{"name"}` |
| `getSettings(names?)` | `{<key>: value}`. Readable keys: `ApiHost`, `AppTerminalEnabled`, `DeviceName`, `GithubSshKeys`, `GithubUsername`, `PhysicalPasswordLogin`, `SshEnabled`. Without `names`: all of them. |
| `setSettings(settings)` | `{<key>: new value}`. Writable keys: `SshEnabled`, `PhysicalPasswordLogin`, `ApiHost`. `null` restores the default. All keys or none: an unknown key fails with `-32602`, a wrong type with `-32000`. All writable keys need an idle device. |
| `getAuthorizedPeers` / `removeAuthorizedPeer(publicKey)` | `{"peers":[{"publicKey","label","createdAt","expiresAt","permissions"}]}` / `{"removed": bool}` |
| `getPairingUrl(permissions, expiresAt?)` | One-time invitation URL for another app, 5 minutes. `permissions`: `{"storage","read","write"}`, optional `expiresAt` (Unix seconds or `null` for never). Needs an idle device. |
| `setAuthorizedPeer(publicKey, permissions, storagePublicKey?, label?, expiresAt?)` | The peer record. Updates an existing peer's permissions or expiry (omitting `expiresAt` keeps the current expiry, `null` clears it; needs an idle device, refuses to leave no permanent `write` peer) or adds a peer directly by public key when `storagePublicKey` and `label` are provided (needs an idle device when `read` or `write` is true). |
| `execCommand(command, cwd?, timeoutMs?, maxOutputBytes?)` | `{"exitCode","stdout","stderr","timedOut","truncated"}`. Runs `bash -lc` as `vamos`. Write permission and idle device required. |
| `startCommand(command, cwd?)` / `pollCommand(sessionId, maxBytes?)` / `stopCommand(sessionId)` | Background shell command as `vamos`. Write permission and idle device required. |
| `listFiles(path, maxEntries?)` / `readFile(path, startLine?, endLine?, maxBytes?)` / `searchFiles(path, query, maxMatches?)` | Read directory entries, UTF-8 text slices, or text matches as `vamos`. Write permission required. |
| `writeFile(path, content)` / `editFile(path, oldText, newText, replaceAll?)` | Atomic UTF-8 file write or exact search/replace as `vamos`. Write permission and idle device required. |
| `setGithubUsername(username)` | `{"username": name \| null}`. An empty name removes the keys. |
| `getNetworkState(scan?)` | See network state below. `scan: true` triggers a fresh Wi-Fi scan first. |
| `connectNetwork(ssid, password?, hidden?)`, `disconnectNetwork(ssid?)`, `forgetNetwork(ssid)` | `null`. The change runs in the background; `operation` in the network state reports it. |
| `setNetworkMetered(metered)` | `null`. `metered`: `"metered"`, `"unmetered"`, or `"default"` (NetworkManager decides). Applies to the active Wi-Fi connection. |
| `getTimeChallenge`, `syncTime(challenge, unixTimeMs)` | |
| `installStack(url, branch?)` / `uninstallStack` | `{"url", "branch", "path", "installedAt"}` (derived from `/data/launch.sh` and `.git` metadata) / `{"removed": path \| null}`. See install flow. |
| `getStackBranches(url)` | `{"url", "default", "branches"}`: the branches of a repository (`git ls-remote`, default branch first, at most 500). `url` is an https Git URL or `owner/repository` (GitHub). |
| `factoryReset` | `null`. Wipes `/data` on the next boot. |

All other methods go to the stack that registered them, unchanged (for example `getParams(names)`, `setParams(params)`). Without one, `vamosd` returns error `-32601`.

OS update state (live state `osUpdate`): `{"state", "phase", "progress", "version", "error"}` from `vamos-update`. `state` is `writing` (installing into the inactive slot), `verified` (installed, not active), `ready` (starts at the next restart), `committed` (the trial boot was healthy; this is the running system), or `failed`. Apps show no update line for `committed`.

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
| `-32005` | The app's role does not allow the method | |

Program errors pass through with their `code`, `message`, and `data`. Bluetooth pairing failures (`ble-pair-request`) arrive as `{"type":"ble-error","id","error":{"code","message","data"?}}`.

## Protocol registry

The current versions are final for 1.0. Each codebase has one named constant per protocol.

| Protocol | Version | Owner (VamOS) | Other implementations |
| --- | --- | --- | --- |
| App session (`v` in session messages) | 7 | `daemons/crates/vamosd/src/session.rs` `SESSION_PROTOCOL` | app `src/device/session.ts`, Android/iOS session, openpilot `system/asius/session.py` |
| Bluetooth wire (frame header, status characteristic, plain `hello`) | 1 | `daemons/crates/vamosd/src/bluetooth.rs` `BLUETOOTH_PROTOCOL` | app `src/bluetooth-wire.ts`, Android/iOS `BleLink` |
| Live-state status stream (`v` in status packets) | 1 | `daemons/crates/vamosd/src/state.rs` `STATUS_PROTOCOL` | app `src/device/status.ts`, Android/iOS status |
| Storage (route data, key grants) | 2 | openpilot `system/loggerd/storage_api.py` `PROTOCOL_VERSION` | `api/storage`, app `src/storage` |
| Flash manifest | 3 | `tools/build/package_flash.py` `MANIFEST_VERSION` | `tools/flash/prepare_rawprogram.py`, `flash/src/lib/manifest.ts` |

The device type in Bluetooth `hello` and `pair-response` (`deviceType`) is `asius-` plus the output of `device-type` (for example `asius-v0`). Apps accept every `asius-` type.

## Byte streams

The app terminal and remote SSH use one stream protocol (`vamosd/stream.py`, app `src/device/byte-stream.ts`). Each message is an event in the encrypted session: `{"type":"event","name":"terminal"|"ssh","payload":{"action":…,"sessionId":…}}`.

| Action | From | Payload |
| --- | --- | --- |
| `open` | app | Terminal: `cols`, `rows`. SSH: `key`, `signature` (see Remote SSH). |
| `opened` | device | The stream is open. |
| `data` | both | `data`: base64 of at most one chunk. |
| `ack` | both | `bytes`: the receiver consumed these bytes. |
| `resize` | app | Terminal only: `cols`, `rows`. |
| `ping` | app | Keeps an idle relay connection open. |
| `close` | both | Device: `exitCode` when the shell ended. |
| `error` | device | `error`: a message. The stream ends. |

A sender keeps at most one window of unacknowledged bytes. A receiver that gets more closes the stream.

| Stream | Chunk | Window | Transports |
| --- | --- | --- | --- |
| `terminal` | 4 KiB | 64 KiB | relay, Bluetooth |
| `ssh` | 32 KiB | 384 KiB | relay |

The terminal is a login shell of the owner (`setsid -c sudo -u vamos -i`, with job control). Only `write` apps open it. The busy lock refuses and closes it. `AppTerminalEnabled` is true while a terminal is open on any transport.

## Remote SSH

`ssh` to the device from any computer through the relay, with the same keys as local SSH (`GithubSshKeys`). The relay sees only ciphertext.

1. While `SshEnabled` is on, the device puts `sha256("asius-ssh-v1\n<type> <base64 key>")` of each `GithubSshKeys` key (at most 32) in its relay allowlist `admissions`.
2. The computer (`asius-ssh`: `curl -fsSL https://dist.asius.ai/asius-ssh/install.sh | sh`) joins the room with a new in-memory identity and that admission. The relay drops other admissions before the device sees them.
3. In the encrypted session it sends the `ssh` stream `open` with the key and an SSH signature (`ssh-keygen -Y sign -n asius-ssh`) of `asius-ssh-v1\n<device address>\n<session id>`. The agent checks it with `ssh-keygen -Y verify` against that key.
4. The agent then forwards the stream to `127.0.0.1:22`. sshd checks the same key again.

The connection gets no app methods, live state, recordings, or program messages. At most 4 SSH streams run at the same time, and their output to the relay is at most 2 MB/s. Turning `SshEnabled` off or removing the key closes the streams. The busy lock does not apply (SSH maintenance).

OpenSSH lowercases `%h`. Device addresses are case-sensitive, so `ProxyCommand` uses `%n` or the address:

```sshconfig
Host four
  User vamos
  ProxyCommand asius-ssh <device address>
```

## Live state

The agent publishes one snapshot per subscriber interval (0.2 s). Agent keys: `bootId`, `ts`, `sampledAt` (monotonic seconds; apps drop a snapshot without `bootId` and `sampledAt`), `deviceName`, `os` (`{"version"}`), `osUpdate` (OS update state or null), `settings` (`SshEnabled`, `PhysicalPasswordLogin`, `AppTerminalEnabled`, `ApiHost`), `stack` (installed stack record merged with `name` and `version`, or null), `stackInstall` (`{"state":"idle"|"installing"|"installed"|"failed", "url", "branch", "error"}`), `busy` (reason or null). The stack's `state` keys come first; agent keys win. The agent does not change the stack's keys (for example its `params`). openpilot sends its updater state as `softwareUpdate`.

## Install flow

1. No `/data/launch.sh`: if one valid `/data/<name>/launch.sh` exists, stage 1, service `stack`, and `vamosd` link `/data/launch.sh -> <name>/launch.sh` automatically. Otherwise service `stack` waits and the app calls `installStack`.
2. `vamosd` clones `git clone --depth 1 --recurse-submodules --shallow-submodules [-b <branch>] <url>` into a staging folder as user `vamos`, checks `launch.sh`, deletes any leftover `/data/<repo name>` (using `/usr/lib/vamos/stack-remove` if owned by another user), and moves the clone into `/data/<repo name>`. All stack files belong to `vamos`.
3. No `launch.sh` in the clone root: `vamosd` deletes the clone and returns an error.
4. `vamosd` sets mode `0755` on `<repo name>/launch.sh`, creates relative symlink `/data/launch.sh -> <repo name>/launch.sh`, and starts `stack`. Stack metadata (`url`, `branch`, `path`, `installedAt`) is derived directly from `/data/launch.sh` and `.git/{HEAD,config}`.
5. `uninstallStack` stops `stack` and deletes `/data/<repo name>` and `/data/launch.sh`.
