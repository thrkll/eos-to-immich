"""Answer multicast DNS for one name, so the page can be opened at http://eos-to-immich.local:PORT.

Minimal responder (RFC 6762): it answers IPv4 address (A) questions for exactly
one .local name with this computer's LAN address, announces it twice at start,
and does nothing else (no service browsing, no conflict probing). It shares UDP
port 5353 with any system responder such as Avahi, which does not own the name
and stays silent. Phones and laptops that resolve .local names (current iOS,
macOS, Windows, most Android and Linux) can then use the name; on networks
where they don't, the plain IP address still works.
"""
import select
import socket
import struct
import threading
import time

GROUP, PORT = '224.0.0.251', 5353
NAME = 'eos-to-immich.local'
TTL = 120
TYPE_A, TYPE_ANY, CLASS_IN = 1, 255, 1


def encode_name(name):
    out = b''
    for label in name.rstrip('.').split('.'):
        raw = label.encode('ascii')
        out += bytes([len(raw)]) + raw
    return out + b'\0'


def read_name(packet, offset):
    """-> (lower-cased dotted name, offset after the name). Follows compression pointers."""
    labels, end, jumps = [], None, 0
    while True:
        if offset >= len(packet):
            raise ValueError('truncated name')
        length = packet[offset]
        if length & 0xC0 == 0xC0:
            if offset + 1 >= len(packet) or jumps > 10:
                raise ValueError('bad pointer')
            if end is None:
                end = offset + 2
            offset = ((length & 0x3F) << 8) | packet[offset + 1]
            jumps += 1
            continue
        if length == 0:
            return '.'.join(labels).lower(), (end if end is not None else offset + 1)
        labels.append(packet[offset + 1:offset + 1 + length].decode('ascii', 'replace'))
        offset += 1 + length


def questions(packet):
    """-> [(name, qtype, unicast_wanted)] of a query, [] for a response or garbage."""
    try:
        _, flags, count = struct.unpack('!HHH', packet[:6])
        if flags & 0x8000:
            return []                       # a response, not a query
        found, offset = [], 12
        for _ in range(count):
            name, offset = read_name(packet, offset)
            qtype, qclass = struct.unpack('!HH', packet[offset:offset + 4])
            offset += 4
            found.append((name, qtype, bool(qclass & 0x8000)))
        return found
    except (struct.error, ValueError):
        return []


def answer(name, address, query_id=0, question=False):
    """An authoritative response with one A record (cache-flush set)."""
    header = struct.pack('!HHHHHH', query_id, 0x8400, 1 if question else 0, 1, 0, 0)
    body = encode_name(name) + struct.pack('!HH', TYPE_A, CLASS_IN) if question else b''
    record = encode_name(name) + struct.pack('!HHIH', TYPE_A, 0x8000 | CLASS_IN, TTL, 4) + socket.inet_aton(address)
    return header + body + record


def wants(packet, name):
    """(asked, unicast) for an A/ANY question about name."""
    asked = [(qtype, uni) for qname, qtype, uni in questions(packet)
             if qname == name.lower() and qtype in (TYPE_A, TYPE_ANY)]
    return bool(asked), any(uni for _, uni in asked)


class Responder:
    def __init__(self, address, name=NAME):
        self.address, self.name = address, name
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, 'SO_REUSEPORT'):
            try:
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        self.sock.bind(('', PORT))
        self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                             socket.inet_aton(GROUP) + socket.inet_aton(address))
        self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(address))
        self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
        self.stopped = threading.Event()

    def handle(self, packet, source):
        asked, unicast = wants(packet, self.name)
        if not asked:
            return
        if source[1] != PORT:
            # A simple resolver asking directly: reply to it, echoing id and question.
            query_id = struct.unpack('!H', packet[:2])[0]
            self.sock.sendto(answer(self.name, self.address, query_id, question=True), source)
        elif unicast:
            self.sock.sendto(answer(self.name, self.address), source)
        else:
            self.sock.sendto(answer(self.name, self.address), (GROUP, PORT))

    def run(self):
        for _ in range(2):                      # announce, as RFC 6762 asks
            try:
                self.sock.sendto(answer(self.name, self.address), (GROUP, PORT))
            except OSError:
                pass
            if self.stopped.wait(1.0):
                return
        while not self.stopped.is_set():
            ready, _, _ = select.select([self.sock], [], [], 1.0)
            if not ready:
                continue
            try:
                packet, source = self.sock.recvfrom(9000)
                self.handle(packet, source)
            except OSError:
                time.sleep(0.5)

    def start(self):
        threading.Thread(target=self.run, name='mdns', daemon=True).start()
        return self

    def stop(self):
        self.stopped.set()
        self.sock.close()
