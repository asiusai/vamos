//! `audiod`: VamOS exclusive ALSA playback priority mixer + 8 kHz A-weighted mic SPL daemon.
//!
//! Replaces `/etc/sv/sound`, `vamosd/speech.py` `aplay` forks, `v0/sound_shaping.py`, and
//! `v0/micd.py`. Opens `/dev/snd/pcmC0D0p` and `/dev/snd/pcmC0D2c` strictly on demand so the
//! Qualcomm ADSP returns to 100% idle sleep (`LPASS_HW_DCODEC=0`, `LPASS_HW_MACRO=0`).

mod alsa;
mod dsp;

use std::collections::HashMap;
use std::fs;
use std::io;
use std::os::fd::AsRawFd;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::Duration;

use vamos_ipc::clock::monotonic_ms;
use vamos_ipc::socket::bind_unix_listener;
use vamos_ipc::{read_frame, write_frame};

use crate::alsa::{AlsaPcm, CAPTURE_DEV, PLAYBACK_DEV};
use crate::dsp::{load_wav_f32, shape_v0_sound, shape_v0_speech, SplAnalyzer, MIC_FFT_SAMPLES};

const DEFAULT_SOCKET: &str = "/run/vamos/audiod.sock";

// Opcodes
pub const OP_PLAY_WAV: u16 = 0x0001; // [prio:u8][shape:u8][loop:u8][vol_f32][utf8_path...] -> [stream_id:u32]
pub const OP_PLAY_PCM: u16 = 0x0002; // [prio:u8][shape:u8][loop:u8][vol_f32][f32_le samples...] -> [stream_id:u32]
pub const OP_STOP: u16 = 0x0003; // [stream_id:u32] (0 = stop all of prio <= flags)
pub const OP_GET_SPL: u16 = 0x0004; // -> SplReply (32 bytes)
pub const OP_SUB_MIC: u16 = 0x0005; // keeps connection open streaming MicFrame packets (SPL + 2400 i16)
pub const OP_PLAY_PAIRING: u16 = 0x0006; // [comma-separated pairing clip names] -> plays via PRIO_SPEECH
pub const OP_SET_VOL: u16 = 0x0007; // [stream_id:u32][vol:f32] -> updates active clip volume smoothly

pub const STOP_AT_LOOP_END: u16 = 0x0100;

pub const PRIO_SPEECH: u8 = 1;
pub const PRIO_ALERT: u8 = 2;
pub const PRIO_CRITICAL: u8 = 3;

pub const SHAPE_NONE: u8 = 0;
pub const SHAPE_SPEECH: u8 = 1;
pub const SHAPE_CHIME: u8 = 2;

const PLAYBACK_PERIOD_FRAMES: usize = 1920; // 40 ms @ 48 kHz
const PLAYBACK_IDLE_CLOSE_MS: f64 = 400.0;
const CAPTURE_PERIOD_FRAMES: usize = 2400; // 50 ms @ 48 kHz (matches v0/micd.py)

// v0 auto-volume curve (matching leds.md & v0/soundd.py)
const AMBIENT_DB: f32 = 19.0;
const DB_SCALE: f32 = 30.0;
const VOLUME_BASE: f32 = 5.0;
const MIN_VOLUME: f32 = 0.1;
const MAX_VOLUME: f32 = 1.0;

#[repr(C)]
#[derive(Debug, Clone, Copy, Default)]
struct SplReply {
    sample_mono_ms: u64,
    sound_pressure: f32,
    sound_pressure_weighted: f32,
    sound_pressure_weighted_db: f32,
    auto_volume: f32,
    playing: u8,
    mic_active: u8,
    _pad: [u8; 6],
}

const _: () = assert!(std::mem::size_of::<SplReply>() == 32);

impl SplReply {
    fn to_bytes(&self) -> [u8; std::mem::size_of::<Self>()] {
        unsafe { std::mem::transmute_copy(self) }
    }
}

