//! Auto-exposure policy and 4-way unrolled ARM64-friendly luminance median histogram.

use crate::os04c10::{
    exposure_score, ANALOG_GAINS, ANALOG_GAIN_MAX_IDX, ANALOG_GAIN_MIN_IDX, ANALOG_GAIN_REC_IDX,
    DC_GAIN_FACTOR, DC_GAIN_MAX_WEIGHT, DC_GAIN_MIN_WEIGHT, DC_GAIN_OFF_GREY, DC_GAIN_ON_GREY,
    EXPOSURE_TIME_MIN, TARGET_GREY_FACTOR,
};

#[derive(Clone, Copy, Default)]
pub struct Rect {
    pub x: usize,
    pub y: usize,
    pub w: usize,
    pub h: usize,
}

pub fn get_exposure_rect(cam_num: usize, fl_pix: f32, width: usize, height: usize) -> Rect {
    // Metering targets in the 1208-row reference image: wide(0), road(1), driver(2)
    const TARGETS: [(i32, i32, i32, f32); 3] = [
        (400, 1734, 524, 567.0),
        (160, 1734, 986, 2648.0),
        (242, 1736, 906, 567.0),
    ];
    let (top, tw, th, tfl) = TARGETS[cam_num.min(2)];
    let scale = fl_pix / tfl;
    let half_w = (scale * tw as f32 / 2.0) as i32;
    let above_center = (scale * (1208 / 2 - top) as f32) as i32;
    let w_i = width as i32;
    let h_i = height as i32;
    let x = (w_i / 2 - half_w).max(0) as usize;
    let y = (h_i / 2 - above_center).max(0) as usize;
    let rw = ((scale * tw as f32) as i32).min(w_i / 2 + half_w).max(0) as usize;
    let rh = ((scale * th as f32) as i32).min(h_i / 2 + above_center).max(0) as usize;
    Rect {
        x,
        y,
        w: rw.min(width.saturating_sub(x)),
        h: rh.min(height.saturating_sub(y)),
    }
}

/// 4-way unrolled luminance median histogram matching `camera_v0.cc::calculate_exposure_value_fast`.
pub fn calculate_exposure_value_fast(
    pix: &[u8],
    stride: usize,
    ae: Rect,
    x_skip: usize,
    y_skip: usize,
) -> f32 {
    if ae.w == 0 || ae.h == 0 || x_skip == 0 || y_skip == 0 {
        return 0.0;
    }
    let mut h0 = [0u32; 256];
    let mut h1 = [0u32; 256];
    let mut h2 = [0u32; 256];
    let mut h3 = [0u32; 256];

    let y_end = ae.y + ae.h;
    let x_end = ae.x + ae.w;
    let n_rows = (ae.h + y_skip - 1) / y_skip;
    let n_cols = (ae.w + x_skip - 1) / x_skip;
    let lum_total = (n_rows * n_cols) as u32;

    if x_skip == 2 {
        let base = pix.as_ptr();
        assert!(y_end <= pix.len() / stride && x_end <= stride);
        let mut y = ae.y;
        while y < y_end {
            let row = unsafe { base.add(y * stride) };
            let mut x = ae.x;
            while x + 7 < x_end {
                let w = unsafe { row.add(x).cast::<u64>().read_unaligned() };
                unsafe {
                    *h0.get_unchecked_mut((w & 0xff) as usize) += 1;
                    *h1.get_unchecked_mut(((w >> 16) & 0xff) as usize) += 1;
                    *h2.get_unchecked_mut(((w >> 32) & 0xff) as usize) += 1;
                    *h3.get_unchecked_mut(((w >> 48) & 0xff) as usize) += 1;
                }
                x += 8;
            }
            while x < x_end {
                unsafe {
                    *h0.get_unchecked_mut(*row.add(x) as usize) += 1;
                }
                x += 2;
            }
            y += y_skip;
        }
    } else {
        let step4 = x_skip * 4;
        let mut y = ae.y;
        while y < y_end {
            let row_off = y * stride;
            let row = &pix[row_off..row_off + x_end];
            let mut x = ae.x;
            while x + x_skip * 3 < x_end {
                h0[row[x] as usize] += 1;
                h1[row[x + x_skip] as usize] += 1;
                h2[row[x + x_skip * 2] as usize] += 1;
                h3[row[x + x_skip * 3] as usize] += 1;
                x += step4;
            }
            while x < x_end {
                h0[row[x] as usize] += 1;
                x += x_skip;
            }
            y += y_skip;
        }
    }

    for i in 0..256 {
        h0[i] += h1[i] + h2[i] + h3[i];
    }

    let half = lum_total / 2;
    let mut lum_cur = 0u32;
    let mut lum_med = 0i32;
    for i in (0..256).rev() {
        lum_cur += h0[i];
        if lum_cur >= half {
            lum_med = i as i32;
            break;
        }
    }
    lum_med as f32 / 256.0
}

pub struct AutoExposure {
    pub cam_num: usize,
    pub exposure_time: i32,
    pub exposure_time_max: i32,
    pub ev_scale: f32,
    pub min_ev: f32,
    pub max_ev: f32,
    pub dc_gain_enabled: bool,
    pub dc_gain_weight: i32,
    pub gain_idx: usize,
    pub cur_ev: [f32; 3],
    pub measured_grey_fraction: f32,
    pub target_grey_fraction: f32,
}

