'use strict';
// Polls /status.json and fills the page. Text only (no innerHTML): filenames and
// error messages are shown as plain text.
const POLL_MS = 1000;      // reads an in-memory snapshot only; paused while the tab is hidden
const STALE_S = 180;      // not heard this long: the camera is probably off (its sign-off can get lost)
const GRACE_S = 8;        // a sign-off followed within seconds by an announcement is a re-announce

const CAMERA_STATES = {
  unknown: 'Not reachable or not seen yet',
  awake: 'On Wi-Fi (announced itself)',
  asleep: 'Left Wi-Fi (signed off)',
  connecting: 'Connecting',
  scanning: 'Session open: reading the card',
  downloading: 'Session open: downloading',
  idle: 'Session finished',
  watching: 'Connected: copying new photos as they are taken',
  cooldown: 'Waiting to retry',
  error: 'Last session failed',
  missed: 'Was on Wi-Fi, but the connection failed',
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

// What the page can observe is the camera's presence on the Wi-Fi network (its SSDP
// announcements), not whether it is switched on.
function network(st) {
  const cam = st.camera, now = st.now;
  if (cam.last_alive === null || cam.last_alive === undefined) {
    return cam.last_byebye ? {on: false, why: 'left'} : {on: false, why: 'never'};
  }
  const leftAfter = cam.last_byebye !== null && cam.last_byebye > cam.last_alive;
  // On every wake and re-announcement the camera signs off and announces itself again
  // about 2 s later: a fresh sign-off is not yet "gone".
  if (leftAfter && now - cam.last_byebye >= GRACE_S) return {on: false, why: 'left'};
  if (now - cam.last_alive >= STALE_S && !leftAfter) return {on: false, why: 'silent'};
  return {on: true};
}

function upToDate(st) {
  const cam = st.camera;
  // Synced since the camera last woke (its re-announcement after a session is no wake).
  return network(st).on && cam.last_success !== null && cam.last_wake !== null &&
    cam.last_success >= cam.last_wake;
}

// The one-sentence answer to "is everything backed up?", most urgent first.
function overview(st) {
  const cam = st.camera, im = st.immich, local = st.local, tr = st.transfer, now = st.now;
  const pending = local ? local.upload_pending : 0;
  const sto = st.storage;
  const done = im.enabled ? 'backed up' : 'saved on the server';
  const setup = st.setup;
  if (setup && !setup.complete && !tr && cam.state !== 'connecting' && cam.state !== 'scanning') {
    const steps = [setup.immich, setup.paired, !!setup.backlog].filter(Boolean).length;
    return {tone: 'idle', title: 'Finish setting up', line: steps + ' of 3 steps done'};
  }
  if (tr) {
    const copied = st.session.downloaded;
    return {tone: 'busy', title: 'Copying photos from the camera…',
            line: (copied ? plural(copied, 'file') + ' copied so far. ' : '') + 'Keep the camera on until this finishes'};
  }
  if (cam.state === 'connecting') {
    return {tone: 'busy', title: 'Camera found, connecting…', line: 'Keep the camera on until this finishes'};
  }
  if (cam.state === 'scanning') {
    return {tone: 'busy', title: 'Checking the camera for new photos…', line: 'Keep the camera on until this finishes'};
  }
  if (cam.state === 'watching') {
    return {tone: 'ok', title: 'Connected: new photos are copied as you take them',
            line: im.enabled ? 'Each photo appears in Immich a few seconds after you take it' : ''};
  }
  if (cam.state === 'cooldown') {
    const wait = cam.next_attempt ? Math.max(0, Math.round(cam.next_attempt - now)) : null;
    return {tone: 'busy', title: 'The camera did not answer, trying again…',
            line: (wait !== null ? 'Next try in ' + wait + ' s. ' : '') + 'Keep the camera on'};
  }
  if (im.enabled && im.state === 'uploading') {
    return {tone: 'busy', title: 'Uploading to Immich…',
            line: (pending ? plural(pending, 'file') + ' to go. ' : '') + 'The camera can be switched off'};
  }
  if (sto.free !== null && sto.min_free !== null && sto.free < sto.min_free) {
    return {tone: 'warn', title: 'The server is running out of space',
            line: 'New photos are not copied until space is freed (' + size(sto.free) + ' left)'};
  }
  if (im.enabled && im.state === 'error') {
    return {tone: 'warn', title: "Can't upload to Immich",
            line: 'The photos are safe on the server and are uploaded when Immich is reachable again'};
  }
  if (cam.state === 'missed') {
    return {tone: 'warn', title: "Couldn't copy from the camera",
            line: 'New photos are copied the next time it joins the network. If this keeps happening, check the camera is still paired'};
  }
  if (im.enabled && pending) {
    return {tone: 'warn', title: plural(pending, 'file') + ' waiting to upload to Immich',
            line: 'Uploading is tried again after the next camera visit'};
  }
  if (!local) return {tone: 'idle', title: 'Starting…', line: ''};
  if (!cam.last_success && !local.staged) {
    return {tone: 'idle', title: 'Waiting for the camera', line: ''};
  }
  if (upToDate(st)) {
    return {tone: 'ok', title: 'Up to date: all new photos from the camera are ' + done, line: ''};
  }
  return {tone: 'ok', title: 'All photos copied so far are ' + done,
          line: 'New photos are copied the next time the camera joins the Wi-Fi network'};
}

// Camera indicator: colour plus words (the colour alone is not the message).
function presence(st) {
  const cam = st.camera, now = st.now;
  const net = network(st);
  const joinHint = 'After switching the camera on or waking it, it usually takes 10–15 seconds to join the network.';
  if (cam.state === 'connecting') return {dot: 'busy', label: 'Camera on Wi-Fi, connecting', extra: '', hint: ''};
  if (cam.state === 'cooldown') return {dot: 'busy', label: 'Camera on Wi-Fi, retrying the connection', extra: '', hint: ''};
  if (cam.state === 'scanning') return {dot: 'busy', label: 'Connected, checking for new photos', extra: '', hint: ''};
  if (cam.state === 'downloading') return {dot: 'busy', label: 'Connected, copying photos', extra: '', hint: ''};
  if (cam.state === 'watching') return {dot: 'on', label: 'Connected, watching for new photos', extra: '', hint: ''};
  const synced = cam.last_success ? 'last synced ' + since(cam.last_success, now) : '';
  if (cam.state === 'missed') {
    return {dot: 'off', label: 'Could not connect to the camera', extra: synced, hint: ''};
  }
  if (net.on) return {dot: 'on', label: 'Camera on Wi-Fi', extra: synced, hint: ''};
  if (net.why === 'never') {
    return {dot: 'unknown', label: 'Camera not seen on Wi-Fi yet', extra: '', hint: joinHint};
  }
  if (net.why === 'silent') {
    return {dot: 'off', label: 'Camera not heard from for ' + since(cam.last_alive, now).replace(' ago', ''),
            extra: synced, hint: 'It is probably off, asleep or out of range. ' + joinHint};
  }
  return {dot: 'off', label: 'Camera not on Wi-Fi', extra: [cam.last_byebye ? 'left ' + since(cam.last_byebye, now) : '', synced].filter(Boolean).join(', '),
          hint: 'Off, asleep or out of range. ' + joinHint};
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
  set('presence-hint', pr.hint);
  document.getElementById('presence-hint').hidden = !pr.hint;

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
  set('camera-alive', ago(cam.last_alive, now));
  set('camera-byebye', ago(cam.last_byebye, now));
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
  if (window.eosSetup) window.eosSetup(st);
}

async function poll() {
  const conn = document.getElementById('conn');
  try {
    const res = await fetch('/status.json', {cache: 'no-store'});
    if (!res.ok) throw new Error('HTTP ' + res.status);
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