struct ActiveClip {
    id: u32,
    priority: u8,
    volume: f32, // < 0 means use dynamic auto-volume
    looping: bool,
    samples: Vec<f32>,
    cursor: usize,
}

struct MixerState {
    next_id: u32,
    clips: Vec<ActiveClip>,
    wav_cache: HashMap<(String, u8), Vec<f32>>,
    last_playing_ms: f64,
    playing_now: bool,
    spl: SplReply,
    filtered_db: f32,
    filtered_init: bool,
}

impl MixerState {
    fn calc_auto_volume(weighted_db: f32) -> f32 {
        let v = ((weighted_db - AMBIENT_DB) / DB_SCALE) * (MAX_VOLUME - MIN_VOLUME) + MIN_VOLUME;
        VOLUME_BASE.powf(v.clamp(MIN_VOLUME, MAX_VOLUME) - 1.0)
    }

    fn push_clip(&mut self, prio: u8, vol: f32, looping: bool, samples: Vec<f32>) -> u32 {
        if prio >= PRIO_CRITICAL {
            // Critical alerts stop speech and replace any previous alert immediately (leds.md)
            self.clips.clear();
        } else if prio == PRIO_ALERT {
            // Replace previous non-critical alert so alerts never overlap
            self.clips.retain(|c| c.priority != PRIO_ALERT);
        } else if prio == PRIO_SPEECH {
            // Replace previous speech clip
            self.clips.retain(|c| c.priority != PRIO_SPEECH);
        }
        self.next_id = self.next_id.wrapping_add(1).max(1);
        let id = self.next_id;
        self.clips.push(ActiveClip {
            id,
            priority: prio,
            volume: vol,
            looping,
            samples,
            cursor: 0,
        });
        id
    }
}

static MIXER_DONE: AtomicBool = AtomicBool::new(false);

/// Configure Dragon ALSA mixer controls once at daemon startup (replaces `sound_init.sh`).
fn init_alsa_mixer() {
    for _ in 0..300 {
        if STOP.load(Ordering::Relaxed) {
            return;
        }
        if Path::new("/dev/snd/controlC0").exists() {
            break;
        }
        thread::sleep(Duration::from_millis(50));
    }
    if !Path::new("/dev/snd/controlC0").exists() {
        return;
    }
    let output = fs::read_to_string("/data/vamos/audio-output").unwrap_or_default();
    let use_aux = output.trim() == "aux";
    let script = if use_aux {
        concat!(
            "cset name=\"PRIMARY_MI2S_RX Audio Mixer MultiMedia1\" 0\n",
            "cset name=\"RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1\" 1\n",
            "cset name=\"HPHL_RDAC Switch\" 1\n",
            "cset name=\"HPHR_RDAC Switch\" 1\n",
            "cset name=\"HPHL Switch\" 1\n",
            "cset name=\"HPHR Switch\" 1\n",
            "cset name=\"HPHR_COMP Switch\" 0\n",
            "cset name=\"HPHL_COMP Switch\" 0\n",
            "cset name=\"CLSH Switch\" 1\n",
            "cset name=\"LO Switch\" 1\n",
            "cset name=\"RX HPH Mode\" CLS_H_LOHIFI\n",
            "cset name=\"RX_HPH PWR Mode\" LOHIFI\n",
            "cset name=\"RX_MACRO RX0 MUX\" AIF1_PB\n",
            "cset name=\"RX_MACRO RX1 MUX\" AIF1_PB\n",
            "cset name=\"RX INT0_1 MIX1 INP0\" RX0\n",
            "cset name=\"RX INT1_1 MIX1 INP0\" RX1\n",
            "cset name=\"RX INT0 DEM MUX\" CLSH_DSM_OUT\n",
            "cset name=\"RX INT1 DEM MUX\" CLSH_DSM_OUT\n",
            "cset name=\"MultiMedia3 Mixer PRIMARY_MI2S_TX\" 1\n",
        )
    } else {
        concat!(
            "cset name=\"RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1\" 0\n",
            "cset name=\"PRIMARY_MI2S_RX Audio Mixer MultiMedia1\" 1\n",
            "cset name=\"MultiMedia3 Mixer PRIMARY_MI2S_TX\" 1\n",
        )
    };
    if let Ok(mut child) = Command::new("amixer")
        .args(["-q", "-D", "hw:0", "-s"])
        .stdin(std::process::Stdio::piped())
        .spawn()
    {
        if let Some(mut stdin) = child.stdin.take() {
            use std::io::Write;
            let _ = stdin.write_all(script.as_bytes());
        }
        let _ = child.wait();
    }
    MIXER_DONE.store(true, Ordering::SeqCst);
}

