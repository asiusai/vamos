//! `vamosd`: VamOS native Rust app transport, pairing, device RPC, button, and stack socket daemon.
//!
//! Replaces the Python `vamos.vamosd` package while maintaining 100% wire compatibility with:
//! - App Session v7 (X-Wing + ML-DSA-65 + AES-256-GCM)
//! - Status Stream v1 (5 Hz delta-encoded live state)
//! - Bluetooth Wire v1 (BlueZ GATT service handle 0x0100 + DisplayYesNo Numeric Comparison)
//! - Stack Socket v1 (`/run/vamos/vamosd/vamosd.sock`)
//! - Relay Room WSS transport + Remote SSH + PTY Terminal + all 30 agent RPCs
//!
//! Hardware LEDs and pairing speech delegate to `lightd` (`/run/vamos/lightd.sock`) and
//! `audiod` (`/run/vamos/audiod.sock`).

mod auth;
mod ble;
mod hardware_bridge;
mod methods;
mod pqc;
mod program;
mod relay;
mod session;
mod settings;
mod stream;

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use ble::{run_bluez, BlePeerEngine, PairingCoordinator};
use hardware_bridge::ButtonWatcher;
use methods::AgentContext;
use pqc::RootIdentity;
use program::ProgramBridge;
use relay::{run_relay, RelayHub};
use settings::{get_device_name, sync_device_hostname};

