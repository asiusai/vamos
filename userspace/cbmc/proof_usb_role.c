#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <string.h>

bool nondet_bool(void);
uint8_t nondet_uint8_t(void);
int nondet_int(void);
long nondet_long(void);
long long nondet_llong(void);

// Model strstr for CBMC (standard body absent in CPROVER)
char *strstr(const char *haystack, const char *needle) {
  if (*needle == '\0') return (char *)haystack;
  for (const char *h = haystack; *h != '\0'; h++) {
    const char *p = h;
    const char *q = needle;
    while (*p != '\0' && *q != '\0' && *p == *q) {
      p++;
      q++;
    }
    if (*q == '\0') return (char *)h;
  }
  return NULL;
}

// Include unmodified usb-role.c with main renamed
#define main usb_role_orig_main
#include "../usb-role/usb-role.c"
#undef main

void proof_usb_role_is_usb_device(void) {
  // Any arbitrary NUL-terminated string up to 15 chars must have zero UB
  char name[16];
  for (int i = 0; i < 15; i++) {
    name[i] = (char)nondet_uint8_t();
  }
  name[15] = '\0';

  bool ok = is_usb_device(name);

  // Rule 1: Empty string, root hub ("usb1"), or interface ("1-1:1.0") MUST return false
  if (name[0] == '\0') {
    __CPROVER_assert(!ok, "empty name rejected");
  }
  if (strchr(name, ':') != NULL) {
    __CPROVER_assert(!ok, "USB interface with ':' rejected");
  }
  if (name[0] < '0' || name[0] > '9') {
    __CPROVER_assert(!ok, "non-digit prefix (e.g. usb1) rejected");
  }
  // Rule 2: Standard USB device "1-1" or "1-1.2" MUST return true
  if (strcmp(name, "1-1") == 0 || strcmp(name, "1-1.2") == 0) {
    __CPROVER_assert(ok, "valid USB device name accepted");
  }
}

void proof_usb_role_netlink_match(void) {
  // Verify the exact uevent matching expression from device_added() (usb-role.c:158-162)
  // over arbitrary short NUL-terminated strings (tests boundary cases like trailing '/', no '/', etc.)
  char message[48];
  for (int i = 0; i < 47; i++) {
    message[i] = (char)nondet_uint8_t();
  }
  message[47] = '\0';

  const char *name = strrchr(message, '/');
  bool matched = has_prefix(message, "add@") &&
                 strstr(message, "/" CONTROLLER "/xhci-hcd.") != NULL &&
                 name != NULL &&
                 is_usb_device(name + 1);

  if (matched) {
    __CPROVER_assert(strncmp(message, "add@", 4) == 0, "matched event must be add@");
    __CPROVER_assert(name != NULL && name[1] >= '0' && name[1] <= '9',
                     "matched basename starts with bus digit");
  }
}

