//! 20 Hz CLOCK_MONOTONIC_RAW software phase lock for Dragon Q6A free-running OS04C10 sensors.

use crate::os04c10::{OS04_DRIVER_SYNC_BASE_VTS, OS04_SYNC_BASE_VTS};

pub const PERIOD_NS: i64 = 50_000_000;
const TRACK_ENTER_NS: i64 = 150_000;
const LOST_NS: i64 = 1_500_000;
const ADVANCE_MAX_NS: i64 = 1_500_000;
const JUMP_GATE_NS: f64 = 200_000.0;
const MAX_WINDOW: usize = 40;

#[derive(Clone, Copy)]
pub struct Mode {
    pub base_vts: u32,
    pub line_ns: f64,
    pub rate: f64,
}

pub const ROAD_MODE: Mode = Mode {
    base_vts: OS04_SYNC_BASE_VTS,
    line_ns: 22_025.0,
    rate: 3.6,
};

pub const DRIVER_MODE: Mode = Mode {
    base_vts: OS04_DRIVER_SYNC_BASE_VTS,
    line_ns: 21_170.0,
    rate: 7.0,
};

pub struct FrameClock {
    pub t0: i64,
}

impl FrameClock {
    pub fn new() -> Self {
        Self { t0: 0 }
    }

    pub fn started(&self) -> bool {
        self.t0 != 0
    }

    pub fn phase(&self, t_raw: i64) -> i64 {
        let mut e = (t_raw - self.t0) % PERIOD_NS;
        if e > PERIOD_NS / 2 {
            e -= PERIOD_NS;
        }
        if e <= -PERIOD_NS / 2 {
            e += PERIOD_NS;
        }
        e
    }
}

struct Gains {
    window: usize,
    phase: f64,
    rate: f64,
    max_lines: f64,
    max_rate_step: f64,
}

pub struct FrameClockLock {
    pub name: &'static str,
    pub failed: bool,
    pub locked: bool,
    pub rate: f64,
    pub offset_ns: i64,
    pub window_phase_ns: i64,
    pub steps: i32,
    pub frames: i32,

    base_vts: u32,
    vts_lo: u32,
    max_lines: i32,
    line_ns: f64,
    tracking: bool,
    long_frame: bool,
    written_lines: i32,
    acc: f64,
    corr: f64,
    delay_lines: i32,
    advance_frames: i32,
    settle: i32,
    acq_min: i64,
    acq_n: i32,
    window: [i64; MAX_WINDOW],
    window_n: usize,
    windows: i32,
    gated: i32,
    have_prev: bool,
    prev_phase_lines: f64,
    lines_since_mid: i32,
    frames_since_mid: i32,
    lines_half: i32,
    frames_half: i32,
}

impl FrameClockLock {
    pub fn new(name: &'static str, mode: Mode, offset_ns: i64) -> Self {
        let vts_lo = mode.base_vts & 0xff;
        Self {
            name,
            failed: false,
            locked: false,
            rate: mode.rate,
            offset_ns,
            window_phase_ns: 0,
            steps: 0,
            frames: 0,
            base_vts: mode.base_vts,
            vts_lo,
            max_lines: (0xff - vts_lo) as i32,
            line_ns: mode.line_ns,
            tracking: false,
            long_frame: false,
            written_lines: 0,
            acc: 0.0,
            corr: 0.0,
            delay_lines: 0,
            advance_frames: 0,
            settle: 0,
            acq_min: 0,
            acq_n: 0,
            window: [0; MAX_WINDOW],
            window_n: 0,
            windows: 0,
            gated: 0,
            have_prev: false,
            prev_phase_lines: 0.0,
            lines_since_mid: 0,
            frames_since_mid: 0,
            lines_half: 0,
            frames_half: 0,
        }
    }

    pub fn delay(&mut self, ns: i64, skip: i32) {
        self.delay_lines = (ns as f64 / self.line_ns).round() as i32;
        self.settle = skip;
        self.acq_n = 0;
        self.steps += 1;
    }

    pub fn fail(&mut self, what: &str) {
        eprintln!("camd: frame clock: {} {what} write failed; lock disabled", self.name);
        self.failed = true;
    }

