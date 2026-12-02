/*
 * vamos-usb-role: select the role of the external USB port.
 *
 * The port serves a USB device (Chestnut) as a host and a PC as an NCM device.
 * No signal tells the Dragon which side is attached, so this service probes.
 *
 * - Host role, device found: keep the host role until the device is gone.
 * - Device role, host active: keep the device role.
 * - Nothing found: stay a device and try the host role for a short time,
 *   first after 5 s, then with a longer interval each time, up to 60 s.
 *
 * SIGUSR1 starts a host probe at once.
 */
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/netlink.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#define CONTROLLER "a600000.usb"

enum state { HOST_PROBE, HOST_HOLD, DEVICE };

static const char *root = "";
static long tick_ms = 100;
/*
 * A Chestnut bridge that starts at USB 2 is on the bus for only 70 ms before
 * it restarts for SuperSpeed. A probe that misses it leaves the bridge at USB 2.
 * Kernel events report each new device, also when this service runs late.
 */
static long probe_tick_ms = 10;
static long boot_probe_ms = 2500;  /* first host probe; stage 1 selected the host role */
static long probe_ms = 1000;       /* later host probes */
static long gone_ms = 3000;        /* a bridge restart takes the device away for about 1 s */
static long reset_grace_ms = 5000; /* a host that reset the bus gets this time to configure */
static long retry_ms = 5000;       /* wait after a failed role write */
static const long backoff_s[] = { 5, 10, 20, 40, 60 };
#define BACKOFF_COUNT ((int)(sizeof(backoff_s) / sizeof(backoff_s[0])))
static long backoff_unit_ms = 1000;

static volatile sig_atomic_t probe_now;
static volatile sig_atomic_t stop;

static void on_signal(int number) {
  if (number == SIGUSR1) probe_now = 1;
  else stop = 1;
}

