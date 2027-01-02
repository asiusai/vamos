//! Asius Relay Room & WSS Transport (`relay_room.py` + `relay.py` + `relayd.py` parity).
//!
//! Device-owned end-to-end encrypted relay room using Session v7 (X-Wing + ML-DSA-65 + AES-256-GCM),
//! Status Stream v1 (5 Hz delta-encoded live state), remote SSH tunneling, PTY terminal forwarding,
//! and instant reconnect on kernel `AF_NETLINK` route/address changes.

use std::collections::{HashMap, HashSet, VecDeque};
use std::os::fd::AsRawFd;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use futures_util::{SinkExt, StreamExt};
use serde_json::{json, Map, Value};
use tokio::net::TcpStream;
use tokio::sync::{Notify, Semaphore};
use tokio_tungstenite::tungstenite::protocol::WebSocketConfig;
use tokio_tungstenite::tungstenite::{Error as WsError, Message as WsMessage};
use url::Url;
use vamos_ipc::clock::monotonic_ms;

use crate::auth::{
    active_invitation_admissions, app_permissions, authorize_app, connecting_apps,
    permits_invitation_admission, verify_pair_token,
};
use crate::methods::{AgentContext, BLOCKING_METHODS};
use crate::pqc::{b64, canonical, random_bytes, RootIdentity};
use crate::session::{
    status_payload, status_tag_from_payload, ReceiveOutcome, SecureSession, StatusStream,
};
use crate::settings::{device_type, get_device_name, get_str, relay_url};
use crate::stream::{
    current_ssh_keys, ssh_admissions, ssh_allows, verify_ssh_sig, RemoteSshManager, StreamSendFn,
    TerminalManager,
};

const PING_INTERVAL: Duration = Duration::from_secs(10);
const RECONNECT_TIMEOUT: Duration = Duration::from_secs(30);
const LIVE_STATE_INTERVAL: Duration = Duration::from_millis(200);
const RELAY_DSCP_TOS: libc::c_int = 0xb8; // DSCP EF (46)

const MAX_CRITICAL_MESSAGES: usize = 512;
const MAX_CRITICAL_BYTES: usize = 8 * 1024 * 1024;
const MAX_QUEUE_MESSAGES: usize = 128;
const MAX_QUEUE_BYTES: usize = 2 * 1024 * 1024;
const MAX_MEMBERS: usize = 64;
const MAX_ACTIVE_SSH: usize = 8;
const MAX_PENDING_SSH: usize = 8;
const PENDING_SSH_TTL_S: f64 = 5.0;
const APP_HANDSHAKE_TTL_S: f64 = 15.0;

// Netlink route groups
const RTMGRP_IPV4_IFADDR: u32 = 0x10;
const RTMGRP_IPV4_ROUTE: u32 = 0x40;
const RTMGRP_IPV6_ROUTE: u32 = 0x400;
const NETLINK_ROUTE_GROUPS: u32 = RTMGRP_IPV4_IFADDR | RTMGRP_IPV4_ROUTE | RTMGRP_IPV6_ROUTE;

fn mono_s() -> f64 {
    monotonic_ms() / 1000.0
}

struct Member {
    peer: String,
    session: SecureSession,
    deadline: f64,
    authorized: bool,
    status_sid: Option<String>,
    status_epoch: Option<String>,
    status_mac: Option<[u8; 32]>,
    ssh_key: Option<String>,
    ssh: bool,
}

struct QueuedItem {
    message: Value,
    connection: Option<String>,
    sid: Option<String>,
    size: usize,
    pairing: bool,
    critical: bool,
    dedupe_key: Option<String>,
    ssh: bool,
}

struct RoomInner {
    closed: bool,
    members: HashMap<String, Member>,
    queue: VecDeque<QueuedItem>,
    queued_bytes: usize,
    queued_critical_messages: usize,
    queued_critical_bytes: usize,
    queued_dedupe_keys: HashSet<String>,
    sequence: u64,
    snapshot: Option<Value>,
    snapshot_revision: i64,
    allowlist: HashSet<String>,
    sent_allowlist: Option<(HashSet<String>, HashSet<String>)>,
    status: StatusStream,
}

pub struct DispatchedMessage {
    pub connection: String,
    pub sender: String,
    pub body: Value,
    pub sid: String,
}

pub struct RelayRoom {
    identity: Arc<RootIdentity>,
    owner: String,
    inner: Mutex<RoomInner>,
    pub wakeup: Notify,
    pub subscribers_notify: Notify,
    on_remove: Arc<dyn Fn(&str) + Send + Sync>,
}

impl RelayRoom {
    pub fn new(
        identity: Arc<RootIdentity>,
        on_remove: Arc<dyn Fn(&str) + Send + Sync>,
    ) -> Self {
        let owner = identity.identity().to_string();
        let allowlist = connecting_apps();
        Self {
            identity,
            owner: owner.clone(),
            inner: Mutex::new(RoomInner {
                closed: false,
                members: HashMap::new(),
                queue: VecDeque::new(),
                queued_bytes: 0,
                queued_critical_messages: 0,
                queued_critical_bytes: 0,
                queued_dedupe_keys: HashSet::new(),
                sequence: 0,
                snapshot: None,
                snapshot_revision: 0,
                allowlist,
                sent_allowlist: None,
                status: StatusStream::new(owner),
            }),
            wakeup: Notify::new(),
            subscribers_notify: Notify::new(),
            on_remove,
        }
    }

    pub fn owner(&self) -> &str {
        &self.owner
    }

    pub fn clear(&self) {
        let removed: Vec<String> = {
            let mut g = self.inner.lock().unwrap();
            g.closed = true;
            let keys: Vec<String> = g.members.keys().cloned().collect();
            for m in g.members.values_mut() {
                m.session.clear();
            }
            g.members.clear();
            g.queue.clear();
            g.queued_bytes = 0;
            g.queued_critical_messages = 0;
            g.queued_critical_bytes = 0;
            g.queued_dedupe_keys.clear();
            g.snapshot = None;
            keys
        };
        self.wakeup.notify_waiters();
        self.subscribers_notify.notify_waiters();
        for conn in removed {
            (self.on_remove)(&conn);
        }
    }

