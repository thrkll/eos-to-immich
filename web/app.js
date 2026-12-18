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
  if (s < 5) return 'just now';
  if (s < 60) return s + ' s ago';
  if (s < 3600) return Math.round(s / 60) + ' min ago';
  if (s < 86400) return Math.round(s / 3600) + ' h ago';
  const d = Math.round(s / 86400);
  return d === 1 ? 'yesterday' : d + ' days ago';
}

// The 24-hour clock setting (null: the browser's own choice). Set by setup.js.
window.eosClock24 = null;
function clockOptions(extra) {
  const o = Object.assign({}, extra);
  if (window.eosClock24 !== null) o.hour12 = !window.eosClock24;
  return o;
}
function ago(t, now) {
  if (t === null || t === undefined) return 'never';
  return since(t, now) + ' (' + new Date(t * 1000).toLocaleString([], clockOptions()) + ')';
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
            line: 'The photos are safe on this server and are uploaded once Immich is back'};
  }
  if (cam.state === 'missed') {
    return {tone: 'warn', title: "Couldn't copy from the camera",
            line: 'New photos are copied next time. If this keeps happening, check that the camera is still paired'};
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
          line: 'New photos are copied the next time the camera is on'};
}

// Camera indicator: colour plus words (the colour alone is not the message).
function presence(st) {
  const cam = st.camera, now = st.now;
  const net = network(st);
  const joinHint = 'After switching the camera on, it takes about 15 seconds to join the network.';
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
            extra: synced, hint: 'Probably off or out of range. ' + joinHint};
  }
  return {dot: 'off', label: 'Camera not on Wi-Fi', extra: [cam.last_byebye ? 'left ' + since(cam.last_byebye, now) : '', synced].filter(Boolean).join(', '),
          hint: 'Off or out of range. ' + joinHint};
}

const HERO_ICON = {ok: 'i-check', busy: 'i-sync', warn: 'i-warn', idle: 'i-camera'};

const FAQ = [
  ['Do I have to keep the camera on?',
   ['No. At home, switch the camera on or half-press the shutter button. New photos are copied a few seconds later, and photos you take while it stays on are copied as you take them. About a minute after your last photo the camera is left alone, so it can switch itself off as usual.',
    'If the camera switches off in the middle of copying, nothing is lost: that photo is copied again next time.']],
  ['Can I delete photos from the memory card?',
   ['Yes, once they are in Immich. When this page says your photos are backed up, you can delete them or format the card in the camera.',
    'This never deletes or changes anything on the card. A photo you delete before it was copied is not backed up, so if in doubt, look for it in Immich first.']],
  ['What happens when I am away from home?',
   ['Nothing changes: your photos stay on the card. Back home, switch the camera on or half-press the shutter button, and they are copied and uploaded.']],
  ['Does it drain the camera\u2019s battery?',
   ['It never wakes the camera; it waits until the camera joins your Wi-Fi. While the camera is on, it checks for new photos every few seconds, which keeps the camera awake, and stops about a minute after your last photo so the camera can switch off.']],
  ['Can I still use the Canon app on my phone?',
   ['Yes. This has its own connection on the camera, and your phone\u2019s connection is kept. The camera talks to one of them at a time: after using the phone, make sure the camera joins your home Wi-Fi again.']],
  ['Where do my photos end up?',
   ['In the Immich account the API key belongs to, as the original files with all their details: date, camera settings and location if recorded. With \u201cAlbum per day\u201d, also in an album for each day.']],
  ['Do my photos leave my home?',
   ['Only to your own Immich server. There is no cloud service in between.']],
  ['Why is a photo in the wrong day\u2019s album?',
   ['Photos are dated by the camera\u2019s own clock, just as Immich would show them from the memory card. If the camera\u2019s clock is off, a photo taken just before midnight can land on the next day. Set the date and time in the camera\u2019s menu to fix it for new photos.']],
  ['Does opening this page wake the camera?',
   ['No. The page only shows what EOS to Immich last saw. It never contacts the camera, so you can keep it open.']],
  ['Why does it take a few seconds after switching on?',
   ['The camera first joins your Wi-Fi network, which usually takes 10 to 15 seconds. Then copying starts.']],
  ['What if Immich or this server is off?',
   ['Photos stay on the camera until this server runs again. Photos already copied wait here and are uploaded as soon as Immich can be reached.']],
  ['Which cameras work?',
   ['Tested with the Canon EOS 80D. Other Canon EOS cameras with a \u201cConnect to smartphone\u201d Wi-Fi function may work but have not been tested yet.']],
];