#[tokio::main(flavor = "multi_thread", worker_threads = 2)]
async fn main() {
    let args: Vec<String> = std::env::args().collect();
    if args.get(1).map(String::as_str) == Some("--print-identity") {
        let path = args
            .get(2)
            .cloned()
            .or_else(|| std::env::var("VAMOS_IDENTITY_PATH").ok())
            .unwrap_or_else(|| "/persist/asius/identity.seed".to_string());
        match RootIdentity::load(std::path::Path::new(&path)) {
            Ok(id) => {
                println!("{}", id.identity());
                return;
            }
            Err(e) => {
                eprintln!("vamosd: failed to load identity from {path}: {e}");
                std::process::exit(1);
            }
        }
    }

    // Required by rustls 0.23 when using ring crypto provider with tokio-tungstenite.
    let _ = rustls::crypto::ring::default_provider().install_default();

    let identity_path = std::env::var("VAMOS_IDENTITY_PATH")
        .unwrap_or_else(|_| "/persist/asius/identity.seed".to_string());
    let identity = match RootIdentity::load(std::path::Path::new(&identity_path)) {
        Ok(id) => Arc::new(id),
        Err(e) => {
            eprintln!("vamosd: failed to load device identity from {identity_path}: {e}");
            std::process::exit(1);
        }
    };
    eprintln!("vamosd: starting (identity={})", identity.identity());

    sync_device_hostname(&get_device_name());

    let stop = Arc::new(AtomicBool::new(false));
    let program = Arc::new(ProgramBridge::new(Arc::clone(&identity)));
    let pairing = PairingCoordinator::new(Arc::clone(&program));
    let agent = Arc::new(AgentContext::new(Arc::clone(&identity), Arc::clone(&program)));
    let relay_hub = RelayHub::build(Arc::clone(&program));
    let ble_engine_slot: Arc<Mutex<Option<Arc<BlePeerEngine>>>> = Arc::new(Mutex::new(None));

    // Wire peer sender (BLE if peer connected over BLE, else relay)
    {
        let ble_slot = Arc::clone(&ble_engine_slot);
        let rh = Arc::clone(&relay_hub);
        program.set_peer_sender(Arc::new(move |to, body| {
            let sent_ble = ble_slot
                .lock()
                .unwrap()
                .as_ref()
                .is_some_and(|e| e.post(to, body.clone()));
            if !sent_ble {
                rh.send_peer_payload(to, body);
            }
        }));
    }

    // Wire program busy lock changes -> disable pairing mode & close terminals/commands
    {
        let p_busy = Arc::clone(&program);
        let pair_busy = Arc::clone(&pairing);
        let ag_busy = Arc::clone(&agent);
        let rh_busy = Arc::clone(&relay_hub);
        let ble_busy = Arc::clone(&ble_engine_slot);
        program.set_on_busy_change(Arc::new(move || {
            if p_busy.busy().is_none() {
                return;
            }
            pair_busy.disable_pairing_mode(false);
            rh_busy.close_all_terminals();
            ag_busy.close_all_commands();
            if let Some(eng) = ble_busy.lock().unwrap().clone() {
                eng.terminal_manager.close_all();
            }
        }));
    }

    // Wire agent callbacks (wake_relay, wake_ble, close_peer)
    {
        let rh = Arc::clone(&relay_hub);
        let pair = Arc::clone(&pairing);
        let rh_c = Arc::clone(&relay_hub);
        let ble_c = Arc::clone(&ble_engine_slot);
        agent.set_callbacks(
            Arc::new(move || rh.wake_reconnect()),
            Arc::new(move || pair.wake_advertisement()),
            Arc::new(move |pk| {
                rh_c.close_identity(pk);
                if let Some(eng) = ble_c.lock().unwrap().clone() {
                    eng.terminal_manager.close_identity(pk);
                }
            }),
        );
    }

    // Initial lightd override sync (setup pending purple if no stack installed, else boot comet/none)
    pairing.sync_lightd_override();

    // Thread 1: Stack Socket v1 (`/run/vamos/vamosd/vamosd.sock`)
    let prog_srv = Arc::clone(&program);
    let stop_prog = Arc::clone(&stop);
    let prog_thread = thread::Builder::new()
        .name("vamosd-program".into())
        .spawn(move || {
            prog_srv.serve(stop_prog);
        })
        .expect("spawn program thread");

    // Thread 2: Hardware button watcher (`pmic_pwrkey` KEY_PROG1) + periodic LED/command maintenance
    let pair_btn = Arc::clone(&pairing);
    let ag_reap = Arc::clone(&agent);
    let stop_btn = Arc::clone(&stop);
    let btn_thread = thread::Builder::new()
        .name("vamosd-button".into())
        .spawn(move || {
            let mut watcher = ButtonWatcher::new();
            let mut ticks = 0u64;
            while !stop_btn.load(Ordering::Relaxed) {
                for ev in watcher.poll() {
                    pair_btn.handle_button(ev.action, ev.started);
                }
                if ticks % 5 == 0 {
                    pair_btn.expire();
                    pair_btn.sync_lightd_override();
                }
                if ticks % 20 == 0 {
                    ag_reap.reap_commands();
                }
                ticks = ticks.wrapping_add(1);

                // Event-driven poll on button FD when idle, 50 ms when holding button or pairing.
                let timeout_ms = if watcher.is_holding() || pair_btn.pairing_mode_active() {
                    50
                } else {
                    1000
                };
                if let Some(fd) = watcher.raw_fd() {
                    let mut pfd = libc::pollfd {
                        fd,
                        events: libc::POLLIN,
                        revents: 0,
                    };
                    unsafe { libc::poll(&mut pfd, 1, timeout_ms) };
                } else {
                    thread::sleep(Duration::from_millis(timeout_ms as u64));
                }
            }
        })
        .expect("spawn button thread");

    // Async Task 1: Relay WSS transport
    let relay_task = tokio::spawn(run_relay(
        Arc::clone(&relay_hub),
        Arc::clone(&agent),
        Arc::clone(&stop),
    ));

    // Async Task 2: BlueZ GATT peripheral + pairing agent
    let ble_task = tokio::spawn(run_bluez(
        Arc::clone(&agent),
        Arc::clone(&pairing),
        Arc::clone(&ble_engine_slot),
        Arc::clone(&stop),
    ));

    // Wait for SIGINT / SIGTERM
    #[cfg(unix)]
    {
        let mut sigterm =
            tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
                .expect("SIGTERM handler");
        let mut sigint =
            tokio::signal::unix::signal(tokio::signal::unix::SignalKind::interrupt())
                .expect("SIGINT handler");
        tokio::select! {
            _ = sigterm.recv() => {}
            _ = sigint.recv() => {}
        }
    }

    eprintln!("vamosd: shutting down");
    stop.store(true, Ordering::SeqCst);
    relay_hub.wake_reconnect();
    pairing.wake_advertisement();
    agent.close_all_commands();
    relay_hub.close_all_terminals();
    relay_hub.remote_ssh.close_all();
    if let Some(eng) = ble_engine_slot.lock().unwrap().clone() {
        eng.terminal_manager.close_all();
    }

    relay_task.abort();
    ble_task.abort();
    let _ = relay_task.await;
    let _ = ble_task.await;
    let _ = prog_thread.join();
    let _ = btn_thread.join();
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::auth::{handle_key_request, verify_pair_token, Permissions};
    use crate::pqc::{b64, canonical, verify_signature};
    use crate::session::{
        ble_decode_message, ble_encode_frames, ble_encode_message, status_payload,
        status_tag_from_payload, unwrap_peer, wrap_peer, FrameAssembler, LiveStateEncoder,
        ReceiveOutcome, SecureSession, StatusStream, BLE_MAX_FRAME_BYTES,
    };
    use serde_json::{json, Value};

    #[test]
    fn session_v7_handshake_and_roundtrip() {
        let dev = RootIdentity::from_seed([0x11u8; 64]);
        let app = RootIdentity::from_seed([0x22u8; 64]);
        let mut dev_s = SecureSession::new(&dev, "web");
        let mut app_s = SecureSession::new(&app, "web");

        let hello = app_s.start(&app, dev.identity());
        let welcome = match dev_s.receive(&dev, &hello).expect("dev hello") {
            ReceiveOutcome::Reply { peer, reply } => {
                assert_eq!(peer, app.identity());
                reply
            }
            _ => panic!("expected welcome reply"),
        };
        match app_s.receive(&app, &welcome).expect("app welcome") {
            ReceiveOutcome::Ready { peer } => assert_eq!(peer, dev.identity()),
            _ => panic!("expected ready"),
        }
        assert!(app_s.ready(dev.identity()));

        let ct = app_s.encrypt(dev.identity(), r#"{"method":"echo"}"#, None).expect("app enc");
        match dev_s.receive(&dev, &ct).expect("dev dec") {
            ReceiveOutcome::Data { peer, text } => {
                assert_eq!(peer, app.identity());
                assert_eq!(text, r#"{"method":"echo"}"#);
            }
            _ => panic!("expected data"),
        }
        assert!(dev_s.ready(app.identity()));

        let reply_ct = dev_s.encrypt(app.identity(), r#"{"result":"ok"}"#, None).expect("dev enc");
        match app_s.receive(&app, &reply_ct).expect("app dec") {
            ReceiveOutcome::Data { text, .. } => assert_eq!(text, r#"{"result":"ok"}"#),
            _ => panic!("expected reply data"),
        }
    }

    #[test]
    fn bluetooth_wire_and_frame_assembler_roundtrip() {
        let dev = RootIdentity::from_seed([0x33u8; 64]);
        let app = RootIdentity::from_seed([0x44u8; 64]);
        let mut app_s = SecureSession::new(&app, "bluetooth");
        let mut dev_s = SecureSession::new(&dev, "bluetooth");

        let hello_wire = wrap_peer(&app_s.start(&app, dev.identity()));
        let bin = ble_encode_message(&hello_wire).expect("encode hello");
        assert_eq!(bin[0], 0xa7);
        let frames = ble_encode_frames(&bin, BLE_MAX_FRAME_BYTES);
        assert!(frames.len() > 10);

        let mut asm = FrameAssembler::new();
        let mut assembled = None;
        for f in &frames {
            assembled = asm.feed("/dev/1", f).expect("feed");
        }
        let decoded = ble_decode_message(&assembled.expect("complete")).expect("decode");
        let unwrapped = unwrap_peer(&decoded, dev.identity()).expect("unwrap");
        match dev_s.receive(&dev, &unwrapped).expect("dev receive") {
            ReceiveOutcome::Reply { peer, .. } => assert_eq!(peer, app.identity()),
            _ => panic!("expected reply"),
        }
    }

    #[test]
    fn status_stream_and_live_state_diff() {
        let mut enc = LiveStateEncoder::new();
        let s1 = enc.encode(json!({ "a": 1, "b": { "x": 10, "y": 20 } }), 100.0);
        assert_eq!(s1["full"], Value::Bool(true));
        let s2 = enc.encode(json!({ "a": 1, "b": { "x": 11 } }), 100.2);
        assert_eq!(s2["full"], Value::Bool(false));
        assert_eq!(s2["changes"], json!({ "b": { "x": 11, "y": null } }));

        let mut st = StatusStream::new("device1".into());
        let pkt = st.encrypt(json!({ "ok": true }), 1).expect("status enc");
        let mac = [0x55u8; 32];
        let tag = status_tag_from_payload(&mac, &status_payload(&pkt));
        assert!(!tag.is_empty());
    }

    #[test]
    fn key_operations_sign_and_unwrap() {
        let dev = RootIdentity::from_seed([0x77u8; 64]);
        let empty_hash = b64(&crate::pqc::sha256(&[]));
        let req = json!({
            "purpose": "request",
            "request": {
                "aud": "https://api.asius.ai",
                "method": "POST",
                "path": "/v1/turn/credentials",
                "bodyHash": empty_hash,
            }
        });
        let res = handle_key_request(&dev, "sign", &req).expect("sign request");
        let auth_hdr = res["authorization"].as_str().unwrap();
        let token = auth_hdr.strip_prefix("Asius ").expect("Asius prefix");
        let full_val: Value =
            serde_json::from_slice(&crate::pqc::unb64(token).unwrap()).unwrap();
        let sig_b = crate::pqc::unb64(full_val["signature"].as_str().unwrap()).unwrap();
        let mut unsigned = full_val.as_object().unwrap().clone();
        unsigned.remove("signature");
        let msg = canonical(&Value::Object(unsigned));
        verify_signature(dev.identity(), dev.signing_public_bytes(), &sig_b, &msg)
            .expect("verify request sig");

        // Test X-Wing grant wrap -> unwrapRecordingKey
        let dev_pub = crate::pqc::XWingPublicKey::from_bytes(&dev.storage_public_bytes()).unwrap();
        let (shared, kem_ct) = dev_pub.encapsulate();
        let key_id = "k_route_123";
        let owner = dev.identity();
        let iv = [0x99u8; 12];
        let mut grant = json!({
            "v": 2,
            "alg": "XWING-HKDF-SHA384-A256GCM",
            "from": owner,
            "to": owner,
            "keyId": key_id,
            "iv": b64(&iv),
            "kem": b64(&kem_ct),
        });
        let salt = format!("asius-data-access-xwing-v1:{owner}:{key_id}");
        let info = format!("{owner}:{owner}");
        let mut wrap_key = [0u8; 32];
        crate::pqc::hkdf_sha384(&shared, salt.as_bytes(), info.as_bytes(), &mut wrap_key);
        let mut aad_obj = grant.as_object().unwrap().clone();
        aad_obj.insert("owner".into(), json!(owner));
        let aad = canonical(&Value::Object(aad_obj));
        let secret = [0xABu8; 32];
        use aes_gcm::aead::{Aead, KeyInit, Payload};
        let wrapped = aes_gcm::Aes256Gcm::new_from_slice(&wrap_key)
            .unwrap()
            .encrypt(aes_gcm::Nonce::from_slice(&iv), Payload { msg: &secret, aad: &aad })
            .unwrap();
        grant["ciphertext"] = json!(b64(&wrapped));
        let unwrap_res = handle_key_request(
            &dev,
            "unwrapRecordingKey",
            &json!({ "keyId": key_id, "grant": grant }),
        )
        .expect("unwrap");
        assert_eq!(unwrap_res["key"].as_str().unwrap(), b64(&secret));
    }

    #[test]
    fn pair_token_issue_and_single_consume() {
        let tmp = std::env::temp_dir().join(format!("vamosd-test-{}", std::process::id()));
        unsafe { std::env::set_var("VAMOSD_RUN", &tmp) };
        let dev = RootIdentity::from_seed([0x88u8; 64]);
        let url = crate::auth::pairing_url(&dev, Permissions::FULL, None).expect("url");
        let token = url.split("#token=").nth(1).unwrap();
        let first = verify_pair_token(token, dev.identity());
        assert_eq!(first, Some((Permissions::FULL, None)));
        // Single-use: second consume must fail
        assert_eq!(verify_pair_token(token, dev.identity()), None);
        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn remote_ssh_data_ack_ping_keep_connection_open_and_close_removes() {
        use std::io::{Read, Write};
        use std::net::TcpListener;
        use std::sync::mpsc;

        // Bind a local echo server to test ByteStream + RemoteSshManager without sshd.
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let srv = thread::spawn(move || {
            if let Ok((mut s, _)) = listener.accept() {
                let mut buf = [0u8; 64];
                if let Ok(n) = s.read(&mut buf) {
                    let _ = s.write_all(&buf[..n]);
                }
            }
        });

        let sock = std::net::TcpStream::connect(addr).unwrap();
        let _ = sock.set_read_timeout(Some(Duration::from_millis(200)));
        let mut r_sock = sock.try_clone().unwrap();
        let mut w_sock = sock.try_clone().unwrap();

        let (tx, rx) = mpsc::channel::<Value>();
        let send_fn: crate::stream::StreamSendFn = Arc::new(move |v| {
            let _ = tx.send(v);
        });
        let bs = crate::stream::ByteStream::start(
            "sess1".into(),
            32 * 1024,
            384 * 1024,
            send_fn,
            Box::new(move |sz| {
                let mut b = vec![0u8; sz];
                match r_sock.read(&mut b) {
                    Ok(n) => {
                        b.truncate(n);
                        Some(b)
                    }
                    Err(e)
                        if matches!(
                            e.kind(),
                            std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
                        ) =>
                    {
                        None
                    }
                    Err(_) => Some(Vec::new()),
                }
            }),
            Box::new(move |d| w_sock.write_all(d).is_ok()),
            Box::new(move || {
                let _ = sock.shutdown(std::net::Shutdown::Both);
                None
            }),
            Box::new(|| true),
            None,
            Box::new(|| {}),
        );

        let mgr = crate::stream::RemoteSshManager::new();
        mgr.insert_for_test("conn1", "sid1", Arc::clone(&bs));

        // data / ping / ack must return Ok(false) (keep connection open!)
        let keep_data = mgr
            .handle_existing("conn1", "sid1", &json!({ "action": "data", "sessionId": "sess1", "data": "aGVsbG8=" }))
            .expect("data");
        assert!(!keep_data, "data must not signal close");

        let keep_ping = mgr
            .handle_existing("conn1", "sid1", &json!({ "action": "ping", "sessionId": "sess1" }))
            .expect("ping");
        assert!(!keep_ping, "ping must not signal close");

        // Wait for echoed bytes from server
        let mut saw_echo = false;
        for _ in 0..10 {
            if let Ok(msg) = rx.recv_timeout(Duration::from_millis(200)) {
                if msg["action"] == "data" && msg["data"] == "aGVsbG8=" {
                    let keep_ack = mgr
                        .handle_existing("conn1", "sid1", &json!({ "action": "ack", "sessionId": "sess1", "bytes": 5 }))
                        .expect("ack");
                    assert!(!keep_ack, "ack must not signal close");
                    saw_echo = true;
                    break;
                }
            }
        }
        assert!(saw_echo, "expected echoed SSH payload");

        // close must return Ok(true) (signal room removal)
        let should_close = mgr
            .handle_existing("conn1", "sid1", &json!({ "action": "close", "sessionId": "sess1" }))
            .expect("close");
        assert!(should_close, "close must signal close");
        let _ = srv.join();
    }
}