    fn drop_queued_for(g: &mut RoomInner, connection: &str) {
        if g.queue.is_empty() {
            return;
        }
        let old = std::mem::take(&mut g.queue);
        g.queued_bytes = 0;
        g.queued_critical_messages = 0;
        g.queued_critical_bytes = 0;
        g.queued_dedupe_keys.clear();
        for item in old {
            if item.connection.as_deref() == Some(connection) {
                continue;
            }
            g.queued_bytes += item.size;
            if item.critical {
                g.queued_critical_messages += 1;
                g.queued_critical_bytes += item.size;
            }
            if let Some(ref dk) = item.dedupe_key {
                g.queued_dedupe_keys.insert(dk.clone());
            }
            g.queue.push_back(item);
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn enqueue(
        g: &mut RoomInner,
        wakeup: &Notify,
        message: Value,
        connection: Option<String>,
        sid: Option<String>,
        critical: bool,
        pairing: bool,
        dedupe_key: Option<String>,
        ssh: bool,
    ) -> Result<(), &'static str> {
        if let Some(ref dk) = dedupe_key {
            if g.queued_dedupe_keys.contains(dk) {
                return Ok(());
            }
        }
        let size = canonical(&message).len();
        if !critical && (g.queue.len() >= MAX_QUEUE_MESSAGES || g.queued_bytes + size > MAX_QUEUE_BYTES) {
            return Err("Relay output queue is full");
        }
        if critical
            && (g.queued_critical_messages >= MAX_CRITICAL_MESSAGES
                || g.queued_critical_bytes + size > MAX_CRITICAL_BYTES)
        {
            return Err("Relay critical output queue is full");
        }
        g.queued_bytes += size;
        if critical {
            g.queued_critical_messages += 1;
            g.queued_critical_bytes += size;
        }
        if let Some(ref dk) = dedupe_key {
            g.queued_dedupe_keys.insert(dk.clone());
        }
        g.queue.push_back(QueuedItem {
            message,
            connection,
            sid,
            size,
            pairing,
            critical,
            dedupe_key,
            ssh,
        });
        wakeup.notify_one();
        Ok(())
    }

    fn remove_locked(g: &mut RoomInner, wakeup: &Notify, connection: &str) -> bool {
        if let Some(mut m) = g.members.remove(connection) {
            m.session.clear();
            Self::drop_queued_for(g, connection);
            let _ = Self::enqueue(
                g,
                wakeup,
                json!({ "type": "remove", "connection": connection }),
                None,
                None,
                true,
                false,
                None,
                false,
            );
            true
        } else {
            false
        }
    }

    pub fn receive(&self, message: &Value) -> Result<Option<DispatchedMessage>, &'static str> {
        let mut removed = Vec::new();
        let mut dispatched: Option<DispatchedMessage> = None;

        {
            let mut g = self.inner.lock().unwrap();
            if g.closed {
                return Ok(None);
            }
            let kind = message.get("type").and_then(Value::as_str).unwrap_or("");
            let conn_opt = message.get("connection").and_then(Value::as_str);

            match kind {
                "join" => {
                    let peer_opt = message.get("from").and_then(Value::as_str);
                    let admission = message.get("admission").and_then(Value::as_str).unwrap_or("");
                    let authorized_set = connecting_apps();
                    let authorized = peer_opt.is_some_and(|p| authorized_set.contains(p));
                    let invited = !authorized && permits_invitation_admission(admission, &self.owner);
                    let ssh_key = if authorized || invited {
                        None
                    } else {
                        current_ssh_keys().remove(admission)
                    };

                    if ssh_key.is_some() {
                        let now = mono_s();
                        let stale: Vec<String> = g
                            .members
                            .iter()
                            .filter(|(_, m)| m.ssh_key.is_some() && !m.ssh && now >= m.deadline)
                            .map(|(c, _)| c.clone())
                            .collect();
                        for c in stale {
                            if Self::remove_locked(&mut g, &self.wakeup, &c) {
                                removed.push(c);
                            }
                        }
                    }

                    let active_ssh = if ssh_key.is_some() {
                        g.members.values().filter(|m| m.ssh).count()
                    } else {
                        0
                    };

                    let valid = match (conn_opt, peer_opt) {
                        (Some(conn), Some(_))
                            if !g.members.contains_key(conn)
                                && (authorized || invited || ssh_key.is_some())
                                && (ssh_key.is_none() || active_ssh < MAX_ACTIVE_SSH) =>
                        {
                            true
                        }
                        _ => false,
                    };

                    if !valid {
                        if let Some(conn) = conn_opt {
                            Self::enqueue(
                                &mut g,
                                &self.wakeup,
                                json!({ "type": "remove", "connection": conn }),
                                None,
                                None,
                                true,
                                false,
                                None,
                                false,
                            )?;
                        }
                    } else {
                        let conn = conn_opt.unwrap();
                        let peer = peer_opt.unwrap();
                        if ssh_key.is_some() {
                            loop {
                                let pending: Vec<(String, f64)> = g
                                    .members
                                    .iter()
                                    .filter(|(_, m)| m.ssh_key.is_some() && !m.ssh)
                                    .map(|(c, m)| (c.clone(), m.deadline))
                                    .collect();
                                if pending.len() >= MAX_PENDING_SSH
                                    || (g.members.len() >= MAX_MEMBERS && !pending.is_empty())
                                {
                                    if let Some((oldest, _)) =
                                        pending.into_iter().min_by(|a, b| a.1.total_cmp(&b.1))
                                    {
                                        if Self::remove_locked(&mut g, &self.wakeup, &oldest) {
                                            removed.push(oldest);
                                        }
                                    } else {
                                        break;
                                    }
                                } else {
                                    break;
                                }
                            }
                        }
                        if g.members.len() >= MAX_MEMBERS {
                            Self::enqueue(
                                &mut g,
                                &self.wakeup,
                                json!({ "type": "remove", "connection": conn }),
                                None,
                                None,
                                true,
                                false,
                                None,
                                false,
                            )?;
                        } else {
                            let ttl = if ssh_key.is_some() {
                                PENDING_SSH_TTL_S
                            } else {
                                APP_HANDSHAKE_TTL_S
                            };
                            let is_ssh = ssh_key.is_some();
                            g.members.insert(
                                conn.to_string(),
                                Member {
                                    peer: peer.to_string(),
                                    session: SecureSession::new(&self.identity, "web"),
                                    deadline: mono_s() + ttl,
                                    authorized,
                                    status_sid: None,
                                    status_epoch: None,
                                    status_mac: None,
                                    ssh_key,
                                    ssh: false,
                                },
                            );
                            Self::enqueue(
                                &mut g,
                                &self.wakeup,
                                json!({ "type": "admit", "connection": conn }),
                                None,
                                None,
                                true,
                                false,
                                None,
                                false,
                            )?;
                            if !is_ssh {
                                self.subscribers_notify.notify_waiters();
                            }
                        }
                    }
                }
                "leave" => {
                    if let Some(conn) = conn_opt {
                        if Self::remove_locked(&mut g, &self.wakeup, conn) {
                            removed.push(conn.to_string());
                        }
                    }
                }
                "peer" => {
                    // Always ack integer deliveries even for invalid ciphertext.
                    if let Some(delivery) = message.get("delivery").and_then(Value::as_i64) {
                        Self::enqueue(
                            &mut g,
                            &self.wakeup,
                            json!({ "type": "ack", "delivery": delivery }),
                            None,
                            None,
                            true,
                            false,
                            Some(format!("ack:{delivery}")),
                            false,
                        )?;
                    }
                    let Some(conn) = conn_opt else {
                        return Ok(None);
                    };
                    let msg_from = message.get("from").and_then(Value::as_str);
                    let msg_to = message.get("to").and_then(Value::as_str);
                    let peer_match = g.members.get(conn).is_some_and(|m| {
                        msg_from == Some(m.peer.as_str()) && msg_to == Some(self.owner.as_str())
                    });
                    if !peer_match {
                        return Ok(None);
                    }
                    let recv_res = (|| -> Result<ReceiveOutcome, String> {
                        let payload_str = message
                            .get("payload")
                            .and_then(Value::as_str)
                            .ok_or("Missing payload")?;
                        let wire: Value =
                            serde_json::from_str(payload_str).map_err(|_| "Bad payload JSON")?;
                        let m = g.members.get_mut(conn).ok_or("No member")?;
                        if wire.get("from").and_then(Value::as_str) != Some(m.peer.as_str())
                            || wire.get("to").and_then(Value::as_str) != Some(self.owner.as_str())
                        {
                            return Err("Session envelope mismatch".into());
                        }
                        m.session.receive(&self.identity, &wire)
                    })();

                    match recv_res {
                        Ok(ReceiveOutcome::Reply { peer, reply }) => {
                            let envelope = json!({
                                "type": "peer",
                                "from": self.owner,
                                "to": peer,
                                "connection": conn,
                                "payload": serde_json::to_string(&reply).unwrap(),
                            });
                            if Self::enqueue(
                                &mut g,
                                &self.wakeup,
                                envelope,
                                Some(conn.to_string()),
                                None,
                                false,
                                false,
                                None,
                                false,
                            )
                            .is_err()
                            {
                                if Self::remove_locked(&mut g, &self.wakeup, conn) {
                                    removed.push(conn.to_string());
                                }
                            }
                        }
                        Ok(ReceiveOutcome::Data { peer, text }) => {
                            let parsed: Result<Value, _> = serde_json::from_str(&text);
                            match parsed {
                                Ok(body) if body.is_object() => {
                                    if let Some(m) = g.members.get(conn) {
                                        if let Some(sid) = m.session.session_id(&peer) {
                                            if m.authorized {
                                                self.subscribers_notify.notify_waiters();
                                            }
                                            dispatched = Some(DispatchedMessage {
                                                connection: conn.to_string(),
                                                sender: peer,
                                                body,
                                                sid,
                                            });
                                        }
                                    }
                                }
                                _ => {
                                    if Self::remove_locked(&mut g, &self.wakeup, conn) {
                                        removed.push(conn.to_string());
                                    }
                                }
                            }
                        }
                        Ok(ReceiveOutcome::Ready { .. }) => {}
                        Err(_) => {
                            if Self::remove_locked(&mut g, &self.wakeup, conn) {
                                removed.push(conn.to_string());
                            }
                        }
                    }
                }
                _ => {}
            }
        }

        for conn in removed {
            (self.on_remove)(&conn);
        }
        Ok(dispatched)
    }