impl AutoExposure {
    pub fn new(cam_num: usize, exposure_time_max: i32, ev_scale: f32) -> Self {
        let min_ev = EXPOSURE_TIME_MIN as f32 * ANALOG_GAINS[ANALOG_GAIN_MIN_IDX];
        let max_ev = exposure_time_max as f32 * DC_GAIN_FACTOR * ANALOG_GAINS[ANALOG_GAIN_MAX_IDX];
        let dc_gain_weight = DC_GAIN_MIN_WEIGHT;
        let gain_idx = ANALOG_GAIN_REC_IDX;
        let exposure_time = 200;
        let gain_factor = 1.0 + dc_gain_weight as f32 * (DC_GAIN_FACTOR - 1.0) / DC_GAIN_MAX_WEIGHT as f32;
        let init_ev = gain_factor * ANALOG_GAINS[gain_idx] * exposure_time as f32;
        Self {
            cam_num,
            exposure_time,
            exposure_time_max,
            ev_scale,
            min_ev,
            max_ev,
            dc_gain_enabled: false,
            dc_gain_weight,
            gain_idx,
            cur_ev: [init_ev; 3],
            measured_grey_fraction: 0.0,
            target_grey_fraction: 0.125,
        }
    }

    pub fn gain_factor(&self) -> f32 {
        1.0 + self.dc_gain_weight as f32 * (DC_GAIN_FACTOR - 1.0) / DC_GAIN_MAX_WEIGHT as f32
    }

    pub fn total_gain(&self) -> f32 {
        ANALOG_GAINS[self.gain_idx] * self.gain_factor()
    }

    pub fn exposure_val_percent(&self, frame_id: u32) -> f32 {
        let ev = self.cur_ev[(frame_id as usize) % 3];
        ((ev - self.min_ev) / (self.max_ev - self.min_ev)).clamp(0.0, 1.0) * 100.0
    }

    /// Returns true if exposure_time or gain_idx changed.
    pub fn update(&mut self, grey_frac: f32, frame_id: u32) -> bool {
        const TARGET_GREY_MINS: [f32; 3] = [0.1, 0.1, 0.125];
        let old_t = self.exposure_time;
        let old_g = self.gain_idx;

        let grey = grey_frac.max(1.0 / 256.0);
        let dt = 0.05f32;
        let k_grey = (dt / 10.0) / (1.0 + dt / 10.0);
        let k_ev = (dt / 0.05) / (1.0 + dt / 0.05);

        let prev_idx = (frame_id.wrapping_sub(1) as usize) % 3;
        let cur_ev_ = self.cur_ev[prev_idx] * self.ev_scale;

        let new_target_grey = (0.4
            - 0.3 * (1.0 + TARGET_GREY_FACTOR * cur_ev_).log2() / 6000.0f32.log2())
        .clamp(TARGET_GREY_MINS[self.cam_num.min(2)], 0.4);
        let target_grey = (1.0 - k_grey) * self.target_grey_fraction + k_grey * new_target_grey;

        let mut desired_ev =
            (cur_ev_ / self.ev_scale * target_grey / grey).clamp(self.min_ev, self.max_ev);
        let k = (1.0 - k_ev) / 3.0;
        desired_ev = k * self.cur_ev[0] + k * self.cur_ev[1] + k * self.cur_ev[2] + k_ev * desired_ev;

        let mut enable_dc = self.dc_gain_enabled;
        if !enable_dc && target_grey < DC_GAIN_ON_GREY {
            enable_dc = true;
            self.dc_gain_weight = DC_GAIN_MIN_WEIGHT;
        } else if enable_dc && target_grey > DC_GAIN_OFF_GREY {
            enable_dc = false;
            self.dc_gain_weight = DC_GAIN_MAX_WEIGHT;
        }
        if enable_dc && self.dc_gain_weight < DC_GAIN_MAX_WEIGHT {
            self.dc_gain_weight += 1;
        }
        if !enable_dc && self.dc_gain_weight > DC_GAIN_MIN_WEIGHT {
            self.dc_gain_weight -= 1;
        }

        let gf = self.gain_factor();
        let mut best_score = 1e9f32;
        let mut best_g = self.gain_idx;
        let mut best_t = self.exposure_time;
        let min_g = self.gain_idx.saturating_sub(1).max(ANALOG_GAIN_MIN_IDX);
        let max_g = (self.gain_idx + 1).min(ANALOG_GAIN_MAX_IDX);
        for g in min_g..=max_g {
            let gain = ANALOG_GAINS[g] * gf;
            let t = ((desired_ev / gain).round() as i32).clamp(EXPOSURE_TIME_MIN, self.exposure_time_max);
            if g < ANALOG_GAIN_REC_IDX && t > 20 && g < self.gain_idx {
                continue;
            }
            let score = exposure_score(desired_ev, t, g, gain, self.gain_idx);
            if score < best_score {
                best_score = score;
                best_g = g;
                best_t = t;
            }
        }

        self.measured_grey_fraction = grey;
        self.target_grey_fraction = target_grey;
        self.gain_idx = best_g;
        self.exposure_time = best_t;
        self.dc_gain_enabled = enable_dc;
        self.cur_ev[(frame_id as usize) % 3] = best_t as f32 * self.total_gain();

        self.exposure_time != old_t || self.gain_idx != old_g
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fast_histogram_matches_constant_frame() {
        let stride = 1408;
        let mut img = vec![100u8; stride * 760];
        for r in 0..760 {
            for c in 0..1344 {
                img[r * stride + c] = if c % 4 == 0 { 80 } else { 120 };
            }
        }
        let rect = get_exposure_rect(1, 8.0 / 0.002 / 2.0, 1344, 760);
        let med = calculate_exposure_value_fast(&img, stride, rect, 2, 2);
        assert!((med - 120.0 / 256.0).abs() < 0.02);
    }
}
