# VamOS kernel

`linux/` pins Linux 7.2.7 from the official stable repository. Build it with
`./vamos build kernel`. The build applies the product patches to that exact
commit and merges `configs/vamos.config` over arm64 defconfig.

Keep hardware policy in userspace and board wiring in the device tree. Retain
driver changes only when the supported product needs behavior absent upstream.
The external USB PHY uses the mainline lane mapping. Transmit calibration is
selected in the board device tree: mode 0 and QMP v4 tap 31 on the external
Dragon port. The shared SoC defaults and internal USB controller are unchanged.

The AW21024 camera LED driver exposes twelve RGB sinks per board at I2C address 0x30.
It initializes all 24 brightness registers to zero before enabling outputs.
Auto power-save is on: the chips sleep while all sinks are off. Awake, the three chips take 0.1 W without light.
Each board also exposes one IR output, from 0 to 100 percent. All three boards use the same controls.
Ten joined sinks reach BR 255 at 100 percent, giving 184.5 mA nominal total with RSET 4.32 kohm.
This is the controller limit. The XYC-IRC18C-24 emitter allows 500 mA continuous.
Only the road boards have boot triggers. RSET limits each RGB sink to 18.52 mA nominal. The RGB LED allows 30 mA at 25 C and about 6 mA at 80 C.
The kernel exposes the controller limits. Userspace applies temperature derating and the 0.5 A connector budget.
RGB and IR updates share a mutex and the hardware UPDATE latch.
A brightness request only records the value and queues one work item per board. The work writes every changed
register, then one UPDATE latches them: all LEDs of a board change together, and the two road boards update in parallel.
Before, the LED core's single ordered queue ran each channel with its own UPDATE, board after board, so one board
visibly changed before the other.
After an I2C failure, disable and clear all sinks. The next request reinitializes the controller without replaying stale IR output.
RGB brightness uses a 0-65535 scale, with per-channel current scaling and PWM for smooth dim fades.
The blue startup curve peaks at 5/255 equivalent brightness. IR retains its existing 0-100 scale and current cap.

CAM1 uses four CSI-2 lanes at 364 MHz link frequency. CAM2 and CAM3 use two lanes.
The sensor and receiver endpoints must agree. Deploy the matching kernel and device tree together.

## Patch scope and provenance

The 6.18 series had 57 patches. The 7.2 series consolidates the remaining changes
by subsystem. Original authors remain credited in patch headers and source.