    pub fn send(
        &self,
        recipient: &str,
        body: Value,
        expected_sid: Option<&str>,
        pairing: bool,
        ssh: bool,
    ) {
        let mut removed = Vec::new();
        {
            let mut g = self.inner.lock().unwrap();
            if g.closed {
                return;
            }
            let authorized = connecting_apps();
            let targets: Vec<(String, String)> = g
                .members
                .iter()
                .filter_map(|(conn, m)| {
                    let allowed = if ssh {
                        recipient == conn && m.ssh
                    } else {
                        !m.ssh
                            && m.ssh_key.is_none()
                            && (recipient == conn || recipient == m.peer)
                            && (authorized.contains(&m.peer) || (pairing && recipient == conn))
                    };
                    if !allowed || !m.session.ready(&m.peer) {
                        return None;
                    }
                    let sid = m.session.session_id(&m.peer)?;
                    if expected_sid.is_some_and(|e| e != sid) {
                        return None;
                    }
                    Some((conn.clone(), sid))
                })
                .collect();

            for (conn, sid) in targets {
                if Self::enqueue(
                    &mut g,
                    &self.wakeup,
                    body.clone(),
                    Some(conn.clone()),
                    Some(sid),
                    false,
                    pairing,
                    None,
                    ssh,
                )
                .is_err()
                {
                    if Self::remove_locked(&mut g, &self.wakeup, &conn) {
                        removed.push(conn);
                    }
                }
            }
        }
        for conn in removed {
            (self.on_remove)(&conn);
        }
    }

    pub fn is_ssh_connection(&self, connection: &str) -> bool {
        let g = self.inner.lock().unwrap();
        g.members
            .get(connection)
            .is_some_and(|m| m.ssh || m.ssh_key.is_some())
    }

    pub fn ssh_key(&self, connection: &str, peer: &str) -> Option<String> {
        let g = self.inner.lock().unwrap();
        let m = g.members.get(connection)?;
        if m.peer == peer && !m.ssh {
            m.ssh_key.clone()
        } else {
            None
        }
    }

    pub fn accept_ssh(&self, connection: &str, peer: &str, sid: &str) -> bool {
        let mut g = self.inner.lock().unwrap();
        let active_ssh = g.members.values().filter(|m| m.ssh).count();
        if active_ssh >= MAX_ACTIVE_SSH {
            return false;
        }
        let Some(m) = g.members.get_mut(connection) else {
            return false;
        };
        let Some(ref key) = m.ssh_key else {
            return false;
        };
        if m.peer != peer
            || m.ssh
            || m.session.session_id(&m.peer).as_deref() != Some(sid)
            || !ssh_allows(key)
        {
            return false;
        }
        m.ssh = true;
        true
    }

    pub fn remove(&self, connection: &str) {
        let did_remove = {
            let mut g = self.inner.lock().unwrap();
            Self::remove_locked(&mut g, &self.wakeup, connection)
        };
        if did_remove {
            (self.on_remove)(connection);
        }
    }

    pub fn publish(&self, snapshot: Value) {
        {
            let mut g = self.inner.lock().unwrap();
            g.snapshot = Some(snapshot);
            g.snapshot_revision += 1;
        }
        self.wakeup.notify_one();
    }

    pub fn has_members(&self) -> bool {
        !self.inner.lock().unwrap().members.is_empty()
    }

