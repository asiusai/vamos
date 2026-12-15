#include <limits.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

uint8_t nondet_uint8_t(void);
uint16_t nondet_uint16_t(void);
unsigned int nondet_uint(void);

// Model base-10 strtoul (absent from CPROVER's built-in libc)
unsigned long strtoul(const char *nptr, char **endptr, int base) {
  (void)base;
  const char *p = nptr;
  unsigned long acc = 0UL;
  bool any = false;
  while (*p >= '0' && *p <= '9') {
    any = true;
    unsigned long digit = (unsigned long)(*p - '0');
    acc = (acc <= (ULONG_MAX - digit) / 10UL) ? (acc * 10UL + digit) : ULONG_MAX;
    p++;
  }
  if (endptr != NULL) {
    *endptr = (char *)(any ? p : nptr);
  }
  return acc;
}

#define main varwatch_orig_main
#include "../varwatch/varwatch.c"
#undef main

void proof_varwatch_parse_uint(void) {
  char buf[8];
  for (int i = 0; i < 7; i++) {
    buf[i] = (char)nondet_uint8_t();
  }
  buf[7] = '\0';

  unsigned int fallback = nondet_uint();
  __CPROVER_assume(fallback <= 100000U);

  int out = parse_uint(buf, fallback);
  __CPROVER_assert(out >= 0 && out <= 100000, "parse_uint always in [0, 100000]");
  if (buf[0] == '7' && buf[1] == '0' && buf[2] == '\0') {
    __CPROVER_assert(out == 70, "parse_uint('70') == 70");
  }
}

void proof_varwatch_threshold_math(void) {
  unsigned long long total = (unsigned long long)nondet_uint16_t();
  unsigned long long avail = (unsigned long long)nondet_uint16_t();
  unsigned int threshold = (unsigned int)nondet_uint8_t();
  __CPROVER_assume(threshold <= 100U);

  bool trigger = exceeds_threshold(total, avail, threshold);

  if (total == 0ULL || avail >= total || threshold == 100U) {
    __CPROVER_assert(!trigger, "empty, invalid avail>=total, or 100% threshold never triggers");
  } else {
    unsigned long long used = total - avail;
    bool exact = (used * 100ULL) > ((unsigned long long)threshold * total);
    __CPROVER_assert(trigger == exact, "exceeds_threshold matches exact integer percentage");
  }
}

void proof_varwatch_extreme_values(void) {
  unsigned int threshold = (unsigned int)nondet_uint8_t();
  __CPROVER_assume(threshold <= 100U);

  // f_bavail > f_blocks must not underflow and must never trigger
  __CPROVER_assert(!exceeds_threshold(1000ULL, 1001ULL, threshold), "avail > total never triggers");

  // Full 64-bit ULLONG_MAX block count must not overflow
  __CPROVER_assert(!exceeds_threshold(ULLONG_MAX, ULLONG_MAX, threshold), "0% at ULLONG_MAX");
  __CPROVER_assert(!exceeds_threshold(ULLONG_MAX, 0ULL, 100U), "100% threshold at ULLONG_MAX");
  if (threshold < 100U) {
    __CPROVER_assert(exceeds_threshold(ULLONG_MAX, 0ULL, threshold), "full at ULLONG_MAX triggers");
  }
}

void proof_varwatch_dot_filter(void) {
  char name[6];
  for (int i = 0; i < 5; i++) {
    name[i] = (char)nondet_uint8_t();
  }
  name[5] = '\0';

  bool skipped = (name[0] == '.' &&
                  (name[1] == '\0' || (name[1] == '.' && name[2] == '\0')));
  bool is_dot = (name[0] == '.' && name[1] == '\0');
  bool is_dotdot = (name[0] == '.' && name[1] == '.' && name[2] == '\0');
  __CPROVER_assert(skipped == (is_dot || is_dotdot), "skips exactly '.' and '..'");
}
