# VamOS C Daemon CBMC Proofs

Bounded model checking ([CBMC](https://github.com/diffblue/cbmc)) proofs for the VamOS root C daemons:

- `userspace/varwatch/varwatch.c` — argument parsing, overflow- and underflow-free `exceeds_threshold`, and `.`/`..` filter.
- `userspace/power-monitor/power-monitor.c` — `max2`, finite positive `valid_config`, activity-monotonic shutdown logic, and `/proc/net/tcp*` SSH port matching.
- `userspace/usb-role/usb-role.c` — `is_usb_device`, netlink uevent matching, and multi-step role state-machine invariants.

## Run

```bash
./userspace/cbmc/run_cbmc.sh
```
