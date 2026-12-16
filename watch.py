"""Watch mode: wait for the camera's SSDP announcement, then run one sync per wake.

Hardware basis (EOS 80D, see docs/hardware-and-protocol.md): in smartphone mode the
camera multicasts SSDP NOTIFY every time its Wi-Fi comes up: a byebye burst, then
an ssdp:alive burst. A wake is therefore the first alive after a byebye; the source
port is no wake identity (it sometimes changes per wake, sometimes stays the same).
Watch mode only listens; it sends the camera nothing until it announces itself, so
it cannot keep the camera awake. The camera refuses new sessions for ~15 s after a
clean close, hence COOLDOWN. After a session closes the camera also re-announces
itself by itself 11-20 s later (observed 5 times), looking exactly like a wake; the
first wake within REANNOUNCE of a completed session is therefore not synced, or
watch mode would loop. A real power-on came 31 s after a close, hence 25 s.
An alive also counts as a wake when nothing was heard from the camera for STALE
seconds: the byebye is a multicast datagram that can be lost, and a camera coming
back into range (the main use: shooting away from home) has not been verified to
send one. The cost is at most one extra short session per lone alive.
"""
import fcntl
import os
import select
import socket
import struct
import time

SSDP_GROUP, SSDP_PORT = '239.255.255.250', 1900
SETTLE = 3.0      # let the camera's Wi-Fi settle after it announces itself
COOLDOWN = 20.0   # minimum gap after any session or attempt (camera needs ~15 s)
ATTEMPTS = 3      # connection attempts per wake before waiting for the next one
REANNOUNCE = 25.0 # the first wake this soon after a completed session is the camera's own re-announce
STALE = 120.0     # an alive after this much silence from the camera is a new wake, byebye or not


def parse_notify(data):
    """Return the NTS value ('ssdp:alive', 'ssdp:byebye') of an SSDP NOTIFY, else None."""
    try:
        text = data.decode('latin-1')
    except Exception:  # pragma: no cover - latin-1 decodes any bytes
        return None
    lines = text.split('\r\n') if '\r\n' in text else text.split('\n')
    if not lines or not lines[0].upper().startswith('NOTIFY '):
        return None
    for line in lines[1:]:
        name, sep, value = line.partition(':')
        if sep and name.strip().lower() == 'nts':
            return value.strip().lower() or None
    return None