    fn refresh_locked(&self, g: &mut RoomInner) -> (HashSet<String>, Vec<String>) {
        let authorized = connecting_apps();
        let mut admissions = active_invitation_admissions(&self.owner);
        admissions.extend(ssh_admissions());

        if authorized != g.allowlist || g.status.expired(0) {
            g.allowlist = authorized.clone();
            g.status = StatusStream::new(self.owner.clone());
        }
        let current = (authorized.clone(), admissions.clone());
        if g.sent_allowlist.as_ref() != Some(&current) {
            g.sent_allowlist = Some(current);
            let mut peers_sorted: Vec<String> = authorized.iter().cloned().collect();
            peers_sorted.sort();
            let mut adm_sorted: Vec<String> = admissions.into_iter().collect();
            adm_sorted.sort();
            let _ = Self::enqueue(
                g,
                &self.wakeup,
                json!({
                    "type": "allowlist",
                    "peers": peers_sorted,
                    "admissions": adm_sorted,
                }),
                None,
                None,
                true,
                false,
                None,
                false,
            );
        }

        let now = mono_s();
        let mut to_remove = Vec::new();
        for (conn, m) in g.members.iter_mut() {
            if m.ssh_key.is_some() || m.ssh {
                let allowed = m.ssh_key.as_deref().is_some_and(ssh_allows);
                if !allowed || (!m.ssh && now >= m.deadline) {
                    to_remove.push(conn.clone());
                }
                continue;
            }
            if m.authorized && !authorized.contains(&m.peer) {
                to_remove.push(conn.clone());
                continue;
            }
            m.authorized = authorized.contains(&m.peer);
            if (!m.authorized || !m.session.ready(&m.peer)) && now >= m.deadline {
                to_remove.push(conn.clone());
            }
        }
        let mut removed = Vec::new();
        for conn in to_remove {
            if Self::remove_locked(g, &self.wakeup, &conn) {
                removed.push(conn);
            }
        }
        (authorized, removed)
    }

    pub fn has_subscribers(&self) -> bool {
        let (res, removed) = {
            let mut g = self.inner.lock().unwrap();
            if g.closed {
                return false;
            }
            let (_, removed) = self.refresh_locked(&mut g);
            let res = g
                .members
                .values()
                .any(|m| !m.ssh && m.ssh_key.is_none() && m.authorized && m.session.ready(&m.peer));
            (res, removed)
        };
        for c in removed {
            (self.on_remove)(&c);
        }
        res
    }

    pub fn next_message(&self) -> Option<String> {
        let (out_str, removed) = {
            let mut g = self.inner.lock().unwrap();
            if g.closed {
                return None;
            }
            let (authorized, mut removed) = self.refresh_locked(&mut g);

            let mut ready_msg: Option<Value> = None;
            while let Some(item) = g.queue.pop_front() {
                g.queued_bytes = g.queued_bytes.saturating_sub(item.size);
                if item.critical {
                    g.queued_critical_messages = g.queued_critical_messages.saturating_sub(1);
                    g.queued_critical_bytes = g.queued_critical_bytes.saturating_sub(item.size);
                }
                if let Some(ref dk) = item.dedupe_key {
                    g.queued_dedupe_keys.remove(dk);
                }
                if let Some(ref conn) = item.connection {
                    if !g.members.contains_key(conn) {
                        continue;
                    }
                    if let Some(ref sid) = item.sid {
                        let peer_name = {
                            let m = g.members.get(conn).unwrap();
                            if m.session.session_id(&m.peer).as_deref() != Some(sid.as_str()) {
                                continue;
                            }
                            if item.ssh {
                                if !m.ssh {
                                    continue;
                                }
                            } else if m.ssh
                                || m.ssh_key.is_some()
                                || (!authorized.contains(&m.peer) && !item.pairing)
                            {
                                continue;
                            }
                            m.peer.clone()
                        };
                        let plain = serde_json::to_string(&item.message).unwrap();
                        let enc_res = g
                            .members
                            .get_mut(conn)
                            .unwrap()
                            .session
                            .encrypt(&peer_name, &plain, Some(sid));
                        let Ok(encrypted) = enc_res else {
                            if Self::remove_locked(&mut g, &self.wakeup, conn) {
                                removed.push(conn.clone());
                            }
                            continue;
                        };
                        let env = json!({
                            "type": "peer",
                            "from": self.owner,
                            "to": peer_name,
                            "connection": conn,
                            "payload": serde_json::to_string(&encrypted).unwrap(),
                        });
                        if item.pairing && !authorized.contains(&peer_name) {
                            if Self::remove_locked(&mut g, &self.wakeup, conn) {
                                removed.push(conn.clone());
                            }
                        }
                        ready_msg = Some(env);
                        break;
                    }
                }
                ready_msg = Some(item.message);
                break;
            }

            if ready_msg.is_none() && g.snapshot.is_some() {
                for _ in 0..2 {
                    let mut recipients: Vec<(String, [u8; 32])> = Vec::new();
                    let mut install_out: Option<Value> = None;
                    let conn_keys: Vec<String> = g.members.keys().cloned().collect();
                    let mut broken = Vec::new();

                    for conn in conn_keys {
                        let (peer, sid, needs_install, existing_mac) = {
                            let Some(m) = g.members.get(&conn) else {
                                continue;
                            };
                            if m.ssh
                                || m.ssh_key.is_some()
                                || !authorized.contains(&m.peer)
                                || !m.session.ready(&m.peer)
                            {
                                continue;
                            }
                            let Some(sid) = m.session.session_id(&m.peer) else {
                                continue;
                            };
                            let needs = m.status_sid.as_deref() != Some(sid.as_str())
                                || m.status_epoch.as_deref() != Some(g.status.epoch.as_str());
                            (m.peer.clone(), sid, needs, m.status_mac)
                        };
                        if needs_install {
                            let mac = random_bytes::<32>();
                            let install_plain =
                                String::from_utf8(canonical(&g.status.installation(&mac))).unwrap();
                            let epoch = g.status.epoch.clone();
                            let enc = g.members.get_mut(&conn).unwrap().session.encrypt(
                                &peer,
                                &install_plain,
                                Some(&sid),
                            );
                            match enc {
                                Ok(payload) => {
                                    let m = g.members.get_mut(&conn).unwrap();
                                    m.status_sid = Some(sid);
                                    m.status_epoch = Some(epoch);
                                    m.status_mac = Some(mac);
                                    install_out = Some(json!({
                                        "type": "peer",
                                        "from": self.owner,
                                        "to": peer,
                                        "connection": conn,
                                        "payload": serde_json::to_string(&payload).unwrap(),
                                    }));
                                    break;
                                }
                                Err(_) => {
                                    broken.push(conn);
                                    continue;
                                }
                            }
                        } else if let Some(mac) = existing_mac {
                            recipients.push((conn, mac));
                        }
                    }

                    for b in broken {
                        if Self::remove_locked(&mut g, &self.wakeup, &b) {
                            removed.push(b);
                        }
                    }

                    if install_out.is_some() {
                        ready_msg = install_out;
                        break;
                    }
                    if recipients.is_empty() || g.status.revision == g.snapshot_revision {
                        break;
                    }
                    let snap = g.snapshot.clone().unwrap();
                    let extra = canonical(&snap).len() as u64
                        + g.status
                            .encoder
                            .previous
                            .as_ref()
                            .map(|p| canonical(p).len() as u64)
                            .unwrap_or(0)
                        + 1024;
                    if g.status.expired(extra) {
                        g.status = StatusStream::new(self.owner.clone());
                        continue;
                    }
                    let rev = g.snapshot_revision;
                    if let Ok(packet) = g.status.encrypt(snap, rev) {
                        let tag_payload = status_payload(&packet);
                        let mut auth_map = Map::new();
                        for (conn, mac) in recipients {
                            auth_map.insert(
                                conn,
                                Value::String(status_tag_from_payload(&mac, &tag_payload)),
                            );
                        }
                        ready_msg = Some(json!({
                            "type": "status",
                            "from": self.owner,
                            "payload": packet,
                            "auth": Value::Object(auth_map),
                        }));
                    }
                    break;
                }
            }

            let encoded = ready_msg.map(|mut msg| {
                g.sequence += 1;
                if let Some(obj) = msg.as_object_mut() {
                    obj.insert("sequence".into(), json!(g.sequence));
                }
                serde_json::to_string(&msg).unwrap()
            });
            (encoded, removed)
        };

        for c in removed {
            (self.on_remove)(&c);
        }
        out_str
    }
}

