"""Device-owned relay room. The server never receives session keys."""
from collections import deque
from dataclasses import dataclass
import json
import secrets
import threading
import time

from cryptography.exceptions import InvalidSignature, InvalidTag

from vamos.vamosd.session import SecureSession, canonical
from vamos.vamosd.status_stream import StatusStream, status_payload, status_tag_from_payload

MAX_CRITICAL_MESSAGES = 512
MAX_CRITICAL_BYTES = 8 * 1024 * 1024
MAX_ACTIVE_SSH = 8
MAX_PENDING_SSH = 8
PENDING_SSH_TTL_S = 5.0

@dataclass
class Member:
  peer: str
  session: SecureSession
  deadline: float
  authorized: bool = False
  status_sid: str | None = None
  status_epoch: str | None = None
  status_mac: bytes | None = None
  ssh_key: str | None = None  # admitted with this key's SSH admission (remote_ssh.py)
  ssh: bool = False  # the key signed this session: tunnel messages only


class RelayRoom:
  def __init__(self, identity, authorized, invitation, dispatch, now=time.monotonic, on_remove=None, admissions=None,
               ssh_key_for=None, ssh_allows=None):
    self.identity = identity
    self.owner = SecureSession(identity, "web").public_key
    self.authorized, self.invitation, self.dispatch, self.now = authorized, invitation, dispatch, now
    self.admissions = admissions if admissions is not None else (lambda: frozenset())
    self.ssh_key_for = ssh_key_for if ssh_key_for is not None else (lambda admission: None)
    self.ssh_allows = ssh_allows if ssh_allows is not None else (lambda key: False)
    self.on_remove = on_remove
    self.members: dict[str, Member] = {}
    self.queue = deque()
    self.queued_bytes = 0
    self.queued_critical_messages = 0
    self.queued_critical_bytes = 0
    self.queued_dedupe_keys = set()
    self.lock = threading.RLock()
    self.wakeup = threading.Event()
    self.subscribers_event = threading.Event()
    self.sequence = 0
    self.snapshot = None
    self.snapshot_revision = 0
    self.closed = False
    self.allowlist = frozenset(authorized())
    self.sent_allowlist: tuple[frozenset[str], frozenset[str]] | None = None
    self.status = StatusStream(self.owner, now)

  def clear(self):
    removed = []
    with self.lock:
      self.closed = True
      removed = list(self.members.keys())
      for member in self.members.values():
        member.session.clear()
      self.members.clear()
      self.queue.clear()
      self.queued_bytes = 0
      self.queued_critical_messages = 0
      self.queued_critical_bytes = 0
      self.queued_dedupe_keys.clear()
      self.snapshot = None
      self.status = None
      self.wakeup.set()
      self.subscribers_event.set()
    if self.on_remove is not None:
      for connection in removed:
        self.on_remove(connection)

  def _drop_queued_for(self, connection):
    if not self.queue:
      return
    kept = deque()
    queued_bytes = 0
    queued_critical_messages = 0
    queued_critical_bytes = 0
    dedupe_keys = set()
    for item in self.queue:
      if item[1] == connection:
        continue
      kept.append(item)
      queued_bytes += item[3]
      if item[5]:
        queued_critical_messages += 1
        queued_critical_bytes += item[3]
      if item[6] is not None:
        dedupe_keys.add(item[6])
    self.queue = kept
    self.queued_bytes = queued_bytes
    self.queued_critical_messages = queued_critical_messages
    self.queued_critical_bytes = queued_critical_bytes
    self.queued_dedupe_keys = dedupe_keys

  def _queue(self, message, connection=None, sid=None, *, critical=False, pairing=False, dedupe_key=None, ssh=False):
    if dedupe_key is not None and dedupe_key in self.queued_dedupe_keys:
      return
    size = len(canonical(message))
    if not critical and (len(self.queue) >= 128 or self.queued_bytes + size > 2 * 1024 * 1024):
      raise BufferError("Relay output queue is full")
    if critical and (self.queued_critical_messages >= MAX_CRITICAL_MESSAGES
                     or self.queued_critical_bytes + size > MAX_CRITICAL_BYTES):
      raise BufferError("Relay critical output queue is full")
    self.queue.append((message, connection, sid, size, pairing, critical, dedupe_key, ssh))
    self.queued_bytes += size
    if critical:
      self.queued_critical_messages += 1
      self.queued_critical_bytes += size
    if dedupe_key is not None:
      self.queued_dedupe_keys.add(dedupe_key)
    self.wakeup.set()

  def _remove_locked(self, connection):
    member = self.members.pop(connection, None)
    if member:
      member.session.clear()
      self._drop_queued_for(connection)
      self._queue({"type": "remove", "connection": connection}, critical=True)
    return member is not None

  def _notify_removed(self, connections):
    if self.on_remove is not None:
      for connection in connections:
        self.on_remove(connection)

  def receive(self, message):
    removed = []
    with self.lock:
      if self.closed:
        return
      kind, connection = message.get("type"), message.get("connection")
      if kind == "join":
        peer, admission = message.get("from"), message.get("admission", "")
        authorized = isinstance(peer, str) and peer in self.authorized()
        invited = not authorized and self.invitation(admission)
        ssh_key = None if authorized or invited else self.ssh_key_for(admission)
        if ssh_key is not None:
          now = self.now()
          for existing_conn, existing in list(self.members.items()):
            if existing.ssh_key is not None and not existing.ssh and now >= existing.deadline:
              if self._remove_locked(existing_conn):
                removed.append(existing_conn)
        active_ssh = sum(m.ssh for m in self.members.values()) if ssh_key is not None else 0
        if (not isinstance(connection, str) or connection in self.members or not isinstance(peer, str)
            or (not authorized and not invited and ssh_key is None)
            or (ssh_key is not None and active_ssh >= MAX_ACTIVE_SSH)):
          self._queue({"type": "remove", "connection": connection}, critical=True)
        else:
          if ssh_key is not None:
            pending_ssh = [c for c, m in self.members.items() if m.ssh_key is not None and not m.ssh]
            while len(pending_ssh) >= MAX_PENDING_SSH or (len(self.members) >= 64 and pending_ssh):
              oldest = min(pending_ssh, key=lambda c: self.members[c].deadline)
              pending_ssh.remove(oldest)
              if self._remove_locked(oldest):
                removed.append(oldest)
          if len(self.members) >= 64:
            self._queue({"type": "remove", "connection": connection}, critical=True)
          else:
            ttl = PENDING_SSH_TTL_S if ssh_key is not None else 15
            self.members[connection] = Member(peer, SecureSession(self.identity, "web"), self.now() + ttl, authorized, ssh_key=ssh_key)
            self._queue({"type": "admit", "connection": connection}, critical=True)
            if not ssh_key:
              self.subscribers_event.set()
        sid = None
      elif kind == "leave":
        if self._remove_locked(connection):
          removed.append(connection)
      elif kind == "peer":
        # Acknowledge even invalid ciphertext. Bad traffic cannot fill the server queue.
        if type(message.get("delivery")) is int:
          delivery = message["delivery"]
          self._queue({"type": "ack", "delivery": delivery}, critical=True, dedupe_key=("ack", delivery))
        member = self.members.get(connection)
        if not member or message.get("from") != member.peer or message.get("to") != self.owner:
          return
        try:
          wire = json.loads(message["payload"])
          if not isinstance(wire, dict) or wire.get("from") != member.peer or wire.get("to") != self.owner:
            raise ValueError("Session envelope mismatch")
          result = member.session.receive(wire)
          body = json.loads(result["text"]) if "text" in result else None
          if "text" in result and not isinstance(body, dict):
            raise ValueError("Invalid private body")
        except (ValueError, TypeError, KeyError, InvalidSignature, InvalidTag):
          if self._remove_locked(connection):
            removed.append(connection)
          result = None
        if result is not None:
          if "reply" in result:
            try:
              self._queue({"type": "peer", "from": self.owner, "to": member.peer, "connection": connection,
                           "payload": json.dumps(result["reply"])}, connection)
            except BufferError:
              if self._remove_locked(connection):
                removed.append(connection)
              result = None
          if result is not None and "text" in result:
            # Bind a delayed response to this exact connection and authenticated session.
            sid = member.session.session_id(member.peer)
            peer = member.peer
            if member.authorized:
              self.subscribers_event.set()
          else:
            sid = None
        else:
          sid = None
      else:
        return
    if removed:
      self._notify_removed(removed)
      return
    if kind == "peer" and sid is not None:
      self.dispatch(connection, peer, body, sid)

  def send(self, recipient, body, expected_sid=None, *, pairing=False, ssh=False):
    """pairing: the pair-response to the invited connection. A storage app gets it although it may not connect.
    ssh: a tunnel message to one connection that proved an SSH key (remote_ssh.py). Nothing else reaches it."""
    removed = []
    with self.lock:
      if self.closed:
        return
      authorized = self.authorized()
      for connection, member in list(self.members.items()):
        if ssh:
          allowed = recipient == connection and member.ssh
        else:
          allowed = (not member.ssh and member.ssh_key is None
                     and recipient in (connection, member.peer)
                     and (member.peer in authorized or (pairing and recipient == connection)))
        if not allowed or not member.session.ready(member.peer):
          continue
        sid = member.session.session_id(member.peer)
        if expected_sid is None or sid == expected_sid:
          try:
            self._queue(body, connection, sid, pairing=pairing, ssh=ssh)
          except BufferError:
            if self._remove_locked(connection):
              removed.append(connection)
    self._notify_removed(removed)

  def is_ssh_connection(self, connection):
    """True for any connection admitted via SSH (pending authentication or active tunnel)."""
    with self.lock:
      member = self.members.get(connection)
      return member is not None and (member.ssh or member.ssh_key is not None)

  def ssh_key(self, connection, peer):
    """The SSH key that admitted a connection whose session has not yet proved it."""
    with self.lock:
      member = self.members.get(connection)
      return member.ssh_key if member is not None and member.peer == peer and not member.ssh else None

  def accept_ssh(self, connection, peer, sid):
    """Bind a connection to the SSH tunnel after its key signed session `sid`."""
    with self.lock:
      member = self.members.get(connection)
      if (member is None or member.peer != peer or member.ssh_key is None or member.ssh
          or sum(m.ssh for m in self.members.values()) >= MAX_ACTIVE_SSH
          or member.session.session_id(member.peer) != sid or not self.ssh_allows(member.ssh_key)):
        return False
      member.ssh = True
      return True

  def remove(self, connection):
    with self.lock:
      removed = self._remove_locked(connection)
    if removed:
      self._notify_removed([connection])

  def publish(self, snapshot):
    with self.lock:
      self.snapshot = snapshot  # Each connection sends only the latest unsent state.
      self.snapshot_revision += 1
      self.wakeup.set()

  def _refresh_locked(self):
    authorized = frozenset(self.authorized())
    active_admissions = frozenset(self.admissions())
    if authorized != self.allowlist or self.status.expired():
      self.allowlist = authorized
      self.status = StatusStream(self.owner, self.now)
    current = (authorized, active_admissions)
    if current != self.sent_allowlist:
      self.sent_allowlist = current
      self._queue({"type": "allowlist", "peers": sorted(authorized), "admissions": sorted(active_admissions)}, critical=True)
    removed = []
    for connection, member in list(self.members.items()):
      if member.ssh_key is not None or member.ssh:
        if member.ssh_key is None or not self.ssh_allows(member.ssh_key):
          # SSH was turned off or the key was removed.
          if self._remove_locked(connection):
            removed.append(connection)
        elif not member.ssh and self.now() >= member.deadline:
          if self._remove_locked(connection):
            removed.append(connection)
        continue
      if member.authorized and member.peer not in authorized:
        if self._remove_locked(connection):
          removed.append(connection)
        continue
      member.authorized = member.peer in authorized
      if member.peer not in authorized or not member.session.ready(member.peer):
        if self.now() >= member.deadline:
          if self._remove_locked(connection):
            removed.append(connection)
    return authorized, removed

  def refresh(self):
    with self.lock:
      if self.closed:
        return frozenset()
      authorized, removed = self._refresh_locked()
    self._notify_removed(removed)
    return authorized

  def has_subscribers(self):
    with self.lock:
      if self.closed:
        return False
      _, removed = self._refresh_locked()
      result = any(not m.ssh and m.ssh_key is None and m.authorized and m.session.ready(m.peer) for m in self.members.values())
    self._notify_removed(removed)
    return result

  def next_message(self):
    removed = []
    with self.lock:
      if self.closed:
        return None
      authorized, removed = self._refresh_locked()
      while self.queue:
        message, connection, sid, size, pairing, critical, dedupe_key, is_ssh = self.queue.popleft()
        self.queued_bytes -= size
        if critical:
          self.queued_critical_messages -= 1
          self.queued_critical_bytes -= size
        if dedupe_key is not None:
          self.queued_dedupe_keys.discard(dedupe_key)
        member = self.members.get(connection) if connection else None
        if connection and member is None:
          continue
        if sid:
          if member.session.session_id(member.peer) != sid:
            continue
          if is_ssh:
            if not member.ssh:
              continue
          elif member.ssh or member.ssh_key is not None or (member.peer not in authorized and not pairing):
            continue
          try:
            encrypted = member.session.encrypt(member.peer, json.dumps(message), expected_sid=sid)
          except ValueError:
            if self._remove_locked(connection):
              removed.append(connection)
            continue
          message = {"type": "peer", "from": self.owner, "to": member.peer, "connection": connection,
                     "payload": json.dumps(encrypted)}
          # A storage-only peer gets its encrypted pair-response, then leaves the room.
          if pairing and member.peer not in authorized:
            if self._remove_locked(connection):
              removed.append(connection)
        break
      else:
        if self.snapshot is None:
          out = None
        else:
          out = None
          for _ in range(2):
            recipients = {}
            out = None
            for connection, member in list(self.members.items()):
              if member.ssh or member.ssh_key is not None or member.peer not in authorized or not member.session.ready(member.peer):
                continue
              sid = member.session.session_id(member.peer)
              if sid != member.status_sid or member.status_epoch != self.status.epoch:
                mac = secrets.token_bytes(32)
                try:
                  payload = member.session.encrypt(member.peer, canonical(self.status.installation(mac)).decode(), expected_sid=sid)
                except ValueError:
                  if self._remove_locked(connection):
                    removed.append(connection)
                  continue
                member.status_sid, member.status_epoch, member.status_mac = sid, self.status.epoch, mac
                out = {"type": "peer", "from": self.owner, "to": member.peer, "connection": connection,
                       "payload": json.dumps(payload)}
                break
              recipients[connection] = member.status_mac
            if out is not None or not recipients or self.status.revision == self.snapshot_revision:
              break
            # Rotate only when a status frame is actually about to be encrypted and exceeds the remaining key budget.
            if self.status.expired(len(canonical(self.snapshot)) + len(canonical(self.status.encoder.previous)) + 1024):
              self.status = StatusStream(self.owner, self.now)
              continue
            packet = self.status.encrypt(self.snapshot, self.snapshot_revision)
            tag_payload = status_payload(packet)
            out = {'type': 'status', 'from': self.owner, 'payload': packet,
                   'auth': {connection: status_tag_from_payload(mac, tag_payload) for connection, mac in recipients.items()}}
            break
        result_out = None
        if out is not None:
          self.sequence += 1
          result_out = json.dumps({**out, "sequence": self.sequence})
      if 'result_out' not in locals():
        self.sequence += 1
        result_out = json.dumps({**message, "sequence": self.sequence})
    self._notify_removed(removed)
    return result_out
