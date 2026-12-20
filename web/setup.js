'use strict';
// First-run setup steps, the settings screen and the "keep this page" box.
// app.js calls window.eosSetup(status) after every poll. Forms are filled from
// /settings.json when it loads and after each save, never while someone types.
// The Immich API key is write-only: the page never receives it.
{
  let view = null;          // /settings.json
  let last = null;          // last status
  let editImmich = false;   // setup: reopen step 1
  const KINDS = ['jpeg', 'raw', 'video'];
  const LABEL = {jpeg: 'JPEG', raw: 'RAW', video: 'videos'};
  const $ = (id) => document.getElementById(id);
  const show = (id, on) => { $(id).hidden = !on; };
  const message = (id, text) => { $(id).textContent = text || ''; $(id).hidden = !text; };

  async function post(path, payload) {
    const res = await fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json'},
                                   body: JSON.stringify(payload), cache: 'no-store'});
    let body = {};
    try { body = await res.json(); } catch (e) { /* no body */ }
    if (res.status === 401 && body.locked && window.eosPoll) window.eosPoll();   // logged out, e.g. after a restart
    if (!res.ok) throw new Error(body.error || 'The server answered ' + res.status + '.');
    return body;
  }

  async function loadView() {
    const res = await fetch('/settings.json', {cache: 'no-store'});
    if (!res.ok) return;
    const got = await res.json();
    if (got.locked) return;               // app.js shows the unlock form
    view = got;
    fill();
    if (last) render(last);
  }

  function includeOf(s) {
    return s.include || KINDS;
  }

  function fill() {
    const s = view.settings, fixed = view.fixed_by_options || [];
    const include = includeOf(s);
    const deleting = s.delete_after_upload === null || s.delete_after_upload === undefined ? true : !!s.delete_after_upload;
    // Setup form
    $('immich-url').value = s.immich_url || '';
    $('immich-key').value = '';
    $('immich-key').placeholder = view.immich_key_saved ? 'Leave empty to keep the saved key' : '';
    const form = $('choices-form');
    form.querySelectorAll('input[name=include]').forEach((b) => { b.checked = include.includes(b.value); });
    form.elements.immich_day_albums.checked = !!s.immich_day_albums;
    form.elements.delete_after_upload.checked = deleting;
    // Settings screen
    document.querySelectorAll('[data-include]').forEach((b) => {
      b.checked = include.includes(b.dataset.include);
      b.disabled = fixed.includes('include');
    });
    document.querySelector('[data-setting=immich_day_albums]').checked = !!s.immich_day_albums;
    document.querySelector('[data-setting=delete_after_upload]').checked = deleting;
    document.querySelectorAll('[data-setting]').forEach((b) => { b.disabled = fixed.includes(b.dataset.setting); });
    $('set-url').textContent = s.immich_url || 'Not connected';
    window.eosClock24 = typeof s.clock_24h === 'boolean' ? s.clock_24h : null;
    $('set-clock').checked = window.eosClock24 === null ? !uses12h() : window.eosClock24;
    $('set-clock').disabled = fixed.includes('clock_24h');
    $('set-url-input').value = s.immich_url || '';
    $('set-immich-change').hidden = fixed.includes('immich_url');
    $('set-password-state').textContent = view.password
      ? 'On: needed to open this page'
      : 'Off: anyone on your home network can open this page and change settings';
    $('set-password-change').textContent = view.password ? 'Change' : 'Set';
    $('set-password-remove').hidden = !view.password;
  }

  function uses12h() {
    return !!new Intl.DateTimeFormat([], {hour: 'numeric'}).resolvedOptions().hour12;
  }

  function stepState(id, state) {
    const li = $('step-' + id);
    li.classList.toggle('current', state === 'current');
    li.classList.toggle('done', state === 'done');
    li.classList.toggle('later', state === 'later');
    const num = $('num-' + id);
    if (state === 'done') {
      num.innerHTML = '<svg><use href="#i-check"/></svg>';
    } else {
      num.textContent = num.dataset.n;
    }
    show('body-' + id, state === 'current');
  }

  function cameraWait(st) {
    const cam = st.camera;
    if (cam.state === 'connecting' || cam.state === 'scanning') {
      return 'Camera found. If it asks to connect, choose OK.';
    }
    if (cam.state === 'error' || cam.state === 'missed') {
      return "The camera didn't accept. Make sure it is waiting for a smartphone, then switch it off and on.";
    }
    return 'Waiting for the camera…';
  }

  function renderSetup(st) {
    const setup = st.setup;
    const immichOpen = !setup.immich || editImmich;
    const order = immichOpen ? 'immich' : !setup.paired ? 'camera' : 'choices';
    const n = {immich: 1, camera: 2, choices: 3}[order];
    $('setup-progress').textContent = 'Step ' + n + ' of 3';
    stepState('immich', immichOpen ? 'current' : 'done');
    stepState('camera', setup.paired ? 'done' : order === 'camera' ? 'current' : 'later');
    stepState('choices', order === 'choices' ? 'current' : 'later');
    $('sum-immich').textContent = setup.immich && view ? 'Connected to ' + (view.settings.immich_url || 'Immich') : '';
    show('edit-immich', setup.immich && !editImmich);
    $('sum-camera').textContent = setup.paired
      ? 'Connected' + (st.camera.ip ? ' at ' + st.camera.ip : '') : '';
    if (!setup.paired) $('camera-wait-text').textContent = cameraWait(st);
    const objects = st.card.objects;
    $('backlog-size').textContent = objects
      ? 'About ' + objects.toLocaleString() + ' files. The first backup can take a while.'
      : 'The first backup can take a while.';
  }

  function renderSettings(st) {
    $('set-camera').textContent = st.camera.ip || 'Not seen yet';
    const model = [st.camera.model, st.camera.firmware && 'firmware ' + st.camera.firmware.replace(/^\d+-/, '')].filter(Boolean).join(', ');
    $('set-name-row').hidden = !model;
    $('set-camera-name').textContent = model;
  }

  function render(st) {
    last = st;
    if (!st.setup || !view) return;
    if (!st.setup.complete) renderSetup(st);
    else renderSettings(st);
    saveBox(st.setup.complete);
  }

  // "Keep this page handy": after setup, until dismissed or opened as an installed app.
  function saveBox(complete) {
    const installed = window.matchMedia('(display-mode: standalone)').matches || navigator.standalone;
    let dismissed = false;
    try { dismissed = localStorage.getItem('eos-save-dismissed') === '1'; } catch (e) { /* private mode */ }
    show('save-page', complete && !installed && !dismissed);
    const host = location.host;
    $('page-address').textContent = /^[\d.:]+$/.test(host) ? host : host;
    const ua = navigator.userAgent;
    let how;
    if (/iPhone|iPad|iPod/.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1)) {
      how = 'Tap Share, then “Add to Home Screen”.';
    } else if (/Android/.test(ua)) {
      how = 'Open the browser menu (⋮), then “Add to Home screen”.';
    } else {
      how = 'Bookmark it with ' + (/Mac/.test(ua) ? '⌘D' : 'Ctrl+D') + '.';
    }
    $('save-how').textContent = how;
  }

  // ---- Setup: step 1
  $('immich-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    message('immich-error', '');
    const button = $('immich-save');
    button.disabled = true;
    button.textContent = 'Checking…';
    try {
      await post('/api/immich', {url: $('immich-url').value, key: $('immich-key').value});
      editImmich = false;
      await loadView();
    } catch (err) {
      message('immich-error', err.message);
    } finally {
      button.disabled = false;
      button.textContent = 'Connect';
    }
  });
  $('edit-immich').addEventListener('click', () => { editImmich = true; if (last) render(last); });

  // ---- Setup: step 3
  $('choices-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    message('choices-error', '');
    const form = ev.target, fixed = view.fixed_by_options || [];
    const include = [...form.querySelectorAll('input[name=include]:checked')].map((b) => b.value);
    if (!include.length && !fixed.includes('include')) {
      message('choices-error', 'Choose at least one of JPEG, RAW or videos.');
      return;
    }
    const payload = {
      include,
      immich_day_albums: form.elements.immich_day_albums.checked,
      delete_after_upload: form.elements.delete_after_upload.checked,
      backlog: form.querySelector('input[name=backlog]:checked').value,
    };
    fixed.forEach((name) => { delete payload[name]; });
    const button = $('choices-save');
    button.disabled = true;
    try {
      await post('/api/settings', payload);
      await loadView();
    } catch (err) {
      message('choices-error', err.message);
    } finally {
      button.disabled = false;
    }
  });

  // ---- Settings: switches save at once
  let toastTimer = null;
  function toast(text, bad) {
    const el = $('toast');
    el.textContent = text;
    el.classList.toggle('bad', !!bad);
    clearTimeout(toastTimer);
    if (!bad) toastTimer = setTimeout(() => { el.textContent = ''; }, 2500);
  }
  async function saveSetting(payload, box) {
    try {
      await post('/api/settings', payload);
      await loadView();
      toast('Saved');
    } catch (err) {
      box.checked = !box.checked;               // undo the switch
      toast(err.message, true);
    }
  }
  document.querySelectorAll('[data-include]').forEach((box) => box.addEventListener('change', () => {
    const include = [...document.querySelectorAll('[data-include]:checked')].map((b) => b.dataset.include);
    if (!include.length) {
      box.checked = true;
      toast('At least one of JPEG, RAW or videos stays on.', true);
      return;
    }
    saveSetting({include}, box);
  }));
  document.querySelectorAll('[data-setting]').forEach((box) => box.addEventListener('change', () => {
    saveSetting({[box.dataset.setting]: box.checked}, box);
  }));
  $('forget-camera').addEventListener('click', async () => {
    if (!window.confirm('Forget this camera and pair a different one?')) return;
    try {
      await post('/api/forget-camera', {});
      location.hash = '';               // setup opens at the camera step
    } catch (err) {
      toast(err.message, true);
    }
  });
  $('set-clock').addEventListener('change', (ev) => {
    saveSetting({clock_24h: ev.target.checked}, ev.target);
  });
  $('set-immich-change').addEventListener('click', () => {
    show('set-immich-form', true);
    show('set-immich-change', false);
    $('set-url-input').focus();
  });
  $('set-immich-cancel').addEventListener('click', () => {
    show('set-immich-form', false);
    show('set-immich-change', true);
    message('set-immich-error', '');
  });
  $('set-immich-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    message('set-immich-error', '');
    const button = $('set-immich-save');
    button.disabled = true;
    try {
      await post('/api/immich', {url: $('set-url-input').value, key: $('set-key-input').value});
      $('set-key-input').value = '';
      show('set-immich-form', false);
      show('set-immich-change', true);
      await loadView();
      toast('Immich connection saved');
    } catch (err) {
      message('set-immich-error', err.message);
    } finally {
      button.disabled = false;
    }
  });

  // ---- Page password
  $('unlock-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    message('unlock-error', '');
    const button = $('unlock-save');
    button.disabled = true;
    try {
      await post('/api/login', {password: $('unlock-input').value});
      $('unlock-input').value = '';
      await loadView();
      await window.eosPoll();
    } catch (err) {
      message('unlock-error', err.message);
    } finally {
      button.disabled = false;
    }
  });
  const closePassword = () => {
    $('set-password-input').value = '';
    show('set-password-form', false);
    show('set-password-change', true);
    message('set-password-error', '');
  };
  $('set-password-change').addEventListener('click', () => {
    show('set-password-form', true);
    show('set-password-change', false);
    $('set-password-input').focus();
  });
  $('set-password-cancel').addEventListener('click', closePassword);
  async function savePassword(password, done) {
    try {
      await post('/api/password', {password});
      closePassword();
      await loadView();
      toast(done);
    } catch (err) {
      message('set-password-error', err.message);
    }
  }
  $('set-password-form').addEventListener('submit', (ev) => {
    ev.preventDefault();
    savePassword($('set-password-input').value || ' ', 'Password saved');
  });
  $('set-password-remove').addEventListener('click', () => {
    if (window.confirm('Remove the password? Anyone on your network can then change settings.')) {
      savePassword('', 'Password removed');
    }
  });

  $('save-dismiss').addEventListener('click', () => {
    try { localStorage.setItem('eos-save-dismissed', '1'); } catch (e) { /* private mode */ }
    show('save-page', false);
  });
  ['immich', 'camera', 'choices'].forEach((id, i) => { $('num-' + id).dataset.n = String(i + 1); });
  window.eosSetup = render;
  loadView();
}
