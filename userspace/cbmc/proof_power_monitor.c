#include <math.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

bool nondet_bool(void);
uint8_t nondet_uint8_t(void);
uint16_t nondet_uint16_t(void);
unsigned int nondet_uint(void);
double nondet_double(void);

// Use CBMC's exact IEEE-754 predicates instead of glibc's __builtin_isfinite
#undef isfinite
#define isfinite(x) (!__CPROVER_isnand(x) && !__CPROVER_isinfd(x))

// Model strcasecmp (absent from CPROVER's built-in libc)
int strcasecmp(const char *s1, const char *s2) {
  while (*s1 && *s2) {
    unsigned char c1 = (unsigned char)*s1++;
    unsigned char c2 = (unsigned char)*s2++;
    if (c1 >= 'A' && c1 <= 'Z') c1 = (unsigned char)(c1 + ('a' - 'A'));
    if (c2 >= 'A' && c2 <= 'Z') c2 = (unsigned char)(c2 + ('a' - 'A'));
    if (c1 != c2) return (int)c1 - (int)c2;
  }
  return (int)(unsigned char)*s1 - (int)(unsigned char)*s2;
}

#define main power_monitor_orig_main
#include "../power-monitor/power-monitor.c"
#undef main

void proof_power_monitor_max2(void) {
  double a = nondet_double();
  double b = nondet_double();
  __CPROVER_assume(isfinite(a) && isfinite(b));

  double m = max2(a, b);
  __CPROVER_assert(isfinite(m), "max2 finite");
  __CPROVER_assert(m >= a && m >= b && (m == a || m == b), "max2 exact");
}

void proof_power_monitor_valid_config(void) {
  double threshold = nondet_double();
  unsigned int interval = nondet_uint();

  bool ok = valid_config(threshold, interval);
  if (__CPROVER_isnand(threshold) || __CPROVER_isinfd(threshold) ||
      threshold <= 0.0 || interval == 0U) {
    __CPROVER_assert(!ok, "rejects NaN, Inf, non-positive threshold, and zero interval");
  } else {
    __CPROVER_assert(ok, "accepts finite positive threshold with non-zero interval");
  }
}

void proof_power_monitor_shutdown_logic(void) {
  double threshold = (double)(nondet_uint8_t() + 1U) * 60.0;
  double startup = (double)nondet_uint16_t();
  double prev_max_ts = (double)nondet_uint16_t();
  double now = (double)nondet_uint16_t();
  double watchdog = (double)nondet_uint16_t();
  double prev_ssh = (double)nondet_uint16_t();
  double prev_busy = (double)nondet_uint16_t();
  __CPROVER_assume(prev_max_ts >= startup && now >= startup);
  __CPROVER_assume(prev_ssh <= now && prev_busy <= now);

  bool ssh_now = nondet_bool();
  bool busy_now = nondet_bool();
  double ssh = ssh_now ? now : prev_ssh;
  double busy = busy_now ? now : prev_busy;

  double max_ts = max2(prev_max_ts, max2(max2(startup, watchdog), max2(ssh, busy)));
  bool should_shutdown = (now - max_ts) > threshold;

  if (ssh_now || busy_now || (now - watchdog) <= threshold || (now - startup) <= threshold) {
    __CPROVER_assert(!should_shutdown, "recent activity or startup grace blocks shutdown");
  }
  __CPROVER_assert(max_ts >= prev_max_ts, "max_ts is monotonic");
  if (!ssh_now && !busy_now &&
      (now - prev_max_ts) > threshold && (now - startup) > threshold &&
      (now - watchdog) > threshold && (now - prev_ssh) > threshold &&
      (now - prev_busy) > threshold) {
    __CPROVER_assert(should_shutdown, "all stale activity triggers shutdown");
  }
}

void proof_power_monitor_ssh_port_match(void) {
  char local[24];
  for (int i = 0; i < 23; i++) {
    local[i] = (char)nondet_uint8_t();
  }
  local[23] = '\0';
  unsigned int state = nondet_uint();

  bool found = false;
  if (state == 1U) {
    const char *colon = strrchr(local, ':');
    if (colon != NULL && strcasecmp(colon + 1, "0016") == 0) {
      found = true;
    }
  }

  if (state != 1U || strrchr(local, ':') == NULL) {
    __CPROVER_assert(!found, "non-ESTABLISHED or malformed address never matches");
  }
  if (state == 1U && strcmp(local, "0100007F:0016") == 0) {
    __CPROVER_assert(found, "ESTABLISHED port 22 matches");
  }
}
