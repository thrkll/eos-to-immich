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

// Decimal units, as cameras, cards and most file browsers show them.
function mib(bytes) {
  return (bytes / 1e6).toFixed(1) + ' MB';
}

function size(bytes) {
  if (bytes === null || bytes === undefined) return 'unknown';
  return bytes >= 1e9 ? (bytes / 1e9).toFixed(1) + ' GB' : mib(bytes);
}

function show(id, on) {
  document.getElementById(id).hidden = !on;
}

// A capture date as the camera wrote it ('20261218T015325'), in the camera's own time.
function captureTime(text) {
  const m = /^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})/.exec(text || '');
  if (!m) return null;
  const d = new Date(+m[1], m[2] - 1, +m[3], +m[4], +m[5], +m[6]);
  const today = new Date();
  const time = d.toLocaleTimeString([], clockOptions({hour: '2-digit', minute: '2-digit'}));
  if (d.toDateString() === today.toDateString()) return 'Today ' + time;
  const opts = {day: 'numeric', month: 'short'};
  if (d.getFullYear() !== today.getFullYear()) opts.year = 'numeric';
  return d.toLocaleDateString([], opts) + ' ' + time;
}

// Minutes the camera's clock is off from this device's local time, ignoring whole hours
// (a missed daylight-saving change or another time zone); null if within 2 min or unknown.
function clockSkew(offset) {
  if (offset === null || offset === undefined) return null;
  const skew = offset + new Date().getTimezoneOffset() * 60;   // camera minus this device's local time
  const residual = skew - Math.round(skew / 3600) * 3600;
  return Math.abs(residual) >= 120 ? Math.round(residual / 60) : null;
}

// Dismissed notices, kept in this browser only.
function dismissed(name) {
  try { return localStorage.getItem('eos-dismiss-' + name); } catch (e) { return null; }
}
function forget(name) {
  try { localStorage.removeItem('eos-dismiss-' + name); } catch (e) { /* storage unavailable */ }
}
document.addEventListener('click', function (event) {
  const button = event.target.closest('[data-dismiss]');
  if (!button) return;
  const name = button.dataset.dismiss;
  try { localStorage.setItem('eos-dismiss-' + name, name === 'clock' ? String(window.eosSkew) : '1'); } catch (e) { /* ignore */ }
  button.closest('.notice').hidden = true;
  const notices = document.getElementById('notices');
  notices.hidden = !notices.querySelector('.notice:not([hidden])');
});

// Desktop: the activity list shows as many entries as fit beside the right-hand column.
const wide = window.matchMedia('(min-width: 860px)');
function fitActivity() {
  const panel = document.getElementById('activity-panel');
  const side = document.getElementById('side');
  const items = panel.querySelectorAll('#summary li');
  items.forEach(function (li, i) { li.hidden = !wide.matches && i >= 8; });
  panel.style.minHeight = '';
  if (!wide.matches || panel.offsetParent === null) return;
  const target = side.offsetHeight;
  for (let i = items.length - 1; i > 0 && panel.offsetHeight > target; i--) items[i].hidden = true;
  panel.style.minHeight = target + 'px';
}
wide.addEventListener('change', fitActivity);
window.addEventListener('resize', fitActivity);

