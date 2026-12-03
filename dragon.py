#!/usr/bin/env python3
"""Dragon Q6A control: power, USB dock, EDL, UART, SSH.

Hardware: 12V via CHA_FAN1 (pwm1 on nct6799 / hwmon5), EDL/NCM over USB
(optional ganged-power dock), serial on /dev/ttyUSB0, NCM at 192.168.42.2.

Usage:
  dragon.py on                        Power on via fan header
  dragon.py off                       Power off
  dragon.py reboot                    Power off, settle, power on
  dragon.py edl                       Enter EDL through a running vamOS device
  dragon.py edl --rts                 Enter hardware EDL using the UART adapter's RTS pin
  dragon.py edl --bios                Cold cycle + navigate BIOS menu to EDL
  dragon.py edl --no-cycle            Skip power cycle, just navigate
  dragon.py normal --storage ufs       Leave EDL over USB, bypassing host detection once
  dragon.py dock on|off|cycle|status  Control the development dock VBUS
  dragon.py ssh [cmd...]               SSH to Dragon over USB NCM (run cmd if given)
  dragon.py status                     Show power, NCM, SSH, UART status
  dragon.py health [--target USER@HOST] Run health check
  dragon.py uart read [SECONDS]       Read UART for N seconds (default 3)
  dragon.py uart send 'string'        Send string (supports \\n/\\r/\\t)
  dragon.py uart exec 'cmd' [SECONDS] Send cmd, collect output
  dragon.py uart login PASSWORD       Root login sequence
  dragon.py uart wake                 Poke with newline, print response
  dragon.py boottrace [--seconds 30]  Cold-boot UART milestone trace
"""
import argparse
import codecs
import datetime
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time

from tools.ssh_key import default_ssh_key

def find_hwmon(name="nct6799"):
    for h in os.listdir("/sys/class/hwmon"):
        try:
            with open(f"/sys/class/hwmon/{h}/name") as f:
                if f.read().strip() == name:
                    return f"/sys/class/hwmon/{h}"
        except FileNotFoundError:
            continue
    subprocess.run(["sudo", "modprobe", "nct6775"], capture_output=True)
    for h in os.listdir("/sys/class/hwmon"):
        try:
            with open(f"/sys/class/hwmon/{h}/name") as f:
                if f.read().strip() == name:
                    return f"/sys/class/hwmon/{h}"
        except FileNotFoundError:
            continue
    return None
PORT = os.environ.get("DRAGON_UART", "/dev/ttyUSB0")
BAUD = 115200
NCM_IP = "192.168.42.2"
NCM_HOST_IP = "192.168.42.50/24"
SSH_KEY = str(default_ssh_key())
OFF_SETTLE_SECS = 5
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
EDL_LOADER = os.path.join(
    SCRIPT_DIR,
    "firmware-dragon/flat_build/spinor/dragon-q6a/prog_firehose_ddr.elf",
)
DOCK_USB2_HUB = os.environ.get("DRAGON_DOCK_USB2_HUB", "1-1")
DOCK_USB3_HUB = os.environ.get("DRAGON_DOCK_USB3_HUB", "2-1")
HEALTH_SCRIPT = os.path.join(SCRIPT_DIR, "dragon_health.py")
REMOTE_HEALTH_SCRIPT = "/tmp/dragon_health.py"
SSH_HOSTKEY_OPTS = [
    "-o", "StrictHostKeyChecking=accept-new",
    "-o", "LogLevel=ERROR",
]
SSH_HEALTH_OPTS = [
    "-o", "ConnectTimeout=5",
    "-o", "ServerAliveInterval=3",
    "-o", "ServerAliveCountMax=2",
]
SSH_OPTS = ["-i", SSH_KEY, *SSH_HOSTKEY_OPTS]

F2 = b"\x1bOQ"
DOWN = b"\x1b[B"
ENTER = b"\r"

# -- power --

def power(state):
    hwmon = find_hwmon()
    if not hwmon:
        sys.exit("nct6799 hwmon not found — is the module loaded?")
    subprocess.run(["sudo", "sh", "-c",
        f"echo 1 > {hwmon}/pwm1_mode && "
        f"echo 1 > {hwmon}/pwm1_enable && "
        f"echo {state} > {hwmon}/pwm1"], check=True)

