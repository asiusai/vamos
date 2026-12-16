"""Hexagon DSP broker for VamOS.

Owns one persistent FastRPC session per boot, caches loaded DSP programs and
model weights across program restarts, and serializes invocations across
clients over /run/vamos/dsp/dsp.sock (AF_UNIX, SOCK_SEQPACKET).
"""
import contextlib
import ctypes
import fcntl
import hashlib
import json
import mmap
import os
import select
import signal
import socket
import struct
import threading
import time
from pathlib import Path


def _iowr(nr: int, size: int) -> int:
  return 3 << 30 | size << 16 | ord('R') << 8 | nr


INVOKE, CREATE, MMAP, MUNMAP = _iowr(3, 16), _iowr(5, 24), _iowr(6, 32), _iowr(7, 16)
DMA_HEAP_ALLOC = 0xc0184800
UNSIGNED_PROCESS = 1 << 3
LOADER, LISTENER, PROCESS = 0, 3, 4
LOADER_OPEN, LOADER_CLOSE, LISTENER_NEXT, LISTENER_INIT, PROCESS_EXIT = 0, 1, 4, 3, 2
FILES, MEMORY = 0x101, 0x102
MESSAGE_SIZE = 1 << 16
MAX_IO_SIZE = 64 << 20
MAX_PROGRAM_SIZE = 32 << 20
MAX_WEIGHTS_SIZE = 1 << 30
RUN, RESET = b'r', b'0'

SOCKET_PATH = os.environ.get('VAMOS_DSP_SOCKET', '/run/vamos/dsp/dsp.sock')
SHELL_PATH = Path(os.environ.get('VAMOS_DSP_SHELL', '/usr/share/vamos/fastrpc_shell_unsigned_3'))


@contextlib.contextmanager
def block_signals():
  """The kernel cannot resume an interrupted FastRPC ioctl without leaking DSP session memory."""
  previous = signal.pthread_sigmask(signal.SIG_BLOCK, signal.valid_signals())
  try:
    yield
  finally:
    signal.pthread_sigmask(signal.SIG_SETMASK, previous)


class Argument(ctypes.Structure):
  _fields_ = [('address', ctypes.c_uint64), ('length', ctypes.c_uint64), ('fd', ctypes.c_int32), ('attributes', ctypes.c_uint32)]


