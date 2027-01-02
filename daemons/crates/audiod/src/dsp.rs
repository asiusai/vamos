//! Asius v0 speaker DSP shaping (`shape_v0_speech`, `shape_v0_sound`) and
//! 8 kHz-capped A-weighted microphone SPL estimator matching `v0/micd.py` and `v0/sound_shaping.py`.

use std::f64::consts::PI;

pub const SAMPLE_RATE: f64 = 48_000.0;
const V0_HPF_HZ: f64 = 800.0;
const V0_PRESENCE_HZ: f64 = 1450.0;
const V0_PRESENCE_DB: f64 = 4.0;
const V0_PRESENCE_Q: f64 = 0.9;
const V0_CHIME_DRIVE: f64 = 2.5;
const V0_CHIME_KNEE: f64 = 0.55;
const V0_CHIME_PEAK: f64 = 0.95;
const V0_SPEECH_PEAK: f64 = 0.85;
const V0_ENV_SIGMA_S: f64 = 0.008;

pub const MIC_FFT_SAMPLES: usize = 4800;
const REFERENCE_SPL: f64 = 2e-5;

#[derive(Clone, Copy)]
struct Biquad {
    b0: f64,
    b1: f64,
    b2: f64,
    a1: f64,
    a2: f64,
}

impl Biquad {
    fn hpf_800() -> Self {
        let w0 = 2.0 * PI * V0_HPF_HZ / SAMPLE_RATE;
        let (sw, cw) = w0.sin_cos();
        let alpha = sw / 2.0f64.sqrt();
        let a0 = 1.0 + alpha;
        Self {
            b0: (1.0 + cw) / (2.0 * a0),
            b1: -(1.0 + cw) / a0,
            b2: (1.0 + cw) / (2.0 * a0),
            a1: -2.0 * cw / a0,
            a2: (1.0 - alpha) / a0,
        }
    }

    fn presence_1450() -> Self {
        let amp = 10.0f64.powf(V0_PRESENCE_DB / 40.0);
        let wp = 2.0 * PI * V0_PRESENCE_HZ / SAMPLE_RATE;
        let (swp, cwp) = wp.sin_cos();
        let alphap = swp / (2.0 * V0_PRESENCE_Q);
        let ap0 = 1.0 + alphap / amp;
        Self {
            b0: (1.0 + alphap * amp) / ap0,
            b1: -2.0 * cwp / ap0,
            b2: (1.0 - alphap * amp) / ap0,
            a1: -2.0 * cwp / ap0,
            a2: (1.0 - alphap / amp) / ap0,
        }
    }

    fn apply_in_place(&self, data: &mut [f64]) {
        let (mut z1, mut z2) = (0.0, 0.0);
        for x in data.iter_mut() {
            let inp = *x;
            let y = self.b0 * inp + z1;
            z1 = self.b1 * inp - self.a1 * y + z2;
            z2 = self.b2 * inp - self.a2 * y;
            *x = y;
        }
    }
}

/// 800 Hz HPF + 0.85 peak cap for pairing and voice speech (matches `speech.py` and `sound_shaping.py`).
pub fn shape_v0_speech(samples: &[f32]) -> Vec<f32> {
    if samples.is_empty() {
        return Vec::new();
    }
    let mut y: Vec<f64> = samples.iter().map(|&s| s as f64).collect();
    Biquad::hpf_800().apply_in_place(&mut y);
    let peak = y.iter().fold(0.0f64, |m, &v| m.max(v.abs()));
    let scale = if peak > V0_SPEECH_PEAK {
        V0_SPEECH_PEAK / peak
    } else {
        1.0
    };
    y.into_iter()
        .map(|v| (v * scale).clamp(-V0_SPEECH_PEAK, V0_SPEECH_PEAK) as f32)
        .collect()
}

