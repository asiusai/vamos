"""Compile the actual AW21024 driver callbacks and inject bus write failures."""
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


class CameraLedRecoveryTest(unittest.TestCase):
  def test_actual_driver_recovers_without_replaying_ir(self):
    patch = (ROOT / 'kernel/patches/0102-leds-aw21024-camera.patch').read_text()
    section = patch.split('@@ -0,0 ', 1)[1].split('diff --git', 1)[0]
    source = '\n'.join(line[1:] for line in section.splitlines() if line.startswith('+'))
    callbacks = source[source.index('#define AW21024_CONTROL'):source.index('static void aw21024_off')]
    with tempfile.TemporaryDirectory() as directory:
      root = pathlib.Path(directory)
      (root / 'check.c').write_text(PREAMBLE + callbacks + CASES)
      subprocess.run(['cc', '-std=c11', '-Wall', '-Werror', str(root / 'check.c'), '-o', str(root / 'check')], check=True)
      subprocess.run([str(root / 'check')], check=True)


PREAMBLE = r'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
typedef uint8_t u8;
enum led_brightness { LED_OFF = 0 };
struct led_classdev { int unused; };
struct mutex { int held; };
struct i2c_client { u8 regs[256]; int writes, fail_at, updates; bool fail_after_write; };
#define container_of(ptr, type, member) ((type *)((char *)(ptr) - offsetof(type, member)))
#define min_t(type, a, b) ((type)(a) < (type)(b) ? (type)(a) : (type)(b))
#define max_t(type, a, b) ((type)(a) > (type)(b) ? (type)(a) : (type)(b))
#define DIV_ROUND_UP(a, b) (((a) + (b) - 1) / (b))
#define DIV_ROUND_CLOSEST(a, b) (((a) + (b) / 2) / (b))
static void mutex_lock(struct mutex *m) { assert(!m->held); m->held = 1; }
static void mutex_unlock(struct mutex *m) { assert(m->held); m->held = 0; }
static void usleep_range(int a, int b) { (void)a; (void)b; }
typedef struct { int held; } spinlock_t;
struct work_struct { int queued; };
static int *system_highpri_wq;
#define BIT(n) (1UL << (n))
#define spin_lock_irqsave(lock, flags) do { assert(!(lock)->held); (lock)->held = 1; (flags) = 0; } while (0)
#define spin_unlock_irqrestore(lock, flags) do { assert((lock)->held); (lock)->held = 0; (void)(flags); } while (0)
#define for_each_set_bit(bit, addr, size) \
  for ((bit) = 0; (bit) < (unsigned int)(size); (bit)++) if (*(addr) & BIT(bit))
static bool queue_work(int *wq, struct work_struct *work) { (void)wq; work->queued = 1; return true; }
static int i2c_smbus_write_byte_data(struct i2c_client *bus, u8 reg, u8 value) {
  bool fail = ++bus->writes == bus->fail_at;
  if (fail && !bus->fail_after_write) return -5;
  if (reg == 0x49) bus->updates++;
  if (reg == 0x7f) memset(bus->regs, 0, sizeof(bus->regs));
  else {
    if (reg == 0 && (value & 1)) {
      for (int i = 1; i <= 24; i++) assert(bus->regs[i] == 0);
    }
    bus->regs[reg] = value;
  }
  return fail ? -5 : 0;
}
'''

CASES = r'''
/* A request queues the board work; the kernel runs it soon after. Run it now. */
static void set_and_run(struct aw21024 *chip, int channel, unsigned int value) {
  aw21024_brightness_set(&chip->leds[channel].cdev, value);
  assert(chip->work.queued);
  chip->work.queued = 0;
  aw21024_work(&chip->work);
  assert(!chip->lock.held && !chip->pending_lock.held);
}

static void setup(struct aw21024 *chip, struct i2c_client *bus) {
  memset(chip, 0, sizeof(*chip));
  memset(bus, 0, sizeof(*bus));
  chip->client = bus;
  for (int i = 0; i <= 12; i++) {
    chip->leds[i].chip = chip;
    chip->leds[i].channel = i;
  }
  assert(aw21024_init(chip) == 0);
  set_and_run(chip, 12, 100);
  for (int i = 1; i <= 10; i++) assert(bus->regs[i] == 255);
  set_and_run(chip, 2, 1285);
  assert(!chip->needs_init && bus->regs[15] == 213);
  assert(bus->regs[0x58] == 6);
}

static void recovered_rgb(struct aw21024 *chip, struct i2c_client *bus) {
  bus->fail_at = 0;
  set_and_run(chip, 2, 1285);
  assert(!chip->needs_init && bus->regs[0] == 0x81);  /* enabled, auto power-save */
  assert(bus->regs[15] == 213 && bus->regs[0x58] == 6);
  /* The IR group stays off: a failure forgets every pending request. */
  for (int i = 1; i <= 12; i++) assert(bus->regs[i] == 0);
  set_and_run(chip, 12, 100);
  for (int i = 1; i <= 10; i++) assert(bus->regs[i] == 255);
  assert(bus->regs[15] == 213);
}

int main(void) {
  struct aw21024 chip;
  struct i2c_client bus;
  /* Requests that arrive before the work runs change the board with one UPDATE. */
  setup(&chip, &bus);
  for (int ch = 0; ch < 12; ch++) aw21024_brightness_set(&chip.leds[ch].cdev, 1285);
  bus.updates = 0;
  aw21024_work(&chip.work);
  assert(bus.updates == 2);  /* one blank latch for the current changes, one final latch */
  for (int ch = 0; ch < 12; ch++) assert(bus.regs[13 + ch] == 213 && bus.regs[0x56 + ch] == 6);
  bus.updates = 0;
  for (int ch = 0; ch < 12; ch++) aw21024_brightness_set(&chip.leds[ch].cdev, 1290);
  aw21024_work(&chip.work);
  assert(bus.updates == 1);  /* same current scale: one latch for all twelve channels */
  /* Fail every write in a normal RGB or grouped IR update. */
  for (int after = 0; after <= 1; after++) {
    for (int ir = 0; ir <= 1; ir++) {
      for (int at = 1; at <= (ir ? 11 : 5); at++) {
        setup(&chip, &bus);
        bus.writes = 0; bus.fail_at = at; bus.fail_after_write = after;
        set_and_run(&chip, ir ? 12 : 0, ir ? 50 : 1285);
        assert(chip.needs_init && bus.regs[0] == 0);
        for (int i = 1; i <= 24; i++) assert(bus.regs[i] == 0);
        recovered_rgb(&chip, &bus);
      }
    }
    /* Recovery itself can fail at any register, including enable. */
    for (int at = 1; at <= 52; at++) {
      setup(&chip, &bus);
      chip.needs_init = true;
      bus.writes = 0; bus.fail_at = at; bus.fail_after_write = after;
      set_and_run(&chip, 2, 1285);
      assert(chip.needs_init && bus.regs[0] == 0);
      recovered_rgb(&chip, &bus);
    }
  }
  return 0;
}
'''


if __name__ == '__main__':
  unittest.main()