function renderFaq() {
  const list = document.getElementById('faq-list');
  list.replaceChildren(...FAQ.map(function (item) {
    const d = document.createElement('details');
    const s = document.createElement('summary');
    s.append(item[0]);
    const chev = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    chev.setAttribute('class', 'chev');
    const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
    use.setAttribute('href', '#i-chev');
    chev.append(use);
    s.append(chev);
    d.append(s, ...item[1].map(function (t) { const p = document.createElement('p'); p.textContent = t; return p; }));
    return d;
  }));
}

function activity(list, events, empty) {
  list.replaceChildren(...events.map(function (e) {
    const li = document.createElement('li');
    const time = document.createElement('time');
    time.textContent = new Date(e.time * 1000).toLocaleTimeString([], clockOptions({hour: '2-digit', minute: '2-digit'}));
    time.title = new Date(e.time * 1000).toLocaleString([], clockOptions());
    const text = document.createElement('span');
    text.textContent = e.text;
    li.append(time, text);
    return li;
  }));
  if (!events.length) {
    const li = document.createElement('li');
    li.className = 'empty';
    li.textContent = empty;
    list.append(li);
  }
}

// Which screen: setup until it is complete, then home, or settings (#settings).
function route(st) {
  const setup = st.setup;
  const inSetup = !!setup && !setup.complete;
  const inSettings = !inSetup && !!setup && location.hash === '#settings';
  document.getElementById('view-setup').hidden = !inSetup;
  document.getElementById('view-settings').hidden = !inSettings;
  document.getElementById('view-home').hidden = inSetup || inSettings;
  document.getElementById('open-settings').hidden = !setup || inSetup || inSettings;
  document.getElementById('back').hidden = !inSettings;
  document.querySelector('.logo').hidden = inSettings;
  set('bar-title', inSettings ? 'Settings' : 'EOS to Immich');
}

