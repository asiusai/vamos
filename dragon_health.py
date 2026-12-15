#!/usr/bin/env python3
"""Dragon Q6A VamOS health check.

Checks connectivity (NCM, Wi-Fi, Bluetooth), the VamOS services, and boot
health, and prints system information. Programs check their own processes.

Invoked from the host via:  dragon.py health
"""
import asyncio
import subprocess
import sys
import time
from pathlib import Path

# Services that run on every VamOS device. Service main waits while no program is installed.
SERVICES = ("vamos-agent", "main", "sshd", "NetworkManager", "bluetoothd")
BOOT_HEALTHY = Path("/run/vamos-boot-healthy")


def section(title):
    print(f"\n{'=' * 60}\n  {title}\n{'=' * 60}")

def ok(msg):   print(f"  [OK]   {msg}")
def warn(msg): print(f"  [WARN] {msg}")
def fail(msg): print(f"  [FAIL] {msg}")

def run(cmd, timeout=10):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return -1, "", ""


def check_ncm():
    section("NCM (USB networking)")
    _, out, _ = run(["ip", "-4", "-o", "addr", "show"])
    for line in out.splitlines():
        if "usb" in line or "192.168.42." in line:
            ok(line.strip())
            return True
    warn("No NCM interface with 192.168.42.x found")
    return False


def check_wifi():
    section("WiFi")
    code, out, _ = run(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device"])
    if code != 0:
        code2, out2, _ = run(["ip", "link", "show", "wlan0"])
        if code2 == 0 and "UP" in out2:
            ok("wlan0 is UP (nmcli unavailable)")
            return True
        warn("Cannot query wifi")
        return False

    for line in out.splitlines():
        parts = line.split(":")
        if len(parts) >= 3 and parts[1] == "wifi" and parts[2] == "connected":
            conn = parts[3] if len(parts) > 3 else ""
            ok(f"WiFi connected: {conn}")
            return True

    warn("WiFi not connected")
    return False


def check_bluetooth():
    section("Bluetooth")
    code, out, _ = run(["bluetoothctl", "show"], timeout=5)
    if code == 0 and out:
        powered = "Powered: yes" in out
        (ok if powered else warn)("Bluetooth " + ("powered on" if powered else "not powered"))
        return powered

    code, out, _ = run(["hciconfig", "hci0"])
    if code == 0:
        up = "UP RUNNING" in out
        (ok if up else warn)("hci0 " + ("UP RUNNING" if up else "down"))
        return up

    try:
        present, powered = asyncio.run(bluez_adapter_state())
        if present:
            (ok if powered else warn)("Bluetooth " + ("powered on" if powered else "not powered"))
            return powered
    except Exception as e:
        warn(f"Cannot query BlueZ: {e}")
        return False

    warn("No Bluetooth controller found")
    return False


async def bluez_adapter_state():
    from dbus_fast.aio import MessageBus
    from dbus_fast.constants import BusType

    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    try:
        introspection = await bus.introspect("org.bluez", "/")
        proxy = bus.get_proxy_object("org.bluez", "/", introspection)
        managed_objects = await proxy.get_interface("org.freedesktop.DBus.ObjectManager").call_get_managed_objects()
        for interfaces in managed_objects.values():
            adapter = interfaces.get("org.bluez.Adapter1")
            if adapter is not None:
                return True, bool(adapter["Powered"].value)
        return False, False
    finally:
        bus.disconnect()


def check_services():
    section("VamOS Services")
    all_ok = True
    for service in SERVICES:
        code, out, _ = run(["sudo", "-n", "sv", "status", f"/var/service/{service}"], timeout=5)
        if code == 0 and out.startswith("run:"):
            ok(out)
        else:
            fail(out or f"{service}: status unavailable")
            all_ok = False
    return all_ok


def check_boot():
    section("Boot")
    if BOOT_HEALTHY.exists():
        ok("Boot is healthy")
        return True
    fail(f"{BOOT_HEALTHY} is missing")
    return False


def system_info():
    section("System Info")
    code, out, _ = run(["uname", "-r"])
    if code == 0:
        ok(f"Kernel: {out}")

    code, out, _ = run(["uptime", "-p"])
    if code == 0:
        ok(f"Uptime: {out}")

    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith(("MemTotal:", "MemAvailable:")):
                    ok(line.strip())
    except Exception:
        pass

    try:
        temps = []
        for tz in sorted(Path("/sys/class/thermal").glob("thermal_zone*")):
            try:
                t = int((tz / "temp").read_text().strip()) / 1000
                name = (tz / "type").read_text().strip()
                temps.append(f"{name}={t:.0f}C")
            except Exception:
                continue
        if temps:
            ok(f"Temps: {', '.join(temps[:6])}")
    except Exception:
        pass

    code, out, _ = run(["df", "-h", "/data"])
    if code == 0 and len(out.splitlines()) > 1:
        ok(f"Disk: {out.splitlines()[-1].strip()}")


def run_checks():
    system_info()
    results = {
        "Boot":       check_boot(),
        "Services":   check_services(),
        "NCM":        check_ncm(),
        "WiFi":       check_wifi(),
        "Bluetooth":  check_bluetooth(),
    }

    section("Summary")
    all_pass = True
    for name, passed in results.items():
        (ok if passed else fail)(name)
        all_pass = all_pass and passed
    print()
    print("  ALL CHECKS PASSED" if all_pass else "  SOME CHECKS FAILED")
    return 0 if all_pass else 1


def main():
    print(f"Dragon Q6A Health Check — {time.strftime('%Y-%m-%d %H:%M:%S')}")
    return run_checks()


if __name__ == "__main__":
    sys.exit(main())