// Camera, card and statistics: each line shows only if this camera reports it.
function renderCamera(st) {
  const cam = st.camera, card = st.card, stats = st.stats || {};
  const name = cam.model ? cam.model.replace(/^Canon\s+/, '') : '';
  set('camera-name', name || 'Camera');
  const hasCard = card.capacity > 0 && card.free !== null && card.free !== undefined;
  show('card-row', hasCard);
  let low = false;
  if (hasCard) {
    low = card.free < 1e9 || card.free / card.capacity < 0.05;
    set('card-space', size(card.free) + ' free of ' + size(card.capacity));
    const fill = document.getElementById('card-fill');
    fill.style.width = (100 * Math.min(1, Math.max(0, 1 - card.free / card.capacity))).toFixed(1) + '%';
    fill.className = 'meter-fill' + (low ? ' low' : '');
  }
  const last = captureTime(stats.last_capture);
  show('fact-last', !!last);
  if (last) set('last-photo', last);
  // "Today" in this browser's time zone: the server sends uploads per quarter hour.
  const midnight = new Date().setHours(0, 0, 0, 0) / 1000;
  const today = (stats.recent || []).reduce(function (n, b) { return b[0] >= midnight ? n + b[1] : n; }, 0);
  show('fact-today', stats.files !== null && stats.files !== undefined);
  set('stat-today', today ? plural(today, 'file') : 'None');
  show('fact-size', stats.bytes > 0);
  if (stats.bytes > 0) set('stat-size', size(stats.bytes));
  const kinds = stats.kinds || {};
  const parts = [['jpeg', 'JPEG'], ['raw', 'RAW'], ['video', 'Video']]
    .filter(function (k) { return kinds[k[0]]; })
    .map(function (k) { return k[1] + ' ' + kinds[k[0]].toLocaleString(); });
  set('stat-kinds', parts.join(' · ') || '–');
  show('fact-speed', stats.speed > 0);
  if (stats.speed > 0) set('stat-speed', (stats.speed / 1e6).toFixed(1) + ' MB/s');
  show('camera-panel', !!name || hasCard || !!last || stats.bytes > 0);

  // Notices. A dismissed one stays hidden until its situation changes: the card was
  // cleared and filled up again, or the clock error changed by two minutes or more.
  const skew = clockSkew(cam.clock_offset);
  if (!(hasCard && low)) forget('card');
  if (skew === null) forget('clock');
  const dismissedSkew = dismissed('clock');
  const showCard = hasCard && low && dismissed('card') === null;
  const showClock = skew !== null && (dismissedSkew === null || Math.abs(skew - Number(dismissedSkew)) >= 2);
  show('notice-card', showCard);
  if (showCard) {
    set('notice-card-text', 'The camera\u2019s memory card is almost full (' + size(card.free) +
        ' left). Check that your photos are in Immich, then format the card in the camera.');
  }
  show('notice-clock', showClock);
  if (showClock) {
    set('notice-clock-text', 'The camera\u2019s clock is about ' + Math.abs(skew) + ' min ' + (skew > 0 ? 'fast' : 'slow') +
        ', so photos get a slightly wrong time. Set the time in the camera\u2019s menu.');
  }
  show('notices', showCard || showClock);
  window.eosSkew = skew;

  set('camera-firmware', cam.firmware || '–');   // raw, e.g. '3-1.0.3'
  set('camera-clock', cam.clock_offset === null || cam.clock_offset === undefined ? '–'
      : (skew === null ? 'OK' : (skew > 0 ? '+' : '') + skew + ' min'));
  set('card-space-tech', hasCard ? size(card.free) + ' free of ' + size(card.capacity) : 'not reported');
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


// Files not in Immich yet: copied and waiting, plus new ones still on the camera.
function waiting(st) {
  return (st.local ? st.local.upload_pending : 0) + ((st.session && st.session.queued) || 0);
}

// The one-sentence answer to "are my photos safe?", most urgent first. Short on purpose.
function overview(st) {
  const cam = st.camera, im = st.immich, local = st.local, tr = st.transfer, now = st.now;
  const pending = waiting(st);
  const sto = st.storage;
  const setup = st.setup;
  const keepOn = 'Keep the camera on';
  if (setup && !setup.complete && !tr && cam.state !== 'connecting' && cam.state !== 'scanning') {
    const steps = [setup.immich, setup.paired, !!setup.backlog].filter(Boolean).length;
    return {tone: 'idle', title: 'Finish setting up', line: steps + ' of 3 steps done'};
  }
  const queued = (st.session && st.session.queued) || 0;
  if (tr) return {tone: 'busy', title: 'Getting new photos…', line: queued > 1 ? plural(queued, 'file') + ' to go. ' + keepOn : keepOn};
  if (cam.state === 'connecting') return {tone: 'busy', title: 'Connecting to the camera…', line: keepOn};
  if (cam.state === 'scanning') return {tone: 'busy', title: 'Looking for new photos…', line: keepOn};
  if (cam.state === 'watching') {
    return {tone: 'ok', title: 'Connected',
            line: im.enabled ? 'New photos go to Immich as you take them' : 'New photos are saved as you take them'};
  }
  if (cam.state === 'cooldown') {
    const wait = cam.next_attempt ? Math.max(0, Math.round(cam.next_attempt - now)) : null;
    return {tone: 'busy', title: 'Camera not answering', line: wait !== null ? 'Trying again in ' + wait + ' s' : 'Trying again'};
  }
  if (im.enabled && im.state === 'uploading') {
    return {tone: 'busy', title: 'Uploading to Immich…', line: 'You can switch the camera off'};
  }
  if (sto.free !== null && sto.min_free !== null && sto.free < sto.min_free) {
    return {tone: 'warn', title: 'Server almost full', line: 'New photos stay on the camera until there is space'};
  }
  if (im.enabled && im.state === 'error') {
    return {tone: 'warn', title: "Can't reach Immich", line: 'Your photos are safe here and upload once Immich is back'};
  }
  if (cam.state === 'missed') {
    return {tone: 'warn', title: "Couldn't connect to the camera", line: 'Trying again next time it is on'};
  }
  if (im.enabled && pending) {
    return {tone: 'warn', title: plural(pending, 'file') + ' waiting for Immich', line: 'Retried automatically'};
  }
  if (!local) return {tone: 'idle', title: 'Starting…', line: ''};
  if (!cam.last_success && !local.staged) {
    return {tone: 'idle', title: 'Waiting for the camera', line: 'Switch it on near the Wi-Fi this server is on'};
  }
  return {tone: 'ok', title: im.enabled ? 'All photos backed up' : 'All photos saved', line: ''};
}

// Camera indicator: colour plus words (the colour alone is not the message).
function presence(st) {
  const cam = st.camera, now = st.now;
  const net = network(st);
  const synced = cam.last_success ? 'synced ' + since(cam.last_success, now) : '';
  if (cam.state === 'connecting' || cam.state === 'cooldown') return {dot: 'busy', label: 'Camera found', extra: '', hint: ''};
  if (cam.state === 'scanning' || cam.state === 'downloading') return {dot: 'busy', label: 'Camera connected', extra: '', hint: ''};
  if (cam.state === 'watching') return {dot: 'on', label: 'Camera connected', extra: '', hint: ''};
  if (cam.state === 'missed') return {dot: 'off', label: 'Camera not reached', extra: synced, hint: ''};
  if (net.on) return {dot: 'on', label: 'Camera on', extra: synced, hint: ''};
  if (net.why === 'never') {
    return {dot: 'unknown', label: 'Camera not seen yet', extra: '',
            hint: 'It shows up about 15 seconds after you switch it on.'};
  }
  return {dot: 'off', label: 'Camera off', extra: synced, hint: ''};
}

const HERO_ICON = {ok: 'i-check', busy: 'i-sync', warn: 'i-warn', idle: 'i-camera'};

const REPORT_URL = 'https://github.com/thrkll/eos-to-immich/issues';
const FAQ = [
  ['Do I have to keep the camera on?',
   ['No. Switch it on within reach of the Wi-Fi network this server is on, and new photos arrive in Immich a few seconds later, also while you keep shooting. About a minute after your last photo, the camera is left alone to switch off as usual.']],
  ['Can I delete photos from the memory card?',
   ['Yes, once they are in Immich. EOS to Immich never deletes or changes anything on the card, so if in doubt, check Immich first.']],
  ['What happens when I am away from home?',
   ['Nothing. Your photos stay on the card and are backed up once you switch the camera on within reach of this server\u2019s Wi-Fi again.']],
  ['Does it drain the battery?',
   ['Barely. It never wakes the camera. While the camera is on it checks for new photos every few seconds, and it stops a minute after your last photo so the camera can sleep.']],
  ['Can I still use the Canon app on my phone?',
   ['Yes. Your phone keeps its own pairing. The camera talks to one at a time, so afterwards let it join this server\u2019s Wi-Fi network again.']],
  ['Where do my photos end up?',
   ['In the Immich account the API key belongs to, as the original files with all their details. With \u201cAlbum per day\u201d, also in an album for each day.']],
  ['Do my photos leave my home?',
   ['Only to your own Immich server. No cloud in between.']],
  ['I got a new router or a new camera. What now?',
   ['New router: on the camera, set up the smartphone connection again on the new Wi-Fi network, as in setup. Nothing changes here.',
    'New camera: open Settings, choose \u201cPair a different camera\u201d and follow the steps.']],
  ['Why is a photo in the wrong day\u2019s album?',
   ['Photos are dated by the camera\u2019s clock. If it is a few minutes off, a photo taken near midnight lands on the wrong day. Set the time in the camera\u2019s menu.']],
  ['Does opening this page wake the camera?',
   ['No. The page only shows what EOS to Immich last saw, so you can keep it open.']],
  ['What if Immich or the server is off?',
   ['Nothing is lost. Photos wait on the camera, or on the server, and are backed up once everything is running again.']],
  ['Which cameras work?',
   ['Tested on the Canon EOS 80D. Most Canon cameras with Wi-Fi and a \u201cConnect to smartphone\u201d option may work too, but we haven\u2019t tried them yet.',
    'Tried it on yours? Please tell us, whether it worked or not: ' + REPORT_URL]],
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
    d.append(s, ...item[1].map(function (t) {
      const p = document.createElement('p');
      const at = t.indexOf('https://');
      if (at < 0) { p.textContent = t; return p; }
      const a = document.createElement('a');
      a.href = a.textContent = t.slice(at);
      a.rel = 'noopener';
      p.append(t.slice(0, at), a);
      return p;
    }));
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
  document.getElementById('view-unlock').hidden = true;
  document.getElementById('view-setup').hidden = !inSetup;
  document.getElementById('view-settings').hidden = !inSettings;
  document.getElementById('view-home').hidden = inSetup || inSettings;
  document.getElementById('open-settings').hidden = !setup || inSetup || inSettings;
  document.getElementById('back').hidden = !inSettings;
  document.querySelector('.logo').hidden = inSettings;
  set('bar-title', inSettings ? 'Settings' : 'EOS to Immich');
}

// A page password is set and this browser has not entered it: only the unlock form.
function showLocked() {
  ['view-setup', 'view-settings', 'view-home', 'open-settings', 'back'].forEach(function (id) {
    document.getElementById(id).hidden = true;
  });
  document.getElementById('view-unlock').hidden = false;
  document.querySelector('.logo').hidden = false;
  set('bar-title', 'EOS to Immich');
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
  activity(document.getElementById('summary'), st.summary || [], 'Nothing yet.');

  const local = st.local || {};
  const backed = (local.uploaded || 0) + (local.duplicate || 0);
  set('stat-backed', st.local ? plural(backed, 'file') : '–');
  const wait = waiting(st);
  set('stat-pending', st.local ? (wait ? plural(wait, 'file') : 'None') : '–');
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
  renderCamera(st);
  fitActivity();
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
  set('subline', 'Check that the server is on. This page reconnects by itself.');
  document.getElementById('subline').hidden = false;
  document.getElementById('progress').hidden = true;
  document.getElementById('dot').className = 'dot dot-unknown';
  set('presence-label', 'Camera unknown');
  set('presence-extra', '');
  document.getElementById('presence-hint').hidden = true;
}

async function poll() {
  try {
    const res = await fetch('/status.json', {cache: 'no-store'});
    if (res.status === 401) {
      lastStatus = null;
      failures = 0;
      showLocked();
      return;
    }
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
window.eosPoll = poll;
poll();
setInterval(function () { if (!document.hidden) poll(); }, POLL_MS);
document.addEventListener('visibilitychange', function () { if (!document.hidden) poll(); });
