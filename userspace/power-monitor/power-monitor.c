/*
 * vamos-power-monitor: turn the device off after an hour without activity.
 * Activity is one of these:
 *   - a program heartbeat: the program writes its CLOCK_MONOTONIC seconds to
 *     /var/tmp/power_watchdog,
 *   - the busy lock: /run/vamos/vamosd/busy exists,
 *   - an established SSH connection.
 * A native daemon: no resident Python process and no shell forks.
 */
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

static const char *root = "";

static double monotonic_seconds(void) {
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

static void build_path(char *out, size_t size, const char *rel) {
  snprintf(out, size, "%s%s", root, rel);
}

static double read_double(const char *rel) {
  char path[512];
  build_path(path, sizeof(path), rel);
  int fd = open(path, O_RDONLY | O_CLOEXEC);
  if (fd < 0) return 0.0;
  char buf[64];
  ssize_t n = read(fd, buf, sizeof(buf) - 1);
  close(fd);
  if (n <= 0) return 0.0;
  buf[n] = '\0';
  char *end = NULL;
  double v = strtod(buf, &end);
  if (end == buf || !isfinite(v)) return 0.0;
  return v;
}

static bool file_exists(const char *rel) {
  char path[512];
  build_path(path, sizeof(path), rel);
  struct stat st;
  return stat(path, &st) == 0;
}

/* Check /proc/net/tcp and /proc/net/tcp6 for ESTABLISHED (state 01) connections on local port 22 (0x0016). */
static bool proc_tcp_has_ssh(const char *rel) {
  char path[512];
  build_path(path, sizeof(path), rel);
  FILE *f = fopen(path, "re");
  if (f == NULL) return false;
  char line[512];
  bool found = false;
  /* Skip header line */
  if (fgets(line, sizeof(line), f) != NULL) {
    while (fgets(line, sizeof(line), f) != NULL) {
      char local[128], remote[128];
      unsigned int state = 0;
      if (sscanf(line, " %*u: %127s %127s %x", local, remote, &state) == 3 && state == 1U) {
        const char *colon = strrchr(local, ':');
        if (colon != NULL && strcasecmp(colon + 1, "0016") == 0) {
          found = true;
          break;
        }
      }
    }
  }
  fclose(f);
  return found;
}

static bool ssh_active(void) {
  return proc_tcp_has_ssh("/proc/net/tcp") || proc_tcp_has_ssh("/proc/net/tcp6");
}

static void write_shutdown_log(double now, double startup, double watchdog, double ssh, double busy, double max_ts) {
  char path[512];
  build_path(path, sizeof(path), "/data/vamos/power-monitor.log");
  int fd = open(path, O_CREAT | O_WRONLY | O_APPEND | O_CLOEXEC, 0644);
  if (fd < 0) {
    fprintf(stderr, "vamos-power-monitor: cannot write %s: %s\n", path, strerror(errno));
    return;
  }
  time_t wall = time(NULL);
  struct tm tm_buf;
  char stamp[64] = "unknown";
  if (localtime_r(&wall, &tm_buf) != NULL) {
    strftime(stamp, sizeof(stamp), "%Y-%m-%d %H:%M:%S", &tm_buf);
  }
  char msg[512];
  int len = snprintf(
    msg, sizeof(msg),
    "SHUTDOWN datetime=%s, time.monotonic=%.3f, startup=%.3f, watchdog=%.3f, ssh=%.3f, busy=%.3f, max=%.3f\n",
    stamp, now, startup, watchdog, ssh, busy, max_ts);
  if (len > 0) {
    size_t to_write = (size_t)len < sizeof(msg) ? (size_t)len : sizeof(msg) - 1;
    ssize_t written = write(fd, msg, to_write);
    (void)written;
    fdatasync(fd);
    fsync(fd);
  }
  close(fd);
}

static double max2(double a, double b) {
  return a > b ? a : b;
}

static bool valid_config(double threshold, unsigned int interval) {
  return isfinite(threshold) && threshold > 0.0 && interval > 0U;
}

int main(int argc, char **argv) {
  double threshold = 3600.0;
  unsigned int interval = 60;
  const char *poweroff_cmd = "/usr/local/sbin/poweroff";

  for (int i = 1; i < argc; i++) {
    const char *value = i + 1 < argc ? argv[i + 1] : NULL;
    if (value != NULL && strcmp(argv[i], "--root") == 0) {
      root = value;
      i++;
    } else if (value != NULL && strcmp(argv[i], "--threshold") == 0) {
      threshold = strtod(value, NULL);
      i++;
    } else if (value != NULL && strcmp(argv[i], "--interval") == 0) {
      interval = (unsigned int)strtoul(value, NULL, 10);
      i++;
    } else if (value != NULL && strcmp(argv[i], "--poweroff-cmd") == 0) {
      poweroff_cmd = value;
      i++;
    } else {
      fprintf(stderr, "usage: %s [--root DIR] [--threshold S] [--interval S] [--poweroff-cmd CMD]\n", argv[0]);
      return 2;
    }
  }
  if (!valid_config(threshold, interval)) {
    fprintf(stderr, "vamos-power-monitor: invalid threshold or interval\n");
    return 2;
  }

  double startup = monotonic_seconds();
  double watchdog = 0.0;
  double ssh = 0.0;
  double busy = 0.0;
  double max_ts = startup;

  const struct timespec delay = { .tv_sec = (time_t)interval, .tv_nsec = 0 };
  for (;;) {
    double now = monotonic_seconds();
    watchdog = read_double("/var/tmp/power_watchdog");
    if (ssh_active()) {
      ssh = now;
    }
    if (file_exists("/run/vamos/vamosd/busy")) {
      busy = now;
    }

    max_ts = max2(max_ts, max2(max2(startup, watchdog), max2(ssh, busy)));
    double dt = now - max_ts;
    if (dt > threshold) {
      write_shutdown_log(now, startup, watchdog, ssh, busy, max_ts);
      execl(poweroff_cmd, poweroff_cmd, (char *)NULL);
      execl("/sbin/poweroff", "poweroff", (char *)NULL);
      fprintf(stderr, "vamos-power-monitor: exec poweroff failed: %s\n", strerror(errno));
      return 1;
    }
    nanosleep(&delay, NULL);
  }
}