// ---- Relay Hub & Long-Running WSS Client ----

pub struct RelayHub {
    active_room: Mutex<Option<Arc<RelayRoom>>>,
    active_host: Mutex<Option<String>>,
    wake_reconnect: Notify,
    wake_poll: Notify,
    waiting_for_network: AtomicBool,
    pub terminal_manager: Arc<TerminalManager>,
    pub remote_ssh: Arc<RemoteSshManager>,
    rpc_slots: Arc<Semaphore>,
}

impl RelayHub {
    pub fn build(program: Arc<crate::program::ProgramBridge>) -> Arc<Self> {
        let hub = Arc::new_cyclic(|weak: &std::sync::Weak<RelayHub>| {
            let w = weak.clone();
            let send_peer: Arc<dyn Fn(&str, Value) + Send + Sync> = Arc::new(move |to, body| {
                if let Some(h) = w.upgrade() {
                    h.send_peer_payload(to, body);
                }
            });
            Self {
                active_room: Mutex::new(None),
                active_host: Mutex::new(None),
                wake_reconnect: Notify::new(),
                wake_poll: Notify::new(),
                waiting_for_network: AtomicBool::new(false),
                terminal_manager: Arc::new(TerminalManager::new(program, send_peer)),
                remote_ssh: Arc::new(RemoteSshManager::new()),
                rpc_slots: Arc::new(Semaphore::new(4)),
            }
        });
        hub
    }

    pub fn send_peer_payload(&self, to: &str, body: Value) {
        if let Some(room) = self.active_room.lock().unwrap().clone() {
            room.send(to, body, None, false, false);
        }
    }

    pub fn notify_allowlist(&self) {
        if let Some(room) = self.active_room.lock().unwrap().clone() {
            room.wakeup.notify_one();
        }
    }

    pub fn wake_reconnect(&self) {
        self.notify_allowlist();
        self.wake_reconnect.notify_waiters();
        let active_host = self.active_host.lock().unwrap().clone();
        if let Some(h) = active_host {
            if get_str("ApiHost").unwrap_or_default() != h {
                self.wake_poll.notify_waiters();
            }
        }
    }

    pub fn close_identity(&self, identity: &str) {
        self.terminal_manager.close_identity(identity);
    }

    pub fn close_all_terminals(&self) {
        self.terminal_manager.close_all();
    }

    fn start_netlink_watcher(self: &Arc<Self>, stop: Arc<AtomicBool>) {
        let hub = Arc::clone(self);
        let _ = thread::Builder::new()
            .name("relay-netlink".into())
            .spawn(move || {
                let fd = unsafe {
                    libc::socket(
                        libc::AF_NETLINK,
                        libc::SOCK_RAW | libc::SOCK_CLOEXEC,
                        libc::NETLINK_ROUTE,
                    )
                };
                if fd < 0 {
                    return;
                }
                let mut addr: libc::sockaddr_nl = unsafe { std::mem::zeroed() };
                addr.nl_family = libc::AF_NETLINK as u16;
                addr.nl_groups = NETLINK_ROUTE_GROUPS;
                if unsafe {
                    libc::bind(
                        fd,
                        &addr as *const _ as *const libc::sockaddr,
                        std::mem::size_of::<libc::sockaddr_nl>() as libc::socklen_t,
                    )
                } != 0
                {
                    unsafe { libc::close(fd) };
                    return;
                }
                let mut buf = [0u8; 4096];
                let mut pfd = libc::pollfd {
                    fd,
                    events: libc::POLLIN,
                    revents: 0,
                };
                while !stop.load(Ordering::Relaxed) {
                    let rc = unsafe { libc::poll(&mut pfd, 1, 1000) };
                    if rc <= 0 {
                        continue;
                    }
                    let n = unsafe { libc::recv(fd, buf.as_mut_ptr() as *mut libc::c_void, buf.len(), 0) };
                    if n <= 0 {
                        break;
                    }
                    // Drain bursts for 100 ms before waking reconnect.
                    while unsafe { libc::poll(&mut pfd, 1, 100) } > 0 {
                        let d = unsafe { libc::recv(fd, buf.as_mut_ptr() as *mut libc::c_void, buf.len(), 0) };
                        if d <= 0 {
                            break;
                        }
                    }
                    if hub.waiting_for_network.load(Ordering::Relaxed) {
                        hub.wake_reconnect.notify_waiters();
                    }
                }
                unsafe { libc::close(fd) };
            });
    }
}

