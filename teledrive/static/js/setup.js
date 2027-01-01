(function () {
  'use strict';

  var metaCsrf = document.querySelector('meta[name="csrf-token"]');
  var CSRF = metaCsrf ? metaCsrf.getAttribute('content') || '' : '';

  function byId(id) {
    return document.getElementById(id);
  }

  function showBox(node, text, kind) {
    if (!node) return;
    node.textContent = '';
    if (!text) return;
    var box = document.createElement('div');
    box.className = 'alert' + (kind ? ' ' + kind : '');
    box.textContent = text;
    node.appendChild(box);
  }

  async function postJson(path, body) {
    var res = await fetch(path, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRF-Token': CSRF,
        'Accept': 'application/json'
      },
      body: JSON.stringify(body || {})
    });
    var data = {};
    try { data = await res.json(); } catch (e) { data = {}; }
    if (!res.ok || !data.ok) {
      throw new Error((data && data.error) || ('HTTP ' + res.status));
    }
    return data;
  }

  var manualMsg = byId('manual-msg');
  var autoMsg = byId('auto-msg');
  var autoStart = byId('btn-auto-start');
  var autoVerify = byId('btn-auto-verify');
  var autoCancel = byId('btn-auto-cancel');
  var saveCreds = byId('btn-creds');

  function setAutoStep(name) {
    var phoneBox = byId('auto-step-phone');
    var codeBox = byId('auto-step-code');
    if (phoneBox) phoneBox.classList.toggle('hidden', name !== 'phone');
    if (codeBox) codeBox.classList.toggle('hidden', name !== 'code');
  }

  if (autoStart) {
    autoStart.addEventListener('click', async function () {
      var phone = (byId('auto-phone').value || '').trim().replace(/\s+/g, '');
      if (!/^\+[1-9]\d{6,15}$/.test(phone)) {
        showBox(autoMsg, 'Use international format starting with + and country code.');
        return;
      }
      autoStart.disabled = true;
      var label = autoStart.textContent;
      autoStart.textContent = 'Sending...';
      try {
        var res = await postJson('/api/setup/web/start', { phone: phone });
        var dest = res.web && res.web.phone ? res.web.phone : 'your Telegram app';
        showBox(autoMsg, 'Code sent to ' + dest + '.', 'ok');
        setAutoStep('code');
      } catch (err) {
        showBox(autoMsg, err.message);
      } finally {
        autoStart.disabled = false;
        autoStart.textContent = label;
      }
    });
  }

  if (autoVerify) {
    autoVerify.addEventListener('click', async function () {
      var code = (byId('auto-code').value || '').trim();
      if (!code) {
        showBox(autoMsg, 'Enter the code first.');
        return;
      }
      autoVerify.disabled = true;
      var label = autoVerify.textContent;
      autoVerify.textContent = 'Working...';
      try {
        var res = await postJson('/api/setup/web/verify', { code: code });
        showBox(autoMsg, 'Saved' + (res.created ? ' (application created)' : '') + '. Opening login...', 'ok');
        setTimeout(function () { window.location.href = '/connect'; }, 700);
      } catch (err) {
        showBox(autoMsg, err.message);
        autoVerify.disabled = false;
        autoVerify.textContent = label;
      }
    });
  }

  if (autoCancel) {
    autoCancel.addEventListener('click', async function () {
      try { await postJson('/api/setup/web/cancel', {}); } catch (e) {}
      byId('auto-code').value = '';
      setAutoStep('phone');
      showBox(autoMsg, '');
    });
  }

  if (saveCreds) {
    saveCreds.addEventListener('click', async function () {
      var apiId = (byId('api-id').value || '').trim();
      var apiHash = (byId('api-hash').value || '').trim();
      if (!apiId) {
        showBox(manualMsg, 'API ID is required.');
        return;
      }
      if (!apiHash) {
        showBox(manualMsg, 'API Hash is required.');
        return;
      }
      saveCreds.disabled = true;
      var label = saveCreds.textContent;
      saveCreds.textContent = 'Saving...';
      try {
        await postJson('/api/instance/credentials', { api_id: apiId, api_hash: apiHash });
        showBox(manualMsg, 'Saved. Opening Telegram login...', 'ok');
        setTimeout(function () { window.location.href = '/connect'; }, 700);
      } catch (err) {
        showBox(manualMsg, err.message);
        saveCreds.disabled = false;
        saveCreds.textContent = label;
      }
    });
  }
})();