class SharedMemory:
  """DMA-heap buffer shared with both the DSP and clients."""
  def __init__(self, size: int):
    self.size = -(-size // mmap.PAGESIZE) * mmap.PAGESIZE
    with open('/dev/dma_heap/system', 'r+b', buffering=0) as heap:
      request = bytearray(struct.pack('=QIIQ', self.size, 0, os.O_RDWR | os.O_CLOEXEC, 0))
      fcntl.ioctl(heap, DMA_HEAP_ALLOC, request, True)
    self.fd = struct.unpack('=QIIQ', request)[1]
    self._closed = False
    try:
      self.map = mmap.mmap(self.fd, self.size)
      self.address = ctypes.addressof(ctypes.c_char.from_buffer(self.map))
    except BaseException:
      os.close(self.fd)
      self.fd = -1
      self._closed = True
      raise

  def close(self) -> None:
    if not self._closed:
      self._closed = True
      self.map.close()
    if self.fd >= 0:
      os.close(self.fd)
      self.fd = -1


class Session:
  """One persistent FastRPC unsigned PD on /dev/fastrpc-cdsp."""
  def __init__(self, shell: bytes):
    self.files: dict[int, tuple[bytes, int]] = {}
    self.images: dict[str, bytes] = {}
    self.fd = os.open('/dev/fastrpc-cdsp', os.O_RDWR | os.O_CLOEXEC)
    self._shell_memory: SharedMemory | None = None
    try:
      self._shell_memory = SharedMemory(len(shell))
      self._shell_memory.map[:len(shell)] = shell
      with block_signals():
        fcntl.ioctl(self.fd, CREATE, struct.pack('=IiIIQ', len(shell), self._shell_memory.fd, UNSIGNED_PROCESS, 0, self._shell_memory.address))
        self.invoke(LISTENER, LISTENER_INIT)
        self.listener = threading.Thread(target=self.listen, daemon=True)
        self.listener.start()
    except BaseException:
      if self._shell_memory is not None:
        self._shell_memory.close()
        self._shell_memory = None
      if self.fd >= 0:
        os.close(self.fd)
        self.fd = -1
      raise

  def invoke(self, handle: int, method: int, ins=(), outs=()) -> None:
    arguments = (Argument * max(1, len(ins) + len(outs)))()
    refs = []
    for argument, value in zip(arguments, [*ins, *outs]):
      if isinstance(value, tuple):
        memory, offset, size = value
        argument.address, argument.length, argument.fd = memory.address + offset, size, memory.fd
      else:
        buf = (ctypes.c_char * len(value)).from_buffer(value)
        refs.append(buf)
        argument.address, argument.length, argument.fd = ctypes.addressof(buf), len(value), -1
    scalars = method << 24 | len(ins) << 16 | len(outs) << 8
    status = fcntl.ioctl(self.fd, INVOKE, bytearray(struct.pack('=IIQ', handle, scalars, ctypes.addressof(arguments))))
    if status:
      raise OSError(f'DSP method {handle:#x}.{method} returned {status:#x}')

  def open(self, name: str, image: bytes, entry: str) -> int:
    self.images[name] = image
    uri = f'file:///{name}?{entry}&_modver=1.0&_dom=cdsp\0'.encode()
    result, message = bytearray(8), bytearray(255)
    self.invoke(LOADER, LOADER_OPEN, [bytearray(struct.pack('II', len(uri), len(message))), bytearray(uri)], [result, message])
    handle, status = struct.unpack('Ii', result)
    if status:
      raise OSError(f'The DSP cannot load {name}: {status:#x} {message.split(bytes(1))[0].decode(errors="replace")}')
    return handle

  def close_program(self, handle: int) -> None:
    self.invoke(LOADER, LOADER_CLOSE, [bytearray(struct.pack('II', handle, 255))], [bytearray(4), bytearray(255)])

  def close(self) -> None:
    if self.fd >= 0:
      try:
        self.invoke(PROCESS, PROCESS_EXIT)
      except OSError:
        pass
      self.listener.join(2)
      time.sleep(.1)
      os.close(self.fd)
      self.fd = -1
    if self._shell_memory is not None:
      self._shell_memory.close()
      self._shell_memory = None

  def listen(self) -> None:
    context, status, reply = 0, 0xffffffff, b''
    header, message = bytearray(16), bytearray(MESSAGE_SIZE)
    while True:
      request = bytearray(struct.pack('4I', context, status, len(reply), len(message)))
      try:
        self.invoke(LISTENER, LISTENER_NEXT, [request, bytearray(reply)], [header, message])
      except OSError:
        return
      context, handle, scalars, _ = struct.unpack('4I', header)
      ins, sizes, at = [], [], 0
      for _ in range(scalars >> 16 & 255):
        size, = struct.unpack_from('I', message, at)
        start = at + 4 + 7 & ~7
        ins.append(bytes(message[start:start + size]))
        at = start + size
      for _ in range(scalars >> 8 & 255):
        sizes.append(struct.unpack_from('I', message, at)[0])
        at += 4
      try:
        outs = self.serve(handle, scalars >> 24 & 31, ins)
        status = 0
      except (OSError, KeyError, NotImplementedError):
        outs, status = [], 1
      packed = bytearray()
      for size, value in zip(sizes, outs):
        packed += struct.pack('I', size)
        packed += bytes(-len(packed) % 8) + value[:size].ljust(size, b'\0')
      reply = bytes(packed)

  def serve(self, handle: int, method: int, ins: list[bytes]) -> list[bytes]:
    if (handle, method) == (0, 0):
      return [struct.pack('Ii', {b'apps_std': FILES, b'apps_mem': MEMORY}[ins[1].split(b'\0')[0]], 0), b'']
    if (handle, method) == (0, 1):
      return [bytes(4), b'']
    if (handle, method) == (FILES, 19):
      file = max(self.files, default=100) + 1
      self.files[file] = (self.images[ins[3].split(b'\0')[0].decode()], 0)
      return [struct.pack('I', file)]
    if (handle, method) == (FILES, 3):
      del self.files[struct.unpack_from('I', ins[0])[0]]
      return []
    if (handle, method) == (FILES, 4):
      file, size = struct.unpack_from('II', ins[0])
      image, at = self.files[file]
      data = image[at:at + size]
      self.files[file] = (image, at + len(data))
      return [struct.pack('II', len(data), len(data) < size), data]
    if (handle, method) == (FILES, 9):
      file, offset, origin = struct.unpack_from('IiI', ins[0])
      image, at = self.files[file]
      self.files[file] = (image, offset + (0, at, len(image))[origin])
      return []
    if (handle, method) == (FILES, 10):
      return [struct.pack('Q', len(self.files[struct.unpack_from('I', ins[0])[0]][0]))]
    if (handle, method) == (MEMORY, 2):
      _, _, flags, _, _, size = struct.unpack_from('iIIIQq', ins[0])
      request = bytearray(struct.pack('=iIQQQ', -1, flags, 0, size, 0))
      fcntl.ioctl(self.fd, MMAP, request, True)
      return [struct.pack('QQ', 0, struct.unpack('=iIQQQ', request)[4])]
    if (handle, method) == (MEMORY, 3):
      fcntl.ioctl(self.fd, MUNMAP, ins[0][:16])
      return []
    raise NotImplementedError


class Slot:
  """Cached DSP model slot and its DMA-heap I/O buffer."""
  def __init__(self, name: str, io_size: int, image_size: int, out_offset: int, out_size: int):
    self.name = name
    self.memory = SharedMemory(io_size)
    self.io_size = io_size
    self.image_size = image_size
    self.out_offset = out_offset
    self.out_size = out_size
    self.out_view = memoryview(self.memory.map)[out_offset:out_offset + out_size]
    self.times = bytearray(384)
    self.model_sha: str | None = None
    self.run_method = 0
    self.start_method = 0
    self.idle_method: int | None = None
    self.idle_pending = False

  def reconfigure(self, io_size: int, image_size: int, out_offset: int, out_size: int) -> None:
    if io_size != self.io_size:
      self.out_view.release()
      self.memory.close()
      self.memory = SharedMemory(io_size)
      self.io_size = io_size
    elif image_size != self.image_size or out_offset != self.out_offset or out_size != self.out_size:
      self.out_view.release()
    else:
      return
    self.image_size, self.out_offset, self.out_size = image_size, out_offset, out_size
    self.out_view = memoryview(self.memory.map)[out_offset:out_offset + out_size]

  def close(self) -> None:
    self.out_view.release()
    self.memory.close()


class Client:
  def __init__(self, conn: socket.socket):
    self.conn = conn
    self.priority = 100
    self.ready = False
    self.slot: Slot | None = None
    self.pending_open: dict | None = None
    self.pending_slot: dict | None = None


class DspBroker:
  def __init__(self, sock_path: str = SOCKET_PATH, shell_path: Path = SHELL_PATH):
    self.sock_path = sock_path
    self.shell_path = shell_path
    self.session: Session | None = None
    self.handle: int | None = None
    self.program_sha: str | None = None
    self.stop_method: int | None = None
    self.slots: dict[str, Slot] = {}
    self.clients: list[Client] = []
    self.rt_configured = False
    Path(sock_path).unlink(missing_ok=True)
    self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    self.listener.bind(sock_path)
    os.chmod(sock_path, 0o660)
    self.listener.listen(8)

  def _ensure_session(self) -> Session:
    if self.session is None:
      self.session = Session(self.shell_path.read_bytes())
    return self.session

  def _configure_rt(self) -> None:
    if self.rt_configured:
      return
    with contextlib.suppress(OSError):
      os.sched_setaffinity(0, {7})
      os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(54))
      self.rt_configured = True

  def _send_json(self, conn: socket.socket, payload: dict, fds: list[int] | None = None) -> None:
    data = json.dumps(payload).encode()
    if fds:
      socket.send_fds(conn, [data], fds)
    else:
      conn.send(data)

  def _drop_client(self, client: Client) -> None:
    if client in self.clients:
      self.clients.remove(client)
    with contextlib.suppress(OSError):
      client.conn.close()
    if client.slot is not None:
      client.slot.idle_pending = False
      client.slot = None
    if not any(c.ready for c in self.clients) and self.session is not None and self.handle is not None and self.stop_method is not None:
      with block_signals(), contextlib.suppress(OSError):
        self.session.invoke(self.handle, self.stop_method)

  def _load_program(self, meta: dict, fd: int, size: int) -> None:
    if not (0 < size <= MAX_PROGRAM_SIZE):
      raise ValueError('invalid program size')
    with mmap.mmap(fd, size, mmap.MAP_PRIVATE, mmap.PROT_READ) as mm:
      data = bytes(mm)
    if hashlib.sha256(data).hexdigest() != meta['program_sha']:
      raise ValueError('program sha256 mismatch')
    if self.program_sha == meta['program_sha'] and self.handle is not None:
      return
    session = self._ensure_session()
    with block_signals():
      if self.handle is not None:
        with contextlib.suppress(OSError):
          session.close_program(self.handle)
        self.handle = None
        for slot in self.slots.values():
          slot.model_sha = None
      self.handle = session.open('model.so', data, meta['entry'])
    self.program_sha = meta['program_sha']
    self.stop_method = meta.get('stop_method')

  def _finish_slot(self, client: Client, meta: dict, weights_fd: int | None = None, weights_size: int = 0) -> None:
    if self.session is None or self.handle is None:
      raise RuntimeError('no DSP program loaded')
    name = meta['slot']
    io_size, image_size, out_offset, out_size = int(meta['io_size']), int(meta['image_size']), int(meta['out_offset']), int(meta['out_size'])
    if not (0 < io_size <= MAX_IO_SIZE and 0 <= image_size <= io_size and 0 <= out_offset <= io_size and 0 < out_size <= io_size - out_offset):
      raise ValueError('invalid slot buffer layout')
    slot = self.slots.get(name)
    if slot is None:
      slot = Slot(name, io_size, image_size, out_offset, out_size)
      self.slots[name] = slot
    else:
      slot.reconfigure(io_size, image_size, out_offset, out_size)
    if weights_fd is not None and slot.model_sha != meta['model_sha']:
      if not (0 < weights_size <= MAX_WEIGHTS_SIZE):
        raise ValueError('invalid weights size')
      mm = mmap.mmap(weights_fd, weights_size, mmap.MAP_PRIVATE, mmap.PROT_READ | mmap.PROT_WRITE)
      mv = memoryview(mm)
      try:
        with block_signals():
          for i in range(0, weights_size, 1 << 20):
            self.session.invoke(self.handle, int(meta['load_method']), [bytearray(struct.pack('II', weights_size, i)), mv[i:i + (1 << 20)]])
      finally:
        mv.release()
        mm.close()
      slot.model_sha = meta['model_sha']
    slot.run_method = int(meta['run_method'])
    slot.start_method = int(meta['start_method'])
    slot.idle_method = int(meta['idle_method']) if meta.get('idle_method') is not None else None
    slot.idle_pending = False
    for other in list(self.clients):
      if other is not client and other.slot is slot:
        self._drop_client(other)
    with block_signals():
      self.session.invoke(self.handle, slot.start_method)
    client.slot = slot
    client.ready = True
    client.pending_slot = None
    self._send_json(client.conn, {'status': 'ok'}, [slot.memory.fd])

  def _handle_control(self, client: Client) -> None:
    raw, fds, _, _ = socket.recv_fds(client.conn, 65536, 1)
    fd = fds[0] if fds else None
    try:
      if not raw:
        raise ConnectionError('eof')
      msg = json.loads(raw.decode())
      op = msg.get('op')
      if op == 'open':
        client.priority = int(msg.get('priority', 100))
        if self.program_sha == msg['program_sha'] and self.handle is not None:
          self.stop_method = msg.get('stop_method', self.stop_method)
          self._send_json(client.conn, {'status': 'ok'})
        else:
          client.pending_open = msg
          self._send_json(client.conn, {'status': 'need_program'})
      elif op == 'program':
        if client.pending_open is None or fd is None:
          raise ValueError('unexpected program message')
        self._load_program(client.pending_open, fd, int(msg['size']))
        client.pending_open = None
        self._send_json(client.conn, {'status': 'ok'})
      elif op == 'slot':
        slot = self.slots.get(msg['slot'])
        if slot is not None and slot.model_sha == msg['model_sha']:
          self._finish_slot(client, msg)
        else:
          client.pending_slot = msg
          self._send_json(client.conn, {'status': 'need_weights'})
      elif op == 'weights':
        if client.pending_slot is None or fd is None:
          raise ValueError('unexpected weights message')
        self._finish_slot(client, client.pending_slot, fd, int(msg['size']))
      else:
        raise ValueError(f'unknown op: {op}')
    finally:
      for extra in fds:
        os.close(extra)

  def _handle_hot(self, client: Client) -> None:
    data = client.conn.recv(65536)
    if not data:
      raise ConnectionError('eof')
    slot = client.slot
    assert slot is not None and self.session is not None and self.handle is not None
    cmd = data[:1]
    if cmd == RUN:
      self._configure_rt()
      with block_signals():
        self.session.invoke(self.handle, slot.run_method, [bytearray(data[1:]), (slot.memory, 0, slot.image_size)], [slot.out_view, slot.times])
      slot.idle_pending = slot.idle_method is not None
      client.conn.send(RUN)
    elif cmd == RESET:
      with block_signals():
        self.session.invoke(self.handle, slot.start_method)
      slot.idle_pending = False
      client.conn.send(RESET)
    else:
      raise ConnectionError('invalid command')

  def _run_idle(self) -> None:
    if self.session is None or self.handle is None:
      return
    for client in sorted(self.clients, key=lambda c: c.priority):
      if client.ready and client.slot is not None and client.slot.idle_pending and client.slot.idle_method is not None:
        client.slot.idle_pending = False
        with block_signals():
          self.session.invoke(self.handle, client.slot.idle_method)

  def serve_forever(self) -> None:
    while True:
      ordered = sorted(self.clients, key=lambda c: (c.priority, c.conn.fileno()))
      sources = [c.conn for c in ordered] + [self.listener]
      ready, _, _ = select.select(sources, [], [], 0)
      if not ready:
        self._run_idle()
        ready, _, _ = select.select(sources, [], [], None)
      if self.listener in ready:
        conn, _ = self.listener.accept()
        self.clients.append(Client(conn))
        continue
      for client in ordered:
        if client.conn not in ready:
          continue
        try:
          if client.ready:
            self._handle_hot(client)
          else:
            self._handle_control(client)
        except Exception as exc:
          if not isinstance(exc, ConnectionError):
            with contextlib.suppress(OSError):
              self._send_json(client.conn, {'status': 'error', 'error': str(exc)})
          self._drop_client(client)
        break

  def close(self) -> None:
    for client in list(self.clients):
      self._drop_client(client)
    for slot in self.slots.values():
      slot.close()
    self.slots.clear()
    with contextlib.suppress(OSError):
      self.listener.close()
    Path(self.sock_path).unlink(missing_ok=True)
    if self.session is not None:
      with block_signals():
        if self.handle is not None:
          with contextlib.suppress(OSError):
            self.session.close_program(self.handle)
        self.session.close()
      self.session = None


def _stop(*_) -> None:
  raise KeyboardInterrupt


def main() -> int:
  for sig in (signal.SIGINT, signal.SIGTERM):
    signal.signal(sig, _stop)
  broker = DspBroker()
  try:
    broker.serve_forever()
  except KeyboardInterrupt:
    pass
  finally:
    broker.close()
  return 0


if __name__ == '__main__':
  raise SystemExit(main())
