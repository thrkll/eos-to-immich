'use strict';
// Polls /status.json and fills the page. Text only (no innerHTML): filenames and
// error messages are shown as plain text.
const POLL_MS = 4000;

const CAMERA_STATES = {
  unknown: 'Unknown: nothing heard from the camera yet',
  awake: 'Awake (announced itself on the network)',
  asleep: 'Asleep or Wi-Fi off',
  connecting: 'Connecting',
  scanning: 'Session open: reading the card',
  downloading: 'Session open: downloading',
  idle: 'Session finished',
  cooldown: 'Waiting to retry',
  error: 'Last session failed',
};
const IMMICH_STATES = {
  unknown: 'No upload pass yet',
  uploading: 'Uploading',
  ok: 'OK',
  failures: 'Some files failed (retried on the next pass)',
  error: 'Error',
};

function set(id, text) {
  document.getElementById(id).textContent = text;
}

function count(value) {
  return value === null || value === undefined ? 'unknown' : value.toLocaleString();
}

function mib(bytes) {
  return (bytes / 1048576).toFixed(1) + ' MiB';
}

function size(bytes) {
  if (bytes === null || bytes === undefined) return 'unknown';
  return bytes >= 1073741824 ? (bytes / 1073741824).toFixed(1) + ' GiB' : mib(bytes);
}

// Times are relative to the server's clock, so a skewed browser clock does not matter.
function ago(t, now) {
  if (t === null || t === undefined) return 'never';
  const s = Math.max(0, Math.round(now - t));
  const when = new Date(t * 1000).toLocaleString();
  if (s < 60) return s + ' s ago (' + when + ')';
  if (s < 3600) return Math.round(s / 60) + ' min ago (' + when + ')';
  if (s < 86400) return Math.round(s / 3600) + ' h ago (' + when + ')';
  return when;
}

function render(st) {
  const now = st.now;
  const cam = st.camera;
  set('camera-state', CAMERA_STATES[cam.state] || cam.state);
  set('camera-ip', cam.ip || '–');
  set('camera-seen', ago(cam.last_seen, now));
  set('camera-session', ago(cam.last_session, now));
  set('camera-success', ago(cam.last_success, now));
  set('camera-next', cam.next_attempt ? 'in ' + Math.max(0, Math.round(cam.next_attempt - now)) + ' s' : '–');
  set('camera-error', cam.last_error || 'none');

  const card = st.card;
  const partial = card.as_of !== null && !card.complete ? ' (partial scan)' : '';
  set('card-objects', count(card.objects) + partial);
  set('card-media', count(card.media) + partial);
  set('card-asof', card.as_of === null ? 'not yet' : ago(card.as_of, now));

  const tr = st.transfer;
  document.getElementById('transfer').hidden = !tr;
  document.getElementById('transfer-idle').hidden = !!tr;
  if (tr) {
    set('transfer-name', tr.name);
    const bar = document.getElementById('transfer-bar');
    bar.max = tr.expected || 1;
    bar.value = tr.received;
    const pct = tr.expected ? Math.floor(100 * tr.received / tr.expected) + '%, ' : '';
    const speed = tr.speed ? ', ' + mib(tr.speed) + '/s' : '';
    set('transfer-detail', pct + mib(tr.received) + ' of ' + mib(tr.expected) + speed);
  }
  set('session-downloaded', count(st.session.downloaded));
  set('session-present', count(st.session.present));

  const im = st.immich;
  set('immich-state', im.enabled ? (IMMICH_STATES[im.state] || im.state) : 'Not configured (local backup only)');
  set('immich-pass', im.enabled ? ago(im.last_pass, now) : '–');
  set('immich-error', im.last_error || 'none');
  const local = st.local || {};
  set('local-pending', count(local.upload_pending));
  set('local-uploaded', count(local.uploaded));
  set('local-duplicate', count(local.duplicate));
  set('local-failed', count(local.upload_failed));
  set('local-staged', count(local.staged));
  set('local-incomplete', count(local.download_incomplete));
  set('local-skipped', count(local.skipped));
  const sto = st.storage;
  const low = sto.free !== null && sto.min_free !== null && sto.free < sto.min_free ? ' (below the minimum; downloads stop)' : '';
  set('storage-free', size(sto.free) + low);

  const list = document.getElementById('events');
  list.replaceChildren(...st.events.map(function (e) {
    const li = document.createElement('li');
    const time = document.createElement('time');
    time.textContent = new Date(e.time * 1000).toLocaleTimeString();
    li.append(time, ' ', e.text);
    return li;
  }));
  if (!st.events.length) {
    const li = document.createElement('li');
    li.textContent = 'Nothing yet.';
    list.append(li);
  }
}

async function poll() {
  const conn = document.getElementById('conn');
  try {
    const res = await fetch('/status.json', {cache: 'no-store'});
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const st = await res.json();
    render(st);
    conn.textContent = 'Running since ' + new Date(st.started * 1000).toLocaleString() + '. Updated ' + new Date().toLocaleTimeString() + '.';
    conn.className = 'muted';
  } catch (err) {
    conn.textContent = 'Cannot reach the sync process (' + err.message + '). The values below may be out of date.';
    conn.className = 'alert';
  }
}

poll();
setInterval(poll, POLL_MS);