def open_listener(group=SSDP_GROUP, port=SSDP_PORT):
    """Join the SSDP multicast group (receive only)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, 'SO_REUSEPORT'):
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
    sock.bind(('', port))
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                    struct.pack('4s4s', socket.inet_aton(group), socket.inet_aton('0.0.0.0')))
    return sock


def receiver(sock):
    """recv(timeout) -> (data, (ip, port)) or None on timeout."""
    def recv(timeout):
        ready, _, _ = select.select([sock], [], [], timeout)
        return sock.recvfrom(65535) if ready else None
    return recv


class InstanceLock:
    """Exclusive lock on DATA_DIR/lock: one process per data directory (and pairing)."""

    def __init__(self, data_dir):
        self.path = os.path.join(str(data_dir), 'lock')
        self.fd = None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise RuntimeError(f'Another eos_sync process is using {os.path.dirname(self.path)} '
                               f'(lock {self.path} is held)') from None
        self.fd = fd
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)  # closing releases the flock; the file itself stays
            self.fd = None


class Watcher:
    """Runs sync_camera() once per camera wake, then upload().

    sync_camera() returns True when the camera session completed. upload() runs
    after each wake whatever the camera result, so earlier pending uploads proceed.
    recv, clock and sleep are injectable for tests.
    """

    def __init__(self, camera_ip, sync_camera, upload, recv, clock=time.monotonic,
                 sleep=time.sleep, log=None, settle=SETTLE, cooldown=COOLDOWN, attempts=ATTEMPTS,
                 reannounce=REANNOUNCE, stale=STALE, status=None):
        self.camera_ip, self.sync_camera, self.upload = camera_ip, sync_camera, upload
        self.recv, self.clock, self.sleep = recv, clock, sleep
        self.log = log or (lambda msg: print(f'{time.strftime("%Y-%m-%d %H:%M:%S")} {msg}', flush=True))
        self.settle, self.cooldown, self.attempts = settle, cooldown, attempts
        self.reannounce, self.stale = reannounce, stale
        self.status = status        # optional status.Status, for the dashboard
        self.heard_at = None        # monotonic time of the camera's last NOTIFY
        self.synced_at = None       # monotonic end of the last completed session, until its re-announce
        self.armed = True           # a byebye was seen since the last alive: the next alive is a new wake
        self.ready_at = 0.0         # no session before this monotonic time
        self.wakes = 0

    def _wait_until(self, deadline):
        remaining = deadline - self.clock()
        if remaining > 0:
            self.sleep(remaining)

    def handle_wake(self, attempts):
        """Up to `attempts` sessions, COOLDOWN apart; then the upload pass."""
        self.wakes += 1
        ok = False
        for attempt in range(1, attempts + 1):
            wait = self.ready_at - self.clock()
            if self.status is not None and wait > 0:
                self.status.update('camera', state='cooldown',
                                   next_attempt=self.status.clock() + wait)
            self._wait_until(self.ready_at)
            if self.status is not None:
                self.status.update('camera', next_attempt=None)
            self.log(f'Camera session (attempt {attempt}/{attempts})')
            try:
                ok = self.sync_camera()
            finally:
                self.ready_at = self.clock() + self.cooldown
            if ok:
                self.synced_at = self.clock()
                break
        if not ok:
            self.log('Camera not synced on this wake; waiting for it to announce itself again')
            if self.status is not None:
                if attempts > 1:    # a real wake (the startup attempt often finds the camera off)
                    self.status.update('camera', state='missed')
                    self.status.event("The camera woke up but couldn't be reached; "
                                      'trying again at its next wake', summary=True)
                else:
                    self.status.update('camera', state='unknown')
        self.upload()
        return ok

    def poll(self, timeout=60.0):
        """Wait for one datagram; handle it. Returns True if a wake was handled."""
        packet = self.recv(timeout)
        if packet is None:
            return False
        data, source = packet[0], (packet[1][0], packet[1][1])
        if source[0] != self.camera_ip:
            return False
        nts = parse_notify(data)
        if nts is None:
            return False
        heard_at, self.heard_at = self.heard_at, self.clock()
        if self.status is not None and nts in ('ssdp:alive', 'ssdp:byebye'):
            # Presence only; a missed wake stays visible until the next session.
            now = self.status.clock()
            state = self.status.snapshot()['camera']['state']
            if nts == 'ssdp:byebye':
                if state != 'missed':
                    state = 'asleep'
                self.status.update('camera', last_seen=now, last_byebye=now, state=state)
            else:
                if state in ('unknown', 'asleep'):
                    state = 'awake'
                self.status.update('camera', last_seen=now, last_alive=now, state=state)
        if nts == 'ssdp:byebye':
            self.armed = True
            return False
        silent = heard_at is None or self.heard_at - heard_at > self.stale
        if nts != 'ssdp:alive' or not (self.armed or silent):
            return False        # not an announcement, or a repeat from the same wake
        self.armed = False
        synced_at, self.synced_at = self.synced_at, None   # only one re-announce per session
        if synced_at is not None and self.clock() - synced_at < self.reannounce:
            # Only after a completed session: after a failed attempt a quick alive may be
            # the real power-on, and a missed retry is worse than one extra session.
            self.log('Camera re-announced itself after our session; not syncing')
            return False
        self.log(f'Camera announced itself (source port {source[1]})')
        if self.status is not None:
            # last_wake: a real wake, not the camera's re-announcement after a session.
            self.status.update('camera', state='connecting', last_wake=self.status.clock())
            self.status.event('Camera joined the Wi-Fi network', summary=True)
        self._wait_until(self.clock() + self.settle)
        self.handle_wake(self.attempts)
        return True

    def run(self, startup_attempt=True):
        """Loop until interrupted (KeyboardInterrupt, raised by SIGTERM in eos_sync.main)."""
        self.log(f'Watching for camera {self.camera_ip} (SSDP, listen only)')
        if startup_attempt:
            # The camera may already be awake; its next announcement could be minutes away.
            self.handle_wake(1)
        while True:
            self.poll()