def cmd_on(_args):
    power(255)
    print("Dragon ON")

def cmd_off(_args):
    power(0)
    print("Dragon OFF")

def cmd_reboot(_args):
    power(0)
    print("Dragon OFF")
    time.sleep(OFF_SETTLE_SECS)
    power(255)
    print("Dragon ON")

# -- ncm --

def find_ncm_interface():
    for iface in os.listdir("/sys/class/net"):
        if iface == "lo":
            continue
        try:
            with open(f"/sys/class/net/{iface}/device/../idVendor") as f:
                vid = f.read().strip()
            with open(f"/sys/class/net/{iface}/device/../idProduct") as f:
                pid = f.read().strip()
            if vid == "1d6b" and pid == "0103":
                return iface
        except FileNotFoundError:
            continue
    return None

def ensure_ncm(timeout=10):
    """Configure the Dragon's re-enumerating USB gadget link."""
    deadline = time.monotonic() + timeout
    last_iface = None
    saw_iface = False

    while time.monotonic() < deadline:
        iface, host_ip = check_ncm()
        if host_ip:
            return
        if not iface:
            time.sleep(0.25)
            continue

        saw_iface = True
        if iface != last_iface:
            print(f"[ncm] bringing up {iface}")
            last_iface = iface

        # The gadget can disappear and return with another MAC/interface name
        # while early userspace configures it.  Rediscover it on every retry and
        # never let a stale interface name abort software EDL.
        link = subprocess.run(
            ["sudo", "ip", "link", "set", iface, "up"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if link.returncode == 0:
            subprocess.run(
                ["sudo", "ip", "address", "replace", NCM_HOST_IP,
                 "dev", iface],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        time.sleep(0.25)

    if not saw_iface:
        sys.exit("No Dragon NCM interface found — is the USB cable connected?")
    sys.exit("[ncm] Dragon USB gadget kept re-enumerating; try again")

# -- USB development dock --

def dock_hub(action, location, check=True):
    if not shutil.which("uhubctl"):
        sys.exit("uhubctl not found — install it before controlling dock VBUS")
    cmd = ["sudo", "uhubctl", "-f", "-e", "-l", location]
    if action:
        cmd.extend(["-a", action])
    return subprocess.run(cmd, check=check)

def dock_power_available():
    if not shutil.which("uhubctl"):
        return False
    for location in (DOCK_USB2_HUB, DOCK_USB3_HUB):
        result = subprocess.run(
            ["sudo", "uhubctl", "-f", "-e", "-l", location],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if result.returncode:
            return False
    return True

def dock_power(enabled):
    action = "on" if enabled else "off"
    locations = (DOCK_USB2_HUB, DOCK_USB3_HUB)
    if enabled:
        # The dock's USB 3 half can disappear when its ganged outputs are off.
        # Restore USB 2 first, then allow USB 3 to re-enumerate before enabling it.
        dock_hub(action, locations[0])
        time.sleep(2)
        last_error = None
        for _ in range(10):
            try:
                dock_hub(action, locations[1])
                break
            except subprocess.CalledProcessError as exc:
                last_error = exc
                time.sleep(0.5)
        else:
            raise last_error
    else:
        for location in locations:
            dock_hub(action, location)

def cmd_dock(args):
    if args.dock_action == "status":
        for location in (DOCK_USB2_HUB, DOCK_USB3_HUB):
            dock_hub(None, location, check=False)
        return
    if args.dock_action == "cycle":
        if args.seconds < 0:
            sys.exit("dock --seconds must not be negative")
        print("[dock] VBUS off")
        dock_power(False)
        time.sleep(args.seconds)
        print("[dock] VBUS on")
        dock_power(True)
        return
    enabled = args.dock_action == "on"
    print(f"[dock] VBUS {'on' if enabled else 'off'}")
    dock_power(enabled)

# -- status --

def check_power():
    hwmon = find_hwmon()
    if not hwmon:
        return None
    try:
        with open(f"{hwmon}/pwm1") as f:
            return int(f.read().strip()) > 0
    except (FileNotFoundError, PermissionError):
        return None

def check_ncm():
    iface = find_ncm_interface()
    if not iface:
        return None, None
    r = subprocess.run(["ip", "-4", "-o", "addr", "show", iface], capture_output=True, text=True)
    for m in re.finditer(r'inet ([\d.]+)', r.stdout):
        if m.group(1).startswith("192.168.42."):
            return iface, m.group(1)
    return iface, None

def check_ssh_cmd(cmd):
    r = subprocess.run(["ssh", *SSH_OPTS,
                        "-o", "ConnectTimeout=2", "-o", "BatchMode=yes",
                        f"comma@{NCM_IP}", cmd],
                       capture_output=True, text=True, timeout=8)
    return r.stdout.strip() if r.returncode == 0 else None

def check_uart():
    try:
        with uart_connection(PORT, timeout=0.3):
            return True
    except Exception:
        return False

def check_edl():
    r = subprocess.run(["lsusb", "-d", "05c6:9008"], capture_output=True, text=True)
    return r.returncode == 0

def cmd_status(_args):
    pwr = check_power()
    if pwr is None:
        print("  power:    ? (can't read nct6799 pwm1)")
    else:
        print(f"  power:    {'on' if pwr else 'off'}")

    uart = check_uart()
    print(f"  uart:     {PORT} {'ok' if uart else 'not available'}")

    edl = check_edl()
    print(f"  edl:      {'yes (05c6:9008)' if edl else 'no'}")

    iface, host_ip = check_ncm()
    if iface and not host_ip:
        try:
            ensure_ncm()
            _, host_ip = check_ncm()
        except (Exception, SystemExit):
            pass

    print(f"  ncm:      {NCM_IP}" if host_ip else "  ncm:      no")

    if host_ip:
        try:
            inet_addrs = check_ssh_cmd("ip -4 addr show | awk '/inet 192\\.168\\./ && !/usb/ {split($2,a,\"/\"); split($NF,d,\" \"); printf \"%s(%s) \", a[1], $NF}'")
        except Exception:
            inet_addrs = None
        print(f"  internet: {inet_addrs.strip()}" if inet_addrs else "  internet: no")
    else:
        print("  internet: -")

# -- ssh --

def cmd_ssh(args):
    ensure_ncm()
    ssh_cmd = ["ssh", *SSH_OPTS, f"comma@{NCM_IP}"]
    if args.ssh_args:
        ssh_cmd.extend(args.ssh_args)
    os.execvp("ssh", ssh_cmd)

# -- edl --

def wait_for_edl_usb(timeout=30):
    return wait_for_usb("05c6:9008", timeout)

def wait_for_usb(vid_pid, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = subprocess.run(["lsusb", "-d", vid_pid],
                           capture_output=True, text=True)
        if r.returncode == 0:
            return True
        time.sleep(0.5)
    return False

def cmd_edl_rts():
    port = os.environ.get("DRAGON_UART")
    if not port:
        adapters = glob.glob("/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_*-if00-port0")
        if len(adapters) != 1:
            sys.exit("[edl] Set DRAGON_UART to the adapter wired to the EDL button")
        port = adapters[0]

    try:
        with uart_connection(port, timeout=0.1) as uart:
            # Assert before changing power. Release even if the USB wait is interrupted.
            try:
                uart.rts = True
                print(f"[edl] holding EDL via RTS on {port}", flush=True)
                power(0)
                time.sleep(OFF_SETTLE_SECS)
                power(255)
                entered = wait_for_edl_usb(timeout=8)
            finally:
                uart.rts = False
    except (ImportError, OSError) as exc:
        sys.exit(f"[edl] RTS control on {port}: {exc}")

    if entered:
        print("[edl] EDL USB device detected (05c6:9008), RTS released")
        return 0
    print("[edl] EDL USB device did not appear, RTS released", file=sys.stderr)
    return 2

def run_uboot_command(command, timeout=10):
    """Catch the next U-Boot rescue window and send one console command."""
    try:
        # U-Boot has a zero-delay autoboot check.  A long blocking read makes
        # the nominal 5 ms poke interval miss that single tstc() window.
        with uart_connection(PORT, timeout=0.001) as uart:
            uart.reset_input_buffer()
            deadline = time.monotonic() + timeout
            response = bytearray()
            next_poke = 0.0
            while time.monotonic() < deadline:
                now = time.monotonic()
                if now >= next_poke:
                    # Queue a byte before U-Boot's zero-delay tstc() check.
                    uart.write(b"\r")
                    uart.flush()
                    next_poke = now + 0.005
                response.extend(uart.read(4096))
                if len(response) > 16384:
                    del response[:-16384]
                # Require U-Boot's prompt at the start of a console line.  Kernel
                # logs and shell output can legitimately contain the two-byte
                # string "=>" and must not make us send the command into Linux.
                if re.search(rb"(?:^|[\r\n])=>[ \t]*$", response):
                    print(f"[uart] U-Boot: {command}")
                    write_uart_command(uart, command)
                    return True
            if os.environ.get("VAMOS_EDL_DEBUG"):
                print(strip_ansi(response.decode("utf-8", "replace")))
    except (ImportError, OSError):
        pass
    return False

def request_uboot_edl(timeout=10):
    """Reboot, interrupt zero-delay autoboot, and run U-Boot's EDL command."""
    iface, _host_ip = check_ncm()
    if iface:
        ensure_ncm()
        subprocess.Popen(
            ["ssh", *SSH_OPTS, "-o", "BatchMode=yes",
             "-o", "ConnectTimeout=4", f"comma@{NCM_IP}",
             "sudo reboot -f"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        # NCM may be unavailable on a broken userspace image. UART recovery
        # still reaches U-Boot without asserting the hardware EDL input.
        print("[edl] NCM unavailable; power-cycling into the U-Boot UART rescue window")
        try:
            power(0)
            time.sleep(OFF_SETTLE_SECS)
            power(255)
        except SystemExit:
            return False
    return run_uboot_command("edl", timeout)

def request_legacy_system_edl():
    """Stage the current updater so old systems can request U-Boot EDL safely."""
    updater = os.path.join(SCRIPT_DIR, "userspace", "root", "usr", "lib",
                           "vamos", "update.py")
    if not os.path.isfile(updater):
        return False
    remote = "/tmp/vamos-request-edl.py"
    copied = subprocess.run(
        ["scp", *SSH_OPTS, updater, f"comma@{NCM_IP}:{remote}"],
        capture_output=True, text=True, timeout=10,
    )
    if copied.returncode:
        return False
    subprocess.Popen(
        ["ssh", *SSH_OPTS, "-o", "BatchMode=yes",
         "-o", "ConnectTimeout=4", f"comma@{NCM_IP}",
         f"sudo python3 {remote} request-edl"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return True

def cmd_edl(args):
    if check_edl():
        print("[edl] Dragon is already in EDL mode (05c6:9008)")
        return 0

    if args.rts:
        return cmd_edl_rts()

    iface, _host_ip = check_ncm()
    if iface and not args.bios:
        ensure_ncm()
        # Legacy vamOS images implement reboot-edl with PSCI reset mode "edl",
        # which enters Qualcomm's 05c6:900e ramdump transport on this platform.
        # Only use the command after proving the installed updater supports the
        # redundant ESP request consumed by U-Boot.
        try:
            capability = subprocess.run(
                ["ssh", *SSH_OPTS, "-o", "BatchMode=yes",
                 "-o", "ConnectTimeout=4", f"comma@{NCM_IP}",
                 "vamos-update request-edl --help"],
                capture_output=True, text=True, timeout=6,
            )
        except subprocess.TimeoutExpired:
            capability = None
        if capability is not None and capability.returncode == 0:
            print("[edl] requesting one-shot U-Boot EDL reset over NCM")
            try:
                subprocess.run(
                    ["ssh", *SSH_OPTS, "-o", "BatchMode=yes",
                     "-o", "ConnectTimeout=4", f"comma@{NCM_IP}",
                     "sudo reboot-edl"],
                    capture_output=True, text=True, timeout=6,
                )
            except subprocess.TimeoutExpired:
                # A successful reboot tears down NCM before SSH can close cleanly.
                pass
            if wait_for_edl_usb(timeout=30):
                print("[edl] Dragon is in EDL mode (05c6:9008)")
                return 0
            print("[edl] Linux EDL reset did not enumerate; trying U-Boot",
                  file=sys.stderr)
        else:
            print("[edl] legacy system lacks safe one-shot EDL; staging compatibility helper")
            if request_legacy_system_edl():
                if wait_for_edl_usb(timeout=30):
                    print("[edl] Dragon is in EDL mode (05c6:9008)")
                    return 0
                print("[edl] compatibility EDL reset did not enumerate; trying U-Boot",
                      file=sys.stderr)

    if not args.bios and request_uboot_edl():
        if wait_for_edl_usb(timeout=30):
            print("[edl] Dragon is in EDL mode (05c6:9008)")
            return 0
        print("[edl] U-Boot EDL reset did not enumerate", file=sys.stderr)

    if args.software_only:
        print("[edl] no working Linux/NCM or U-Boot software EDL path",
              file=sys.stderr)
        return 2

    return cmd_edl_bios(args)

def cmd_edl_bios(args):
    try:
        s = uart_connection(PORT, timeout=0.2)
    except ImportError:
        sys.exit("pyserial not installed — run: pip3 install --user pyserial")
    except Exception as e:
        sys.exit(f"[edl] open {PORT}: {e}")

    if not args.no_cycle:
        print("[edl] power off")
        power(0)
        time.sleep(6)
        print("[edl] power on")
        power(255)
        print(f"[edl] pressing F2 for {args.f2_wait:.0f}s to enter setup")
        end = time.time() + args.f2_wait
        while time.time() < end:
            s.write(F2)
            s.flush()
            time.sleep(0.4)
        s.read(200000)
        time.sleep(1)

    print("[edl] nav: 7 x down + Enter")
    for _ in range(7):
        s.write(DOWN)
        s.flush()
        time.sleep(0.5)
    time.sleep(0.5)
    s.write(ENTER)
    s.flush()
    s.close()

    print("[edl] Enter sent, waiting for EDL USB...")
    if wait_for_edl_usb(timeout=30):
        print("[edl] Dragon is in EDL mode (05c6:9008)")
        return 0
    print("[edl] EDL device did not appear on USB within 30s", file=sys.stderr)
    return 2

def detach_qcserial():
    base = "/sys/bus/usb/drivers/qcserial"
    if not os.path.isdir(base):
        return
    for name in os.listdir(base):
        if ":" not in name or not os.path.islink(os.path.join(base, name)):
            continue
        subprocess.run(["sudo", "tee", os.path.join(base, "unbind")],
                       input=name, text=True, stdout=subprocess.DEVNULL,
                       check=True)

def cmd_normal(args):
    if not check_edl():
        if wait_for_usb("1d6b:0103", timeout=1):
            print("[normal] Dragon is already in normal NCM mode")
            ensure_ncm()
            return 0
        sys.exit("[normal] Dragon is not visible in EDL or NCM mode")
    if not shutil.which("edl-ng"):
        sys.exit("edl-ng not found")
    if args.delay < 1:
        sys.exit("normal --delay must be at least 1 second")
    if not os.path.isfile(EDL_LOADER):
        sys.exit(f"Firehose loader not found: {EDL_LOADER}")

    memory = args.storage.capitalize()
    if memory != "Ufs":
        sys.exit("VAMOS_EDL_MEMORY must be Ufs")

    detach_qcserial()
    from tools.flash.edl_normal import EdlDisk, request_normal

    try:
        with EdlDisk(EDL_LOADER, memory) as disk:
            print(f"[normal] requesting one normal boot through {memory} Firehose", flush=True)
            state = request_normal(disk)
            print(f"[normal] verified both boot records at generation {state['generation']}", flush=True)
            disk.reset(args.delay)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"[normal] {exc}", file=sys.stderr)
        return 2

    if not wait_for_usb("1d6b:0103", timeout=args.delay + 45):
        if check_edl():
            print("[normal] Dragon returned to EDL; the boot-time trigger was not bypassed",
                  file=sys.stderr)
        else:
            print(f"[normal] NCM did not enumerate within {args.delay + 45}s", file=sys.stderr)
        return 2
    ensure_ncm()
    print(f"[normal] Dragon is in normal mode at {NCM_IP}")
    return 0

# -- uart --

def uart_connection(port, timeout):
    import serial
    # pyserial asserts RTS on open by default. Ordinary console use must release EDL.
    uart = serial.Serial(baudrate=BAUD, timeout=timeout)
    uart.rts = False
    uart.port = port
    uart.open()
    return uart

def open_port():
    try:
        return uart_connection(PORT, timeout=0.1)
    except ImportError:
        sys.exit("pyserial not installed — run: pip3 install --user pyserial")
    except Exception as e:
        sys.exit(f"open {PORT}: {e}")

def strip_ansi(s):
    return re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', s).replace('\r', '')

def drain(s, seconds, echo=True):
    buf = bytearray()
    end = time.time() + seconds
    while time.time() < end:
        d = s.read(4096)
        if d:
            buf.extend(d)
            if echo:
                sys.stdout.write(strip_ansi(d.decode('utf-8', 'replace')))
                sys.stdout.flush()
            end = time.time() + 0.4
    if not echo:
        return strip_ansi(bytes(buf).decode('utf-8', 'replace'))


def write_uart_command(s, command):
    """Pace console input so the early U-Boot GENI FIFO cannot drop bytes."""
    for byte in command.encode('utf-8') + b'\r\n':
        s.write(bytes((byte,)))
        s.flush()
        time.sleep(0.002)

def cmd_uart(args):
    sub = args.uart_cmd
    if sub == "read":
        secs = float(args.uart_args[0]) if args.uart_args else 3.0
        with open_port() as s:
            drain(s, secs)
    elif sub == "send":
        if not args.uart_args:
            sys.exit("uart send: need string")
        data = codecs.decode(args.uart_args[0], 'unicode_escape').encode('utf-8', 'replace')
        with open_port() as s:
            s.write(data)
            s.flush()
    elif sub == "wake":
        with open_port() as s:
            s.write(b'\r\n')
            s.flush()
            drain(s, 2.0)
    elif sub == "exec":
        if not args.uart_args:
            sys.exit("uart exec: need command")
        command = args.uart_args[0]
        secs = float(args.uart_args[1]) if len(args.uart_args) > 1 else 3.0
        with open_port() as s:
            drain(s, 0.3, echo=False)
            write_uart_command(s, command)
            drain(s, secs)
    elif sub == "login":
        if not args.uart_args:
            sys.exit("uart login: need password")
        pw = args.uart_args[0]
        with open_port() as s:
            s.write(b'\r\n')
            out = drain(s, 2.0, echo=False)
            sys.stdout.write(out)
            sys.stdout.flush()
            if '#' in (out.splitlines()[-1:] or ['']):
                print("\n[already logged in as root]")
                return

            if 'login:' not in out and 'password:' not in out.lower():
                s.write(b'\r\n')
                out = drain(s, 2.0, echo=False)
                sys.stdout.write(out)
                sys.stdout.flush()

            if 'login:' in out:
                s.write(b'root\r\n')
                out = drain(s, 2.0, echo=False)
                sys.stdout.write(out)
                sys.stdout.flush()

            if 'password' in out.lower():
                s.write(pw.encode() + b'\r\n')
                drain(s, 3.0)
            else:
                print("\n[uart login prompt not found]", file=sys.stderr)
                return
    else:
        sys.exit(f"uart: unknown subcommand '{sub}'")

# -- boot timing --

BOOT_MARKERS = (
    ("sbl_start", re.compile(r"SBL1, Start")),
    ("appsbl_loaded", re.compile(r"APPSBL Image Loaded")),
    ("uefi_start", re.compile(r"UEFI Start")),
    ("uboot_start", re.compile(r"U-Boot 20")),
    ("kernel_handoff", re.compile(r"Starting kernel|Booting Linux")),
    ("linux_start", re.compile(r"Linux version")),
    ("pid1", re.compile(r"Run /sbin/init|runit.*pid 1", re.I)),
    ("runit_stage1", re.compile(r"runit.*stage 1|stage 1", re.I)),
    ("login", re.compile(r"login:")),
)

def cmd_boottrace(args):
    if args.seconds <= 0:
        sys.exit("boottrace --seconds must be positive")

    with open_port() as serial_port:
        drain(serial_port, 0.3, echo=False)
        if not args.no_cycle:
            print("[boottrace] power off", flush=True)
            power(0)
            time.sleep(OFF_SETTLE_SECS)
            serial_port.reset_input_buffer()
            print("[boottrace] power on", flush=True)
            started = time.monotonic()
            power(255)
        else:
            print("[boottrace] capturing without a power cycle", flush=True)
            started = time.monotonic()

        deadline = started + args.seconds
        raw = bytearray()
        pending = bytearray()
        milestones = {}
        while time.monotonic() < deadline:
            data = serial_port.read(4096)
            if data:
                raw.extend(data)
                pending.extend(data)
                while b"\n" in pending:
                    encoded, _, pending = pending.partition(b"\n")
                    line = strip_ansi(encoded.decode("utf-8", "replace"))
                    print(line, flush=True)
                    elapsed = time.monotonic() - started
                    for name, pattern in BOOT_MARKERS:
                        if name not in milestones and pattern.search(line):
                            milestones[name] = round(elapsed, 3)
            if "ncm_usb" not in milestones and find_ncm_interface():
                milestones["ncm_usb"] = round(time.monotonic() - started, 3)

        if pending:
            print(strip_ansi(pending.decode("utf-8", "replace")), flush=True)

    timestamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
    output = args.output or os.path.join(SCRIPT_DIR, "build", "boot-traces", timestamp)
    output = os.path.abspath(output)
    os.makedirs(os.path.dirname(output), exist_ok=True)
    uart_path = output + ".uart.log"
    json_path = output + ".json"
    with open(uart_path, "wb") as log_file:
        log_file.write(raw)
    result = {
        "captured_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "duration_seconds": args.seconds,
        "milestones_seconds_from_power_on": milestones,
        "uart_log": uart_path,
    }
    with open(json_path, "w", encoding="utf-8") as result_file:
        json.dump(result, result_file, indent=2, sort_keys=True)
        result_file.write("\n")
    print(json.dumps(result, indent=2, sort_keys=True))
    print(f"[boottrace] wrote {json_path}")

# -- health --

def cmd_health(args):
    target = args.target or f"comma@{NCM_IP}"
    openpilot_root = args.openpilot_root.rstrip("/") or "/"
    ssh_opts = [*(SSH_HOSTKEY_OPTS if args.target else SSH_OPTS), *SSH_HEALTH_OPTS]
    if args.identity:
        ssh_opts = ["-i", os.path.expanduser(args.identity), *SSH_HOSTKEY_OPTS, *SSH_HEALTH_OPTS]
    if not args.target:
        ensure_ncm()
    if not os.path.isfile(HEALTH_SCRIPT):
        sys.exit(f"health script not found: {HEALTH_SCRIPT}")

    print(f"[health] copying {HEALTH_SCRIPT} to {target}:{REMOTE_HEALTH_SCRIPT}", flush=True)
    subprocess.run(["scp", *ssh_opts, HEALTH_SCRIPT,
                    f"{target}:{REMOTE_HEALTH_SCRIPT}"], check=True)

    root = shlex.quote(openpilot_root)
    print(f"[health] testing openpilot root {openpilot_root}", flush=True)
    ssh_cmd = ["ssh", *ssh_opts, target,
               f"cd {root} && PYTHONPATH={root}:{root}/tinygrad_repo "
               f"OPENPILOT_ROOT={root} "
               f"python3 -u {REMOTE_HEALTH_SCRIPT}"]
    ret = subprocess.run(ssh_cmd).returncode
    local_dir = "/tmp/dragon_health_local"
    os.makedirs(local_dir, exist_ok=True)
    print(f"\n[health] pulling snapshots to {local_dir}", flush=True)
    if not args.target:
        ensure_ncm()
    subprocess.run(["scp", *ssh_opts,
                    f"{target}:/tmp/dragon_health/*.jpg", local_dir])
    return ret

# -- main --

def main():
    ap = argparse.ArgumentParser(description="Dragon Q6A control")
    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("on", help="Power on")
    sub.add_parser("off", help="Power off")
    sub.add_parser("reboot", help="Power cycle")
    sub.add_parser("status", help="Show Dragon status")
    dock_p = sub.add_parser("dock", help="Control development dock VBUS")
    dock_p.add_argument("dock_action", choices=["on", "off", "cycle", "status"])
    dock_p.add_argument("--seconds", type=float, default=3.0,
                        help="Off time for dock cycle (default 3 seconds)")
    ssh_p = sub.add_parser("ssh", help="SSH over USB NCM")
    ssh_p.add_argument("ssh_args", nargs="*")

    edl_p = sub.add_parser("edl", help="Enter EDL mode over NCM, with BIOS fallback")
    edl_method = edl_p.add_mutually_exclusive_group()
    edl_method.add_argument("--rts", action="store_true",
                            help="Power-cycle with the hardware EDL button held via UART RTS")
    edl_method.add_argument("--bios", action="store_true",
                            help="Force the legacy BIOS navigation method")
    edl_method.add_argument("--software-only", action="store_true",
                            help="Do not fall back to BIOS if reboot-edl fails")
    edl_p.add_argument("--no-cycle", action="store_true",
                       help="Skip power cycle (assume BIOS already at main menu)")
    edl_p.add_argument("--f2-wait", type=float, default=10.0,
                       help="Seconds to press F2 after power-on (default 10)")

    normal_p = sub.add_parser("normal", help="Boot normally once using only the EDL USB cable")
    normal_p.add_argument("--storage", choices=("ufs",),
                          default=os.environ.get("VAMOS_EDL_MEMORY", "ufs").lower(),
                          help="installed storage (default: VAMOS_EDL_MEMORY or ufs)")
    normal_p.add_argument("--delay", type=int, default=1,
                          help="Firehose reset delay in seconds (default 1)")

    uart_p = sub.add_parser("uart", help="UART commands")
    uart_p.add_argument("uart_cmd", choices=["read", "send", "exec", "login", "wake"])
    uart_p.add_argument("uart_args", nargs="*")

    trace_p = sub.add_parser("boottrace", help="Measure a cold boot over UART")
    trace_p.add_argument("--seconds", type=float, default=30.0,
                         help="capture duration after power-on (default 30)")
    trace_p.add_argument("--output",
                         help="output path prefix (default build/boot-traces/TIMESTAMP)")
    trace_p.add_argument("--no-cycle", action="store_true",
                         help="capture UART without changing Dragon power")

    health_p = sub.add_parser("health", help="Run system health check on Dragon")
    health_p.add_argument("--target", help="SSH target, e.g. comma@asius1. Defaults to USB NCM.")
    health_p.add_argument("--identity", help="SSH identity file for health target.")
    health_p.add_argument("--openpilot-root", default="/data/openpilot",
                          help="Remote openpilot checkout to test (default: /data/openpilot).")

    args = ap.parse_args()
    if args.cmd == "edl" and args.rts and args.no_cycle:
        edl_p.error("--rts requires a power cycle and cannot be used with --no-cycle")
    if not args.cmd:
        ap.print_help()
        sys.exit(1)

    dispatch = {"on": cmd_on, "off": cmd_off, "reboot": cmd_reboot,
                "status": cmd_status, "dock": cmd_dock, "ssh": cmd_ssh,
                "edl": cmd_edl, "normal": cmd_normal, "uart": cmd_uart,
                "boottrace": cmd_boottrace, "health": cmd_health}
    ret = dispatch[args.cmd](args)
    sys.exit(ret or 0)

if __name__ == "__main__":
    main()