    fn gains(windows_done: i32) -> Gains {
        if windows_done < 3 {
            Gains { window: 8, phase: 0.6, rate: 0.6, max_lines: 40.0, max_rate_step: 2.0 }
        } else if windows_done < 13 {
            Gains { window: 20, phase: 0.5, rate: 0.4, max_lines: 12.0, max_rate_step: 0.15 }
        } else {
            Gains { window: MAX_WINDOW, phase: 0.3, rate: 0.2, max_lines: 4.0, max_rate_step: 0.03 }
        }
    }

    fn acquire(&mut self, phase_ns: i64) {
        if self.settle > 0 {
            self.settle -= 1;
            return;
        }
        self.acq_min = if self.acq_n == 0 { phase_ns } else { self.acq_min.min(phase_ns) };
        self.acq_n += 1;
        self.window_phase_ns = self.acq_min;
        if self.acq_n < 2 {
            return;
        }
        if self.acq_min.abs() <= TRACK_ENTER_NS {
            self.tracking = true;
            self.window_n = 0;
            self.windows = 0;
            self.gated = 0;
            self.have_prev = false;
            self.corr = 0.0;
            if !self.locked {
                self.locked = true;
                eprintln!(
                    "camd: frame clock: {} locked, phase {:.3} ms after {} frames, {} steps",
                    self.name,
                    self.acq_min as f64 / 1e6,
                    self.frames,
                    self.steps
                );
            }
            return;
        }
        if self.acq_n < 4 {
            return;
        }
        if self.acq_min > 0 && self.acq_min <= ADVANCE_MAX_NS {
            self.advance_frames = ((self.acq_min as f64) / (self.rate * self.line_ns))
                .round()
                .max(1.0) as i32;
            self.settle = self.advance_frames + 1;
            self.acq_n = 0;
            self.steps += 1;
            return;
        }
        let d = if self.acq_min < 0 { -self.acq_min } else { PERIOD_NS - self.acq_min };
        self.delay(d, 1);
    }

    fn track(&mut self, phase_ns: i64) {
        let g = Self::gains(self.windows);
        self.window[self.window_n] = phase_ns;
        self.window_n += 1;
        if self.window_n == g.window / 2 {
            self.lines_half = self.lines_since_mid;
            self.frames_half = self.frames_since_mid;
        }
        if self.window_n < g.window {
            return;
        }
        let slice = &mut self.window[..g.window];
        let k = g.window / 5;
        slice.select_nth_unstable(k);
        let m = slice[k];
        self.window_phase_ns = m;
        self.window_n = 0;
        self.windows += 1;
        if m.abs() > LOST_NS {
            eprintln!(
                "camd: frame clock: {} lost clock, phase {:.3} ms; acquiring again",
                self.name,
                m as f64 / 1e6
            );
            self.tracking = false;
            self.acq_n = 0;
            return;
        }
        let phase_lines = m as f64 / self.line_ns;
        if self.have_prev && self.frames_half > 0 {
            let rate_est = (self.lines_half as f64 - (phase_lines - self.prev_phase_lines))
                / self.frames_half as f64;
            let jump_ns = (self.rate - rate_est) * self.frames_half as f64 * self.line_ns;
            if self.windows > 3 && jump_ns.abs() > JUMP_GATE_NS && self.gated < 2 {
                self.gated += 1;
                self.corr = 0.0;
                return;
            }
            let step = (g.rate * (rate_est - self.rate)).clamp(-g.max_rate_step, g.max_rate_step);
            self.rate = (self.rate + step).clamp(0.5, 30.0);
        }
        self.gated = 0;
        self.have_prev = true;
        self.prev_phase_lines = phase_lines;
        self.lines_since_mid -= self.lines_half;
        self.frames_since_mid -= self.frames_half;
        let next_w = Self::gains(self.windows).window as f64;
        self.corr = -(g.phase * phase_lines).clamp(-g.max_lines, g.max_lines) / next_w;
    }