| Patch | Purpose and previous patches |
| --- | --- |
| 0016 | Qualcomm vendor PSCI reset modes, from Elliot Berman |
| 0020 | SC7280 UFS Gear 4 initialization, from Xilin Wu |
| 0037 | RPMh resource/regulator readback, from Maulik Shah and Kamal Wadhwa (0037, 0038) |
| 0042 | Removable UFS detection from Xilin Wu, plus device temperature support (0042, 0084) |
| 0043 | Drain internal UFS commands before clock-scaling quiesce; fixes a 7.2.7 health-read deadlock |
| 0044 | Keep internal UFS recovery commands dispatchable, from Stanley Jhu's upstream v3 proposal |
| 0054 | Asius firmware memory map, peripherals, static USB wiring, TX calibration and recovery properties (0031, 0032, 0054, 0081-0083, 0092) |
| 0055 | Dragon QSEECOM allowlist |
| 0057 | OS04C10 sensor, VFE170 PIX/NV12 capture and camera clocks |
| 0058 | Root command-line fallback for stock EFI boot |
| 0059 | Held power-key handling |
| 0060 | Venus IDR period, realtime sessions, scaling, default max-OPP active clock/bandwidth (`clock_scaling=0` debugfs toggle), and EL1 recovery (0060, 0061, 0064, 0085) |
| 0062 | SOM identity and boot LED trigger |
| 0063 | Privileged Adreno compute submissions |
| 0065 | Remoteproc retry and boot-firmware handoff, from Xilin Wu and Stephan Gerhold (0023, 0065-0070) |
| 0071 | SMP2P boot-firmware takeover and bounded entry handling, from Stephan Gerhold (0071-0075) |
| 0077 | Stock-EFI device-tree peripheral setup (0077, 0079, 0080) |
| 0078 | Panda MI2S audio routing |
| 0086-0088 | Optional board USB transmit calibration: replace the DWC3 mode field and apply a validated QMP v4 tap before startup |
| 0090 | DWC3 receiver detection and stuck SuperSpeed recovery (0090, 0091), adapted from an earlier Qualcomm board kernel |
| 0093 | Enforce the Dragon Panda SPI bus ceiling in the controller, including per-transfer userspace requests |
| 0094 | Match Bluetooth command completions and preserve waits for later events during bonded phone reconnection |
| 0095 | Preserve the LE setup reference when encryption completes before remote features |
| 0096 | Use Bluetooth address types and on-air peer addresses in Secure Connections authentication |
| 0097 | Check authenticated LE encryption separately from BR/EDR link keys in SC-only mode |
| 0098 | Resolve AIC8800D80 private Bluetooth addresses in Linux to preserve the pairing address transcript |
| 0099-0101 | TrustZone SPI NOR access through SCM and MTD, from Junhao Xie and Armbian; limit transfers to 64 KiB |
| 0102 | Give Dragon EL2 shared buffers access for both the current caller and HLOS |
| 0103-0105 | Bound GENI GPI SPI transfers, handle missing IOMMU trace devices, and fix standalone GPI I2C reads |
| 0107-0108 | Restore GCC power-domain retention flags (except PCIe0) and runtime PM |
| 0109-0114 | Correct AudioReach buffer release, graph teardown, ring wrap and hardware-pointer reset |
| 0115, 0117 | Bound AudioReach topology configuration copies, tuple headers and offsets |
| 0116 | Add intermediate GPU thermal trips before the critical trip |
| 0118 | Release PS_HOLD directly for reboot mode `warm`: TrustZone makes each PSCI reset a PMIC hard reset, which drops USB VBUS |
| 0119 | Probe the three OS04C10 sensors asynchronously: their probes ran one after another ahead of the UFS host and delayed the root device. With cameras, the UFS host registers 0.21 s earlier and all three cameras deliver frames |
| 0120 | Keep a USB port with `asius,dual-role` dual-role when boot firmware wrote a fixed `dr_mode`. Older U-Boot builds write `host` or `peripheral` for the saved USB mode; the role must change at run time |
| 0121 | Make the external USB port dual-role with the device role at start. `vamos-usb-role` selects the role from what is attached |
| 0122 | Reload GENI UART firmware when boot firmware preloaded another protocol on the serial engine, and restore SE resources and pinctrl after firmware loading |
| 0123 | Guard `ufs_qcom_enable_lane_clks()` with `host->is_lane_clks_enabled` so UFS runtime resumes do not leak clock enable counts and block idle clock gating |
| 0124 | Release `macro` and `dcodec` Q6PRM clocks during `lpass-{rx,tx,va}-macro` runtime suspend so ADSP enters idle sleep while keeping Panda MI2S and AUX audio working |
| 0125 | Implement `qcom_pcie_remove()` and expose `qcom-pcie` bind/unbind so `vamos-ethernet` powers down the entire unused `pcie0` root complex, QMP PHY, clocks, GDSC, regulators, and RTL8111h (`PERST#`) when no Ethernet cable is attached |
| 0126 | Lower CAMSS_7280 `vfe_bpl_align_pix` from 2048 to 128 (`1344 -> 1408` matching Venus NV12 stride) and add `VFE_SET_UV_OFFSET` ioctl on `camss-video` so VFE175 writes NV12 directly into VisionIPC buffers without per-frame CPU copy |
| 0127 | Skip the deadlocking `q6apm_get_apm_state()` call inside `apm_probe()` before `apr_device_probe()` installs `svc.callback`, eliminating the 5 s `CMD timeout for [1001021] opcode` audio boot stall |
| 0128 | Set `XHCI_STATE_HALTED` and `CMD_RING_STATE_STOPPED` in `xhci_shutdown()` before `xhci_halt()` (matching `xhci_stop()`), eliminating the 5.2 s stop-endpoint timeout when `dwc3_qcom_remove()` tears down `xhci` after a `-110` halt timeout |

