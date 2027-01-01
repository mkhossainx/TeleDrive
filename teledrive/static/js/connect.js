(function () {
  'use strict';

  var metaCsrf = document.querySelector('meta[name="csrf-token"]');
  var CSRF = metaCsrf ? metaCsrf.getAttribute('content') || '' : '';

  function byId(id) {
    return document.getElementById(id);
  }

  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  var msg = byId('msg');
  var steps = [byId('s1'), byId('s2'), byId('s3')].filter(Boolean);

  function show(text, kind) {
    if (!msg) return;
    msg.textContent = '';
    if (!text) return;
    var box = document.createElement('div');
    box.className = 'alert' + (kind ? ' ' + kind : '');
    box.textContent = text;
    msg.appendChild(box);
  }

  function setStep(active) {
    steps.forEach(function (step, index) {
      step.className = 'step' + (index < active ? ' done' : (index === active ? ' on' : ''));
    });
  }

  function panel(name) {
    ['phone', 'code', 'password', 'done'].forEach(function (part) {
      var node = byId('step-' + part);
      if (node) node.classList.toggle('hidden', part !== name);
    });
    setStep(name === 'phone' ? 0 : name === 'code' ? 1 : 2);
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

  function setBusy(btn, on, label) {
    if (!btn) return;
    btn.disabled = on;
    if (on) {
      btn.dataset.label = btn.textContent;
      btn.textContent = label || 'Working...';
    } else if (btn.dataset.label) {
      btn.textContent = btn.dataset.label;
    }
  }

  async function refresh() {
    try {
      var res = await fetch('/api/tg/status', { headers: { 'Accept': 'application/json' } });
      var data = await res.json();
      var st = (data && data.status) || {};
      if (st.authorized) {
        panel('done');
        var me = st.me || {};
        var ch = st.channel || {};
        var who = me.first_name || me.username || me.id || 'Telegram user';
        byId('meta').innerHTML =
          '<div>Signed in as <b>' + esc(who) + '</b>' +
          (me.username ? ' (@' + esc(me.username) + ')' : '') + '</div>' +
          '<div>Storage channel: <b>' + esc(ch.title || 'not created yet') + '</b></div>' +
          '<div>Client: <b>' + (st.connected ? 'connected' : 'disconnected') + '</b></div>';
        if (st.error && st.configured) show(st.error);
      } else if (st.step === 'password') {
        panel('password');
        show('Enter your two-step verification password.', 'info');
      } else if (st.step === 'code') {
        panel('code');
        show('A login code was sent to your Telegram app.', 'info');
      } else {
        panel('phone');
        if (st.error && st.configured) show(st.error);
      }
    } catch (err) {
      show('Could not read Telegram status: ' + err.message);
    }
  }

  function bind(id, handler) {
    var el = byId(id);
    if (el) el.addEventListener('click', handler);
  }

  bind('btn-phone', async function () {
    var phone = (byId('phone').value || '').trim().replace(/\s+/g, '');
    if (!/^\+[1-9]\d{6,15}$/.test(phone)) {
      show('Use international format starting with + and country code.');
      return;
    }
    setBusy(byId('btn-phone'), true, 'Sending...');
    try {
      await postJson('/api/tg/phone', { phone: phone });
      show('Code sent. Check your Telegram app.', 'ok');
      panel('code');
    } catch (err) {
      show(err.message);
    } finally {
      setBusy(byId('btn-phone'), false);
    }
  });

  bind('btn-code', async function () {
    var code = (byId('code').value || '').trim();
    if (!code) {
      show('Enter the code first.');
      return;
    }
    setBusy(byId('btn-code'), true, 'Verifying...');
    try {
      var data = await postJson('/api/tg/code', { code: code });
      if (data.step && data.step.step === 'password') {
        panel('password');
        show('Two-step verification password required.', 'info');
      } else {
        show('Signed in. Preparing your storage channel...', 'ok');
        setTimeout(refresh, 600);
      }
    } catch (err) {
      show(err.message);
    } finally {
      setBusy(byId('btn-code'), false);
    }
  });

  bind('btn-password', async function () {
    var password = byId('password').value || '';
    if (!password) {
      show('Enter your password.');
      return;
    }
    setBusy(byId('btn-password'), true, 'Signing in...');
    try {
      await postJson('/api/tg/password', { password: password });
      show('Signed in. Preparing your storage channel...', 'ok');
      setTimeout(refresh, 600);
    } catch (err) {
      show(err.message);
    } finally {
      setBusy(byId('btn-password'), false);
    }
  });

  bind('btn-restart', async function () {
    try { await postJson('/api/tg/cancel', {}); } catch (e) {}
    byId('code').value = '';
    byId('password').value = '';
    panel('phone');
    show('');
  });

  refresh();
})();