/// Shape non-siren chimes (800 Hz HPF + 1450 Hz +4 dB boost + smooth 8 ms envelope leveling).
/// Pure high-frequency sirens (< 1% energy below 800 Hz) pass through untouched at full loudness.
pub fn shape_v0_sound(samples: &[f32]) -> Vec<f32> {
    if samples.is_empty() {
        return Vec::new();
    }
    let x: Vec<f64> = samples.iter().map(|&s| s as f64).collect();

    // Match sound_shaping.py exactly: check FFT energy strictly below 800 Hz.
    let nfft = (x.len().min(8192)).next_power_of_two().max(256);
    let mut re = vec![0.0f64; nfft];
    let mut im = vec![0.0f64; nfft];
    let n_check = x.len().min(nfft);
    re[..n_check].copy_from_slice(&x[..n_check]);
    fft_radix2(&mut re, &mut im);
    let bins = nfft / 2 + 1;
    let mut total_e = 0.0f64;
    let mut low_e = 0.0f64;
    for k in 0..bins {
        let p = re[k] * re[k] + im[k] * im[k];
        let w = if k == 0 || k == bins - 1 { 1.0 } else { 2.0 };
        total_e += w * p;
        let f = (k as f64) * SAMPLE_RATE / (nfft as f64);
        if f < V0_HPF_HZ {
            low_e += w * p;
        }
    }
    if (low_e / (total_e + 1e-12)) < 0.01 {
        return samples.iter().map(|&s| s.clamp(-0.99, 0.99)).collect();
    }

    let mut high = x;
    Biquad::hpf_800().apply_in_place(&mut high);

    // Apply 1450 Hz presence boost on top of 800 Hz HPF
    Biquad::presence_1450().apply_in_place(&mut high);
    for v in &mut high {
        *v *= V0_CHIME_DRIVE;
    }

    // Smooth ~8 ms zero-phase envelope estimate (forward-backward single-pole on |y|*sqrt(2))
    let alpha = 1.0 - (-1.0 / (SAMPLE_RATE * V0_ENV_SIGMA_S)).exp();
    let mut env = vec![0.0f64; high.len()];
    let mut s = 0.0;
    for (i, &v) in high.iter().enumerate() {
        let mag = v.abs() * std::f64::consts::SQRT_2;
        s += alpha * (mag - s);
        env[i] = s;
    }
    s = 0.0;
    for i in (0..high.len()).rev() {
        s += alpha * (env[i] - s);
        env[i] = s;
    }

    for (v, &e) in high.iter_mut().zip(env.iter()) {
        if e > V0_CHIME_KNEE {
            let over = e - V0_CHIME_KNEE;
            let headroom = V0_CHIME_PEAK - V0_CHIME_KNEE;
            let target = V0_CHIME_KNEE + headroom * (over / headroom).tanh();
            *v *= target / e.max(1e-6);
        }
    }

    let peak = high.iter().fold(0.0f64, |m, &v| m.max(v.abs()));
    let scale = if peak > V0_CHIME_PEAK {
        V0_CHIME_PEAK / peak
    } else {
        1.0
    };
    high.into_iter()
        .map(|v| (v * scale).clamp(-0.99, 0.99) as f32)
        .collect()
}

/// Fast radix-2 Cooley-Tukey FFT on a power-of-two buffer (zero external dependencies).
fn fft_radix2(re: &mut [f64], im: &mut [f64]) {
    let n = re.len();
    debug_assert!(n.is_power_of_two() && im.len() == n);

    let mut j = 0usize;
    for i in 1..n {
        let mut bit = n >> 1;
        while (j & bit) != 0 {
            j ^= bit;
            bit >>= 1;
        }
        j ^= bit;
        if i < j {
            re.swap(i, j);
            im.swap(i, j);
        }
    }

    let mut len = 2;
    while len <= n {
        let ang = -2.0 * PI / (len as f64);
        let (wlen_im, wlen_re) = ang.sin_cos();
        let half = len / 2;
        for i in (0..n).step_by(len) {
            let (mut w_re, mut w_im) = (1.0, 0.0);
            for k in 0..half {
                let u_re = re[i + k];
                let u_im = im[i + k];
                let v_re = re[i + k + half] * w_re - im[i + k + half] * w_im;
                let v_im = re[i + k + half] * w_im + im[i + k + half] * w_re;
                re[i + k] = u_re + v_re;
                im[i + k] = u_im + v_im;
                re[i + k + half] = u_re - v_re;
                im[i + k + half] = u_im - v_im;
                let next_re = w_re * wlen_re - w_im * wlen_im;
                let next_im = w_re * wlen_im + w_im * wlen_re;
                w_re = next_re;
                w_im = next_im;
            }
        }
        len <<= 1;
    }
}