void proof_usb_role_state_machine(void) {
  // Verify 4 symbolic iterations of the exact state machine in usb-role.c lines 202-296
  // with arbitrary valid CLI timing parameters (1..3600000 ms).
  boot_probe_ms = nondet_long();
  probe_ms = nondet_long();
  gone_ms = nondet_long();
  reset_grace_ms = nondet_long();
  retry_ms = nondet_long();
  backoff_unit_ms = nondet_long();
  __CPROVER_assume(boot_probe_ms >= 1 && boot_probe_ms <= 3600000);
  __CPROVER_assume(probe_ms >= 1 && probe_ms <= 3600000);
  __CPROVER_assume(gone_ms >= 1 && gone_ms <= 3600000);
  __CPROVER_assume(reset_grace_ms >= 1 && reset_grace_ms <= 3600000);
  __CPROVER_assume(retry_ms >= 1 && retry_ms <= 3600000);
  __CPROVER_assume(backoff_unit_ms >= 1 && backoff_unit_ms <= 3600000);

  int backoff = 0;
  bool session = false;
  bool first_probe = true;
  long long now = nondet_llong();
  __CPROVER_assume(now >= 1 && now <= 1000000000000LL);  // monotonic ms (>0, <31 years)
  long long deadline = now + boot_probe_ms;
  long long last_seen = now;
  long long next_probe = now;
  long long reset_since = 0;

  enum state state = nondet_bool() ? HOST_PROBE : DEVICE;
  if (state == HOST_PROBE) {
    first_probe = false;
  }

  for (int step = 0; step < 4; step++) {
    long long dt = nondet_llong();
    __CPROVER_assume(dt >= 0 && dt <= 10000000LL);
    now += dt;

    bool added = nondet_bool();
    bool dev_present = nondet_bool();
    bool role_ok = nondet_bool();
    bool sig_probe = nondet_bool();

    // UDC state in DEVICE role: 0=unknown, 1=configured/addressed, 2=default, 3=suspended, 4=not attached
    uint8_t udc = nondet_uint8_t();
    __CPROVER_assume(udc < 5U);
    bool known = (udc != 0U);
    bool active = (udc == 1U);
    bool is_default = (udc == 2U);
    bool is_suspended = (udc == 3U);

    enum state prev_state = state;

    if (state == HOST_PROBE) {
      if (added || dev_present) {
        state = HOST_HOLD;
        last_seen = now;
      } else if (now >= deadline) {
        if (role_ok) {
          state = DEVICE;
          __CPROVER_assert(backoff >= 0 && backoff < BACKOFF_COUNT, "backoff index in bounds (HOST_PROBE)");
          next_probe = now + backoff_s[backoff] * backoff_unit_ms;
        } else {
          deadline = now + retry_ms;
        }
      }
    } else if (state == HOST_HOLD) {
      if (added || dev_present) {
        last_seen = now;
      } else if (now - last_seen >= gone_ms) {
        if (role_ok) {
          state = DEVICE;
          backoff = 0;
          next_probe = now + backoff_s[0] * backoff_unit_ms;
        } else {
          last_seen = now + retry_ms - gone_ms;
        }
      }
    } else {
      if (active) {
        session = true;
        backoff = 0;
        next_probe = now + backoff_s[0] * backoff_unit_ms;
      } else if (known && is_default) {
        if (reset_since == 0) {
          reset_since = now;
        }
        if (now - reset_since < reset_grace_ms && next_probe < reset_since + reset_grace_ms) {
          next_probe = reset_since + reset_grace_ms;
        }
      } else if (session && known && is_suspended) {
        if (backoff != BACKOFF_COUNT - 1) {
          backoff = BACKOFF_COUNT - 1;
          next_probe = now + backoff_s[backoff] * backoff_unit_ms;
        }
      } else if (session && known) {
        session = false;
      }
      if (!known || !is_default) {
        reset_since = 0;
      }
      if (sig_probe || (!active && now >= next_probe)) {
        if (role_ok) {
          state = HOST_PROBE;
          deadline = now + (first_probe ? boot_probe_ms : probe_ms);
          first_probe = false;
          session = false;
          reset_since = 0;
          if (backoff < BACKOFF_COUNT - 1) {
            backoff++;
          }
        } else {
          next_probe = now + retry_ms;
        }
      }
    }

    // Invariants after every step:
    __CPROVER_assert(backoff >= 0 && backoff < BACKOFF_COUNT, "backoff always in [0, BACKOFF_COUNT-1]");
    // Active USB host in DEVICE role is never kicked off unless SIGUSR1 fired
    if (prev_state == DEVICE && active && !sig_probe) {
      __CPROVER_assert(state == DEVICE, "active USB host never preempted without SIGUSR1");
    }
    // Active USB device in HOST_HOLD is never kicked off while present
    if (prev_state == HOST_HOLD && (added || dev_present)) {
      __CPROVER_assert(state == HOST_HOLD, "present USB device never dropped from HOST_HOLD");
    }
    // Failed role write never changes state
    if (!role_ok && prev_state == DEVICE) {
      __CPROVER_assert(state == DEVICE, "failed set_role('host') keeps DEVICE state");
    }
    if (!role_ok && prev_state == HOST_HOLD) {
      __CPROVER_assert(state == HOST_HOLD, "failed set_role('device') keeps HOST_HOLD state");
    }
  }
}