Patches 0103-0116 come from the pinned
[Armbian QCS6490 series](https://github.com/armbian/build/tree/c17c62a7c4cf435de60e650831274a9291ced2c2/patch/kernel/archive/qcs6490-7.3).
Their headers retain the original authors and upstream commit references.
Patch 0117 completes the topology parser bounds checks.
Run `python3 -m unittest tools.test_audioreach_topology` to test the actual patched parser with AddressSanitizer and UndefinedBehaviorSanitizer.
Cases cover valid configuration blobs, truncated headers, invalid sizes, tuple traversal and allocation failure.

The new GPU passive trips start at 100 and 105 degrees Celsius.
Userspace sets the three GPU passive trips to 105, 108 and 109 degrees Celsius, including after repeated initialization.
The critical trip remains 110 degrees Celsius.
Qualify audio restart, IMU transfers, storage, USB, PCIe and thermal policy after kernel changes.

The 2026-11-14 Dragon Q6A bench run passed 12 PCM playback cycles and three forced-underrun recoveries.
Three sound-card reattachments with playback passed; the previous kernel failed its first reattachment with a DSP buffer-allocation error.
The native camera suite passed eight tests with two expected platform skips. All three live video streams passed at 20 FPS.
Storage write/read verification, repeated GPU policy initialization, and simulated uncommitted-trial fallback also passed.
The installed kernel, both DTBs, hardware policy, and module files matched the built artifacts.
Direct `qcom-apm` unbind/rebind failed because APR removed its service port without registering it again. Reboot restored audio.
Panda SPI, IMU transfers, audible speaker output, full suspend/resume, and thermal-load behavior still require hardware qualification.

The upstream Dragon DTS uses a different firmware memory layout. Its board
support replaces the old full-board addition, but the Asius carveouts and
U-Boot/stock-EFI handoff remain necessary. Camera aliases are board-local. Keep
the established camera buses 16, 18 and 20: camera programs identify sensors by
these names. Bus 20 explicitly maps to `cci1_i2c1`; the old duplicate bus-19
alias for `cci1_i2c0` is removed. Disable upstream header `i2c0`: it owns
GPIO0, which Asius uses for the IMU interrupt. The IMU I2C controller remains
`i2c6` through the existing userspace `/dev/i2c-1` link.
Disable header `spi14` too: GPIO56 drives `GNSS_PWR_EN`, GPIO57 stays free for IR, and GPIO58/GPIO59 run `uart14` (`serial1`, `/dev/ttyHS1`, symlink `/dev/gnss`) for the onboard UBX-M10050 GNSS receiver.
Its sleep pinctrl drives GPIO58 low and pulls GPIO59 down whenever `/dev/gnss` is closed, preventing back-powering while `GNSS_PWR_EN` is off.
Patch 0122 reloads GENI UART firmware over the SPI protocol that boot firmware preloads on `0xa98000`.
Firmware gap reservations exclude named
`no-map` regions: overlapping `/memreserve/` entries prevent
upstream remoteproc from requesting the DSP regions on 7.2. The complete
firmware memory range remains reserved. The build checks the compiled DTB
for these overlaps before packaging it.

UFS internal commands now share the host tagset. Patch 0043 orders the
clock-scaling write lock before queue quiescing, so a health read holding
the read lock can finish. Patch 0044 separately preserves recovery command
dispatch, following the [upstream proposal](https://lore.kernel.org/r/20260912131625.2301486-1-stanleyjhu@google.com).
Retest concurrent health queries, I/O and frequency changes when replacing
these patches with a later stable kernel. Neither patch disables scaling.

Dragon UFS defaults to HS Rate A through `limit-gear-rate` in patch 0054.
Gear 4, two active lanes, frequency scaling, clock gating, and runtime power management remain available.
Rate A uses 9.984 Gbit/s per lane, versus Rate B's 11.664 Gbit/s.
A Samsung `KLUDG4UHGC-B0E1` sample passed checked I/O, a cold power cycle, and 60 idle cycles without link errors.
Its initial checked speeds were 730 MB/s write and 822 MB/s read. Rate B repeatedly triggered data-link NAC recovery.
A second Samsung sample, firmware `0700`, passed three checked runs, twenty idle cycles, and cold verification without errors at Rate A.
Median checked speeds were 765.9 MB/s write and 861.4 MB/s read. Rate B reproduced three data-link errors during its idle checks.
Another firmware `1001` sample passed three checked runs, twenty idle cycles, and cold verification without errors at Rate A.
Its median checked speeds were 772.5 MB/s write and 868.7 MB/s read. Rate B reproduced 66 data-link errors.
This is a board-wide default. A stock YMTC `YMUS8A1TE2D1C1` sample also passed checked I/O, cold boot, and twenty idle cycles without errors.
Three runs per rate used the same kernel, userspace, CPU settings, and normal UFS power management.
Median checked writes changed from 242.6 to 242.1 MB/s; checked reads changed from 863.8 to 814.8 MB/s, a 5.7% reduction.
These speeds include SHA-256 overhead. Maximum raw bandwidth, concurrent application performance, additional modules, and sustained thermal/endurance behavior remain unverified.
The compiled DTB check requires Rate A and two lanes before packaging.

Patch 0094 prevents an LE LTK Reply from completing a pending remote-features
request. On Asius 1, this race disconnected a bonded iPhone during connection
setup. BlueZ then retained a stale connection. The patch preserves command
credits and completion errors. Retest bonded Android and iOS reconnection when
replacing it with an upstream fix.

Patch 0095 fixes the next stage of the same reconnect sequence. Encryption
completion must not release the LE remote-features request's reference.
Releasing it twice disconnects an active ATT connection four seconds later.
Initial Pixel and iPhone pairing and reconnection passed on Asius 1. Repeat pairing required patch 0098 below.

Patch 0096 corrects the address transcript used for LE Secure Connections.
The controller reports resolved identity address types. SMP needs the public/random
address type and the peer's on-air address. The wrong transcript caused matching
comparison numbers to fail the DHKey check on the Pixel.

Patch 0097 checks LE security with its security level, key size and encryption flags.
The previous SC-only check required a BR/EDR link-key type that LE does not set.
It disconnected the Pixel immediately after successful encryption.
LE still requires authenticated Secure Connections, a 16-byte key and active AES-CCM encryption.
BR/EDR checks are unchanged. The host regression compiles the actual patched checks:
`python3 -m unittest tools/test_bluetooth_security.py`.

Patch 0098 disables controller-side address resolution on USB device `a69c:8d81`.
The AIC8800D80 reports a resolved identity but omits the peer's on-air private address.
After removing an iPhone bond, repeat pairing fails its DHKey check despite matching comparison digits.
Linux resolves private addresses with saved IRKs instead. Secure Connections, Numeric Comparison and authenticated GATT remain required.
The regression tests check the privacy capability and the security checks together.

Kernel `#285` passed real Linux Chrome enrollment and two reconnect tests on Asius 1.
The iPhone passed enrollment, reconnection and another enrollment after removing both authorizations and bonds.
The second enrollment used the same device boot without a Bluetooth controller reset.
Tests compared independently calculated digits and injected a fresh three-second Panda input hold after a 12-second listening delay.
Microphone recordings confirmed the spoken comparison and success announcement on the PC and iPhone tests.
The Pixel was unavailable for this repeat-pairing test. Clean-flash validation remains pending.
The default 1.28-second advertisement interval caused second-client connection timeouts with the iPhone already connected.
Asius bluetoothd now requests a 100-150 ms interval through BlueZ.
Fresh Linux Chrome enrollment and repeated authenticated reconnects passed while the iPhone remained connected.
The iPhone also passed reconnection while Chrome remained connected. Both clients retained independent encrypted sessions.

## Removed patches

| Previous patches | Reason |
| --- | --- |
| 0010 | Static QMP USB lane mapping is upstream |
| 0053 | Correct DWC3 xHCI register mapping is upstream |
| 0076 | SMP2P IRQ line-state query is upstream; retain upstream error handling |
| 0011, 0016-wifi, 0017 | ath10k is unused on Dragon; the onboard radio is AIC8800D80 USB |
| 0012 | No VamOS squashfs mount requests the unsupported `discard` option |
| 0029 | QSPI flash remains disabled because Linux probing it resets the board; boot firmware owns it |
| 0035 | Extra GENI `MODULE_FIRMWARE` metadata is unnecessary for the explicitly packaged/built-in firmware |
| 0047, 0049, 0052 | Display/HDMI-only patches; Asius v0 is headless |
| 0021 | Asius v0 has UFS storage only. Patch 0054 disables PCIe1, the M.2 slot: the wait for its absent link delayed the root device by 0.3 to 0.7 s |
| 0106 | Keep `gcc_pcie_0_gdsc` at upstream `PWRSTS_OFF_ON` without `RETAIN_FF_ENABLE` so unbinding `pcie0` collapses its power domain cleanly |

The unused ath10k firmware, IMX577 and KVM overlay files from the old board
patch are also gone.
The product DTS and kernel configuration supply the required settings directly.

## Wireless modules

`aic8800/` pins Radxa's driver and its packaging patches, including the 7.2 API
updates and USB suspend/reboot fix. `tools/build/build_aic8800.sh` applies that
series in a disposable build directory and builds the USB Wi-Fi and firmware
loader against the same kernel configuration and symbol versions as the image.
The source checkout stays clean. Firmware remains under
`kernel/firmware/aic8800_fw/USB`.

`aic8800-patches/` holds VamOS changes applied after that series. Patch 0001 drops a
500 ms busy-wait from the firmware loader's disconnect: it held the USB hub, so the chip
re-enumerated as the Wi-Fi device 0.8 s after its firmware restart instead of 0.3 s.
`wlan0` now appears at 5.2-5.5 s kernel time (was 5.8-6.1 s). The rest is the chip's RF
calibration (1.3 s, `MM_SET_RF_CALIB`), which stays. Patch 0002 guards `rwnx_close()` and
`rwnx_cfg80211_disconnect()` against `BUS_DOWN_ST` so reboot/USB disconnect does not spin
4.1 s and trigger `WARN_ON(1)` after `aicwf_bus_deinit()` stops the USB bus, and removes an
unconditional 500 ms busy-wait in `aicwf_usb_exit()`. Patch 0003 replaces a 100 ms `msleep(100)`
wait for the RX/TX kthreads in `aicwf_bus_init()` with `usleep_range(500, 1000)` and drops the
unused `NL80211_IFTYPE_P2P_DEVICE` interface mode so NetworkManager does not spend ~110 ms
creating `p2p-dev-wlan0`.
Patch 0004 removes an unconditional `app_cmp` kernel log from the USB receive submit path.

`vamos-wifi-scan` remembers the channels of joined networks in `/data/vamos/wifi`. Its first scan after
boot covers only those (0.06 s) and starts before NetworkManager's full 1.5 s scan, so the station
joins a known network 0.7-1.7 s after `wlan0` appears (was 2.2 s). Driver abort of a running scan
is not supported, so the first scan must win the start. Later it scans fast only for 2 min after boot or
a lost network and while a phone is linked over Bluetooth (kernel HCI connection list); otherwise the
known channels every 10 s. Measured CPU, Wi-Fi stack, one core: 0.3 % NetworkManager alone, 1.1 % slow,
3.4 % fast in the office (many networks); back-to-back scans had cost 7.8 %.

Bluetooth uses the in-tree `btusb` driver. No prebuilt `.ko`, forced module load,
or external `aic_btusb` module is required. Both the system image and kernel
modules must be deployed together when changing the kernel version.

Magic SysRq input from the debug UART and from keyboards is off by default (`CONFIG_MAGIC_SYSRQ_DEFAULT_ENABLE=0x0`).
A BREAK plus `b` on the UART otherwise resets the device at once. Root can still write to `/proc/sysrq-trigger`.

The optional RTL8169 Ethernet driver is a module so its PHY lookup runs after
asynchronous PCIe host discovery, outside that asynchronous probe context.

The AIC8800 source is pinned to Radxa release `5.0+git20260123.5f7be68d-10`.
Its firmware-path fix replaces overlapping `sprintf` calls with bounded appends.
The D80 firmware blobs and in-tree Bluetooth driver are unchanged.

Keep `GPIO_CDEV_V1` enabled: sensor programs use the upstream v1 line-event
ioctl for IMU interrupts. Linux 7.2 no longer enables that API by default.

## Boot firmware storage

Patches 0099-0101 provide the proposed upstream SCM storage interface and its MTD driver.
They come from [Armbian's QCS6490 series](https://github.com/armbian/build/commit/1ecbaf6c93d3c026eaf3d6f6e91a3d842a8dac60).
The [64 KiB transfer limit](https://github.com/armbian/build/commit/91b98a0a28966eaa1dab76271860064ba0ee5fdb) keeps each allocation within the SCM memory pool.

Dragon U-Boot uses Secure Launch to enter EL2.
On this path, HLOS-only shared buffers cause SMC error `-8`.
Self-owner-only buffers permit initialization but fail the storage-information query.
Patch 0102 grants read/write access to both, only on Dragon boots with EL2 available.
Other boards and stock EL1 boots retain the existing behavior.

The `qcom_scm_storage` module exposes NOR through MTD.
Load it with `sudo modprobe qcom_scm_storage`.
Find the device by its `qcom_scm_storage` name; its device number can change.
Direct QSPI remains disabled because it resets this board.
This interface supports explicit firmware maintenance over SSH.
`vamos-boot-firmware` installs U-Boot after a healthy boot; see the bootloader README.
Preserve a verified device-specific backup before writing boot firmware.
Asius 1 passed full NOR reads and erase/write/restore tests in unallocated space.
On 2026-11-12, Dragon `5fe4fd01` passed active XBL replacement through this interface from stock UEFI Linux with kernel `7.2.7-vamos`.
The test used the signed U-Boot recipe, two matching full NOR backups, and a verified host backup.
Each changed 4 KiB sector passed erase and write readback. Final full NOR verification confirmed preservation outside XBL.
Automatic warm and cold boots passed after selecting the installed OS slot.
Dragon `b3ecb144` also passed active XBL replacement, full NOR verification, and automatic warm and cold boots on the same date.
Its stock firmware required a locally signed recipe built from its own NOR and the exact published U-Boot core.
That additional recipe has not been published. These results validate two boards and their recipes, not all firmware replacements.
One EDL return failed before Linux started. See the bootloader README for this unresolved boot limitation.

## Video driver selection

Keep `VIDEO_QCOM_IRIS` disabled. The 7.2 arm64 defconfig enables Iris and
Venus then omits the SC7280 compatible. Iris currently exposes decoding only;
video recording requires the Venus encoder and its product controls.

## Upgrade validation

The eight road-camera LEDs show a wide blue comet during boot, travelling left to right and back every 4.4 seconds.
The head slows at each end. Two delayed positions create a soft tail, with a peak of 5/255 equivalent brightness.
The 60 Hz table uses 16-bit brightness and linear interpolation without floating point in the kernel.
`tools/build/generate_boot_led_pattern.py` generates the table in patch 0062.
Patches 0054 and 0077 map separate RGB triggers to each physical LED for U-Boot and stock EFI.
Logical LEDs 1-8 map to camera 3 packages 3-0, then camera 2 packages 3-0.
The comet runs until the VamOS agent or a program takes the LEDs over. It then writes the LEDs directly and draws no comet.
Fresh wide-road exposure sets the comet brightness from 5/255 to 127/255.

Keep the previous kernel, DTB, modules, and boot metadata recoverable before a
trial. Compare boot recovery, USB host/NCM, Wi-Fi, Bluetooth, UFS throughput,
CPU/Adreno performance, KVM, remote processors and video encoding on the same
board. Use temporary test/log/cache directories under `/data`.

Camera capture, Panda power/SPI, audio, IMU and full program operation require
the corresponding hardware. A bare-board pass does not establish those results.

## USB transmit calibration

The Dragon DTS selects DWC3 mode 0 and QMP v4 tap 31 on its external USB port.
The equipped USB-C board with a 3 m cable and 7900 XTX passed model compilation,
1,200 synthetic model frames, three 1,600-frame live-camera runs, three normal
reboots, and an 8 GiB transfer test in each direction. Stock TX settings failed
GPU initialization and model compilation in the same fixture.

The second USB-C Dragon passed 2 GiB in each direction with both settings and
clean GPU finalization. The calibrated run reported zero additional link errors;
the stock run reported one. This short comparison does not establish a speed
advantage. Mode 0 / tap 31 is selected because it passed on both tested boards.
The equipped board still failed to enumerate after a cable flip with either
setting, so the change is not a complete fix for orientation or attachment.
Earlier stock USB-A tests favored stock settings; they are a different fixture.
On 2026-11-28 a bare Dragon USB-A port with a stock Chestnut counted about 2.5 link errors per second with mode 0 and none with mode 1.
The device tree keeps mode 0 for the USB-C board. No runtime selection exists.

Patches 0086-0088 add an optional, validated board calibration without changing
the common PHY table. Patch 0054 selects it for the external Dragon controller
(`/soc@0/usb@a600000`) using `snps,tx_de_emphasis_quirk` and
`snps,tx_de_emphasis = /bits/ 8 <0>`. Its PHY (`/soc@0/phy@88e8000`)
uses `qcom,tx-deemph-6db = <31>`. Receiver EQ and VGA stay at their SoC defaults.
The driver reapplies the tap before PHY startup, including after power loss.
No userspace register writes are required. The custom Chestnut firmware remains
unchanged by this calibration update.

## Panda SPI clock

The Dragon Panda controller has a 37 MHz request ceiling in the board DTS,
which selects a 33.33 MHz GENI clock. The next clock step is unreliable through
the board's level translator. Patch 0093 applies that limit to the controller,
so the SPI core clamps both the spidev default and explicit transfer speeds.
Host clients can request the upstream 50 MHz without a hardware-specific override.
The Panda slave firmware does not set this clock. A child device's
`spi-max-frequency` alone does not prevent spidev from requesting a faster clock.

Validated on `asius-v0-2` with unchanged Panda firmware: 500 reads each at
37 MHz, explicit 50 MHz, and a 50 MHz spidev default passed without additional
SPI errors with conservative protocol pacing. The upstream Python client also
passed 500 reads at 50 MHz without retries; 37 MHz comparison runs needed one
and two retries. Native pandad remained healthy with the shared default at
50 MHz. Install this kernel before using host clients without the Dragon override.