function render(st) {
  const now = st.now;
  route(st);
  const o = overview(st);
  document.getElementById('overview').className = 'hero tone-' + o.tone;
  document.getElementById('hero-icon').firstElementChild.setAttribute('href', '#' + (HERO_ICON[o.tone] || 'i-camera'));
  set('headline', o.title);
  set('subline', o.line);
  document.getElementById('subline').hidden = !o.line;
  const pr = presence(st);
  document.getElementById('dot').className = 'dot dot-' + pr.dot;
  set('presence-label', pr.label);
  set('presence-extra', pr.extra || '');
  set('presence-hint', pr.hint);
  document.getElementById('presence-hint').hidden = !pr.hint;

  const tr = st.transfer;
  document.getElementById('progress').hidden = !tr;
  if (tr) {
    const pct = tr.expected ? Math.min(100, 100 * tr.received / tr.expected) : 0;
    document.getElementById('progress-fill').style.width = pct.toFixed(1) + '%';
    set('progress-text', tr.name + ' · ' + Math.floor(pct) + '% of ' + mib(tr.expected));
  }
  activity(document.getElementById('summary'), (st.summary || []).slice(0, 8), 'Nothing yet. Activity shows up here once the camera has been on.');

  const local = st.local || {};
  const backed = (local.uploaded || 0) + (local.duplicate || 0);
  set('stat-backed', st.local ? plural(backed, 'file') : '–');
  set('stat-pending', st.local ? (local.upload_pending ? plural(local.upload_pending, 'file') : 'None') : '–');
  set('stat-free', size(st.storage.free));

  // Technical details
  const cam = st.camera;
  set('camera-state', CAMERA_STATES[cam.state] || cam.state);
  set('camera-ip', cam.ip || '–');
  set('camera-alive', ago(cam.last_alive, now));
  set('camera-byebye', ago(cam.last_byebye, now));
  set('camera-session', ago(cam.last_session, now));
  set('camera-success', ago(cam.last_success, now));
  set('camera-next', cam.next_attempt ? 'in ' + Math.max(0, Math.round(cam.next_attempt - now)) + ' s' : '–');
  set('camera-error', cam.last_error || 'none');
  set('camera-model', cam.model || '–');
  set('camera-services', (cam.services || []).join(', ') || '–');
  const card = st.card;
  const partial = card.as_of !== null && !card.complete ? ' (partial scan)' : '';
  set('card-objects', count(card.objects) + partial);
  set('card-media', count(card.media) + partial);
  const other = Object.entries(card.other || {}).map(function (e) { return e[1] + ' ' + e[0]; });
  set('card-other', card.as_of === null ? '–' : (other.join(', ') || 'none'));
  set('card-asof', card.as_of === null ? 'not yet' : ago(card.as_of, now));
  set('session-downloaded', count(st.session.downloaded));
  set('session-present', count(st.session.present));
  const im = st.immich;
  set('immich-state', im.enabled ? (IMMICH_STATES[im.state] || im.state) : 'Not configured');
  set('immich-pass', im.enabled ? ago(im.last_pass, now) : '–');
  set('immich-error', im.last_error || 'none');
  set('local-pending', count(local.upload_pending));
  set('local-uploaded', count(local.uploaded));
  set('local-duplicate', count(local.duplicate));
  set('local-failed', count(local.upload_failed));
  set('local-staged', count(local.staged));
  set('local-incomplete', count(local.download_incomplete));
  set('local-skipped', count(local.skipped));
  const sto = st.storage;
  const low = sto.free !== null && sto.min_free !== null && sto.free < sto.min_free ? ' (below the minimum; copying stops)' : '';
  set('storage-free', size(sto.free) + low);
  set('started', ago(st.started, now));
  activity(document.getElementById('events'), st.events, 'Nothing yet.');
  if (window.eosSetup) window.eosSetup(st);
}

let lastStatus = null;
let failures = 0;
const LOST_AFTER = 3;      // failed polls in a row before saying so (one can fail in passing)

// The server can't be reached: replace the status instead of showing stale "Connected".
function lost() {
  document.getElementById('overview').className = 'hero tone-idle';
  document.getElementById('hero-icon').firstElementChild.setAttribute('href', '#i-warn');
  set('headline', "Can't reach EOS to Immich");
  set('subline', 'Check that the server it runs on is on. This page reconnects by itself.');
  document.getElementById('subline').hidden = false;
  document.getElementById('progress').hidden = true;
  document.getElementById('dot').className = 'dot dot-unknown';
  set('presence-label', 'Camera status unknown');
  set('presence-extra', '');
  document.getElementById('presence-hint').hidden = true;
}

async function poll() {
  try {
    const res = await fetch('/status.json', {cache: 'no-store'});
    if (!res.ok) throw new Error('HTTP ' + res.status);
    lastStatus = await res.json();
    failures = 0;
    render(lastStatus);
  } catch (err) {
    failures += 1;
    if (failures >= LOST_AFTER) lost();
  }
}

renderFaq();
document.getElementById('open-settings').addEventListener('click', function () { location.hash = '#settings'; });
document.getElementById('back').addEventListener('click', function () { location.hash = ''; });
window.addEventListener('hashchange', function () { if (lastStatus) render(lastStatus); window.scrollTo(0, 0); });
poll();
setInterval(function () { if (!document.hidden) poll(); }, POLL_MS);
document.addEventListener('visibilitychange', function () { if (!document.hidden) poll(); });