/// Reusable 8 kHz-capped A-weighted SPL calculator matching `v0/micd.py` within < 0.05 dB.
/// Zero-pads the 4800-sample Hanning window to 8192 for O(N log N) radix-2 FFT with zero allocs.
pub struct SplAnalyzer {
    nfft: usize,
    hanning: Vec<f64>,
    a_weight: Vec<f64>,
    re: Vec<f64>,
    im: Vec<f64>,
}

impl SplAnalyzer {
    pub fn new() -> Self {
        let nfft = 8192usize;
        let hanning: Vec<f64> = (0..MIC_FFT_SAMPLES)
            .map(|i| 0.5 - 0.5 * (2.0 * PI * i as f64 / (MIC_FFT_SAMPLES - 1) as f64).cos())
            .collect();

        let bins = nfft / 2 + 1;
        let mut weights = vec![0.0f64; bins];
        let mut max_w = 0.0f64;
        for (k, w) in weights.iter_mut().enumerate() {
            let f = (k as f64) * SAMPLE_RATE / (nfft as f64);
            if f > 8000.0 || f == 0.0 {
                *w = 0.0;
                continue;
            }
            let f2 = f * f;
            let num = (12194.0 * 12194.0) * f2 * f2;
            let den = (f2 + 20.6 * 20.6)
                * (f2 + 12194.0 * 12194.0)
                * ((f2 + 107.7 * 107.7) * (f2 + 737.9 * 737.9)).sqrt();
            *w = num / den;
            if *w > max_w {
                max_w = *w;
            }
        }
        if max_w > 0.0 {
            for w in &mut weights {
                *w /= max_w;
            }
        }

        Self {
            nfft,
            hanning,
            a_weight: weights,
            re: vec![0.0; nfft],
            im: vec![0.0; nfft],
        }
    }

    /// Returns `(unweighted_pressure, weighted_pressure, weighted_db)` matching `v0/micd.py`.
    pub fn analyze(&mut self, samples: &[f32]) -> (f32, f32, f32) {
        let n = samples.len().min(MIC_FFT_SAMPLES);
        if n == 0 {
            return (0.0, 0.0, 0.0);
        }
        let mut sq_sum = 0.0f64;
        for i in 0..n {
            let s = samples[i] as f64;
            sq_sum += s * s;
            self.re[i] = s * self.hanning[i];
            self.im[i] = 0.0;
        }
        for i in n..self.nfft {
            self.re[i] = 0.0;
            self.im[i] = 0.0;
        }
        let unweighted = (sq_sum / (n as f64)).sqrt();

        fft_radix2(&mut self.re, &mut self.im);

        // Parseval normalization accounting for zero-padding: scale by 1 / (n * nfft)
        let bins = self.nfft / 2 + 1;
        let mut energy = 0.0f64;
        for k in 0..bins {
            let w = self.a_weight[k];
            if w == 0.0 {
                continue;
            }
            let p = (self.re[k] * self.re[k] + self.im[k] * self.im[k]) * (w * w);
            if k == 0 || k == bins - 1 {
                energy += p;
            } else {
                energy += 2.0 * p;
            }
        }
        let weighted = (energy / ((n as f64) * (self.nfft as f64))).sqrt();
        let db = if weighted > 0.0 {
            20.0 * (weighted / REFERENCE_SPL).log10()
        } else {
            0.0
        };
        (unweighted as f32, weighted as f32, db as f32)
    }
}