    pub fn on_frame(&mut self, have_phase: bool, phase_ns: i64, pending: &mut Vec<(u16, u16)>) {
        if self.failed {
            return;
        }
        self.frames += 1;
        if have_phase {
            if self.tracking {
                self.track(phase_ns);
            } else {
                self.acquire(phase_ns);
            }
        }
        let mut n = 0i32;
        if self.advance_frames > 0 {
            self.advance_frames -= 1;
        } else {
            self.acc += self.rate + self.corr;
            n = (self.acc.floor() as i32).clamp(0, self.max_lines);
            self.acc = (self.acc - n as f64).clamp(-2.0, 2.0);
            self.lines_since_mid += n;
        }
        self.frames_since_mid += 1;
        if self.delay_lines > 0 || self.long_frame {
            let vts = (self.base_vts as i32 + n + self.delay_lines) as u32;
            self.long_frame = self.delay_lines > 0;
            self.delay_lines = 0;
            pending.push((0x380e, ((vts >> 8) & 0xff) as u16));
            pending.push((0x380f, (vts & 0xff) as u16));
            self.written_lines = n;
        } else if n != self.written_lines {
            pending.push((0x380f, (self.vts_lo as i32 + n) as u16));
            self.written_lines = n;
        }
    }
}

pub struct FrameSync {
    pub enabled: bool,
    pub have_driver: bool,
    pub timed_out: bool,
    pub clock: FrameClock,
    pub cam: [FrameClockLock; 2], // 0 = road, 1 = wide
    pub driver: FrameClockLock,
    frames: i32,
    seen: [i32; 2],
    sof: [i64; 2],
}

impl FrameSync {
    pub const ROAD: usize = 0;
    pub const WIDE: usize = 1;
    pub const ACQUIRE_TIMEOUT_FRAMES: i32 = 160;
    const START_SAMPLES: i32 = 2;

    pub fn new(enabled: bool, have_driver: bool) -> Self {
        Self {
            enabled,
            have_driver,
            timed_out: false,
            clock: FrameClock::new(),
            cam: [
                FrameClockLock::new("road", ROAD_MODE, 0),
                FrameClockLock::new("wide", ROAD_MODE, 0),
            ],
            driver: FrameClockLock::new("driver", DRIVER_MODE, PERIOD_NS / 2),
            frames: 0,
            seen: [0; 2],
            sof: [0; 2],
        }
    }

    pub fn acquiring(&self) -> bool {
        if !self.enabled || self.timed_out || self.cam[Self::ROAD].failed || self.cam[Self::WIDE].failed {
            return false;
        }
        let driver_ready = !self.have_driver || self.driver.locked || self.driver.failed;
        !(self.cam[Self::ROAD].locked && self.cam[Self::WIDE].locked && driver_ready)
    }

    pub fn on_frame(&mut self, which: usize, sof_raw_ns: i64, pending: &mut Vec<(u16, u16)>) {
        if !self.enabled {
            return;
        }
        self.frames += 1;
        let started = self.clock.started();
        if !started {
            self.sof[which] = if self.seen[which] > 0 {
                (self.sof[which] + PERIOD_NS).min(sof_raw_ns)
            } else {
                sof_raw_ns
            };
            self.seen[which] += 1;
            if self.seen[Self::ROAD] >= Self::START_SAMPLES && self.seen[Self::WIDE] >= Self::START_SAMPLES {
                let mut d = (self.sof[Self::ROAD] - self.sof[Self::WIDE]) % PERIOD_NS;
                if d > PERIOD_NS / 2 {
                    d -= PERIOD_NS;
                }
                if d <= -PERIOD_NS / 2 {
                    d += PERIOD_NS;
                }
                let later = if d >= 0 { Self::ROAD } else { Self::WIDE };
                self.clock.t0 = self.sof[later];
                let skip = if 1 - later == which { 1 } else { 2 };
                self.cam[1 - later].delay(d.abs(), skip);
                eprintln!(
                    "camd: frame clock started on {} camera; road minus wide {:.3} ms",
                    if later == Self::ROAD { "road" } else { "wide" },
                    d as f64 / 1e6
                );
            }
        }
        let phase = if started { self.clock.phase(sof_raw_ns) } else { 0 };
        self.cam[which].on_frame(started, phase, pending);
        if !self.timed_out && self.acquiring() && self.frames >= 2 * Self::ACQUIRE_TIMEOUT_FRAMES {
            self.timed_out = true;
            eprintln!("camd: frame clock lock timed out; publishing unlocked");
        }
    }

    pub fn on_driver_frame(&mut self, sof_raw_ns: i64, pending: &mut Vec<(u16, u16)>) -> i64 {
        if !self.enabled || !self.have_driver {
            return 0;
        }
        let started = self.clock.started();
        let phase = if started {
            self.clock.phase(sof_raw_ns - self.driver.offset_ns)
        } else {
            0
        };
        self.driver.on_frame(started, phase, pending);
        phase
    }
}