static long long now_ms(void) {
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  return (long long)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

static void path(char *out, size_t size, const char *relative) {
  snprintf(out, size, "%s%s", root, relative);
}

static bool read_word(const char *relative, char *out, size_t size) {
  char name[512];
  path(name, sizeof(name), relative);
  int fd = open(name, O_RDONLY | O_CLOEXEC);
  if (fd < 0) return false;
  ssize_t count = read(fd, out, size - 1);
  close(fd);
  if (count <= 0) return false;
  out[count] = '\0';
  out[strcspn(out, "\n")] = '\0';
  return true;
}

static bool set_role(const char *role) {
  char name[512];
  path(name, sizeof(name), "/sys/class/usb_role/" CONTROLLER "-role-switch/role");
  int fd = open(name, O_WRONLY | O_TRUNC | O_CLOEXEC);
  if (fd < 0) {
    fprintf(stderr, "vamos-usb-role: cannot open %s: %s\n", name, strerror(errno));
    return false;
  }
  bool ok = write(fd, role, strlen(role)) == (ssize_t)strlen(role);
  if (!ok) fprintf(stderr, "vamos-usb-role: cannot select %s: %s\n", role, strerror(errno));
  close(fd);
  return ok;
}

/* A USB device name is <bus>-<port>[.<port>...]. Root hubs and interfaces do not match. */
static bool is_usb_device(const char *name) {
  const char *dash = strchr(name, '-');
  if (name[0] < '0' || name[0] > '9' || dash == NULL || strchr(name, ':') != NULL) return false;
  return dash[1] >= '0' && dash[1] <= '9';
}

static bool has_prefix(const char *name, const char *prefix) {
  return strncmp(name, prefix, strlen(prefix)) == 0;
}

/* True when a device is on a root port of the external controller. */
static bool device_present(void) {
  char controller[512];
  path(controller, sizeof(controller), "/sys/bus/platform/devices/" CONTROLLER);
  DIR *hosts = opendir(controller);
  if (hosts == NULL) return false;
  bool found = false;
  struct dirent *host;
  while (!found && (host = readdir(hosts)) != NULL) {
    if (!has_prefix(host->d_name, "xhci-hcd.")) continue;
    char host_path[800];
    snprintf(host_path, sizeof(host_path), "%s/%s", controller, host->d_name);
    DIR *buses = opendir(host_path);
    if (buses == NULL) continue;
    struct dirent *bus;
    while (!found && (bus = readdir(buses)) != NULL) {
      if (!has_prefix(bus->d_name, "usb")) continue;
      char bus_path[1100];
      snprintf(bus_path, sizeof(bus_path), "%s/%s", host_path, bus->d_name);
      DIR *devices = opendir(bus_path);
      if (devices == NULL) continue;
      struct dirent *device;
      while (!found && (device = readdir(devices)) != NULL) {
        found = is_usb_device(device->d_name);
      }
      closedir(devices);
    }
    closedir(buses);
  }
  closedir(hosts);
  return found;
}

static int open_events(void) {
  int fd = socket(AF_NETLINK, SOCK_DGRAM | SOCK_CLOEXEC | SOCK_NONBLOCK, NETLINK_KOBJECT_UEVENT);
  if (fd < 0) return -1;
  struct sockaddr_nl address = { .nl_family = AF_NETLINK, .nl_groups = 1 };
  if (bind(fd, (struct sockaddr *)&address, sizeof(address)) != 0) {
    close(fd);
    return -1;
  }
  return fd;
}

/* Read all waiting kernel events. True when a device was added on the external controller. */
static bool device_added(int fd) {
  bool added = false;
  char message[4096];
  for (;;) {
    ssize_t size = recv(fd, message, sizeof(message) - 1, 0);
    if (size <= 0) break;
    message[size] = '\0';
    /* The first string is "<action>@<device path>". */
    const char *name = strrchr(message, '/');
    if (has_prefix(message, "add@") && strstr(message, "/" CONTROLLER "/xhci-hcd.") != NULL &&
        name != NULL && is_usb_device(name + 1)) {
      added = true;
    }
  }
  return added;
}

static long parse_ms(const char *value) {
  char *end = NULL;
  long parsed = strtol(value, &end, 10);
  if (end == value || *end != '\0' || parsed <= 0 || parsed > 3600000) {
    fprintf(stderr, "vamos-usb-role: invalid time %s\n", value);
    exit(2);
  }
  return parsed;
}

int main(int argc, char **argv) {
  for (int i = 1; i < argc; i++) {
    const char *value = i + 1 < argc ? argv[i + 1] : NULL;
    if (value != NULL && strcmp(argv[i], "--root") == 0) root = value;
    else if (value != NULL && strcmp(argv[i], "--tick-ms") == 0) tick_ms = parse_ms(value);
    else if (value != NULL && strcmp(argv[i], "--probe-tick-ms") == 0) probe_tick_ms = parse_ms(value);
    else if (value != NULL && strcmp(argv[i], "--boot-probe-ms") == 0) boot_probe_ms = parse_ms(value);
    else if (value != NULL && strcmp(argv[i], "--probe-ms") == 0) probe_ms = parse_ms(value);
    else if (value != NULL && strcmp(argv[i], "--gone-ms") == 0) gone_ms = parse_ms(value);
    else if (value != NULL && strcmp(argv[i], "--reset-grace-ms") == 0) reset_grace_ms = parse_ms(value);
    else if (value != NULL && strcmp(argv[i], "--retry-ms") == 0) retry_ms = parse_ms(value);
    else if (value != NULL && strcmp(argv[i], "--backoff-unit-ms") == 0) backoff_unit_ms = parse_ms(value);
    else {
      fprintf(stderr, "usage: vamos-usb-role [--root DIR] [--tick-ms N] [--probe-tick-ms N] [--boot-probe-ms N] [--probe-ms N]\n"
                      "                      [--gone-ms N] [--reset-grace-ms N] [--retry-ms N] [--backoff-unit-ms N]\n");
      return 2;
    }
    i++;
  }

  struct sigaction action = { .sa_handler = on_signal };
  sigaction(SIGUSR1, &action, NULL);
  sigaction(SIGTERM, &action, NULL);
  sigaction(SIGINT, &action, NULL);
  setvbuf(stdout, NULL, _IOLBF, 0);

  int backoff = 0;
  bool session = false;      /* a host configured this device since the last host probe */
  bool first_probe = true;   /* the first probe waits longer: a bridge can still start */
  long long now = now_ms();
  long long deadline = now + boot_probe_ms;
  long long last_seen = now;
  long long next_probe = now;
  long long reset_since = 0; /* when the device state became "default" */
  char word[32];

  if (!read_word("/sys/class/usb_role/" CONTROLLER "-role-switch/role", word, sizeof(word))) {
    fprintf(stderr, "vamos-usb-role: no role switch for " CONTROLLER "\n");
    return 1;
  }
  int events = open_events();
  if (events < 0) fprintf(stderr, "vamos-usb-role: no kernel events: %s\n", strerror(errno));

  /* Stage 1 selects the host role. After a service restart, keep an active host. */
  enum state state = strcmp(word, "host") == 0 ? HOST_PROBE : DEVICE;
  if (state == HOST_PROBE) first_probe = false;

  while (!stop) {
    struct pollfd wait = { .fd = events, .events = POLLIN };
    poll(&wait, events >= 0 ? 1 : 0, (int)(state == HOST_PROBE ? probe_tick_ms : tick_ms));
    now = now_ms();
    bool added = events >= 0 && device_added(events);

    if (state == HOST_PROBE) {
      if (added || device_present()) {
        printf("vamos-usb-role: USB device found, host role\n");
        state = HOST_HOLD;
        last_seen = now;
      } else if (now >= deadline) {
        if (set_role("device")) {
          state = DEVICE;
          next_probe = now + backoff_s[backoff] * backoff_unit_ms;
        } else {
          deadline = now + retry_ms;
        }
      }
    } else if (state == HOST_HOLD) {
      if (added || device_present()) {
        last_seen = now;
      } else if (now - last_seen >= gone_ms) {
        printf("vamos-usb-role: USB device gone, device role\n");
        if (set_role("device")) {
          state = DEVICE;
          backoff = 0;
          next_probe = now + backoff_s[0] * backoff_unit_ms;
        } else {
          last_seen = now + retry_ms - gone_ms;
        }
      }
    } else {
      bool known = read_word("/sys/class/udc/" CONTROLLER "/state", word, sizeof(word));
      bool active = known && (strcmp(word, "configured") == 0 || strcmp(word, "addressed") == 0);
      if (active) {
        if (!session) printf("vamos-usb-role: USB host found, device role\n");
        session = true;
        backoff = 0;
        next_probe = now + backoff_s[0] * backoff_unit_ms;
      } else if (known && strcmp(word, "default") == 0) {
        /* A host reset the bus. Do not take the port away while it configures this device. */
        if (reset_since == 0) reset_since = now;
        if (now - reset_since < reset_grace_ms && next_probe < reset_since + reset_grace_ms) {
          next_probe = reset_since + reset_grace_ms;
        }
      } else if (session && known && strcmp(word, "suspended") == 0) {
        /*
         * A host that suspends the link and an unplugged USB 2 host look the same.
         * Probe at the longest interval: a sleeping host sees a short disconnect.
         */
        if (backoff != BACKOFF_COUNT - 1) {
          backoff = BACKOFF_COUNT - 1;
          next_probe = now + backoff_s[backoff] * backoff_unit_ms;
        }
      } else if (session && known) {
        printf("vamos-usb-role: USB host gone\n");
        session = false;
      }
      if (!known || strcmp(word, "default") != 0) reset_since = 0;
      if (probe_now || (!active && now >= next_probe)) {
        probe_now = 0;
        if (set_role("host")) {
          state = HOST_PROBE;
          deadline = now + (first_probe ? boot_probe_ms : probe_ms);
          first_probe = false;
          session = false;
          reset_since = 0;
          if (backoff < BACKOFF_COUNT - 1) backoff++;
        } else {
          next_probe = now + retry_ms;
        }
      }
    }
  }
  return 0;
}