fn configure_tcp_socket(stream: &TcpStream) {
    let fd = stream.as_raw_fd();
    let _ = stream.set_nodelay(true);
    unsafe {
        let on: libc::c_int = 1;
        let user_timeout: libc::c_int = 16_000;
        let keepidle: libc::c_int = 7;
        let keepintvl: libc::c_int = 7;
        let keepcnt: libc::c_int = 2;
        libc::setsockopt(
            fd,
            libc::SOL_SOCKET,
            libc::SO_KEEPALIVE,
            &on as *const _ as *const libc::c_void,
            std::mem::size_of::<libc::c_int>() as libc::socklen_t,
        );
        libc::setsockopt(
            fd,
            libc::IPPROTO_TCP,
            libc::TCP_USER_TIMEOUT,
            &user_timeout as *const _ as *const libc::c_void,
            std::mem::size_of::<libc::c_int>() as libc::socklen_t,
        );
        libc::setsockopt(
            fd,
            libc::IPPROTO_TCP,
            libc::TCP_KEEPIDLE,
            &keepidle as *const _ as *const libc::c_void,
            std::mem::size_of::<libc::c_int>() as libc::socklen_t,
        );
        libc::setsockopt(
            fd,
            libc::IPPROTO_TCP,
            libc::TCP_KEEPINTVL,
            &keepintvl as *const _ as *const libc::c_void,
            std::mem::size_of::<libc::c_int>() as libc::socklen_t,
        );
        libc::setsockopt(
            fd,
            libc::IPPROTO_TCP,
            libc::TCP_KEEPCNT,
            &keepcnt as *const _ as *const libc::c_void,
            std::mem::size_of::<libc::c_int>() as libc::socklen_t,
        );
        if let Ok(addr) = stream.peer_addr() {
            if addr.is_ipv4() {
                libc::setsockopt(
                    fd,
                    libc::IPPROTO_IP,
                    libc::IP_TOS,
                    &RELAY_DSCP_TOS as *const _ as *const libc::c_void,
                    std::mem::size_of::<libc::c_int>() as libc::socklen_t,
                );
            } else {
                libc::setsockopt(
                    fd,
                    libc::IPPROTO_IPV6,
                    libc::IPV6_TCLASS,
                    &RELAY_DSCP_TOS as *const _ as *const libc::c_void,
                    std::mem::size_of::<libc::c_int>() as libc::socklen_t,
                );
            }
        }
    }
}

fn backoff_duration(retries: u32, long: bool) -> Duration {
    let cap: f64 = if long { 120.0 } else { 10.0 };
    let exp = 2.0_f64.powi(retries.min(7) as i32);
    let ceil = cap.min(exp);
    let r = u32::from_le_bytes(random_bytes::<4>()) as f64 / (u32::MAX as f64);
    Duration::from_secs_f64(ceil * (0.5 + 0.5 * r))
}

fn is_not_registered_error(err: &WsError) -> bool {
    if let WsError::Http(resp) = err {
        if resp.status().as_u16() == 403 {
            if let Some(body) = resp.body() {
                if let Ok(v) = serde_json::from_slice::<Value>(body) {
                    return v
                        .pointer("/error/code")
                        .and_then(Value::as_str)
                        == Some("registration_required");
                }
            }
        }
    }
    false
}

fn handle_ssh_event(
    hub: &Arc<RelayHub>,
    room: &Arc<RelayRoom>,
    connection: &str,
    sender: &str,
    sid: &str,
    owner: &str,
    payload: &Value,
) {
    let Some(obj) = payload.as_object() else {
        room.remove(connection);
        return;
    };
    let action = obj.get("action").and_then(Value::as_str).unwrap_or("");
    if action == "open" {
        let Some(session_id) = obj.get("sessionId").and_then(Value::as_str) else {
            room.remove(connection);
            return;
        };
        let Some(signature) = obj.get("signature").and_then(Value::as_str) else {
            room.remove(connection);
            return;
        };
        let Some(key) = room.ssh_key(connection, sender) else {
            room.remove(connection);
            return;
        };
        if !verify_ssh_sig(&key, owner, sid, signature) || !room.accept_ssh(connection, sender, sid)
        {
            room.remove(connection);
            return;
        }
        let r_send = Arc::clone(room);
        let conn_s = connection.to_string();
        let sid_s = sid.to_string();
        let send_fn: StreamSendFn = Arc::new(move |pl| {
            r_send.send(
                &conn_s,
                json!({ "type": "event", "name": "ssh", "payload": pl }),
                Some(&sid_s),
                false,
                true,
            );
        });
        if hub
            .remote_ssh
            .open_tunnel(connection, sid, session_id, key, send_fn)
            .is_err()
        {
            room.remove(connection);
        }
        return;
    }
    match hub.remote_ssh.handle_existing(connection, sid, payload) {
        Ok(closed) => {
            if closed {
                room.remove(connection);
            }
        }
        Err(_) => room.remove(connection),
    }
}

fn handle_peer_message(
    hub: &Arc<RelayHub>,
    agent: &Arc<AgentContext>,
    room: &Arc<RelayRoom>,
    msg: DispatchedMessage,
) {
    let DispatchedMessage {
        connection,
        sender,
        body,
        sid,
    } = msg;
    let owner = room.owner().to_string();

    if room.is_ssh_connection(&connection) {
        if body.get("type").and_then(Value::as_str) == Some("event")
            && body.get("name").and_then(Value::as_str) == Some("ssh")
        {
            let payload = body.get("payload").cloned().unwrap_or(Value::Null);
            let action = payload.get("action").and_then(Value::as_str).unwrap_or("");
            if action == "open" {
                let h = Arc::clone(hub);
                let r = Arc::clone(room);
                tokio::task::spawn_blocking(move || {
                    handle_ssh_event(&h, &r, &connection, &sender, &sid, &owner, &payload);
                });
            } else {
                handle_ssh_event(hub, room, &connection, &sender, &sid, &owner, &payload);
            }
        } else {
            room.remove(&connection);
        }
        return;
    }

    if body.get("type").and_then(Value::as_str) == Some("event")
        && body.get("name").and_then(Value::as_str) == Some("ssh")
    {
        room.remove(&connection);
        return;
    }

    if body.get("type").and_then(Value::as_str) == Some("pair-request") {
        let ok = (|| -> Result<(), String> {
            if body.get("publicKey").and_then(Value::as_str) != Some(sender.as_str()) {
                return Err("Invalid pairing invitation".into());
            }
            let token = body
                .get("pairToken")
                .and_then(Value::as_str)
                .ok_or("Invalid pairing invitation")?;
            let (perms, expires_at) =
                verify_pair_token(token, &owner).ok_or("Invalid pairing invitation")?;
            if perms.read {
                agent.program.require_idle().map_err(|e| e.message)?;
            }
            let spk = body
                .get("storagePublicKey")
                .and_then(Value::as_str)
                .ok_or("Invalid recording public key")?;
            let label = body.get("label").and_then(Value::as_str).map(ToString::to_string);
            authorize_app(&sender, spk, perms, label, expires_at)?;
            room.send(
                &connection,
                json!({
                    "type": "pair-response",
                    "publicKey": owner,
                    "deviceType": device_type(),
                    "name": get_device_name(),
                    "permissions": perms.to_value(),
                }),
                Some(&sid),
                true,
                false,
            );
            hub.notify_allowlist();
            Ok(())
        })();
        if let Err(e) = ok {
            eprintln!("vamosd: relay pair-request failed: {e}");
        }
        return;
    }

    let Some(perms) = app_permissions(&sender) else {
        return;
    };
    if !perms.read {
        return;
    }

    if body.get("type").and_then(Value::as_str) == Some("event") {
        if body.get("name").and_then(Value::as_str) == Some("terminal") && perms.write {
            let payload = body.get("payload").cloned().unwrap_or(Value::Null);
            let action = payload.get("action").and_then(Value::as_str).unwrap_or("");
            if action == "open" || action == "close" {
                let tm = Arc::clone(&hub.terminal_manager);
                let conn_c = connection.clone();
                let snd_c = sender.clone();
                tokio::task::spawn_blocking(move || {
                    tm.handle(&conn_c, &payload, &snd_c);
                });
            } else {
                hub.terminal_manager.handle(&connection, &payload, &sender);
            }
        }
        return;
    }

    if let Some(method) = body.get("method").and_then(Value::as_str) {
        let needs_thread =
            BLOCKING_METHODS.contains(&method) || agent.program.provides(method);
        if !needs_thread {
            let resp = agent.route(&sender, "relay", &body);
            room.send(&connection, resp, Some(&sid), false, false);
            return;
        }
        let Ok(permit) = Arc::clone(&hub.rpc_slots).try_acquire_owned() else {
            room.send(
                &connection,
                json!({
                    "jsonrpc": "2.0",
                    "id": body.get("id").cloned().unwrap_or(Value::Null),
                    "error": { "code": -32000, "message": "Too many requests. Try again." },
                }),
                Some(&sid),
                false,
                false,
            );
            return;
        };
        let ag = Arc::clone(agent);
        let rm = Arc::clone(room);
        tokio::task::spawn_blocking(move || {
            let _p = permit;
            let resp = ag.route(&sender, "relay", &body);
            rm.send(&connection, resp, Some(&sid), false, false);
        });
    }
}

