# Dragon Q6A U-Boot

The selected firmware baseline is Radxa `dragon-q6a_flat_build_wp_260916`.
Use [this pinned package](https://dl.radxa.com/dragon/q6a/images/dragon-q6a_flat_build_wp_260916.zip).
Its SHA256 is `f736fdd6744cbbcce6d5b76feb813d6cd02593493b3a1213e8b3c7deb1f9d1fc`.
The bundled Firehose programmer has SHA256 `a35ca2f9e30e10c0d16fb7e9d7508d00c0f03717bca565950f00ddc7ed7a35eb`.
This programmer is also used by the OS flasher.

Validation used VamOS U-Boot, Linux 7.2.7, and UFS on Asius 1.
It covered cameras, Panda, USB NCM, Adreno compute, and hardware video encoding and decoding.
Stock EDK2 operation with this release remains untested.
Two EDL returns entered crash-dump mode before Linux started.
Both stored boot stages were `loading`. Recovery succeeded without changing NOR.
Both firmware logs contain XPU protection errors in trusted-app memory.
The exact cause remains unresolved; repeated successful boots do not establish full reboot reliability.
OS updates install the U-Boot recipe in `bootloader/release/`: see [Installation by OS updates](#installation-by-os-updates).
`vamos uboot` and the device replace XBL and two DEVCFG sectors on the existing firmware base. They do not upgrade the other NOR partitions.
Preserve a complete device-specific NOR backup before a full firmware upgrade.

Dragon Q6A does not use RB3 Gen 2's separate `uefi_a`/`uefi_b` layout. Its EDK2
core is a 0x9f000000 load segment inside the SPI NOR `XBL` image; `ImageFv` is
only a data firmware volume and is not the APPSBL entry point. vamOS patches
only that EDK2 segment while retaining the stock XBL_SEC, TrustZone and
hypervisor firmware. The complete XBL is then rehashed with Qualcomm's v6
format. Secure boot is disabled on the Dragon Q6A, so the qtestsign wrapper is
an image-format requirement rather than a security boundary.

Install the published U-Boot with `./vamos uboot`. This saves and verifies a complete NOR backup.

The commands below are for local firmware development and recovery.
Build with:

```sh
./vamos build uboot
```

The build applies `patches/u-boot` to the U-Boot checkout and removes the patch again at exit, so the
checkout stays clean. A checkout that already holds the patch stays as it is: to change U-Boot, apply the
patch, edit the tree, and regenerate the patch with `git add -N . && git diff HEAD`. The patched signing
tools go to `build/qtestsign`; `package_uboot.py` and `uboot-local.sh` use that copy.

The XBL-ready result is `build/u-boot/u-boot-xbl-core.bin`; it is
`u-boot.bin` linked at the Dragon XBL segment base, `0x9f000000`. The build starts from
`qcm6490_defconfig`, applies `configs/dragon-q6a.config`, and fails if the
core is larger than the stock EDK2 XBL segment. The device flash step combines
it with the exact XBL read from the module and emits
`build/u-boot-dragon-q6a-xbl.mbn`.

The flash step also extracts Radxa's XOR-obfuscated, Microsoft-signed Secure
Launch TCB boot application from that private stock-XBL backup, plus
`mssecapp.mbn` and the platform ACPI/CSRT package from the module's existing
firmware partitions. It validates and embeds them at a fixed gap after U-Boot.
The ACPI package is registered only for QHEE's pre-launch contract; Linux
continues to boot from device tree. The public source and ordinary build
artifacts therefore contain none of these proprietary payloads; TrustZone
authenticates the generated device payload before the EL2 handoff. Install the
`uefitool-cli` host package to provide `uefiextract`.

Flash with the device already in EDL, or let the command request EDL from a
running vamOS system:

```sh
./tools/flash/uboot-local.sh
```

The first flash saves the current XBL as `build/xbl-stock-dragon-q6a.bin`.
Later U-Boot upgrades validate and reuse the board-specific Secure Launch
firmware embedded by the first flash, so they do not require the original
stock XBL on the build host. Keep the stock backup for restoring UEFI.
Restore it with:

```sh
./tools/flash/uboot-local.sh --restore-stock
```

The fast path initializes UFS, the only supported boot storage. U-Boot has no
PCIe or NVMe support. U-Boot then reads the existing redundant
`EFI/vamos/grubenv` records, persists a trial attempt before Linux, and boots a
raw arm64 `Image` plus the slot DTB. This deliberately keeps the current OTA
state format readable by both U-Boot and the old GRUB/UEFI path during rollout.

U-Boot loads `adsp.mbn`, `cdsp.mbn` and `qupv3fw.elf` from the selected ESP's
`EFI/vamos` directory. Initialize GENI firmware before the Secure Launch EL2 handoff.

The USB host probe waits 350 ms for USB link speed negotiation and extends to 750 ms once a host negotiates speed. The boot script starts the probe first.
UFS runs at 300 MHz AXI/UniPro clocks in HS-G4 Rate A 2-lane mode; UFS start-up, the five boot files, and the copy of the DSP images into their regions (`dspload`) finish in about 110 ms inside that window.
`vamosboot scsi 0 peek` names the ESP for this without a change of the boot records.
Every step that changes state waits for the probe result: the boot records, the DSP start (`dspboot`), GENI, and Secure Launch.
A host found by the probe therefore meets the same state as before at the EDL reset.
`dspload` makes no TrustZone call and zeroes and flushes only the ELF span (`max_addr - min_addr`). `dspboot` skips the copy for an image that `dspload` copied.

The DWC3 driver waits 1 ms where it waited 100 ms: three times at the controller start and once at the stop.
On gadget stop (`dwc3_gadget_run_stop`), DWC3 acknowledges unread hardware events in `GEVNTCOUNT` without dispatching them to EP0 and polls `DEVCTRLHLT` every 100 us (50 ms max). Without discarding unread events after `edlprobe` stops polling, DWC3 refused to halt and stalled 4.0 s on every USB-host-connected boot.
Linux uses no such waits on this controller. The 256 MiB heap is not cleared at start (90 ms).

U-Boot must not map memory that TrustZone protects. An access to it stops the CPU in EL3 with no report.
Under the hypervisor, stage 2 keeps speculative and prefetch accesses away from that memory. After Secure Launch nothing does.
Before the launch, U-Boot therefore unmaps the hypervisor, XBL, AOP, CPUCP, and TrustZone ranges.
The PAS boot command unmaps each DSP region after its start. The ranges follow the no-map nodes of the Linux device tree.
The command database and SMEM stay mapped. Update the table in `secure_launch.c` when these device-tree ranges change.
Without the unmap, U-Boot went silent just after the launch in 5 to 12 percent of boots.
The earlier stalls inside the launch call are probably the same event; that is not separately confirmed.

The console sends each character at line rate before U-Boot continues: 87 microseconds per character at 115200 baud.
PAS, GENI, ACPI, and QSEE calls therefore print only when they fail, and the boot script scans UFS with `vamosscan`,
which omits the unit list of `scsi scan`. This saved 0.25 s per boot. Keep new boot-path messages short.
The environment starts with `silent=1`: U-Boot prints nothing before the boot script. The script ends the silence, starts `edlprobe`, prints the version, silences the `fatload` output during `vamos_fetch`, and sets the silence again for `booti`, after its own `Starting kernel ...` line.
A stop at the UART rescue window ends the silence too. Failure messages after the start of the script stay visible.
This saved another 0.15 s. The rescue window is 10 ms; `dragon.py` sends a byte each 5 ms.

XBL enters U-Boot with the MMU and the caches off. At entry, U-Boot maps the first 4 GiB in 1 GiB blocks and turns on the MMU and both caches.
`enable_caches()` replaces that map after relocation. This cut the time before relocation from 0.65 s to 0.14 s.
U-Boot does not read the OS filesystem. EROFS compression
therefore needs only a Linux decoder. `./vamos build esp` includes the same
pinned DSP firmware used by the Linux runtime.

Before upgrading an existing device's U-Boot, add these firmware files to
both ESPs. Preserve each slot's kernel, device tree and boot records.
This also keeps the previous ext4 OS bootable for rollback.

OTA release manifests are signed independently of the bootloader image. Remote
installs reject an unsigned manifest; create the matching `vamos.json.sig` with
an ML-DSA-65 release key by setting `VAMOS_OTA_SIGNING_KEY` or passing
`tools/build/package_ota.py --signing-key KEY.pem`. Development builds may emit
an unsigned local manifest and explicitly remove any stale signature.

Replacing XBL requires working EDL recovery. The bench flash command verifies
the stock backup and every programmed payload by reading the partition back
before resetting the device.

Software recovery crosses the kernel handoff through the redundant A/B
metadata. `/usr/bin/reboot-edl` writes and syncs a one-shot `edl_request` while
preserving the current stable or trial OTA state. U-Boot consumes and clears
the request with a higher generation before it invokes the proven SCM32 EDL
sequence. At a U-Boot prompt, `edl` remains available directly.
`dragon.py edl --software-only` tries the metadata path over NCM first and then
the bounded zero-delay U-Boot UART rescue window. When NCM is unavailable, the
UART path can power-cycle the board; it does not assert the hardware EDL input
or navigate the stock BIOS.

At normal autoboot, `edlprobe` briefly attaches the external USB controller as a
USB2 peripheral. A standard device-descriptor request from an upstream host
triggers the existing `edl` command without needing Linux. Before resetting,
U-Boot attempts to clear a pending one-shot EDL request on the selected storage
variant. This avoids leaving the usual software request pending for the next
normal boot. Missing storage or unreadable boot metadata does not prevent the
EDL reset. Connector VBUS alone does not trigger recovery. The probe waits up
to 350 ms after USB initialization for bus speed negotiation (extending to 750 ms once a host negotiates speed), then releases the controller and continues
normal boot if no host is detected. The boot files load in that time. Its USB2-only configuration does not
initialize the shared USB3/DisplayPort PHY or change the separate Linux device tree.

A PC connected at power-on therefore enters `05c6:9008` without the separate
EDL-button wire. This still depends on working early XBL and U-Boot; keep access
to the onboard EDL button for boot-firmware recovery. Other USB hosts can also
trigger it. The probe detects host traffic, not a particular computer identity.

The probe driver has no-op reset, suspend, and resume callbacks: DWC3 calls them without a NULL check.
The host resets the bus again after the refused request. Without them U-Boot jumped to address 0 and the board
reset in a loop instead of entering EDL. The probe also stops all USB work before its console line.
After it sees the host, a started probe handles no more USB events. The host retries the refused request while
storage and the boot files load; a second stall gave back a stale ep0 request in DWC3 (`list_del` of NULL,
`Synchronous Abort`). The CPU reset after it is a PMIC hard reset.

The PMIC reads the Dragon power key as asserted (KPDPWR, `PON_RT_STS` 0x1310 = 0x90, nobody presses it).
XBL arms the KPDPWR S2 reset at each boot, warm or cold, and the PMIC then resets the board about 13 s after XBL
(`PM: Reset by PWR key S2`); the S3 reset (`PM: xVdd reset. keypad S3`) also has KPDPWR as its source.
Linux removes KPDPWR from both (kernel patch 0059). U-Boot does the same in `sllaunch` (normal boot) and in `edl`,
which runs Secure Launch first. EDL then stays up for a full Firehose flash.
Rules, all measured on `c75af62d`:
- SPMI writes need EL2. At EL1 under the hypervisor a write never completes.
- Without waits, the writes reset the board (in `sllaunch`) or the EDL reset ended in `keypad S3`. Normal boot uses `sllaunch defer` and runs `fdt` and `vamosboot kernel` during the 20 ms post-Secure-Launch window, then runs `sllaunch pon` before `booti` (without a trailing 20 ms delay because no reset follows). `edl` waits 20 ms after Secure Launch, 1 ms after each PON write, and 20 ms after the last one before resetting.
- `S3_DBC_CTL` (0x875) keeps its other bits: read it before the unlock (a read after the unlock returns 0, and
  0x07 instead of 0x0f fires S3 at once). Each protected write takes its own unlock (0xa5 to 0x8d0).

To boot Linux while leaving the PC cable attached, use `./dragon.py normal`
from EDL, or `./dragon.py normal --storage ufs` for a UFS module. The command
uses only the EDL USB connection. Firehose locates the existing boot records
through their GPT/FAT metadata, writes `normal_request=1` with a higher
generation, verifies both copies, then resets. The backup is written first;
only sectors containing the 1024-byte records are changed, preserving their
surrounding bytes. A/B slot, trial state, root mappings, and USB role are retained.

On the next boot, `vamosboot ... usb-check` consumes and clears that request
before bypassing host-triggered EDL. It also clears any pending EDL request.
The consumed record gets another higher generation, so a stale redundant copy
cannot repeat the bypass. The following boot again detects a connected PC.
This needs the updated U-Boot and valid GPT, FAT, and boot records on both ESPs;
the host command refuses malformed metadata without attempting filesystem repair.
Normal NCM enumeration is checked after reset. A stored USB host role does not
expose NCM and must be changed separately if USB networking is wanted.

The build applies the tracked patches under `bootloader/patches/` to both upstream checkouts.
Normal Git status hides their worktree changes. Patch edits and submodule revision changes remain visible.
Use `git status --ignore-submodules=none` to inspect the patched checkouts.

## Hypervisor memory clear

Radxa's WP DEVCFG sets `hyp_secure_mor_enabled = 1` for the hypervisor.
After each unclean start, the hypervisor clears memory and requests a PMIC hard reset.
Every supply cycle then runs the firmware twice. The reset costs about 2.4 seconds and dips USB VBUS.
Each signed recipe sets the property to zero and replaces the SHA-384 digest of its segment.
`tools/build/devcfg_edit.py` finds both edits in the reference DEVCFG. Only two DEVCFG sectors change.
The stale OEM signature is accepted because secure boot is off. The hypervisor no longer clears memory after an unclean restart.
Radxa's Linux and Android releases also leave this function off.
`./vamos uboot` and the Flash application apply the edits. `tools/flash/uboot-local.sh` changes XBL only.

## Browser U-Boot package

`tools/build/package_uboot.py` creates browser templates and firmware reconstruction instructions.
Supply a built U-Boot core and private, complete NOR reference files:

```sh
python3 tools/build/package_uboot.py \
  --core build/u-boot/u-boot-xbl-core.bin \
  --reference /private/stock-nor.bin \
  --output build/browser-uboot
```

Repeat `--reference` for each supported firmware revision. Each reference must contain the stock DEVCFG.
The public template contains zeroes where device firmware must be copied.
Sign `uboot.json` with the OS release key before publishing it.
Never publish reference NOR files.
Test reconstruction and physical boot before publishing the stable manifest.

## Installation by OS updates

Each OS image carries the signed public recipe: `bootloader/release/uboot.json`, its signature, and the templates.
`tools/test_boot_firmware_release.py` checks the signature, the template hashes, and that no template holds device firmware.
The device and the flash tool run the same recipe code, `tools/flash/uboot_recipe.py`.

`vamos-boot-firmware` installs the recipe on the device through the `qcom_scm_storage` MTD device:

1. The `vamos-boot-firmware` service waits for a healthy boot. A trial slot commits first, and a pending stock-UEFI EL2 hypervisor reboot runs before any SPI NOR write.
2. It does nothing while a program holds the busy lock (`/run/vamos/vamosd/busy` exists), and holds `/run/lock/vamos-boot-firmware.lock` across the install so `vamos-hypervisor-reboot` cannot interrupt a write.
3. It reads the complete flash twice and selects the recipe variant. An unknown firmware revision gets no write.
4. It saves the flash as `/data/vamos/boot-firmware/nor-<sha256>.bin` and reads the file back. It keeps the first and the latest backup.
5. It writes only the sectors that differ, XBL first, then DEVCFG. Each sector is erased, written, and read back.
6. It reads the complete flash again and compares the SHA-256 with the signed result.

`vamos-boot-firmware status` shows the state without a write. `/data/vamos/boot-firmware/state.json` holds the last result.

One sector takes about 67 ms. An update from an earlier VamOS U-Boot changes about 340 sectors: about 23 s.
A power cut in that time leaves a device that starts in EDL. The recipe then completes the installation:
the device firmware ranges in XBL are never rewritten, so `vamos uboot` rebuilds XBL from the template and those ranges.
`tools/flash/test_uboot_recipe.py` tests this for a cut after each part of the write, with private reference images.

The recipe accepts stock firmware 260916 and 260120, each with stock XBL, the U-Boot of 2026-11-23, or another VamOS U-Boot
whose device firmware ranges are in place. The signed result hash decides. A reference image for a variant needs the stock DEVCFG.

Measure a boot without a UART: the ARM counter starts at the SoC reset, 0.23 s after supply-on on the bench.
`CNTVCT_EL0 / CNTFRQ_EL0` minus `CLOCK_MONOTONIC_RAW` is the time of the kernel clock start.

Publish a new U-Boot in this order: build it, test it on a device, generate the recipe from the private references,
sign `uboot.json`, replace `bootloader/release/`, upload the same files to `dist.asius.ai/bootloader/`, and release the OS.

## Boot watchdog and diagnostics

U-Boot starts the Qualcomm hardware watchdog after relocation, before USB and
storage discovery, with a 30-second timeout. Its cooperative servicing stops
if execution hangs. The timer remains enabled across the Linux handoff; the
QCOM kernel driver adopts it. `watchdog.open_timeout=45` bounds the kernel's
servicing before userspace opens `/dev/watchdog0`. Earlier XBL and pre-relocation
U-Boot execution are outside this coverage.

Runit takes ownership immediately after mounting the pseudo-filesystems, before
filesystem checks and userdata migration. Both stable boots and OTA trials get
a 180-second userspace health deadline and a 30-second hardware timeout. The
existing stage-1, userdata and configured-workload checks must pass before the
watchdog is disarmed. An uncommitted trial rolls back on the next normal boot;
a stable-boot timeout resets the device without automatically promoting its
other slot. A connected USB host still selects EDL after a reset.

The redundant boot records retain a boot counter, slot, last stage and previous
boot's stage. Stages are `loading` (before DSP/kernel loads), `kernel` (before
handoff), `userspace` (after userdata setup), and `healthy`. They survive complete
power removal, unlike a RAM-only marker. Diagnostic writes require at least one
writable ESP. Entering EDL does not count as a Linux boot or change these stages,
and stops the watchdog so that recovery is not limited to 30 seconds.

`sudo vamos-boot status` shows the current report. `/data/vamos/boot/` retains
`latest.json`, `last-incomplete.json`, and a history bounded to 32 boots. An
incomplete stage establishes where progress stopped, not why power was lost.
Reset evidence includes the watchdog driver's `GETBOOTSTATUS` result and the
raw PMIC power-on status that XBL saved in SMEM item 403. Its layout is firmware
specific; missing data is reported as unavailable and zero watchdog flags do
not establish that no watchdog reset occurred. Additional EDL/Firehose resets
can replace hardware reset evidence before Linux starts.

At a U-Boot prompt, `vamosboot scsi 0 status` reads the persisted stages on UFS.
`vamosboot ... kernel` records the handoff stage and is
normally called by the boot script.

UART remains an optional diagnostic route: `run vamos_boot` at the U-Boot
prompt bypasses the probe directly. `edlprobe [timeout_ms]` returns success only
when it sees the host request and does not reset by itself. A bare Firehose
reset without the one-shot request returns to EDL while the PC is attached.
