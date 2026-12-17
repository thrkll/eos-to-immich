'use strict';
// Setup steps and settings. app.js calls window.eosSetup(status) after every poll.
// The forms are filled from /settings.json once (and after each save), never while
// the user is typing. The Immich API key is write-only: the page never receives it.
(function () {
  let view = null;          // /settings.json
  let settingsOpen = false;
  let editingImmich = false;
  let last = null;          // last status snapshot

  const $ = function (id) { return document.getElementById(id); };

  function show(id, on) { $(id).hidden = !on; }

  function message(id, text) {
    $(id).textContent = text || '';
    $(id).hidden = !text;
  }

  async function post(path, payload) {
    const res = await fetch(path, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
      cache: 'no-store',
    });
    let body = {};
    try { body = await res.json(); } catch (e) { /* empty */ }
    if (!res.ok) throw new Error(body.error || 'The server answered ' + res.status + '.');
    return body;
  }

  async function loadView() {
    const res = await fetch('/settings.json', {cache: 'no-store'});
    if (!res.ok) return;
    view = await res.json();
    fill();
  }

  function fill() {
    const s = view.settings;
    $('immich-url').value = s.immich_url || '';
    $('immich-key').value = '';
    show('key-saved-hint', view.immich_key_saved);
    const form = $('choices-form');
    const format = s.photo_format || 'both';
    form.querySelector('input[name=photo_format][value=' + format + ']').checked = true;
    form.elements.immich_day_albums.checked = !!s.immich_day_albums;
    form.elements.delete_after_upload.checked = s.delete_after_upload === null ? true : !!s.delete_after_upload;
    if (s.backlog) form.querySelector('input[name=backlog][value=' + s.backlog + ']').checked = true;
    const fixed = view.fixed_by_options || [];
    ['photo_format', 'immich_day_albums', 'delete_after_upload', 'backlog'].forEach(function (name) {
      form.querySelectorAll('input[name=' + name + ']').forEach(function (input) {
        input.disabled = fixed.indexOf(name) >= 0;
      });
    });
    $('immich-url').disabled = fixed.indexOf('immich_url') >= 0;
  }

  function mark(id, done) {
    $(id).textContent = done ? '✓' : $(id).dataset.n;
    $(id).classList.toggle('num-done', done);
  }

  function cameraWait(st) {
    const cam = st.camera;
    if (cam.state === 'connecting' || cam.state === 'scanning') {
      return 'Camera found' + (cam.ip ? ' at ' + cam.ip : '') +
        ', connecting… If the camera asks whether to connect, choose OK.';
    }
    if (cam.state === 'error' || cam.state === 'missed') {
      return "The camera was found but didn't accept the connection" +
        (cam.last_error ? ' (' + cam.last_error + ')' : '') +
        '. Check that it is waiting for the smartphone, then switch the camera off and on to try again.';
    }
    if (cam.ip) return 'Camera seen at ' + cam.ip + '. Waiting for it to connect…';
    return 'Waiting for the camera to appear on the network…';
  }

  function render(st) {
    last = st;
    const setup = st.setup;
    if (!setup) return;                       // not watch mode
    const visible = !setup.complete || settingsOpen;
    show('setup', visible);
    show('open-settings', setup.complete && !settingsOpen);
    if (!visible || !view) return;

    const title = $('setup').querySelector('h1');
    title.textContent = setup.complete ? 'Settings' : 'Set up EOS to Immich';
    title.nextElementSibling.hidden = setup.complete;

    // 1 Immich
    mark('num-immich', setup.immich);
    const immichDone = setup.immich && !editingImmich;
    show('immich-done', immichDone);
    show('immich-form', !immichDone);
    if (immichDone) {
      $('immich-done').replaceChildren('Connected to ' + (view.settings.immich_url || 'Immich') + '. ');
      const change = document.createElement('button');
      change.type = 'button';
      change.className = 'link';
      change.textContent = 'Change';
      change.addEventListener('click', function () { editingImmich = true; render(last); });
      $('immich-done').append(change);
    }

    // 2 Camera
    mark('num-camera', setup.paired);
    show('camera-done', setup.paired);
    show('camera-todo', !setup.paired);
    if (setup.paired) {
      const objects = st.card.objects;
      $('camera-done').textContent = 'Camera connected' + (st.camera.ip ? ' (' + st.camera.ip + ')' : '') +
        (objects !== null && !setup.backlog ? '. About ' + objects.toLocaleString() + ' files on the card.' : '.');
    } else {
      $('camera-wait').textContent = cameraWait(st);
    }

    // 3 Choices
    const decided = !!setup.backlog;
    mark('num-choices', decided);
    show('choices-wait', !setup.paired && !decided);
    show('choices-form', setup.paired || decided);
    show('backlog-field', !decided);
  }

  $('immich-form').addEventListener('submit', async function (ev) {
    ev.preventDefault();
    message('immich-error', '');
    const button = $('immich-save');
    button.disabled = true;
    button.textContent = 'Checking…';
    try {
      await post('/api/immich', {url: $('immich-url').value, key: $('immich-key').value});
      editingImmich = false;
      await loadView();
    } catch (err) {
      message('immich-error', err.message);
    } finally {
      button.disabled = false;
      button.textContent = 'Connect';
      if (last) render(last);
    }
  });

  $('choices-form').addEventListener('submit', async function (ev) {
    ev.preventDefault();
    message('choices-error', '');
    message('choices-done', '');
    const form = ev.target;
    const fixed = view.fixed_by_options || [];
    const payload = {
      photo_format: form.querySelector('input[name=photo_format]:checked').value,
      immich_day_albums: form.elements.immich_day_albums.checked,
      delete_after_upload: form.elements.delete_after_upload.checked,
    };
    const firstTime = last && last.setup && !last.setup.backlog;
    if (firstTime) payload.backlog = form.querySelector('input[name=backlog]:checked').value;
    fixed.forEach(function (name) { delete payload[name]; });
    const button = $('choices-save');
    button.disabled = true;
    try {
      await post('/api/settings', payload);
      await loadView();
      message('choices-done', firstTime
        ? 'Done. From now on, photos are backed up each time the camera joins your Wi-Fi network. ' +
          'If the camera is still on, the first backup starts now.'
        : 'Saved. The new settings apply from the next backup.');
    } catch (err) {
      message('choices-error', err.message);
    } finally {
      button.disabled = false;
    }
  });

  $('open-settings').addEventListener('click', function () {
    settingsOpen = true;
    if (last) render(last);
    $('setup').scrollIntoView({behavior: 'smooth'});
  });

  ['num-immich', 'num-camera', 'num-choices'].forEach(function (id, i) { $(id).dataset.n = String(i + 1); });
  window.eosSetup = render;
  loadView();
})();