pub async fn run_relay(
    hub: Arc<RelayHub>,
    agent: Arc<AgentContext>,
    stop: Arc<AtomicBool>,
) {
    hub.start_netlink_watcher(Arc::clone(&stop));
    let dongle_id = agent.identity.identity().to_string();
    let mut conn_retries: u32 = 0;

    while !stop.load(Ordering::Relaxed) {
        let relay_host = get_str("ApiHost").unwrap_or_default();
        if relay_host.is_empty() {
            tokio::select! {
                _ = tokio::time::sleep(Duration::from_secs(30)) => {}
                _ = hub.wake_reconnect.notified() => {}
            }
            continue;
        }

        let ws_uri = match relay_url(&relay_host) {
            Ok(base) => format!("{base}/v1/devices/{dongle_id}/relay/{dongle_id}"),
            Err(_) => {
                tokio::time::sleep(Duration::from_secs(30)).await;
                continue;
            }
        };

        let mut unregistered = false;
        let conn_res = connect_and_run_session(&hub, &agent, &ws_uri, &relay_host, &stop).await;
        match conn_res {
            Ok(had_ready) => {
                if had_ready {
                    conn_retries = 0;
                } else {
                    conn_retries = conn_retries.saturating_add(1);
                }
            }
            Err(RelaySessionError::NotRegistered) => {
                unregistered = true;
                eprintln!("vamosd: relay not registered (403 registration_required), retry={conn_retries}");
                conn_retries = conn_retries.saturating_add(1);
            }
            Err(RelaySessionError::Other(msg)) => {
                eprintln!("vamosd: relay disconnected: {msg} (retry={conn_retries})");
                conn_retries = conn_retries.saturating_add(1);
            }
        }

        if stop.load(Ordering::Relaxed) {
            break;
        }
        if !unregistered {
            hub.waiting_for_network.store(true, Ordering::Relaxed);
        }
        let delay = backoff_duration(conn_retries, unregistered);
        let woke = tokio::select! {
            _ = tokio::time::sleep(delay) => false,
            _ = hub.wake_reconnect.notified() => true,
        };
        hub.waiting_for_network.store(false, Ordering::Relaxed);
        if woke {
            conn_retries = 0;
        }
    }
}

enum RelaySessionError {
    NotRegistered,
    Other(String),
}

