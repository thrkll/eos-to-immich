"""Simulated Canon PTP/IP peer for tests. Not a model of real camera timing.

Implements only the read-only flow used by eos_sync.py and records every byte
and operation it receives so tests can assert on wire format and opcodes.
"""
import socket
import struct
import threading

OK = 0x2001
GENERAL_ERROR = 0x2002
NOT_SUPPORTED = 0x2005
DEVICE_BUSY = 0x2019
FMT_JPEG, FMT_CR2, FMT_DIR, FMT_UNDEFINED = 0x3801, 0xB103, 0x3001, 0x3000
READ_ONLY_OPS = {0x1001, 0x1002, 0x1003, 0x1004, 0x1005, 0x1007, 0x1008, 0x1009}


def pack(kind, body=b''):
    return struct.pack('<II', 8 + len(body), kind) + body


def ptp_string(text):
    if not text:
        return b'\0'
    encoded = (text + '\0').encode('utf-16le')
    return bytes([len(encoded) // 2]) + encoded


def object_info(storage, fmt, size, parent, name, date):
    """Standard PTP ObjectInfo dataset (offsets match eos_sync.metadata)."""
    return (struct.pack('<IHHI', storage, fmt, 0, size) +
            struct.pack('<HIIIIII', 0, 0, 0, 0, 0, 0, 0) +
            struct.pack('<IHII', parent, 0, 0, 0) +
            ptp_string(name) + ptp_string(date) + ptp_string(date) + ptp_string(''))


class Obj:
    def __init__(self, name, data=b'', fmt=FMT_JPEG, parent=0x90000001,
                 date='20261201T101500', info_size=None):
        self.name, self.data, self.fmt, self.parent, self.date = name, data, fmt, parent, date
        self.info_size = len(data) if info_size is None else info_size


class FakeCamera:
    """Serves one client session (command + event channel) on 127.0.0.1."""

    def __init__(self, objects, storage=0x00020001, faults=None, reject=False):
        self.objects, self.storage = objects, storage
        self.faults = faults or {}  # (opcode, handle-or-None) -> fault name
        self.reject = reject
        self.evt = None         # event channel, for tests that close it or send on it
        # Optional details; set to None to answer Operation Not Supported, like cameras that lack them.
        self.device = {'manufacturer': 'Canon Inc.', 'model': 'Canon EOS Fake', 'version': '1.0.0',
                       'serial': 'FAKESERIAL123', 'operations': sorted(READ_ONLY_OPS)}
        self.card = (64_000_000_000, 20_000_000_000)    # capacity, free bytes
        self.busy = 0           # OpenSession answers Device Busy this many times first
        self.init_command = self.init_event = None
        self.ops = []           # (opcode, tx, params)
        self.raw_ops = []       # complete operation request packets
        self.probe_replies = []
        self.error = None
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen(2)
        self.listener.settimeout(10)
        self.port = self.listener.getsockname()[1]
        self.thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.thread.join(10)
        self.listener.close()

    @property
    def opcodes(self):
        return [op for op, _, _ in self.ops]

    # --- socket helpers -------------------------------------------------
    @staticmethod
    def _read_exact(sock, size):
        data = b''
        while len(data) < size:
            chunk = sock.recv(size - len(data))
            if not chunk:
                return None
            data += chunk
        return data

    def _read_packet(self, sock):
        head = self._read_exact(sock, 8)
        if head is None:
            return None, None, None
        size, kind = struct.unpack('<II', head)
        body = self._read_exact(sock, size - 8) if size > 8 else b''
        return kind, body, head + (body or b'')

    # --- session --------------------------------------------------------
    def _run(self):
        cmd = evt = None
        try:
            cmd, _ = self.listener.accept()
            cmd.settimeout(10)
            kind, _, raw = self._read_packet(cmd)
            self.init_command = raw
            if self.reject:
                cmd.sendall(pack(5, struct.pack('<I', 1)))
                return
            cmd.sendall(pack(2, struct.pack('<I', 7) + bytes(16) + ptp_name('FakeEOS') +
                             struct.pack('<I', 0x10000)))
            evt, _ = self.listener.accept()
            evt.settimeout(10)
            _, _, self.init_event = self._read_packet(evt)
            evt.sendall(pack(4))
            self.evt = evt
            while True:
                kind, body, raw = self._read_packet(cmd)
                if kind is None:
                    return
                if kind != 6:
                    raise AssertionError(f'unexpected client packet type {kind}')
                self.raw_ops.append(raw)
                _, opcode, tx = struct.unpack_from('<IHI', body)
                params = struct.unpack_from(f'<{(len(body) - 10) // 4}I', body, 10)
                self.ops.append((opcode, tx, params))
                if not self._handle(cmd, opcode, tx, params):
                    return
        except Exception as exc:  # surfaced to the test via self.error
            self.error = exc
        finally:
            for sock in (evt, cmd):
                if sock is not None:
                    sock.close()

    def _fault(self, opcode, handle=None):
        return self.faults.get((opcode, handle)) or self.faults.get((opcode, None))

    def _handle(self, cmd, opcode, tx, params):
        handle = params[0] if params else None
        fault = self._fault(opcode, handle)
        if fault == 'probe':
            cmd.sendall(pack(13))
            kind, _, _ = self._read_packet(cmd)
            self.probe_replies.append(kind)
        if fault == 'error':
            cmd.sendall(pack(7, struct.pack('<HI', GENERAL_ERROR, tx)))
            return True
        if opcode == 0x1002 and self.busy:
            self.busy -= 1
            cmd.sendall(pack(7, struct.pack('<HI', DEVICE_BUSY, tx)))
            return True
        if opcode in (0x1002, 0x1003):
            cmd.sendall(pack(7, struct.pack('<HI', OK, tx)))
            return opcode != 0x1003
        if opcode == 0x1001 and self.device is not None:
            d = self.device
            ops = d['operations']
            empty = struct.pack('<I', 0)
            payload = (struct.pack('<HIH', 100, 6, 100) + ptp_string('') + struct.pack('<H', 0) +
                       struct.pack(f'<I{len(ops)}H', len(ops), *ops) + empty * 4 +
                       ptp_string(d['manufacturer']) + ptp_string(d['model']) +
                       ptp_string(d['version']) + ptp_string(d['serial']))
        elif opcode == 0x1005 and self.card is not None:
            capacity, free = self.card
            payload = (struct.pack('<HHHQQI', 4, 3, 0, capacity, free, 0xFFFFFFFF) +
                       ptp_string('SD') + ptp_string(''))
        elif opcode == 0x1004:
            payload = struct.pack('<II', 1, self.storage)
        elif opcode == 0x1007:
            handles = sorted(self.objects)
            payload = struct.pack(f'<I{len(handles)}I', len(handles), *handles)
        elif opcode == 0x1008:
            o = self.objects[handle]
            payload = object_info(self.storage, o.fmt, o.info_size, o.parent, o.name, o.date)
        elif opcode == 0x1009:
            payload = self.objects[handle].data
        else:
            cmd.sendall(pack(7, struct.pack('<HI', NOT_SUPPORTED, tx)))
            return True
        return self._send_data(cmd, tx, payload, fault)

    def _send_data(self, cmd, tx, payload, fault):
        announced = len(payload) + (10 if fault == 'short' else 0)
        cmd.sendall(pack(9, struct.pack('<IQ', tx, announced)))
        data_tx = tx + 1 if fault == 'bad_tx' else tx
        chunk = 64 * 1024
        pieces = [payload[i:i + chunk] for i in range(0, len(payload), chunk)] or [b'']
        for i, piece in enumerate(pieces):
            if fault == 'drop' and i == len(pieces) // 2:
                cmd.sendall(pack(10, struct.pack('<I', data_tx) + piece[:len(piece) // 2]))
                return False  # close mid-transfer
            if fault == 'stall' and i == len(pieces) // 2:
                # camera out of range: data stops, the connection is never closed
                cmd.sendall(pack(10, struct.pack('<I', data_tx) + piece[:len(piece) // 2]))
                cmd.settimeout(None)
                while cmd.recv(65536):
                    pass
                return False
            kind = 12 if i == len(pieces) - 1 else 10
            cmd.sendall(pack(kind, struct.pack('<I', data_tx) + piece))
        cmd.sendall(pack(7, struct.pack('<HI', OK, tx)))
        return True


def ptp_name(text):
    return (text + '\0').encode('utf-16le')