static STOP: AtomicBool = AtomicBool::new(false);

extern "C" fn handle_signal(_sig: libc::c_int) {
    STOP.store(true, Ordering::SeqCst);
}

fn apply_shape(shape: u8, raw: Vec<f32>) -> Vec<f32> {
    match shape {
        SHAPE_SPEECH => shape_v0_speech(&raw),
        SHAPE_CHIME => shape_v0_sound(&raw),
        _ => raw,
    }
}

fn playback_loop(shared: Arc<(Mutex<MixerState>, Condvar)>) {
    let mut pcm: Option<AlsaPcm> = None;
    let mut mix_mono = vec![0.0f32; PLAYBACK_PERIOD_FRAMES];
    let mut out_stereo = vec![0i16; PLAYBACK_PERIOD_FRAMES * 2];

    while !STOP.load(Ordering::Relaxed) {
        let has_audio = {
            let mut guard = shared.0.lock().unwrap();
            if guard.clips.is_empty() {
                let now = monotonic_ms();
                if pcm.is_some() && (now - guard.last_playing_ms) >= PLAYBACK_IDLE_CLOSE_MS {
                    // Close ALSA playback device so Qualcomm ADSP sleeps 100% at idle.
                    if let Some(dev) = pcm.take() {
                        dev.drain();
                    }
                    guard.playing_now = false;
                    guard.spl.playing = 0;
                }
                let wait_ms = if pcm.is_some() { 100 } else { 2000 };
                let (g, _) = shared
                    .1
                    .wait_timeout(guard, Duration::from_millis(wait_ms))
                    .unwrap();
                !g.clips.is_empty()
            } else {
                true
            }
        };

        if !has_audio {
            continue;
        }

        if pcm.is_none() {
            for _ in 0..100 {
                if MIXER_DONE.load(Ordering::Relaxed) || STOP.load(Ordering::Relaxed) {
                    break;
                }
                thread::sleep(Duration::from_millis(50));
            }
            match AlsaPcm::open(PLAYBACK_DEV, false, PLAYBACK_PERIOD_FRAMES as u32, 4) {
                Ok(dev) => pcm = Some(dev),
                Err(e) => {
                    eprintln!("audiod: open playback {PLAYBACK_DEV} failed: {e}");
                    thread::sleep(Duration::from_millis(200));
                    continue;
                }
            }
        }

        // Mix one period across active clips (critical overrides; speech mixes over noncritical with 15% headroom)
        mix_mono.fill(0.0);
        {
            let mut st = shared.0.lock().unwrap();
            let auto_vol = st.spl.auto_volume.clamp(MIN_VOLUME, MAX_VOLUME);
            let has_critical = st.clips.iter().any(|c| c.priority >= PRIO_CRITICAL);
            let mut any_sample = false;

            for clip in &mut st.clips {
                if has_critical && clip.priority < PRIO_CRITICAL {
                    continue;
                }
                let gain = if clip.volume < 0.0 {
                    auto_vol
                } else {
                    clip.volume.clamp(0.0, 1.0)
                };
                let headroom = if clip.priority == PRIO_SPEECH && !has_critical {
                    0.85
                } else {
                    1.0
                };
                let eff_gain = gain * headroom;
                for dst in &mut mix_mono {
                    if clip.cursor >= clip.samples.len() {
                        if clip.looping && !clip.samples.is_empty() {
                            clip.cursor = 0;
                        } else {
                            break;
                        }
                    }
                    *dst += clip.samples[clip.cursor] * eff_gain;
                    clip.cursor += 1;
                    any_sample = true;
                }
            }
            st.clips.retain(|c| c.looping || c.cursor < c.samples.len());
            if any_sample {
                st.last_playing_ms = monotonic_ms();
                st.playing_now = true;
                st.spl.playing = 1;
            }
        }

        for (i, &s) in mix_mono.iter().enumerate() {
            let v = (s.clamp(-1.0, 1.0) * 32767.0).round() as i16;
            out_stereo[i * 2] = v;
            out_stereo[i * 2 + 1] = v;
        }

        if let Some(ref dev) = pcm {
            if let Err(e) = dev.write_stereo(&out_stereo) {
                eprintln!("audiod: playback write failed: {e}");
                dev.drop_stream();
                pcm = None;
            }
        }
    }

    if let Some(dev) = pcm.take() {
        dev.drop_stream();
    }
}