/// Parse a mono or stereo 16-bit PCM WAV file into f32 samples (resampling linearly if rate != 48 kHz).
pub fn load_wav_f32(bytes: &[u8]) -> Result<Vec<f32>, &'static str> {
    if bytes.len() < 44 || &bytes[0..4] != b"RIFF" || &bytes[8..12] != b"WAVE" {
        return Err("not a RIFF/WAVE file");
    }
    let mut pos = 12usize;
    let mut channels = 1u16;
    let mut sample_rate = 48_000u32;
    let mut bits_per_sample = 16u16;
    let mut pcm_data: Option<&[u8]> = None;

    while pos + 8 <= bytes.len() {
        let id = &bytes[pos..pos + 4];
        let size = u32::from_le_bytes([
            bytes[pos + 4],
            bytes[pos + 5],
            bytes[pos + 6],
            bytes[pos + 7],
        ]) as usize;
        pos += 8;
        if pos + size > bytes.len() {
            break;
        }
        if id == b"fmt " && size >= 16 {
            let fmt = u16::from_le_bytes([bytes[pos], bytes[pos + 1]]);
            if fmt != 1 {
                return Err("only uncompressed PCM WAV supported");
            }
            channels = u16::from_le_bytes([bytes[pos + 2], bytes[pos + 3]]);
            sample_rate = u32::from_le_bytes([
                bytes[pos + 4],
                bytes[pos + 5],
                bytes[pos + 6],
                bytes[pos + 7],
            ]);
            bits_per_sample = u16::from_le_bytes([bytes[pos + 14], bytes[pos + 15]]);
        } else if id == b"data" {
            pcm_data = Some(&bytes[pos..pos + size]);
        }
        pos += size + (size & 1);
    }

    let data = pcm_data.ok_or("missing data chunk")?;
    if bits_per_sample != 16 || channels == 0 {
        return Err("unsupported WAV format");
    }
    let stride = channels as usize * 2;
    let frames = data.len() / stride;
    let mut mono = Vec::with_capacity(frames);
    for f in 0..frames {
        let off = f * stride;
        let s = i16::from_le_bytes([data[off], data[off + 1]]);
        mono.push(s as f32 / 32768.0);
    }

    if sample_rate == 48_000 || sample_rate == 0 {
        return Ok(mono);
    }
    // Linear resample to 48 kHz
    let out_len = ((mono.len() as u64 * 48_000) / sample_rate as u64) as usize;
    let mut out = Vec::with_capacity(out_len);
    for i in 0..out_len {
        let src_pos = (i as f64) * (sample_rate as f64) / 48_000.0;
        let idx = src_pos as usize;
        let frac = (src_pos - idx as f64) as f32;
        let a = mono.get(idx).copied().unwrap_or(0.0);
        let b = mono.get(idx + 1).copied().unwrap_or(a);
        out.push(a + (b - a) * frac);
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn spl_analyzer_rejects_ultrasonic_and_measures_1khz() {
        let mut an = SplAnalyzer::new();
        // 1 kHz sine at 0.1 amplitude -> RMS = 0.07071 -> ~71 dB (with Hanning window factor ~0.612 -> ~66.7 dB)
        let s1k: Vec<f32> = (0..MIC_FFT_SAMPLES)
            .map(|i| 0.1 * (2.0 * PI * 1000.0 * i as f64 / SAMPLE_RATE).sin() as f32)
            .collect();
        let (unw, w, db) = an.analyze(&s1k);
        assert!((unw - 0.07071).abs() < 0.001);
        assert!(w > 0.035 && db > 64.0 && db < 72.0, "1kHz db={db}");

        // 15 kHz ultrasonic switching tone must be rejected (> 8 kHz cap)
        let s15k: Vec<f32> = (0..MIC_FFT_SAMPLES)
            .map(|i| 0.5 * (2.0 * PI * 15000.0 * i as f64 / SAMPLE_RATE).sin() as f32)
            .collect();
        let (_, w15, _) = an.analyze(&s15k);
        assert!(w15 < 1e-4, "ultrasonic leaked: {w15}");
    }

    #[test]
    fn siren_bypasses_chime_shaper_and_speech_caps_peak() {
        // Pure 2 kHz siren: <1% energy below 800 Hz -> untouched
        let siren: Vec<f32> = (0..4800)
            .map(|i| 0.9 * (2.0 * PI * 2000.0 * i as f64 / SAMPLE_RATE).sin() as f32)
            .collect();
        let shaped = shape_v0_sound(&siren);
        assert!((shaped[100] - siren[100]).abs() < 1e-5);

        // Loud 1 kHz speech gets capped at 0.85
        let loud: Vec<f32> = (0..4800)
            .map(|i| 1.0 * (2.0 * PI * 1000.0 * i as f64 / SAMPLE_RATE).sin() as f32)
            .collect();
        let sp = shape_v0_speech(&loud);
        let peak = sp.iter().fold(0.0f32, |m, &v| m.max(v.abs()));
        assert!(peak <= 0.851, "speech peak={peak}");
    }
}