async fn connect_and_run_session(
    hub: &Arc<RelayHub>,
    agent: &Arc<AgentContext>,
    ws_uri: &str,
    relay_host: &str,
    stop: &Arc<AtomicBool>,
) -> Result<bool, RelaySessionError> {
    let parsed = Url::parse(ws_uri).map_err(|e| RelaySessionError::Other(format!("bad url: {e}")))?;
    let host = parsed
        .host_str()
        .ok_or_else(|| RelaySessionError::Other("missing host".into()))?;
    let port = parsed.port_or_known_default().unwrap_or(443);

    let tcp = tokio::time::timeout(
        Duration::from_secs(30),
        TcpStream::connect((host, port)),
    )
    .await
    .map_err(|_| RelaySessionError::Other("tcp connect timeout".into()))?
    .map_err(|e| RelaySessionError::Other(format!("tcp connect failed: {e}")))?;

    configure_tcp_socket(&tcp);

    let ws_cfg = WebSocketConfig::default();
    let (mut ws, _) = tokio::time::timeout(
        Duration::from_secs(30),
        tokio_tungstenite::client_async_tls_with_config(ws_uri, tcp, Some(ws_cfg), None),
    )
    .await
    .map_err(|_| RelaySessionError::Other("ws handshake timeout".into()))?
    .map_err(|e| {
        if is_not_registered_error(&e) {
            RelaySessionError::NotRegistered
        } else {
            RelaySessionError::Other(format!("ws handshake failed: {e}"))
        }
    })?;

    // Challenge / authenticate / ready handshake
    let challenge_msg = tokio::time::timeout(Duration::from_secs(30), ws.next())
        .await
        .map_err(|_| RelaySessionError::Other("challenge timeout".into()))?
        .ok_or_else(|| RelaySessionError::Other("closed before challenge".into()))?
        .map_err(|e| RelaySessionError::Other(format!("challenge recv: {e}")))?;

    let challenge_text = challenge_msg
        .into_text()
        .map_err(|_| RelaySessionError::Other("non-text challenge".into()))?;
    let challenge_val: Value = serde_json::from_str(&challenge_text)
        .map_err(|_| RelaySessionError::Other("bad challenge JSON".into()))?;
    if challenge_val.get("type").and_then(Value::as_str) != Some("challenge") {
        return Err(RelaySessionError::Other("missing challenge".into()));
    }
    let challenge = challenge_val
        .get("challenge")
        .and_then(Value::as_str)
        .ok_or_else(|| RelaySessionError::Other("missing challenge string".into()))?;

    let did = agent.identity.identity();
    let proof = format!("asius-room-auth-pq-v1\n{did}\n{did}\n{challenge}\n");
    let sig = b64(&agent.identity.sign(proof.as_bytes()));
    let auth_frame = serde_json::to_string(&json!({
        "type": "authenticate",
        "signature": sig,
        "key": b64(agent.identity.signing_public_bytes()),
    }))
    .unwrap();
    ws.send(WsMessage::Text(auth_frame.into()))
        .await
        .map_err(|e| RelaySessionError::Other(format!("auth send: {e}")))?;

    let ready_msg = tokio::time::timeout(Duration::from_secs(30), ws.next())
        .await
        .map_err(|_| RelaySessionError::Other("ready timeout".into()))?
        .ok_or_else(|| RelaySessionError::Other("closed before ready".into()))?
        .map_err(|e| RelaySessionError::Other(format!("ready recv: {e}")))?;
    let ready_text = ready_msg
        .into_text()
        .map_err(|_| RelaySessionError::Other("non-text ready".into()))?;
    let ready_val: Value = serde_json::from_str(&ready_text)
        .map_err(|_| RelaySessionError::Other("bad ready JSON".into()))?;
    if ready_val.get("type").and_then(Value::as_str) != Some("ready") {
        return Err(RelaySessionError::Other("relay auth rejected".into()));
    }

    eprintln!("vamosd: relay connected ({ws_uri})");

    let h_rem = Arc::clone(hub);
    let on_remove: Arc<dyn Fn(&str) + Send + Sync> = Arc::new(move |conn| {
        h_rem.terminal_manager.close_peer(conn);
        h_rem.remote_ssh.close(conn);
    });
    let room = Arc::new(RelayRoom::new(Arc::clone(&agent.identity), on_remove));
    *hub.active_room.lock().unwrap() = Some(Arc::clone(&room));
    *hub.active_host.lock().unwrap() = Some(relay_host.to_string());
    room.wakeup.notify_one();

    let (mut sink, mut stream) = ws.split();
    let end_flag = Arc::new(AtomicBool::new(false));
    let end_notify = Arc::new(Notify::new());

    // Live-state 5 Hz task (sleeps on subscribers_notify when no subscribers)
    let ls_room = Arc::clone(&room);
    let ls_agent = Arc::clone(agent);
    let ls_end = Arc::clone(&end_flag);
    let ls_end_n = Arc::clone(&end_notify);
    let ls_stop = Arc::clone(stop);
    let live_task = tokio::spawn(async move {
        while !ls_end.load(Ordering::Relaxed) && !ls_stop.load(Ordering::Relaxed) {
            if ls_room.has_subscribers() {
                let started = Instant::now();
                let ag = Arc::clone(&ls_agent);
                if let Ok(snap) = tokio::task::spawn_blocking(move || ag.live_snapshot()).await {
                    ls_room.publish(snap);
                }
                let elapsed = started.elapsed();
                let wait = LIVE_STATE_INTERVAL.saturating_sub(elapsed);
                if !wait.is_zero() {
                    tokio::select! {
                        _ = tokio::time::sleep(wait) => {}
                        _ = ls_end_n.notified() => break,
                    }
                }
            } else {
                tokio::select! {
                    _ = ls_room.subscribers_notify.notified() => {}
                    _ = ls_end_n.notified() => break,
                }
            }
        }
    });

    // Main multiplexed WS read / write / ping / ApiHost watcher loop
    let mut last_pong = Instant::now();
    let mut ping_interval = tokio::time::interval(PING_INTERVAL);
    ping_interval.tick().await; // consume immediate first tick; send first ping after 10s (or send immediately below)
    let mut host_check = tokio::time::interval(Duration::from_secs(30));
    host_check.tick().await;

    // Drain initial allowlist immediately before waiting
    loop {
        if stop.load(Ordering::Relaxed) {
            break;
        }
        while let Some(outbound) = room.next_message() {
            if sink.send(WsMessage::Text(outbound.into())).await.is_err() {
                end_flag.store(true, Ordering::SeqCst);
                break;
            }
        }
        if end_flag.load(Ordering::Relaxed) {
            break;
        }

        let idle_wait = if room.has_members() {
            Duration::from_secs(15)
        } else {
            Duration::from_secs(60)
        };

        tokio::select! {
            biased;
            _ = hub.wake_poll.notified() => {
                if get_str("ApiHost").unwrap_or_default() != relay_host {
                    break;
                }
            }
            _ = room.wakeup.notified() => {
                // Next loop iteration drains room.next_message().
            }
            frame = stream.next() => {
                match frame {
                    Some(Ok(WsMessage::Text(txt))) => {
                        if let Ok(val) = serde_json::from_str::<Value>(&txt) {
                            match room.receive(&val) {
                                Ok(Some(dispatched)) => {
                                    handle_peer_message(hub, agent, &room, dispatched);
                                }
                                Ok(None) => {}
                                Err(e) => {
                                    eprintln!("vamosd: relay queue full: {e}");
                                    break;
                                }
                            }
                        }
                    }
                    Some(Ok(WsMessage::Ping(p))) => {
                        last_pong = Instant::now();
                        if sink.send(WsMessage::Pong(p)).await.is_err() {
                            break;
                        }
                    }
                    Some(Ok(WsMessage::Pong(_))) => {
                        last_pong = Instant::now();
                    }
                    Some(Ok(WsMessage::Close(_))) | None => {
                        break;
                    }
                    Some(Ok(_)) => {}
                    Some(Err(_)) => {
                        break;
                    }
                }
            }
            _ = ping_interval.tick() => {
                if last_pong.elapsed() > RECONNECT_TIMEOUT {
                    eprintln!("vamosd: relay pong timeout");
                    break;
                }
                if sink.send(WsMessage::Ping(Vec::new().into())).await.is_err() {
                    break;
                }
            }
            _ = host_check.tick() => {
                if get_str("ApiHost").unwrap_or_default() != relay_host {
                    break;
                }
            }
            _ = tokio::time::sleep(idle_wait) => {
                // Triggers room.next_message() -> refresh_locked() for member expiry.
            }
        }
    }

    end_flag.store(true, Ordering::SeqCst);
    end_notify.notify_waiters();
    room.clear();
    *hub.active_room.lock().unwrap() = None;
    *hub.active_host.lock().unwrap() = None;
    let _ = live_task.await;
    hub.terminal_manager.close_all();
    hub.remote_ssh.close_all();
    Ok(true)
}