fn mic_loop(
    shared: Arc<(Mutex<MixerState>, Condvar)>,
    mic_subs: Arc<Mutex<Vec<UnixStream>>>,
    mic_sub_count: Arc<AtomicUsize>,
    mic_wake: Arc<(Mutex<()>, Condvar)>,
) {
    let mut analyzer = SplAnalyzer::new();
    let mut pcm: Option<AlsaPcm> = None;
    let mut stereo_buf = vec![0i16; CAPTURE_PERIOD_FRAMES * 2];
    let mut mono_i16 = vec![0i16; CAPTURE_PERIOD_FRAMES];
    let mut ring = vec![0.0f32; MIC_FFT_SAMPLES * 2];
    let mut ring_pos = 0usize;
    let mut ring_filled = 0usize;
    let mut window = vec![0.0f32; MIC_FFT_SAMPLES];
    let mut pkt = Vec::with_capacity(28 + CAPTURE_PERIOD_FRAMES * 2);

    while !STOP.load(Ordering::Relaxed) {
        if mic_sub_count.load(Ordering::Relaxed) == 0 {
            if pcm.take().is_some() {
                shared.0.lock().unwrap().spl.mic_active = 0;
            }
            let guard = mic_wake.0.lock().unwrap();
            let _ = mic_wake.1.wait_timeout(guard, Duration::from_millis(500));
            continue;
        }

        if pcm.is_none() {
            for _ in 0..100 {
                if MIXER_DONE.load(Ordering::Relaxed) || STOP.load(Ordering::Relaxed) {
                    break;
                }
                thread::sleep(Duration::from_millis(50));
            }
            match AlsaPcm::open(CAPTURE_DEV, true, CAPTURE_PERIOD_FRAMES as u32, 4) {
                Ok(dev) => {
                    pcm = Some(dev);
                    ring_pos = 0;
                    ring_filled = 0;
                    shared.0.lock().unwrap().spl.mic_active = 1;
                }
                Err(e) => {
                    eprintln!("audiod: open capture {CAPTURE_DEV} failed: {e}");
                    thread::sleep(Duration::from_millis(500));
                    continue;
                }
            }
        }

        let read_ok = match pcm.as_ref().unwrap().read_stereo(&mut stereo_buf) {
            Ok(n) if n > 0 => n,
            Ok(_) => continue,
            Err(e) => {
                eprintln!("audiod: capture read failed: {e}");
                pcm = None;
                thread::sleep(Duration::from_millis(200));
                continue;
            }
        };

        for i in 0..read_ok {
            let s = stereo_buf[i * 2];
            mono_i16[i] = s;
            ring[ring_pos] = s as f32 / 32768.0;
            ring_pos = (ring_pos + 1) % ring.len();
            ring_filled = (ring_filled + 1).min(ring.len());
        }

        let now = monotonic_ms();
        let spl_snapshot = if ring_filled >= MIC_FFT_SAMPLES {
            let start = (ring_pos + ring.len() - MIC_FFT_SAMPLES) % ring.len();
            for i in 0..MIC_FFT_SAMPLES {
                window[i] = ring[(start + i) % ring.len()];
            }
            let (unw, w, db) = analyzer.analyze(&window);
            let mut st = shared.0.lock().unwrap();
            let frozen = st.playing_now || (now - st.last_playing_ms) < PLAYBACK_IDLE_CLOSE_MS;
            if !frozen {
                if !st.filtered_init {
                    st.filtered_db = db;
                    st.filtered_init = true;
                } else {
                    // First-order smoothing matching soundd (tau ~ 2.5 s at 20 Hz -> alpha ~ 0.02)
                    st.filtered_db += 0.02 * (db - st.filtered_db);
                }
                st.spl.auto_volume = MixerState::calc_auto_volume(st.filtered_db);
            }
            st.spl.sample_mono_ms = now as u64;
            st.spl.sound_pressure = unw;
            st.spl.sound_pressure_weighted = w;
            st.spl.sound_pressure_weighted_db = db;
            st.spl
        } else {
            shared.0.lock().unwrap().spl
        };

        // Fan out SplReply + raw mono i16 samples to subscribers
        pkt.clear();
        pkt.extend_from_slice(&spl_snapshot.to_bytes());
        for &s in &mono_i16[..read_ok] {
            pkt.extend_from_slice(&s.to_le_bytes());
        }
        let mut subs = mic_subs.lock().unwrap();
        subs.retain_mut(|s| write_frame(s, OP_SUB_MIC, 0, &pkt).is_ok());
        mic_sub_count.store(subs.len(), Ordering::Relaxed);
    }

    if let Some(dev) = pcm.take() {
        dev.drop_stream();
    }
}

