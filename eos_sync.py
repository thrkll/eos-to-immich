#!/usr/bin/env python3
"""Minimal read-only Canon PTP/IP file downloader. Python 3.9+."""
import argparse
import io
import socket
import struct
import time
import uuid
from pathlib import Path

NAME = 'EOS-Sync'
OK = 0x2001
MEDIA = {'.jpg', '.jpeg', '.cr2', '.cr3', '.mp4', '.mov'}


def read_exact(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(min(size - len(data), 1024 * 1024))
        if not chunk:
            raise ConnectionError('Camera closed the connection')
        data.extend(chunk)
    return bytes(data)


def send(sock, kind, body=b''):
    sock.sendall(struct.pack('<II', 8 + len(body), kind) + body)


def header(sock):
    size, kind = struct.unpack('<II', read_exact(sock, 8))
    if size < 8:
        raise ValueError('Invalid PTP/IP packet length')
    return kind, size - 8


def small_packet(sock):
    kind, size = header(sock)
    if size > 1024 * 1024:
        raise ValueError('Unexpected large handshake packet')
    return kind, read_exact(sock, size)


class Camera:
    def __init__(self, host, guid, name):
        self.host, self.guid, self.name = host, guid, name
        self.cmd = self.evt = None
        self.tx = 0
        self.opened = False

    def connect(self):
        self.cmd = socket.create_connection((self.host, 15740), timeout=5)
        self.cmd.settimeout(60)
        send(self.cmd, 1, uuid.UUID(self.guid).bytes_le +
             (self.name + '\0').encode('utf-16le') + struct.pack('<I', 65536))
        kind, body = small_packet(self.cmd)
        if kind != 2:
            raise ConnectionError(f'Command channel rejected: packet {kind}, {body.hex()}')
        self.evt = socket.create_connection((self.host, 15740), timeout=5)
        self.evt.settimeout(15)
        send(self.evt, 3, body[:4])
        kind, _ = small_packet(self.evt)
        if kind != 4:
            raise ConnectionError(f'Event channel rejected: packet {kind}')
        self.op(0x1002, 1)
        self.opened = True
        print('SESSION OPEN', flush=True)

    def op(self, opcode, *params, sink=None):
        tx = self.tx
        self.tx += 1
        send(self.cmd, 6, struct.pack('<IHI', 1, opcode, tx) +
             b''.join(struct.pack('<I', p) for p in params))
        data = io.BytesIO() if sink is None else sink
        total = 0
        expected = None
        while True:
            kind, length = header(self.cmd)
            if kind in (10, 12):
                if length < 4:
                    raise ValueError('Invalid data packet')
                packet_tx, = struct.unpack('<I', read_exact(self.cmd, 4))
                if packet_tx != tx:
                    raise ValueError('Data transaction mismatch')
                remaining = length - 4
                if sink is None and total + remaining > 32 * 1024 * 1024:
                    raise ValueError('Metadata exceeds 32 MiB')
                while remaining:
                    chunk = read_exact(self.cmd, min(remaining, 1024 * 1024))
                    data.write(chunk)
                    remaining -= len(chunk)
                    total += len(chunk)
                continue
            if length > 1024 * 1024:
                raise ValueError('Unexpected control packet size')
            body = read_exact(self.cmd, length)
            if kind == 9:
                packet_tx, expected = struct.unpack_from('<IQ', body)
                if packet_tx != tx:
                    raise ValueError('StartData transaction mismatch')
            elif kind == 7:
                code, packet_tx = struct.unpack_from('<HI', body)
                if packet_tx != tx:
                    raise ValueError('Response transaction mismatch')
                if code != OK:
                    raise RuntimeError(f'PTP 0x{opcode:04X}: response 0x{code:04X}')
                if expected is not None and expected != 0xFFFFFFFFFFFFFFFF and total != expected:
                    raise ValueError(f'Data length mismatch: {total} != {expected}')
                return data.getvalue() if sink is None else total
            elif kind == 13:
                send(self.cmd, 14)
            else:
                raise ValueError(f'Unexpected packet type {kind}')

    def close(self, graceful=True):
        try:
            if self.opened and graceful:
                self.op(0x1003)
        finally:
            self.opened = False
            for sock in (self.evt, self.cmd):
                if sock is not None:
                    sock.close()


def uints(data):
    count, = struct.unpack_from('<I', data)
    if len(data) != 4 + count * 4:
        raise ValueError('Invalid PTP array length')
    return struct.unpack_from(f'<{count}I', data, 4)


def ptp_string(data, offset):
    if offset >= len(data):
        return '', offset
    count = data[offset]
    end = offset + 1 + 2 * count
    if end > len(data):
        raise ValueError('Invalid PTP string')
    return data[offset + 1:end].decode('utf-16le').rstrip('\0'), end


def metadata(data):
    name, offset = ptp_string(data, 52)
    date, _ = ptp_string(data, offset)
    size, = struct.unpack_from('<I', data, 8)
    parent, = struct.unpack_from('<I', data, 38)
    return name, size, parent, date


def sync(args):
    camera = Camera(args.ip, args.guid, args.name)
    success = False
    downloaded = skipped = scanned = 0
    matched = False
    try:
        camera.connect()
        for storage in uints(camera.op(0x1004)):
            handles = sorted(uints(camera.op(0x1007, storage, 0, 0)), reverse=True)
            print(f'Storage 0x{storage:08X}: {len(handles)} objects', flush=True)
            if args.limit:
                handles = handles[:args.limit]
            for handle in handles:
                name, size, parent, date = metadata(camera.op(0x1008, handle))
                scanned += 1
                if scanned % 100 == 0:
                    print(f'Inspected {scanned} objects', flush=True)
                if not name or Path(name).suffix.lower() not in MEDIA or not size:
                    continue
                if args.file and name.casefold() != args.file.casefold():
                    continue
                matched = True
                if args.list:
                    print(f'{name}  {size:,} bytes  {date}', flush=True)
                    continue
                if '/' in name or '\\' in name or name in ('.', '..'):
                    raise ValueError('Unsafe camera filename')
                # Folder identity prevents collisions when Canon wraps filenames.
                date_key = ''.join(c for c in date[:8] if c.isascii() and c.isalnum()) or 'undated'
                folder = args.output / f'{storage:08x}-{parent:08x}' / date_key
                folder.mkdir(parents=True, exist_ok=True)
                path = folder / name
                if path.exists():
                    if path.stat().st_size != size:
                        raise FileExistsError(f'Existing file has different size: {path}')
                    skipped += 1
                    if args.file:
                        print(f'Already downloaded: {path}', flush=True)
                        break
                    continue
                partial = path.with_name(path.name + '.part')
                print(f'Downloading {name}: {size / 1048576:.2f} MiB', flush=True)
                start = time.monotonic()
                with partial.open('wb') as target:
                    count = camera.op(0x1009, handle, sink=target)
                if count != size:
                    raise ValueError(f'File size mismatch: {count} != {size}; retained {partial}')
                partial.replace(path)
                elapsed = time.monotonic() - start
                print(f'Saved {path} ({elapsed:.1f}s, {count / 1048576 / max(elapsed, .001):.2f} MiB/s)', flush=True)
                downloaded += 1
                if args.file:
                    break
            if args.file and matched and not args.list:
                break
        if args.file and not matched:
            print('Requested file not found in inspected objects.', flush=True)
        success = True
        print(f'Finished: {scanned} inspected, {downloaded} downloaded, {skipped} already present', flush=True)
    finally:
        camera.close(graceful=success)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ip', required=True, help='Camera IP address')
    parser.add_argument('--guid', required=True, help='Paired client GUID (keep private)')
    parser.add_argument('--name', default=NAME)
    parser.add_argument('--output', type=Path, default=Path('downloads'))
    parser.add_argument('--limit', type=int, default=0, help='Inspect at most N handles per storage; 0 = all')
    parser.add_argument('--file', help='Download only a given filename')
    parser.add_argument('--list', action='store_true', help='List metadata without downloading')
    args = parser.parse_args()
    if args.limit < 0:
        parser.error('--limit must be nonnegative')
    try:
        sync(args)
    except (OSError, ValueError, RuntimeError, struct.error) as exc:
        parser.exit(1, f'FAILED: {exc}\n')


if __name__ == '__main__':
    main()
