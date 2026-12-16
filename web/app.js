'use strict';
// Polls /status.json and fills the page. Text only (no innerHTML): filenames and
// error messages are shown as plain text.
const POLL_MS = 1000;      // reads an in-memory snapshot only; paused while the tab is hidden
const STALE_S = 180;      // not heard this long: the camera is probably off (its sign-off can get lost)

const CAMERA_STATES = {
  unknown: 'Not reachable or not seen yet',
  awake: 'Awake (announced itself on the network)',
  asleep: 'Asleep or Wi-Fi off',
  connecting: 'Connecting',
  scanning: 'Session open: reading the card',
  downloading: 'Session open: downloading',
  idle: 'Session finished',
  cooldown: 'Waiting to retry',
  error: 'Last session failed',
  missed: 'Woke up but could not be reached',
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

function plural(n, word) {
  return n.toLocaleString() + ' ' + word + (n === 1 ? '' : 's');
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
function since(t, now) {
  const s = Math.max(0, Math.round(now - t));
  if (s < 60) return 'just now';
  if (s < 3600) return Math.round(s / 60) + ' min ago';
  if (s < 86400) return Math.round(s / 3600) + ' h ago';
  const d = Math.round(s / 86400);
  return d === 1 ? 'yesterday' : d + ' days ago';
}

function ago(t, now) {
  if (t === null || t === undefined) return 'never';
  return since(t, now) + ' (' + new Date(t * 1000).toLocaleString() + ')';
}

// The one-sentence answer to "is everything backed up?", most urgent first.
function overview(st) {
  const cam = st.camera, im = st.immich, local = st.local, tr = st.transfer, now = st.now;
  const pending = local ? local.upload_pending : 0;
  const sto = st.storage;
  if (tr) {
    const copied = st.session.downloaded;
    return {tone: 'busy', title: 'Copying photos from the camera…',
            line: copied ? plural(copied, 'file') + ' copied so far' : 'Keep the camera on until this finishes'};
  }
  if (cam.state === 'connecting' || cam.state === 'scanning') {
    return {tone: 'busy', title: 'Looking for new photos on the camera…', line: 'Keep the camera on until this finishes'};
  }
  if (im.enabled && im.state === 'uploading') {
    return {tone: 'busy', title: 'Uploading to Immich…', line: pending ? plural(pending, 'file') + ' to go' : ''};
  }
  if (cam.state === 'cooldown') {
    const wait = cam.next_attempt ? Math.max(0, Math.round(cam.next_attempt - now)) : null;
    return {tone: 'busy', title: 'Connecting to the camera…', line: wait !== null ? 'Next try in ' + wait + ' s' : ''};
  }
  if (sto.free !== null && sto.min_free !== null && sto.free < sto.min_free) {
    return {tone: 'warn', title: 'The server is running out of space',
            line: 'New photos are not copied until space is freed (' + size(sto.free) + ' left)'};
  }
  if (im.enabled && im.state === 'error') {
    return {tone: 'warn', title: "Can't upload to Immich",
            line: 'Your photos are safe on the server and are uploaded when Immich is reachable again'};
  }
  if (cam.state === 'missed') {
    return {tone: 'warn', title: "The camera woke up but couldn't be reached",
            line: 'Trying again the next time it wakes'};
  }
  if (im.enabled && pending) {
    return {tone: 'warn', title: plural(pending, 'file') + ' waiting to upload to Immich',
            line: 'Tried again after the next camera visit'};
  }
  if (!local) return {tone: 'idle', title: 'Starting…', line: ''};
  if (!cam.last_success && !local.staged) {
    return {tone: 'idle', title: 'Waiting for the camera',
            line: 'Switch the camera on with its Wi-Fi connected to this network'};
  }
  return {tone: 'ok', title: im.enabled ? 'All photos are backed up' : 'All photos are saved on the server', line: ''};
}

// Camera indicator: colour plus words (the colour alone is not the message).
function presence(st) {
  const cam = st.camera, now = st.now;
  const heard = cam.last_seen !== null && now - cam.last_seen < STALE_S;
  let dot, label;
  if (cam.state === 'connecting' || cam.state === 'cooldown') {
    dot = 'busy'; label = 'Connecting to the camera';
  } else if (cam.state === 'scanning') {
    dot = 'busy'; label = 'Camera connected, checking for new photos';
  } else if (cam.state === 'downloading') {
    dot = 'busy'; label = 'Camera connected, copying photos';
  } else if (cam.state === 'missed') {
    dot = 'off'; label = "Camera couldn't be reached";
  } else if (['awake', 'idle', 'error'].includes(cam.state) && heard) {
    dot = 'on'; label = 'Camera on';
  } else if (cam.last_seen !== null) {
    dot = 'off'; label = 'Camera off or asleep';
  } else {
    dot = 'unknown'; label = 'Camera not seen yet';
  }
  const parts = [];
  if (cam.last_success) parts.push('last synced ' + since(cam.last_success, now));
  else if (dot === 'off' && cam.last_seen) parts.push('last seen ' + since(cam.last_seen, now));
  return {dot: dot, label: label, extra: parts.join(', ')};
}

function activity(list, events, now, empty) {
  list.replaceChildren(...events.map(function (e) {
    const li = document.createElement('li');
    const time = document.createElement('time');
    time.textContent = new Date(e.time * 1000).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});
    time.title = new Date(e.time * 1000).toLocaleString();
    li.append(time, ' ', e.text);
    return li;
  }));
  if (!events.length) {
    const li = document.createElement('li');
    li.className = 'muted';
    li.textContent = empty;
    list.append(li);
  }
}

function render(st) {
  const now = st.now;
  const o = overview(st);
  document.getElementById('overview').className = 'overview tone-' + o.tone;
  set('headline', o.title);
  set('subline', o.line);
  document.getElementById('subline').hidden = !o.line;
  const pr = presence(st);
  document.getElementById('dot').className = 'dot dot-' + pr.dot;
  set('presence-label', pr.label);
  set('presence-extra', pr.extra ? ' · ' + pr.extra : '');

  const tr = st.transfer;
  document.getElementById('progress').hidden = !tr;
  if (tr) {
    const bar = document.getElementById('progress-bar');
    bar.max = tr.expected || 1;
    bar.value = tr.received;
    const pct = tr.expected ? Math.floor(100 * tr.received / tr.expected) + '% of ' : '';
    set('progress-text', tr.name + ': ' + pct + mib(tr.expected));
  }
  activity(document.getElementById('summary'), (st.summary || []).slice(0, 8), now, 'Nothing yet.');

  // Details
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
  set('started', ago(st.started, now));
  activity(document.getElementById('events'), st.events, now, 'Nothing yet.');
}

async function poll() {
  const conn = document.getElementById('conn');
  try {
    const res = await fetch('/status.json', {cache: 'no-store'});
    if (!res.ok) throw new Error(res.status === 401 ? 'open the link with the access key again' : 'HTTP ' + res.status);
    render(await res.json());
    conn.hidden = true;
  } catch (err) {
    conn.textContent = "Can't reach the backup service (" + err.message + '). What you see may be out of date.';
    conn.hidden = false;
  }
}

poll();
setInterval(function () { if (!document.hidden) poll(); }, POLL_MS);
document.addEventListener('visibilitychange', function () { if (!document.hidden) poll(); });