fn handle_client(
    mut stream: UnixStream,
    shared: Arc<(Mutex<MixerState>, Condvar)>,
    mic_subs: Arc<Mutex<Vec<UnixStream>>>,
    mic_sub_count: Arc<AtomicUsize>,
    mic_wake: Arc<(Mutex<()>, Condvar)>,
) {
    let mut req = Vec::with_capacity(4096);
    loop {
        let hdr = match read_frame(&mut stream, &mut req) {
            Ok(Some(h)) => h,
            _ => break,
        };
        let res = match hdr.opcode {
            OP_PLAY_WAV => {
                if req.len() < 8 {
                    write_frame(&mut stream, OP_PLAY_WAV, 0, &0u32.to_le_bytes())
                } else {
                    let prio = req[0];
                    let shape = req[1];
                    let looping = req[2] != 0;
                    let vol = f32::from_le_bytes([req[3], req[4], req[5], req[6]]);
                    let path = String::from_utf8_lossy(&req[7..]).to_string();
                    let cached = {
                        shared
                            .0
                            .lock()
                            .unwrap()
                            .wav_cache
                            .get(&(path.clone(), shape))
                            .cloned()
                    };
                    let samples = match cached {
                        Some(s) => Some(s),
                        None => fs::read(&path)
                            .ok()
                            .and_then(|b| load_wav_f32(&b).ok())
                            .map(|raw| {
                                let shaped = apply_shape(shape, raw);
                                let mut st = shared.0.lock().unwrap();
                                if st.wav_cache.len() < 64 {
                                    st.wav_cache.insert((path.clone(), shape), shaped.clone());
                                }
                                shaped
                            }),
                    };
                    let id = match samples {
                        Some(shaped) => {
                            let id = shared.0.lock().unwrap().push_clip(prio, vol, looping, shaped);
                            shared.1.notify_all();
                            id
                        }
                        None => 0,
                    };
                    write_frame(&mut stream, OP_PLAY_WAV, 0, &id.to_le_bytes())
                }
            }
            OP_PLAY_PCM => {
                if req.len() < 7 {
                    write_frame(&mut stream, OP_PLAY_PCM, 0, &0u32.to_le_bytes())
                } else {
                    let prio = req[0];
                    let shape = req[1];
                    let looping = req[2] != 0;
                    let vol = f32::from_le_bytes([req[3], req[4], req[5], req[6]]);
                    let sample_bytes = &req[7..];
                    let count = sample_bytes.len() / 4;
                    let mut raw = Vec::with_capacity(count);
                    for i in 0..count {
                        let o = i * 4;
                        raw.push(f32::from_le_bytes([
                            sample_bytes[o],
                            sample_bytes[o + 1],
                            sample_bytes[o + 2],
                            sample_bytes[o + 3],
                        ]));
                    }
                    let shaped = apply_shape(shape, raw);
                    let id = shared.0.lock().unwrap().push_clip(prio, vol, looping, shaped);
                    shared.1.notify_all();
                    write_frame(&mut stream, OP_PLAY_PCM, 0, &id.to_le_bytes())
                }
            }
            OP_PLAY_PAIRING => {
                let names = String::from_utf8_lossy(&req);
                let mut combined = Vec::new();
                for name in names.split(',').map(str::trim).filter(|s| !s.is_empty()) {
                    let p = format!("/usr/share/vamos/sounds/pairing/pairing_{name}.wav");
                    if let Some(s) = fs::read(&p).ok().and_then(|b| load_wav_f32(&b).ok()) {
                        combined.extend_from_slice(&s);
                    }
                }
                let id = if !combined.is_empty() {
                    let shaped = shape_v0_speech(&combined);
                    let id = shared
                        .0
                        .lock()
                        .unwrap()
                        .push_clip(PRIO_SPEECH, 0.8, false, shaped);
                    shared.1.notify_all();
                    id
                } else {
                    0
                };
                write_frame(&mut stream, OP_PLAY_PAIRING, 0, &id.to_le_bytes())
            }
            OP_STOP => {
                let target_id = if req.len() >= 4 {
                    u32::from_le_bytes([req[0], req[1], req[2], req[3]])
                } else {
                    0
                };
                let finish_loop = (hdr.flags & STOP_AT_LOOP_END) != 0;
                {
                    let mut st = shared.0.lock().unwrap();
                    if target_id == 0 {
                        let max_prio = (hdr.flags & 0x00FF) as u8;
                        if finish_loop {
                            for c in &mut st.clips {
                                if max_prio == 0 || c.priority <= max_prio {
                                    c.looping = false;
                                }
                            }
                        } else if max_prio == 0 {
                            st.clips.clear();
                        } else {
                            st.clips.retain(|c| c.priority > max_prio);
                        }
                    } else if finish_loop {
                        for c in &mut st.clips {
                            if c.id == target_id {
                                c.looping = false;
                            }
                        }
                    } else {
                        st.clips.retain(|c| c.id != target_id);
                    }
                }
                shared.1.notify_all();
                write_frame(&mut stream, OP_STOP, 0, &[0])
            }
            OP_SET_VOL => {
                let updated: u8 = if req.len() >= 8 {
                    let target_id = u32::from_le_bytes([req[0], req[1], req[2], req[3]]);
                    let vol = f32::from_le_bytes([req[4], req[5], req[6], req[7]]);
                    let mut st = shared.0.lock().unwrap();
                    let mut found = 0u8;
                    for c in &mut st.clips {
                        if c.id == target_id {
                            c.volume = vol;
                            found = 1;
                        }
                    }
                    found
                } else {
                    0
                };
                write_frame(&mut stream, OP_SET_VOL, 0, &[updated])
            }
            OP_GET_SPL => {
                let bytes = shared.0.lock().unwrap().spl.to_bytes();
                write_frame(&mut stream, OP_GET_SPL, 0, &bytes)
            }
            OP_SUB_MIC => {
                // Transfer this connection to mic_subs streaming fan-out and exit request loop
                let _ = stream.set_write_timeout(Some(Duration::from_millis(500)));
                {
                    let mut subs = mic_subs.lock().unwrap();
                    subs.push(stream);
                    mic_sub_count.store(subs.len(), Ordering::Relaxed);
                }
                mic_wake.1.notify_all();
                return;
            }
            _ => write_frame(&mut stream, hdr.opcode, 0, &(-libc::ENOSYS).to_le_bytes()),
        };
        if res.is_err() {
            break;
        }
    }
}

fn main() -> io::Result<()> {
    unsafe {
        libc::signal(libc::SIGINT, handle_signal as *const () as libc::sighandler_t);
        libc::signal(libc::SIGTERM, handle_signal as *const () as libc::sighandler_t);
        libc::signal(libc::SIGPIPE, libc::SIG_IGN);
    }

    let mut socket_path = PathBuf::from(DEFAULT_SOCKET);
    let mut skip_mixer_init = false;
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--socket" => {
                if let Some(v) = args.next() {
                    socket_path = PathBuf::from(v);
                }
            }
            "--skip-mixer-init" => skip_mixer_init = true,
            _ => {}
        }
    }

    if skip_mixer_init {
        MIXER_DONE.store(true, Ordering::SeqCst);
    } else {
        thread::spawn(init_alsa_mixer);
    }

    let shared = Arc::new((
        Mutex::new(MixerState {
            next_id: 0,
            clips: Vec::new(),
            wav_cache: HashMap::new(),
            last_playing_ms: -1e9,
            playing_now: false,
            spl: SplReply {
                auto_volume: 0.8,
                ..Default::default()
            },
            filtered_db: AMBIENT_DB,
            filtered_init: false,
        }),
        Condvar::new(),
    ));
    let mic_subs: Arc<Mutex<Vec<UnixStream>>> = Arc::new(Mutex::new(Vec::new()));
    let mic_sub_count = Arc::new(AtomicUsize::new(0));
    let mic_wake = Arc::new((Mutex::new(()), Condvar::new()));

    let listener = bind_unix_listener(&socket_path, 0o660, Some("audio"))?;
    listener.set_nonblocking(true)?;

    let pb_shared = Arc::clone(&shared);
    let pb_thread = thread::spawn(move || playback_loop(pb_shared));

    let m_shared = Arc::clone(&shared);
    let m_subs = Arc::clone(&mic_subs);
    let m_cnt = Arc::clone(&mic_sub_count);
    let m_wake = Arc::clone(&mic_wake);
    let mic_thread = thread::spawn(move || mic_loop(m_shared, m_subs, m_cnt, m_wake));

    let mut pfd = libc::pollfd {
        fd: listener.as_raw_fd(),
        events: libc::POLLIN,
        revents: 0,
    };
    while !STOP.load(Ordering::Relaxed) {
        let ready = unsafe { libc::poll(&mut pfd, 1, 250) };
        if ready <= 0 {
            continue;
        }
        loop {
            match listener.accept() {
                Ok((stream, _)) => {
                    let _ = stream.set_nonblocking(false);
                    let s = Arc::clone(&shared);
                    let ms = Arc::clone(&mic_subs);
                    let mc = Arc::clone(&mic_sub_count);
                    let mw = Arc::clone(&mic_wake);
                    thread::spawn(move || handle_client(stream, s, ms, mc, mw));
                }
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => break,
                Err(_) => break,
            }
        }
    }

    shared.1.notify_all();
    mic_wake.1.notify_all();
    let _ = pb_thread.join();
    let _ = mic_thread.join();
    let _ = fs::remove_file(&socket_path);
    Ok(())
}
