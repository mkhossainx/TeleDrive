(function () {
  'use strict';

  var B = {};
  try { B = JSON.parse(document.getElementById('bootstrap').textContent || '{}'); } catch (e) { B = {}; }
  var CSRF = B.csrf || '';
  var ROOT = 'root';

  var state = {
    view: B.view || 'files',
    folder: B.folder || ROOT,
    query: '',
    sort: (B.settings && B.settings.sort) || 'name',
    dir: 'asc',
    filter: 'all',
    mode: (B.settings && B.settings.view_mode) === 'list' ? 'list' : 'grid',
    items: [],
    breadcrumb: [],
    selection: new Set(),
    tree: [],
    tg: null,
    openFile: null,
    jobs: [],
    local: [],
    seenDone: new Set(),
    poll: null
  };

  var textCache = {};
  var vaultCache = null;
  var modalRoot = null;

  var SVG_CHECK = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M5 13l4 4L19 7"/></svg>';
  var SVG_STAR = '<svg viewBox="0 0 24 24" fill="currentColor" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"><path d="m12 3 2.6 5.6 6.1.8-4.5 4.2 1.1 6-5.3-3-5.3 3 1.1-6L3.3 9.4l6.1-.8z"/></svg>';
  var SVG_KEBAB = '<svg viewBox="0 0 24 24" fill="currentColor"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></svg>';
  var SVG_CLOSE = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg>';

  var COLORS = {
    image: '#22d3ee',
    video: '#a78bfa',
    audio: '#f472b6',
    pdf: '#f87171',
    archive: '#fbbf24',
    doc: '#60a5fa',
    code: '#34d399',
    folder: '#8b9cff',
    other: '#94a3b8'
  };

  var PATHS = {
    folder: 'M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z',
    image: 'M4 5h16v14H4zM8 11a1.6 1.6 0 1 0 0-3.2A1.6 1.6 0 0 0 8 11zm-3 7 5-6 3 3.5 2-2.2L20 18',
    video: 'M4 6h11v12H4zM15 10l5-3v10l-5-3',
    audio: 'M9 18V6l10-2v12M9 18a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0zm10-2a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0z',
    pdf: 'M7 3h7l5 5v13H7zM14 3v5h5M10 13h6M10 17h4',
    archive: 'M4 4h16v5H4zM6 9v11h12V9M10 13h4',
    doc: 'M7 3h7l5 5v13H7zM14 3v5h5M10 12h6M10 16h6',
    code: 'm9 8-4 4 4 4m6-8 4 4-4 4',
    other: 'M7 3h7l5 5v13H7zM14 3v5h5',
    lock: 'M6 11h12v9H6zM9 11V8a3 3 0 0 1 6 0v3'
  };

  var FILTERS = [
    ['all', 'All'],
    ['image', 'Images'],
    ['video', 'Video'],
    ['audio', 'Audio'],
    ['doc', 'Docs'],
    ['archive', 'Archives'],
    ['other', 'Other']
  ];

  var TEXT_EXT = {
    txt: 1, md: 1, markdown: 1, rst: 1, log: 1, csv: 1, tsv: 1, json: 1, jsonl: 1,
    yaml: 1, yml: 1, toml: 1, ini: 1, cfg: 1, conf: 1, env: 1, sql: 1, py: 1, js: 1,
    mjs: 1, ts: 1, jsx: 1, tsx: 1, c: 1, h: 1, cpp: 1, hpp: 1, cc: 1, cs: 1, rs: 1,
    go: 1, java: 1, kt: 1, rb: 1, php: 1, sh: 1, bash: 1, zsh: 1, lua: 1, html: 1,
    htm: 1, css: 1, scss: 1, xml: 1, svg: 1, srt: 1, vtt: 1, diff: 1, patch: 1
  };

  function $(sel, root) { return (root || document).querySelector(sel); }
  function $$(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }

  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function fmtSize(n) {
    n = Number(n) || 0;
    if (n < 1024) return n + ' B';
    var units = ['KB', 'MB', 'GB', 'TB'];
    var i = -1;
    do { n /= 1024; i++; } while (n >= 1024 && i < units.length - 1);
    return n.toFixed(n < 10 ? 2 : 1) + ' ' + units[i];
  }

  function fmtSpeed(bps) {
    if (!bps || bps < 1) return '';
    return fmtSize(bps) + '/s';
  }

  function fmtDate(ts) {
    if (!ts) return '';
    var d = new Date(ts * 1000);
    return d.toLocaleDateString(undefined, { day: '2-digit', month: 'short', year: 'numeric' });
  }

  function ago(ts) {
    if (!ts) return '';
    var s = Math.max(0, Math.floor(Date.now() / 1000 - ts));
    if (s < 60) return 'just now';
    if (s < 3600) return Math.floor(s / 60) + 'm ago';
    if (s < 86400) return Math.floor(s / 3600) + 'h ago';
    if (s < 604800) return Math.floor(s / 86400) + 'd ago';
    return fmtDate(ts);
  }

  async function api(path, opts) {
    opts = opts || {};
    var init = {
      method: opts.method || 'GET',
      headers: { 'Accept': 'application/json' },
      credentials: 'same-origin'
    };
    if (opts.body !== undefined) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(opts.body);
    }
    if (init.method !== 'GET') init.headers['X-CSRF-Token'] = CSRF;
    var res = await fetch(path, init);
    var data = null;
    try { data = await res.json(); } catch (e) { data = null; }
    if (res.status === 401) { window.location.href = '/login'; throw new Error('Session expired'); }
    if (!res.ok || !data || data.ok === false) {
      throw new Error((data && data.error) || ('HTTP ' + res.status));
    }
    return data;
  }

  function toast(message, kind) {
    var root = $('#toasts');
    if (!root) return;
    var now = Date.now();
    if (root.dataset.last === message && now - Number(root.dataset.lastAt || 0) < 4000) return;
    root.dataset.last = message;
    root.dataset.lastAt = String(now);
    var node = document.createElement('div');
    node.className = 'toast' + (kind ? ' ' + kind : '');
    node.textContent = message;
    root.appendChild(node);
    while (root.children.length > 3) root.removeChild(root.firstChild);
    setTimeout(function () {
      node.style.opacity = '0';
      node.style.transform = 'translateY(-6px)';
      node.style.transition = '.2s';
      setTimeout(function () { node.remove(); }, 220);
    }, kind === 'err' ? 5000 : 3000);
  }

  function enterView(node) {
    if (!node) return;
    node.classList.remove('view-enter');
    void node.offsetWidth;
    node.classList.add('view-enter');
  }

  function errorListHtml(errors) {
    if (!errors || !errors.length) {
      return '<p class="small muted" style="margin-top:14px">No server errors recorded.</p>';
    }
    return '<p class="small" style="margin:16px 0 8px"><b>Last server errors</b></p>' +
      errors.map(function (e) {
        return '<details style="margin-bottom:8px">' +
          '<summary class="small" style="cursor:pointer">' + esc(e.id) + ' - ' + esc(e.method) + ' ' +
            esc(e.path) + ' - ' + esc(e.type) + ' - ' + esc(new Date(e.ts * 1000).toLocaleString()) + '</summary>' +
          '<div class="small muted" style="margin:8px 0 0;white-space:pre-wrap;word-break:break-word;font-family:ui-monospace,monospace">' +
            esc(e.message) + '\n\n' + esc(e.traceback || '') + '</div></details>';
      }).join('');
  }

  function skeletonGrid(count) {
    var out = '';
    for (var i = 0; i < (count || 8); i++) out += '<div class="skel-card"></div>';
    return '<div class="skels">' + out + '</div>';
  }

  function icon(category, encrypted) {
    var color = COLORS[category] || COLORS.other;
    var path = PATHS[category] || PATHS.other;
    var svg = '<svg viewBox="0 0 24 24" fill="none" stroke="' + color + '" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="' + path + '"/></svg>';
    if (encrypted) {
      svg += '<svg viewBox="0 0 24 24" fill="none" stroke="#fbbf24" stroke-width="1.8" style="width:12px;height:12px;position:absolute;right:12px;bottom:12px"><path d="' + PATHS.lock + '"/></svg>';
    }
    return svg;
  }

  function renderChip() {
    var chip = $('#tg-chip');
    if (!chip) return;
    var st = state.tg || {};
    chip.className = 'chip hide-mobile';
    if (st.authorized && st.connected) {
      var me = st.me || {};
      chip.classList.add('ok');
      chip.innerHTML = '<span class="dot"></span><span>' + esc(me.username ? '@' + me.username : (me.first_name || 'Telegram')) + '</span>';
    } else if (st.authorized) {
      chip.classList.add('warn');
      chip.innerHTML = '<span class="dot"></span><span>Reconnecting</span>';
    } else if (!B.telegram_configured) {
      chip.classList.add('bad');
      chip.innerHTML = '<span class="dot"></span><span>Telegram not configured</span>';
    } else {
      chip.classList.add('bad');
      chip.innerHTML = '<span class="dot"></span><span>Not connected</span> <a href="/connect">Connect</a>';
    }
  }

  async function refreshTg() {
    try {
      var data = await api('/api/tg/status');
      state.tg = data.status || {};
    } catch (err) {
      state.tg = { error: err.message };
    }
    renderChip();
    return state.tg;
  }

  function closeModal() {
    if (!modalRoot) return;
    modalRoot.classList.remove('show');
    $('#modal-slot').innerHTML = '';
    state.openFile = null;
  }

  function openModal(opts) {
    modalRoot = $('#modal-root');
    var slot = $('#modal-slot');
    slot.innerHTML =
      '<div class="modal' + (opts.wide ? ' wide' : '') + '" role="dialog" aria-modal="true">' +
        '<h3>' + esc(opts.title) + '</h3>' +
        (opts.subtitle ? '<p class="subtitle">' + esc(opts.subtitle) + '</p>' : '') +
        '<div id="modal-body">' + (opts.body || '') + '</div>' +
        (opts.footer === false ? '' :
        '<div class="actions">' +
          '<button class="btn ghost" type="button" data-close="1">' + esc(opts.cancelLabel || 'Cancel') + '</button>' +
          '<button class="btn ' + (opts.danger ? 'danger' : 'primary') + '" type="button" id="modal-ok">' + esc(opts.okLabel || 'Save') + '</button>' +
        '</div>') +
      '</div>';
    modalRoot.classList.add('show');
    var ok = $('#modal-ok');
    if (ok) {
      ok.addEventListener('click', async function () {
        ok.disabled = true;
        try {
          var keep = await opts.onSubmit();
          if (keep !== false) closeModal();
        } catch (err) {
          toast(err.message, 'err');
        } finally {
          ok.disabled = false;
        }
      });
    }
    var first = slot.querySelector('input, select');
    if (first) setTimeout(function () { first.focus(); }, 40);
    if (opts.onMount) opts.onMount(slot);
  }

  function flattenTree(nodes, out) {
    out = out || [];
    (nodes || []).forEach(function (node) {
      out.push(node);
      flattenTree(node.children, out);
    });
    return out;
  }

  function collectSubtreeIds(nodes, roots, out) {
    out = out || new Set();
    var rootSet = new Set(roots || []);
    function walk(list, inside) {
      (list || []).forEach(function (node) {
        var matched = inside || rootSet.has(node.id);
        if (matched) out.add(node.id);
        walk(node.children, matched);
      });
    }
    walk(nodes, false);
    return out;
  }

  async function folderOptionsHtml(exclude) {
    var data = await api('/api/folders');
    state.tree = data.tree || [];
    var flat = flattenTree(state.tree);
    var excludeSet = collectSubtreeIds(state.tree, exclude || []);
    var html = '<option value="' + ROOT + '">My Drive (root)</option>';
    flat.forEach(function (node) {
      if (excludeSet.has(node.id)) return;
      html += '<option value="' + esc(node.id) + '">' + '- '.repeat(node.depth + 1) + esc(node.name) + '</option>';
    });
    return html;
  }

  function selectedIds() { return Array.from(state.selection); }

  function itemHtml(item) {
    var isFolder = item.type === 'folder';
    var category = isFolder ? 'folder' : (item.category || 'other');
    var meta = isFolder
      ? (item.count || 0) + ' item' + (item.count === 1 ? '' : 's')
      : fmtSize(item.size) + ' - ' + fmtDate(item.created);
    var star = isFolder
      ? '<span class="star empty" aria-hidden="true"></span>'
      : '<button class="star' + (item.favorite ? ' on' : '') + '" type="button" data-act="fav" data-id="' + esc(item.id) + '" aria-label="Favorite">' + SVG_STAR + '</button>';
    return '<div class="item' + (state.selection.has(item.id) ? ' selected' : '') + '"' +
      ' data-id="' + esc(item.id) + '" data-type="' + (isFolder ? 'folder' : 'file') + '" tabindex="0" role="button">' +
      '<div class="check" data-act="select" data-id="' + esc(item.id) + '" role="checkbox" aria-label="Select">' + SVG_CHECK + '</div>' +
      '<div class="thumb" style="--tint:' + (COLORS[category] || COLORS.other) + '">' +
        icon(category, item.encrypted) + '</div>' +
      '<div class="name">' + esc(item.name) + '</div>' +
      '<div class="meta">' + esc(meta) + '</div>' +
      star +
      '<button class="kebab" type="button" data-act="menu" data-id="' + esc(item.id) + '" data-type="' +
        (isFolder ? 'folder' : 'file') + '" aria-label="Actions" aria-haspopup="true">' + SVG_KEBAB + '</button>' +
      '</div>';
  }

  function matchesFilter(item) {
    if (state.filter === 'all') return true;
    if (item.type === 'folder') return true;
    var cat = item.category || 'other';
    if (state.filter === 'doc') return cat === 'doc' || cat === 'pdf';
    if (state.filter === 'other') return cat === 'code' || cat === 'other';
    return cat === state.filter;
  }

  function chipsHtml() {
    return '<div class="chips" role="tablist">' + FILTERS.map(function (pair) {
      return '<button type="button" role="tab" aria-selected="' + (state.filter === pair[0] ? 'true' : 'false') +
        '" data-act="filter" data-filter="' + pair[0] + '" class="' + (state.filter === pair[0] ? 'on' : '') + '">' +
        pair[1] + '</button>';
    }).join('') + '</div>';
  }

  function closeMenu() {
    var root = document.getElementById('menu-root');
    if (root) root.innerHTML = '';
  }

  function openItemMenu(anchor, id, type) {
    closeMenu();
    var root = document.getElementById('menu-root');
    if (!root || !anchor) return;
    var item = state.items.filter(function (i) { return i.id === id; })[0] || {};
    var entries;
    if (state.view === 'trash') {
      entries = [['restore-one', 'Restore'], ['delete-one', 'Delete forever', 'danger']];
    } else if (type === 'folder') {
      entries = [
        ['open-one', 'Open'],
        ['rename', 'Rename'],
        ['move-one', 'Move'],
        ['copy-one', 'Copy'],
        ['trash-one', 'Trash', 'danger']
      ];
    } else {
      entries = [
        ['preview-one', 'Preview'],
        ['download', 'Download'],
        ['copy-link', 'Copy link'],
        ['rename', 'Rename'],
        ['move-one', 'Move'],
        ['copy-one', 'Copy'],
        ['fav-toggle', item.favorite ? 'Remove favorite' : 'Add to favorites'],
        ['trash-one', 'Trash', 'danger']
      ];
    }
    var menu = document.createElement('div');
    menu.className = 'menu';
    menu.setAttribute('role', 'menu');
    menu.innerHTML = entries.map(function (e) {
      return '<button type="button" role="menuitem" data-act="' + e[0] + '" data-id="' + esc(id) +
        '" data-type="' + esc(type) + '"' + (e[2] ? ' class="' + e[2] + '"' : '') + '>' + esc(e[1]) + '</button>';
    }).join('');
    root.appendChild(menu);
    var r = anchor.getBoundingClientRect();
    var w = menu.offsetWidth;
    var h = menu.offsetHeight;
    var left = Math.min(Math.max(8, r.right - w), window.innerWidth - w - 8);
    var top = r.bottom + 6;
    if (top + h > window.innerHeight - 8) top = Math.max(8, r.top - h - 6);
    menu.style.left = left + 'px';
    menu.style.top = top + 'px';
  }

  function bulkbarHtml(trashView) {
    if (!state.selection.size) return '';
    var n = state.selection.size;
    var buttons = trashView
      ? '<button type="button" class="btn sm" data-act="bulk-restore">Restore</button>' +
        '<button type="button" class="btn sm danger" data-act="bulk-delete">Delete forever</button>'
      : '<button type="button" class="btn sm" data-act="bulk-move">Move</button>' +
        '<button type="button" class="btn sm" data-act="bulk-copy">Copy</button>' +
        '<button type="button" class="btn sm" data-act="bulk-fav">Favorite</button>' +
        '<button type="button" class="btn sm danger" data-act="bulk-trash">Trash</button>';
    return '<div class="bulkbar show"><span class="count">' + n + ' selected</span>' + buttons +
      '<button type="button" class="btn sm ghost" data-act="clear-sel">Clear</button></div>';
  }

  function toolbarHtml(opts) {
    opts = opts || {};
    var crumbs = '';
    if (state.breadcrumb.length) {
      crumbs = state.breadcrumb.map(function (node, index) {
        var last = index === state.breadcrumb.length - 1;
        var label = esc(node.name);
        return last
          ? '<span class="here">' + label + '</span>'
          : '<a href="/files/' + esc(node.id) + '">' + label + '</a>';
      }).join('<span class="sep">/</span>');
    }
    var sortSel = '<select class="sel" id="sort-select">' +
      ['name', 'date', 'size', 'type'].map(function (key) {
        return '<option value="' + key + '"' + (state.sort === key ? ' selected' : '') + '>' +
          key.charAt(0).toUpperCase() + key.slice(1) + '</option>';
      }).join('') + '</select>';
    return '<div class="toolbar">' +
      '<div class="crumbs">' + crumbs + '</div>' +
      '<div class="spacer"></div>' +
      (opts.noSort ? '' : sortSel) +
      '<div class="seg">' +
        '<button type="button" data-act="mode" data-mode="grid" class="' + (state.mode === 'grid' ? 'on' : '') + '">Grid</button>' +
        '<button type="button" data-act="mode" data-mode="list" class="' + (state.mode === 'list' ? 'on' : '') + '">List</button>' +
      '</div>' +
      (opts.noNew ? '' : '<button type="button" class="btn sm" data-act="new-folder">New folder</button>') +
      '<button type="button" class="btn sm ghost refresh-btn" data-act="refresh">Refresh</button>' +
      '</div>';
  }

  function renderItems(opts) {
    opts = opts || {};
    var view = $('#view');
    var trashView = state.view === 'trash';
    var visible = state.items.filter(matchesFilter);
    var body;
    if (!state.items.length) {
      body = '<div class="empty">' +
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.4"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>' +
        '<h3>' + esc(opts.emptyTitle || 'Nothing here yet') + '</h3><p>' +
        esc(opts.emptyText || 'Upload a file or create a folder to get started.') + '</p></div>';
    } else if (!visible.length) {
      body = '<div class="empty"><h3>No files match this filter</h3><p>Select All to see every item in this view.</p></div>';
    } else {
      body = '<div class="items' + (state.mode === 'list' ? ' list-view' : '') + '">' +
        visible.map(itemHtml).join('') + '</div>';
    }
    view.innerHTML =
      (opts.title ? '<h1 class="page-title">' + esc(opts.title) + '</h1>' +
        '<p class="page-sub">' + esc(opts.subtitle || '') + '</p>' : '') +
      toolbarHtml(opts) + (trashView ? '' : chipsHtml()) + body + bulkbarHtml(trashView);
    enterView(view);
    var sortSelect = $('#sort-select');
    if (sortSelect) {
      sortSelect.addEventListener('change', function () {
        state.sort = sortSelect.value;
        loadItems();
      });
    }
  }

  function viewMeta() {
    switch (state.view) {
      case 'recent':
        return { title: 'Recent files', subtitle: 'The newest 200 files in your drive.', noNew: true };
      case 'favorites':
        return { title: 'Favorites', subtitle: 'Files you starred.', noNew: true, emptyTitle: 'No favorites yet', emptyText: 'Star a file to pin it here.' };
      case 'trash':
        return { title: 'Trash', subtitle: 'Restore items, or delete them permanently.', noNew: true, noSort: false, emptyTitle: 'Trash is empty', emptyText: 'Deleted items appear here before being purged from Telegram.' };
      case 'search':
        return { title: 'Search results', subtitle: state.query ? ('Matches for "' + state.query + '"') : '', emptyTitle: 'No matches', emptyText: 'Try a different keyword.' };
      default:
        return {};
    }
  }

  async function loadItems() {
    var params = new URLSearchParams({
      view: state.view === 'search' ? 'search' : state.view,
      folder: state.folder,
      sort: state.sort,
      dir: state.dir,
      q: state.query
    });
    try {
      var data = await api('/api/list?' + params.toString());
      state.items = data.items || [];
      state.breadcrumb = data.breadcrumb || [];
      state.selection.forEach(function (id) {
        if (!state.items.some(function (i) { return i.id === id; })) state.selection.delete(id);
      });
      renderItems(viewMeta());
    } catch (err) {
      $('#view').innerHTML = '<div class="empty"><h3>Could not load this view</h3><p>' + esc(err.message) + '</p></div>';
    }
  }

  function renderCurrentView() {
    switch (state.view) {
      case 'dashboard': renderDashboard(); break;
      case 'uploads': pollJobs(); renderUploadsPage(); break;
      case 'settings': renderSettings(); break;
      default: loadItems(); break;
    }
  }

  async function renderDashboard() {
    var view = $('#view');
    view.innerHTML = skeletonGrid(4);
    var stats, events;
    try {
      var results = await Promise.all([api('/api/stats'), api('/api/activity?limit=12')]);
      stats = results[0].stats;
      events = results[1].events || [];
    } catch (err) {
      view.innerHTML = '<div class="empty"><h3>Could not load the dashboard</h3><p>' + esc(err.message) + '</p></div>';
      return;
    }
    var tg = await refreshTg();
    var dist = stats.distribution || [];
    var maxSize = dist.reduce(function (m, d) { return Math.max(m, d.size); }, 1);
    var bars = dist.length ? dist.map(function (d) {
      var pct = Math.max(3, Math.round((d.size / maxSize) * 100));
      return '<div class="bar-row"><span class="lbl">' + esc(d.category) + '</span>' +
        '<div class="bar"><span style="width:' + pct + '%"></span></div>' +
        '<span class="val">' + fmtSize(d.size) + '</span></div>';
    }).join('') : '<p class="muted small">No files indexed yet.</p>';

    var recent = (stats.recent || []).map(function (f) {
      return '<div class="feed-item"><span class="feed-dot"></span><span class="txt">' + esc(f.name) +
        ' <span class="muted small">- ' + fmtSize(f.size) + '</span></span>' +
        '<span class="t">' + esc(ago(f.created)) + '</span></div>';
    }).join('') || '<p class="muted small">No uploads yet.</p>';

    var feed = events.map(function (e) {
      return '<div class="feed-item"><span class="feed-dot"></span><span class="txt">' + esc(e.message) +
        '</span><span class="t">' + esc(ago(e.ts)) + '</span></div>';
    }).join('') || '<p class="muted small">No activity recorded yet.</p>';

    var queue = (stats.queue || []).slice(0, 4).map(jobHtml).join('');
    var banner = '';
    if (tg && tg.authorized === false) {
      banner = '<div class="panel" style="margin-bottom:16px;padding:14px 16px;border-color:rgba(248,113,113,.35)">' +
        '<strong>Telegram is not connected.</strong> <span class="muted small">Files cannot be uploaded or downloaded until you link your account.</span> ' +
        '<a class="btn sm" href="/connect" style="margin-left:10px">Connect Telegram</a></div>';
    }

    view.innerHTML =
      banner +
      '<h1 class="page-title">Dashboard</h1>' +
      '<p class="page-sub">Indexed files and Telegram storage overview.</p>' +
      '<div class="bento">' +
        '<div class="stat b-3"><div class="k">Indexed storage</div><div class="v">' + fmtSize(stats.total_size) +
          '</div><div class="s">' + fmtSize(stats.stored_size) + ' in Telegram</div></div>' +
        '<div class="stat b-3"><div class="k">Files</div><div class="v">' + stats.files +
          '</div><div class="s">' + stats.folders + ' folders</div></div>' +
        '<div class="stat b-3"><div class="k">Favorites</div><div class="v">' + stats.favorites +
          '</div><div class="s">' + stats.trash + ' in trash</div></div>' +
        '<div class="stat b-3"><div class="k">Uploads</div><div class="v">' + (stats.active_uploads || 0) +
          '</div><div class="s">active in queue</div></div>' +
        '<div class="panel b-7"><div class="panel-head"><h3>Recent uploads</h3>' +
          '<a class="small muted" href="/recent">View all</a></div><div class="panel-body">' + recent + '</div></div>' +
        '<div class="panel b-5"><div class="panel-head"><h3>Storage by type</h3></div>' +
          '<div class="panel-body"><div class="bars">' + bars + '</div></div></div>' +
        '<div class="panel b-6"><div class="panel-head"><h3>Activity</h3></div>' +
          '<div class="panel-body"><div class="feed">' + feed + '</div></div></div>' +
        '<div class="panel b-6"><div class="panel-head"><h3>Upload queue</h3>' +
          '<a class="small muted" href="/uploads">Open</a></div><div class="panel-body">' +
          (queue || '<p class="muted small">The queue is empty.</p>') + '</div></div>' +
      '</div>';
    enterView(view);
  }

  function jobHtml(job) {
    var pct = job.total ? Math.min(100, Math.round((job.sent / job.total) * 100)) : 0;
    var cls = job.status === 'error' ? ' err' : (job.status === 'done' ? ' done' : '');
    var label = job.status === 'done' ? 100 : pct;
    var detail = job.status === 'error'
      ? esc(job.error || 'Failed')
      : job.status === 'done'
        ? 'Stored in Telegram'
        : (job.phase === 'encrypting' ? 'Encrypting ' : 'Uploading ') + fmtSize(job.sent) + ' / ' + fmtSize(job.total) +
          (job.speed ? ' - ' + fmtSpeed(job.speed) : '');
    var actions = '';
    if (job.status === 'running' || job.status === 'queued') {
      actions = '<button type="button" class="btn sm ghost" data-act="upload-cancel" data-id="' + esc(job.id) + '">Cancel</button>';
    } else if (job.status === 'error' || job.status === 'interrupted') {
      actions = '<button type="button" class="btn sm" data-act="upload-retry" data-id="' + esc(job.id) + '">Retry</button>' +
        '<button type="button" class="btn sm ghost" data-act="upload-clear" data-id="' + esc(job.id) + '">Clear</button>';
    } else {
      actions = '<button type="button" class="btn sm ghost" data-act="upload-clear" data-id="' + esc(job.id) + '">Clear</button>';
    }
    return '<div class="job' + cls + '">' +
      '<div class="top"><span class="n">' + esc(job.name) + '</span>' +
      '<span class="muted small">' + fmtSize(job.size) + '</span></div>' +
      '<div class="bar" role="progressbar" aria-valuenow="' + label + '" aria-valuemin="0" aria-valuemax="100">' +
        '<span style="width:' + label + '%"></span></div>' +
      '<div class="foot"><span>' + detail + '</span><span class="sp"></span>' +
        (job.status === 'error' ? '' : '<span class="pct">' + label + '%</span>') + actions + '</div>' +
      '</div>';
  }

  function localHtml(row) {
    var pct = row.size ? Math.min(100, Math.round((row.loaded / row.size) * 100)) : 0;
    var cls = row.status === 'error' ? ' err' : '';
    var detail = row.status === 'error'
      ? esc(row.error || 'Failed')
      : (row.jobId ? 'Queued' : 'Sending ' + fmtSize(row.loaded) + ' / ' + fmtSize(row.size));
    var actions = (row.status === 'error' && row.file)
      ? '<button type="button" class="btn sm" data-act="upload-resend" data-local="' + esc(row.id) + '">Retry</button>' +
        '<button type="button" class="btn sm ghost" data-act="upload-dismiss" data-local="' + esc(row.id) + '">Dismiss</button>'
      : '';
    return '<div class="job' + cls + '">' +
      '<div class="top"><span class="n">' + esc(row.name) + '</span><span class="muted small">' + fmtSize(row.size) + '</span></div>' +
      '<div class="bar" role="progressbar" aria-valuenow="' + pct + '" aria-valuemin="0" aria-valuemax="100">' +
        '<span style="width:' + pct + '%"></span></div>' +
      '<div class="foot"><span>' + detail + '</span><span class="sp"></span>' +
        '<span class="pct">' + pct + '%</span>' + actions + '</div></div>';
  }

  function renderTray() {
    var tray = $('#tray');
    if (!tray) return;
    var rows = state.local.filter(function (r) { return r.status === 'sending' || r.status === 'error'; }).map(localHtml);
    var jobs = state.jobs.filter(function (j) {
      return j.status === 'running' || j.status === 'queued' || j.status === 'error';
    }).slice(0, 4).map(jobHtml);
    var all = rows.concat(jobs);
    if (!all.length) { tray.classList.remove('show'); tray.innerHTML = ''; return; }
    tray.classList.add('show');
    tray.innerHTML = '<h4>Transfers <button type="button" data-act="tray-close" aria-label="Hide">' + SVG_CLOSE + '</button></h4>' + all.join('');
  }

  function activeCount() {
    var localActive = state.local.filter(function (r) { return r.status === 'sending'; }).length;
    var serverActive = state.jobs.filter(function (j) { return j.status === 'running' || j.status === 'queued'; }).length;
    return localActive + serverActive;
  }

  function updateNavBadge() {
    var badge = $('#nav-uploads');
    if (!badge) return;
    var n = activeCount();
    badge.textContent = n ? String(n) : '';
  }

  async function pollJobs() {
    try {
      var data = await api('/api/upload/queue');
      var jobs = data.jobs || [];
      var changed = false;
      jobs.forEach(function (job) {
        if (job.status === 'done' && !state.seenDone.has(job.id)) {
          state.seenDone.add(job.id);
          toast('Uploaded ' + job.name, 'ok');
          changed = true;
        }
        if (job.status === 'error' && !state.seenDone.has(job.id + ':err')) {
          state.seenDone.add(job.id + ':err');
          toast(job.name + ': ' + (job.error || 'upload failed'), 'err');
        }
      });
      state.jobs = jobs;
      var liveIds = {};
      jobs.forEach(function (j) { liveIds[j.id] = true; });
      state.local = state.local.filter(function (r) {
        if (r.jobId && liveIds[r.jobId]) return false;
        return r.status === 'sending' || r.status === 'error';
      });
      renderTray();
      updateNavBadge();
      if (state.view === 'uploads') renderUploadsPage();
      if (changed && (state.view === 'files' || state.view === 'recent' || state.view === 'favorites' || state.view === 'dashboard')) {
        if (state.view === 'dashboard') renderDashboard(); else loadItems();
      }
      if (activeCount() === 0) stopPolling();
    } catch (err) {}
  }

  function startPolling() {
    if (state.poll) return;
    state.poll = setInterval(pollJobs, 600);
    pollJobs();
  }

  function stopPolling() {
    if (state.poll) { clearInterval(state.poll); state.poll = null; }
  }

  function renderUploadsPage() {
    var view = $('#view');
    var jobs = state.jobs.length ? state.jobs : [];
    var body = jobs.length
      ? jobs.map(jobHtml).join('')
      : '<div class="empty"><h3>The queue is empty</h3><p>Drop files anywhere in the window, or use Upload.</p></div>';
    view.innerHTML = '<h1 class="page-title">Uploads</h1>' +
      '<p class="page-sub">Server-managed upload queue. Files are indexed once Telegram confirms storage.</p>' +
      '<div class="panel"><div class="panel-head"><h3>Queue</h3><button type="button" class="btn sm ghost" data-act="refresh">Refresh</button></div>' +
      '<div class="panel-body">' + body + '</div></div>';
    enterView(view);
  }

  function uploadFiles(files) {
    if (!files || !files.length) return;
    if (!B.telegram_configured) {
      toast('The server has no Telegram API credentials configured.', 'err');
      return;
    }
    Array.prototype.forEach.call(files, sendOne);
  }

  function sendOne(file) {
    if (file.size > (B.limits.max_upload_bytes || Infinity)) {
      toast(file.name + ' exceeds the size limit (' + fmtSize(B.limits.max_upload_bytes) + ').', 'err');
      return;
    }
    var row = {
      id: 'L' + Math.random().toString(36).slice(2),
      file: file,
      name: file.name,
      size: file.size,
      loaded: 0,
      status: 'sending',
      error: null
    };
    state.local.push(row);
    renderTray();
    updateNavBadge();

    var form = new FormData();
    form.append('file', file);
    form.append('folder', state.folder);
    var xhr = new XMLHttpRequest();
    xhr.open('POST', '/api/upload', true);
    xhr.setRequestHeader('X-CSRF-Token', CSRF);
    xhr.setRequestHeader('Accept', 'application/json');
    xhr.upload.onprogress = function (evt) {
      if (evt.lengthComputable) { row.loaded = evt.loaded; renderTray(); }
    };
    xhr.onload = function () {
      var data = null;
      try { data = JSON.parse(xhr.responseText); } catch (e) { data = null; }
      if (xhr.status >= 200 && xhr.status < 300 && data && data.ok) {
        row.jobId = data.job && data.job.id;
        row.loaded = row.size;
        startPolling();
      } else {
        row.status = 'error';
        row.error = (data && data.error) || ('HTTP ' + xhr.status);
        toast(file.name + ': ' + row.error, 'err');
      }
      renderTray();
      updateNavBadge();
    };
    xhr.onerror = function () {
      row.status = 'error';
      row.error = 'Network error while sending to the server.';
      renderTray();
      updateNavBadge();
    };
    xhr.send(form);
  }

  async function renderSettings() {
    var view = $('#view');
    view.innerHTML = '<div class="skels" style="grid-template-columns:repeat(auto-fit,minmax(320px,1fr))">' +
      '<div class="skel-tile"></div><div class="skel-tile"></div></div>';
    var data, tg;
    try {
      data = await api('/api/settings');
      tg = await refreshTg();
    } catch (err) {
      view.innerHTML = '<div class="empty"><h3>Could not load settings</h3><p>' + esc(err.message) + '</p></div>';
      return;
    }
    var s = data.settings || {};
    var crypto = data.crypto || {};
    var server = data.server || {};
    var inst = data.instance || {};
    var me = (tg && tg.me) || {};
    var channel = (tg && tg.channel) || {};

    var credsBody =
      '<div class="kv"><span>Status</span><span>' + (inst.configured ? 'configured' : 'missing') + '</span></div>' +
      '<div class="kv"><span>Source</span><span>' +
        (inst.source === 'env' ? 'environment variables' : (inst.source === 'web' ? 'entered in panel' : 'not set')) +
      '</span></div>' +
      (inst.api_id ? '<div class="kv"><span>API ID</span><span>' + esc(inst.api_id) + '</span></div>' : '') +
      (inst.api_hash_set ? '<div class="kv"><span>API Hash</span><span>' + esc(inst.api_hash_masked) + '</span></div>' : '') +
      ((inst.env_locked || !inst.can_edit)
        ? '<p class="small muted" style="margin:12px 0 0">' +
            (inst.env_locked
              ? 'Credentials come from TG_API_ID and TG_API_HASH environment variables.'
              : 'Only the server owner can modify API credentials.') +
          '</p>'
        : '<div class="form-row" style="margin-top:14px">' +
            '<div class="field" style="flex:1"><label for="cred-id">API ID</label>' +
              '<input type="text" id="cred-id" inputmode="numeric" value="' + esc(inst.api_id || '') + '"></div>' +
            '<div class="field" style="flex:2"><label for="cred-hash">API Hash</label>' +
              '<input type="password" id="cred-hash" autocomplete="off"></div>' +
          '</div>' +
          '<div class="form-row" style="margin-top:10px">' +
            '<button type="button" class="btn sm" data-act="save-creds">Save</button>' +
            (inst.source === 'web' ? '<button type="button" class="btn sm ghost" data-act="clear-creds">Remove</button>' : '') +
          '</div>') +
      '<p class="small muted" style="margin:12px 0 0">Server-wide credentials shared across accounts.</p>';

    var tgBody = tg && tg.authorized
      ? '<div class="kv"><span>Account</span><span>' + esc(me.username ? '@' + me.username : (me.first_name || String(me.id))) + '</span></div>' +
        '<div class="kv"><span>Session</span><span>' + (tg.connected ? 'connected' : 'disconnected') + '</span></div>' +
        '<div class="kv"><span>Storage channel</span><span>' + esc(channel.title || 'not created') + '</span></div>' +
        '<div class="kv"><span>Premium</span><span>' + (me.premium ? 'yes (4 GB files)' : 'no (2 GB files)') + '</span></div>' +
        '<div class="form-row" style="margin-top:14px">' +
          '<button type="button" class="btn sm" data-act="tg-reconnect">Reconnect</button>' +
          '<button type="button" class="btn sm ghost" data-act="tg-disconnect">Disconnect</button>' +
          '<button type="button" class="btn sm danger" data-act="tg-revoke">Revoke session</button>' +
        '</div>'
      : '<div class="kv"><span>Status</span><span>' + (data.telegram_configured ? 'not connected' : 'server not configured') + '</span></div>' +
        '<a class="btn sm" href="/connect" style="margin-top:12px;display:inline-flex">Connect Telegram</a>';

    var cryptoBody =
      '<div class="kv"><span>Package available</span><span>' + (crypto.available ? 'yes' : 'no') + '</span></div>' +
      '<div class="kv"><span>Vault</span><span>' + (crypto.unlocked ? 'unlocked' : (crypto.configured ? 'locked' : 'not created')) + '</span></div>' +
      '<div class="kv"><span>Encrypt new uploads</span><span>' + (s.encrypt_uploads ? 'on' : 'off') + '</span></div>' +
      '<div class="kv"><span>Record size</span><span>' + fmtSize(crypto.chunk_size) + '</span></div>' +
      '<p class="small muted" style="margin:12px 0 0">AES-256-GCM encryption at rest. Key stays in server memory while unlocked.</p>' +
      '<div class="form-row" style="margin-top:14px">' +
        '<div class="field" style="flex:2"><label for="passphrase">Passphrase</label><input type="password" id="passphrase" autocomplete="new-password"></div>' +
        '<button type="button" class="btn sm" data-act="crypto-unlock">' + (crypto.unlocked ? 'Re-unlock' : 'Unlock') + '</button>' +
        '<button type="button" class="btn sm ghost" data-act="crypto-lock"' + (crypto.unlocked ? '' : ' disabled') + '>Lock</button>' +
      '</div>' +
      '<label class="switch" style="margin-top:10px"><input type="checkbox" id="enc-toggle"' + (s.encrypt_uploads ? ' checked' : '') + '> Encrypt new uploads</label>';

    var transferBody =
      '<div class="form-row">' +
        '<div class="field"><label for="chunk-kb">Upload part size</label><select id="chunk-kb">' +
          [32, 64, 128, 256, 512].map(function (v) {
            return '<option value="' + v + '"' + (Number(s.chunk_kb) === v ? ' selected' : '') + '>' + v + ' KB</option>';
          }).join('') + '</select></div>' +
        '<div class="field"><label for="concurrency">Concurrent uploads</label><select id="concurrency">' +
          [1, 2, 3, 4, 6, 8].map(function (v) {
            return '<option value="' + v + '"' + (Number(s.concurrency) === v ? ' selected' : '') + '>' + v + '</option>';
          }).join('') + '</select></div>' +
        '<button type="button" class="btn sm" data-act="save-transfer">Save</button>' +
      '</div>' +
      '<div class="kv" style="margin-top:12px"><span>Maximum file size</span><span>' + fmtSize(server.max_upload_bytes) + '</span></div>' +
      '<div class="kv"><span>Download request size</span><span>' + fmtSize(B.limits.download_request_size) + '</span></div>';

    var appearanceBody =
      '<div class="form-row">' +
        '<div class="field"><label for="sort-pref">Default sort</label><select id="sort-pref">' +
          ['name', 'date', 'size', 'type'].map(function (v) {
            return '<option value="' + v + '"' + (s.sort === v ? ' selected' : '') + '>' + v + '</option>';
          }).join('') + '</select></div>' +
        '<div class="field"><label for="view-pref">Layout</label><select id="view-pref">' +
          ['grid', 'list'].map(function (v) {
            return '<option value="' + v + '"' + (s.view_mode === v ? ' selected' : '') + '>' + v + '</option>';
          }).join('') + '</select></div>' +
        '<button type="button" class="btn sm" data-act="save-appearance">Save</button>' +
      '</div>';

    var accountBody =
      '<div class="field"><label for="pw-current">Current password</label><input type="password" id="pw-current" autocomplete="current-password"></div>' +
      '<div class="field"><label for="pw-new">New password</label><input type="password" id="pw-new" autocomplete="new-password"></div>' +
      '<button type="button" class="btn sm" data-act="change-password">Change password</button>';

    var diagBody =
      '<div id="diag-body" class="small muted">Check disk writes, JSON index, Telegram session, and free space.</div>' +
      '<div class="form-row" style="margin-top:12px">' +
        '<button type="button" class="btn sm" data-act="run-selftest">Run self-test</button>' +
        '<button type="button" class="btn sm ghost" data-act="load-diag">Environment and errors</button>' +
      '</div>';

    var serverBody =
      '<div class="kv"><span>Version</span><span>' + esc(server.version) + '</span></div>' +
      '<div class="kv"><span>Build</span><span>' + esc(server.build) + '</span></div>' +
      '<div class="kv"><span>Telegram API</span><span>' + (data.telegram_configured ? 'configured' : 'missing') + '</span></div>';

    view.innerHTML =
      '<h1 class="page-title">Settings</h1><p class="page-sub">Connection, encryption, and transfer preferences.</p>' +
      '<div class="settings-grid">' +
        '<div class="panel"><div class="panel-head"><h3>Telegram API</h3></div><div class="panel-body">' + credsBody + '</div></div>' +
        '<div class="panel"><div class="panel-head"><h3>Telegram account</h3></div><div class="panel-body">' + tgBody + '</div></div>' +
        '<div class="panel"><div class="panel-head"><h3>Encryption</h3></div><div class="panel-body">' + cryptoBody + '</div></div>' +
        '<div class="panel"><div class="panel-head"><h3>Transfers</h3></div><div class="panel-body">' + transferBody + '</div></div>' +
        '<div class="panel"><div class="panel-head"><h3>Appearance</h3></div><div class="panel-body">' + appearanceBody + '</div></div>' +
        '<div class="panel"><div class="panel-head"><h3>Account</h3></div><div class="panel-body">' + accountBody + '</div></div>' +
        '<div class="panel"><div class="panel-head"><h3>Server</h3></div><div class="panel-body">' + serverBody + '</div></div>' +
        (inst.can_edit
          ? '<div class="panel"><div class="panel-head"><h3>Diagnostics</h3></div><div class="panel-body">' + diagBody + '</div></div>'
          : '') +
      '</div>';
    enterView(view);
  }

  function isTextItem(item) {
    if (!item || item.type !== 'file') return false;
    var mime = (item.mime || '').toLowerCase();
    if (mime.indexOf('text/') === 0) return true;
    if (mime === 'application/json' || mime === 'application/xml' ||
        mime === 'application/javascript' || mime === 'application/x-yaml') return true;
    var name = item.name || '';
    var ext = name.indexOf('.') >= 0 ? name.split('.').pop().toLowerCase() : '';
    return !!TEXT_EXT[ext];
  }

  function copyText(value) {
    function done() { toast('Link copied', 'ok'); }
    function fallback() {
      var area = document.createElement('textarea');
      area.value = value;
      area.setAttribute('readonly', '');
      area.style.position = 'fixed';
      area.style.top = '-1000px';
      document.body.appendChild(area);
      area.select();
      var copied = false;
      try { copied = document.execCommand('copy'); } catch (e) { copied = false; }
      document.body.removeChild(area);
      if (copied) done();
      else toast('Clipboard copy is unavailable in this browser context.', 'err');
    }
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(value).then(done).catch(fallback);
    } else {
      fallback();
    }
  }

  function fileLink(id) {
    return window.location.origin + '/s/' + encodeURIComponent(id);
  }

  function textToolbar(id) {
    return '<div class="textbar">' +
      '<button type="button" class="btn sm" data-act="text-edit">Edit</button>' +
      '<button type="button" class="btn sm ghost" data-act="copy-link" data-id="' + esc(id) + '">Copy link</button>' +
      '<button type="button" class="btn sm ghost" data-act="open-raw" data-id="' + esc(id) + '">Open in tab</button>' +
      '</div>';
  }

  async function loadText(id) {
    var box = $('#text-view');
    if (!box) return;
    try {
      var res = await api('/api/file/text?id=' + encodeURIComponent(id));
      var file = res.file || {};
      textCache[id] = file.text || '';
      box.innerHTML = '<pre class="pre">' + esc(file.text || '') + '</pre>' +
        (file.truncated ? '<p class="small muted" style="margin:8px 0 0">Showing the first 1 MB.</p>' : '');
    } catch (err) {
      box.innerHTML = '<div class="empty"><h3>Could not read this file</h3><p>' + esc(err.message) + '</p></div>';
    }
  }

  async function vaultUnlocked() {
    if (vaultCache !== null) return vaultCache;
    try {
      var data = await api('/api/crypto/status');
      vaultCache = !!(data.crypto && data.crypto.unlocked);
    } catch (e) { vaultCache = false; }
    return vaultCache;
  }

  async function openItem(id, type) {
    var item = state.items.filter(function (i) { return i.id === id; })[0];
    if (!item) return;

    if (state.view === 'trash') {
      openModal({
        title: item.name,
        subtitle: 'This item is in Trash. Restore it or delete it permanently.',
        body: '<div class="form-row">' +
          '<button type="button" class="btn sm" data-act="restore-one" data-id="' + esc(id) + '">Restore</button>' +
          '<button type="button" class="btn sm danger" data-act="delete-one" data-id="' + esc(id) + '">Delete forever</button>' +
        '</div>',
        footer: false
      });
      return;
    }

    if (type === 'folder') {
      window.location.href = '/files/' + encodeURIComponent(id);
      return;
    }

    state.openFile = item;
    var src = '/s/' + encodeURIComponent(id);
    var body;
    var mediaError = null;
    var needsStream = item.category === 'image' || item.category === 'video' ||
      item.category === 'audio' || item.category === 'pdf';
    var locked = item.encrypted && !(await vaultUnlocked());

    if (locked) {
      body = '<div class="empty"><h3>Vault locked</h3><p>Unlock the encryption vault in Settings to view this file.</p></div>';
      needsStream = false;
    } else if (needsStream) {
      try {
        await api('/api/file/ready?id=' + encodeURIComponent(id));
      } catch (err) {
        mediaError = err.message;
      }
    }

    if (locked) {
      body = '<div class="empty"><h3>Vault locked</h3><p>Unlock the encryption vault in Settings to view this file.</p></div>';
    } else if (mediaError) {
      body = '<div class="empty"><h3>Cannot open this file</h3><p>' + esc(mediaError) + '</p></div>';
    } else if (item.category === 'image') {
      body = '<div class="preview"><img src="' + src + '" alt=""></div>';
    } else if (item.category === 'video') {
      body = '<div class="preview"><video src="' + src + '" controls playsinline preload="metadata"></video></div>';
    } else if (item.category === 'audio') {
      body = '<div class="preview" style="padding:22px;width:100%"><audio src="' + src + '" controls style="width:100%"></audio></div>';
    } else if (item.category === 'pdf') {
      body = '<div class="preview"><iframe src="' + src + '" title="PDF"></iframe></div>' +
        '<p class="small muted" style="margin:8px 0 0">If the PDF does not render, use Download.</p>';
    } else if (isTextItem(item)) {
      body = '<div class="textwrap">' + textToolbar(id) +
        '<div id="text-view" class="textview"><span class="muted">Loading...</span></div></div>';
    } else {
      body = '<div class="empty"><h3>No preview for this type</h3><p>' + esc(item.mime) + ' - ' + fmtSize(item.size) + '</p></div>';
    }

    body += '<div class="form-row" style="margin-top:14px">' +
      '<a class="btn sm" href="/d/' + encodeURIComponent(id) + '">Download</a>' +
      (isTextItem(item) ? '' : '<button type="button" class="btn sm ghost" data-act="copy-link" data-id="' + esc(id) + '">Copy link</button>') +
      '<button type="button" class="btn sm ghost" data-act="rename" data-id="' + esc(id) + '" data-type="file">Rename</button>' +
      '<button type="button" class="btn sm ghost" data-act="move-one" data-id="' + esc(id) + '">Move</button>' +
      '<button type="button" class="btn sm danger" data-act="trash-one" data-id="' + esc(id) + '">Trash</button>' +
      '</div>';
    openModal({
      title: item.name,
      subtitle: fmtSize(item.size) + ' - ' + (item.mime || 'application/octet-stream'),
      body: body,
      footer: false,
      wide: true
    });
    if (isTextItem(item) && !locked) loadText(id);
  }

  async function handleAction(act, data, el) {
    try {
      switch (act) {
        case 'menu':
          openItemMenu(el, data.id, data.type);
          break;
        case 'filter':
          state.filter = data.filter || 'all';
          state.selection.clear();
          renderItems(viewMeta());
          break;
        case 'open-one':
          openItem(data.id, 'folder');
          break;
        case 'preview-one':
          openItem(data.id, 'file');
          break;
        case 'copy-link':
          copyText(fileLink(data.id));
          break;
        case 'open-raw':
          window.open('/s/' + encodeURIComponent(data.id), '_blank');
          break;
        case 'text-edit': {
          var openItemRef = state.openFile;
          var box = $('#text-view');
          if (!openItemRef || !box) break;
          box.innerHTML = '<textarea id="text-area" class="textedit" spellcheck="false"></textarea>';
          $('#text-area').value = textCache[openItemRef.id] != null ? textCache[openItemRef.id] : '';
          var bar = document.querySelector('.textbar');
          if (bar) {
            bar.innerHTML = '<button type="button" class="btn sm" data-act="text-save">Save</button>' +
              '<button type="button" class="btn sm ghost" data-act="text-cancel">Cancel</button>';
          }
          $('#text-area').focus();
          break;
        }
        case 'text-save': {
          var target = state.openFile;
          var area = $('#text-area');
          if (!target || !area) break;
          var saveBtn = document.querySelector('[data-act="text-save"]');
          if (saveBtn) { saveBtn.disabled = true; saveBtn.textContent = 'Saving...'; }
          try {
            await api('/api/file/content', { method: 'POST', body: { id: target.id, text: area.value } });
            toast('Saved', 'ok');
            closeModal();
            loadItems();
          } catch (err) {
            toast(err.message, 'err');
            if (saveBtn) { saveBtn.disabled = false; saveBtn.textContent = 'Save'; }
          }
          break;
        }
        case 'text-cancel': {
          var shown = state.openFile;
          if (!shown) break;
          var barBack = document.querySelector('.textbar');
          if (barBack) {
            barBack.innerHTML = textToolbar(shown.id).replace(/^<div class="textbar">|<\/div>$/g, '');
          }
          loadText(shown.id);
          break;
        }
        case 'fav-toggle': {
          var favItem = state.items.filter(function (i) { return i.id === data.id; })[0] || {};
          await api('/api/favorite', { method: 'POST', body: { ids: [data.id], value: !favItem.favorite } });
          if (state.view === 'favorites') loadItems();
          else { favItem.favorite = !favItem.favorite; renderItems(viewMeta()); }
          break;
        }
        case 'restore-one':
          await api('/api/restore', { method: 'POST', body: { ids: [data.id] } });
          toast('Restored', 'ok');
          closeModal();
          state.selection.clear();
          loadItems();
          break;
        case 'delete-one':
          openModal({
            title: 'Delete forever',
            danger: true,
            okLabel: 'Delete',
            subtitle: 'The index entry is removed and the Telegram message is purged when nothing else references it. This cannot be undone.',
            body: '',
            onSubmit: async function () {
              var one = await api('/api/delete', { method: 'POST', body: { ids: [data.id] } });
              toast('Deleted ' + one.deleted + ' item(s), purged ' + one.purged + ' message(s)', 'ok');
              if (one.failed && one.failed.length) {
                toast('Kept: Telegram refused to purge (' + one.failed[0].error + ')', 'err');
              }
              state.selection.clear();
              loadItems();
            }
          });
          break;
        case 'select': {
          var id = data.id;
          if (state.selection.has(id)) state.selection.delete(id); else state.selection.add(id);
          var node = document.querySelector('.item[data-id="' + id + '"]');
          if (node) node.classList.toggle('selected', state.selection.has(id));
          var barEl = document.querySelector('.bulkbar');
          var fresh = bulkbarHtml(state.view === 'trash');
          if (barEl) barEl.outerHTML = fresh; else if (fresh) $('#view').insertAdjacentHTML('beforeend', fresh);
          break;
        }
        case 'clear-sel':
          state.selection.clear();
          $$('.item.selected').forEach(function (n) { n.classList.remove('selected'); });
          var b = document.querySelector('.bulkbar');
          if (b) b.classList.remove('show');
          break;
        case 'mode':
          state.mode = data.mode === 'list' ? 'list' : 'grid';
          renderItems(viewMeta());
          break;
        case 'refresh':
          renderCurrentView();
          break;
        case 'new-folder': {
          var parentOptions = await folderOptionsHtml();
          openModal({
            title: 'New folder',
            subtitle: 'Created inside the selected parent folder.',
            body: '<div class="field"><label for="folder-name">Name</label><input type="text" id="folder-name"></div>' +
                  '<div class="field"><label for="folder-parent">Parent</label><select id="folder-parent">' + parentOptions + '</select></div>',
            okLabel: 'Create',
            onMount: function () { var sel = $('#folder-parent'); if (sel) sel.value = state.folder; },
            onSubmit: async function () {
              var name = ($('#folder-name').value || '').trim();
              var parent = $('#folder-parent').value;
              if (!name) { toast('Name is required.', 'err'); return false; }
              await api('/api/folders/create', { method: 'POST', body: { name: name, parent: parent } });
              toast('Folder created', 'ok');
              if (state.view === 'files' || state.view === 'search') loadItems();
              else window.location.href = '/files/' + encodeURIComponent(parent);
            }
          });
          break;
        }
        case 'rename': {
          var itemId = data.id;
          var current = (state.items.filter(function (i) { return i.id === itemId; })[0] || {}).name || '';
          openModal({
            title: 'Rename',
            subtitle: 'Updates metadata only without re-uploading to Telegram.',
            body: '<div class="field"><label for="new-name">New name</label><input type="text" id="new-name" value="' + esc(current) + '"></div>',
            okLabel: 'Rename',
            onSubmit: async function () {
              var name = ($('#new-name').value || '').trim();
              if (!name) { toast('Name is required.', 'err'); return false; }
              await api('/api/rename', { method: 'POST', body: { id: itemId, name: name } });
              toast('Renamed', 'ok');
              closeModal();
              loadItems();
            }
          });
          break;
        }
        case 'fav': {
          var favId = data.id;
          var isFav = !!(state.items.filter(function (i) { return i.id === favId; })[0] || {}).favorite;
          await api('/api/favorite', { method: 'POST', body: { ids: [favId], value: !isFav } });
          if (state.view === 'favorites') loadItems();
          else {
            state.items.forEach(function (i) { if (i.id === favId) i.favorite = !isFav; });
            renderItems(viewMeta());
          }
          break;
        }
        case 'download':
          window.location.href = '/d/' + encodeURIComponent(data.id);
          break;
        case 'trash-one':
          await api('/api/trash', { method: 'POST', body: { ids: [data.id] } });
          toast('Moved to trash', 'ok');
          closeModal();
          state.selection.clear();
          loadItems();
          break;
        case 'bulk-trash':
          await api('/api/trash', { method: 'POST', body: { ids: selectedIds() } });
          toast('Moved to trash', 'ok');
          state.selection.clear();
          loadItems();
          break;
        case 'bulk-restore':
          await api('/api/restore', { method: 'POST', body: { ids: selectedIds() } });
          toast('Restored', 'ok');
          state.selection.clear();
          loadItems();
          break;
        case 'bulk-delete':
          openModal({
            title: 'Delete forever',
            danger: true,
            okLabel: 'Delete',
            subtitle: 'Selected items are removed from the index and unreferenced Telegram messages are purged.',
            body: '<p class="small muted">' + state.selection.size + ' item(s) selected.</p>',
            onSubmit: async function () {
              var res = await api('/api/delete', { method: 'POST', body: { ids: selectedIds() } });
              toast('Deleted ' + res.deleted + ' item(s), purged ' + res.purged + ' message(s)', 'ok');
              if (res.failed && res.failed.length) {
                toast(res.failed.length + ' item(s) kept: Telegram refused to purge (' + res.failed[0].error + ')', 'err');
              }
              state.selection.clear();
              loadItems();
            }
          });
          break;
        case 'bulk-fav':
          await api('/api/favorite', { method: 'POST', body: { ids: selectedIds(), value: true } });
          toast('Added to favorites', 'ok');
          state.selection.clear();
          loadItems();
          break;
        case 'bulk-move':
        case 'bulk-copy':
        case 'move-one':
        case 'copy-one': {
          var single = (act === 'move-one' || act === 'copy-one');
          var ids = single ? [data.id] : selectedIds();
          var copy = (act === 'bulk-copy' || act === 'copy-one');
          var excludedFolders = copy ? [] : ids.filter(function (x) { return x.indexOf('d_') === 0; });
          var options = await folderOptionsHtml(excludedFolders);
          openModal({
            title: copy ? 'Copy to folder' : 'Move to folder',
            subtitle: copy ? 'Creates new index entries referencing the same Telegram messages.' : 'Updates folder references in the index.',
            body: '<div class="field"><label for="target-folder">Destination</label><select id="target-folder">' + options + '</select></div>',
            okLabel: copy ? 'Copy' : 'Move',
            onSubmit: async function () {
              var target = $('#target-folder').value;
              await api(copy ? '/api/copy' : '/api/move', { method: 'POST', body: { ids: ids, target: target } });
              toast(copy ? 'Copied' : 'Moved', 'ok');
              state.selection.clear();
              closeModal();
              loadItems();
            }
          });
          break;
        }
        case 'upload-cancel':
          await api('/api/upload/cancel', { method: 'POST', body: { job: data.id } });
          pollJobs();
          break;
        case 'upload-retry':
          await api('/api/upload/retry', { method: 'POST', body: { job: data.id } });
          startPolling();
          break;
        case 'upload-clear':
          await api('/api/upload/clear', { method: 'POST', body: { job: data.id } });
          pollJobs();
          break;
        case 'tray-close':
          $('#tray').classList.remove('show');
          break;
        case 'crypto-unlock': {
          var pass = ($('#passphrase') || {}).value || '';
          if (pass.length < 8) { toast('Use at least 8 characters.', 'err'); break; }
          var unlockRes = await api('/api/crypto/unlock', { method: 'POST', body: { passphrase: pass } });
          vaultCache = true;
          toast(unlockRes.created ? 'Vault created and unlocked' : 'Vault unlocked', 'ok');
          renderSettings();
          break;
        }
        case 'crypto-lock':
          await api('/api/crypto/lock', { method: 'POST', body: {} });
          vaultCache = false;
          toast('Vault locked', 'ok');
          renderSettings();
          break;
        case 'save-transfer': {
          var chunk = Number($('#chunk-kb').value);
          var conc = Number($('#concurrency').value);
          await api('/api/settings', { method: 'POST', body: { chunk_kb: chunk, concurrency: conc } });
          toast('Transfer settings saved', 'ok');
          break;
        }
        case 'save-appearance': {
          var nextSort = $('#sort-pref').value;
          var nextView = $('#view-pref').value;
          await api('/api/settings', { method: 'POST', body: { sort: nextSort, view_mode: nextView } });
          state.sort = nextSort;
          state.mode = nextView === 'list' ? 'list' : 'grid';
          toast('Appearance saved', 'ok');
          break;
        }
        case 'change-password': {
          var cur = $('#pw-current').value;
          var next = $('#pw-new').value;
          if (!cur || !next) { toast('Fill both password fields.', 'err'); break; }
          await api('/api/password', { method: 'POST', body: { current: cur, new: next } });
          toast('Password changed', 'ok');
          $('#pw-current').value = '';
          $('#pw-new').value = '';
          break;
        }
        case 'upload-resend': {
          var resend = state.local.filter(function (r) { return r.id === data.local; })[0];
          if (!resend || !resend.file) { toast('That file is no longer in memory; select it again.', 'err'); break; }
          state.local = state.local.filter(function (r) { return r !== resend; });
          sendOne(resend.file);
          break;
        }
        case 'upload-dismiss':
          state.local = state.local.filter(function (r) { return r.id !== data.local; });
          renderTray();
          break;
        case 'run-selftest': {
          var diagBox = $('#diag-body');
          diagBox.innerHTML = '<span class="muted">Running...</span>';
          var testRes = await api('/api/selftest', { method: 'POST', body: {} });
          diagBox.innerHTML = (testRes.checks || []).map(function (c) {
            return '<div class="kv"><span class="kv-status ' + (c.ok ? 'pass' : 'fail') + '"><span class="dot"></span>' + esc(c.name) + '</span>' +
              '<span style="max-width:56%;text-align:right;word-break:break-word">' + esc(c.detail) + '</span></div>';
          }).join('') + errorListHtml(testRes.errors);
          break;
        }
        case 'load-diag': {
          var diagBox2 = $('#diag-body');
          diagBox2.innerHTML = '<span class="muted">Loading...</span>';
          var diagRes = await api('/api/diagnostics');
          var d = diagRes.diagnostics || {};
          var rt = d.runtime || {};
          var st2 = d.storage || {};
          var tg2 = d.telegram || {};
          var rows = function (obj) {
            return Object.keys(obj).map(function (k) {
              return '<div class="kv"><span>' + esc(k) + '</span><span style="max-width:58%;text-align:right;word-break:break-all">' +
                esc(String(obj[k])) + '</span></div>';
            }).join('');
          };
          diagBox2.innerHTML =
            '<p class="small" style="margin:0 0 6px"><b>Runtime</b></p>' + rows(rt) +
            '<p class="small" style="margin:14px 0 6px"><b>Storage</b></p>' + rows(st2) +
            '<p class="small" style="margin:14px 0 6px"><b>Telegram</b></p>' + rows(tg2) +
            errorListHtml(d.errors);
          break;
        }
        case 'save-creds': {
          var credId = ($('#cred-id').value || '').trim();
          var credHash = ($('#cred-hash').value || '').trim();
          if (!credId) { toast('API ID is required.', 'err'); break; }
          var credRes = await api('/api/instance/credentials', { method: 'POST', body: { api_id: credId, api_hash: credHash } });
          toast('Telegram API credentials saved', 'ok');
          B.telegram_configured = !!(credRes.instance && credRes.instance.configured);
          await refreshTg();
          renderSettings();
          break;
        }
        case 'clear-creds':
          openModal({
            title: 'Remove API credentials',
            danger: true,
            okLabel: 'Remove',
            subtitle: 'Stored API ID and API Hash are deleted from instance.json.',
            body: '',
            onSubmit: async function () {
              await api('/api/instance/clear', { method: 'POST', body: {} });
              toast('Credentials removed', 'ok');
              B.telegram_configured = false;
              await refreshTg();
              renderSettings();
            }
          });
          break;
        case 'tg-reconnect':
          await api('/api/tg/reconnect', { method: 'POST', body: {} });
          toast('Reconnected', 'ok');
          renderSettings();
          break;
        case 'tg-disconnect':
          await api('/api/tg/disconnect', { method: 'POST', body: { revoke: false } });
          toast('Client disconnected (session kept)', 'ok');
          renderSettings();
          break;
        case 'tg-revoke':
          openModal({
            title: 'Revoke Telegram session',
            danger: true,
            okLabel: 'Revoke',
            subtitle: 'Logs out the Telegram session. Existing files remain in the storage channel.',
            body: '',
            onSubmit: async function () {
              await api('/api/tg/disconnect', { method: 'POST', body: { revoke: true } });
              toast('Session revoked', 'ok');
              renderSettings();
            }
          });
          break;
        default:
          break;
      }
    } catch (err) {
      toast(err.message, 'err');
    }
  }

  document.addEventListener('change', async function (ev) {
    if (ev.target && ev.target.id === 'enc-toggle') {
      var toggle = ev.target;
      var enabled = !!toggle.checked;
      toggle.disabled = true;
      try {
        await api('/api/settings', { method: 'POST', body: { encrypt_uploads: enabled } });
        toast(enabled ? 'Upload encryption enabled' : 'Upload encryption disabled', 'ok');
        renderSettings();
      } catch (err) {
        toggle.checked = !enabled;
        toast(err.message, 'err');
      } finally {
        toggle.disabled = false;
      }
    }
  });

  document.addEventListener('click', function (ev) {
    var actEl = ev.target.closest ? ev.target.closest('[data-act]') : null;
    if (actEl) {
      ev.preventDefault();
      ev.stopPropagation();
      handleAction(actEl.dataset.act, actEl.dataset, actEl);
      if (actEl.closest('.menu')) closeMenu();
      return;
    }
    closeMenu();
    if (ev.target.closest('[data-close]')) { closeModal(); return; }
    var item = ev.target.closest ? ev.target.closest('.item') : null;
    if (item) {
      if (ev.shiftKey) { handleAction('select', { id: item.dataset.id }); return; }
      openItem(item.dataset.id, item.dataset.type);
    }
  });

  document.addEventListener('keydown', function (ev) {
    if (ev.key === 'Escape') {
      closeModal();
      closeMenu();
      $('#app').classList.remove('nav-open');
      var sc = document.getElementById('nav-scrim');
      if (sc) sc.classList.remove('show');
    }
    if ((ev.key === 'Enter' || ev.key === ' ') && ev.target.classList && ev.target.classList.contains('item')) {
      ev.preventDefault();
      openItem(ev.target.dataset.id, ev.target.dataset.type);
    }
    if (ev.key === 'Delete' && state.selection.size && document.activeElement === document.body) {
      handleAction(state.view === 'trash' ? 'bulk-delete' : 'bulk-trash', {});
    }
  });

  var searchTimer = null;
  document.addEventListener('input', function (ev) {
    if (ev.target.id !== 'search') return;
    var value = ev.target.value.trim();
    clearTimeout(searchTimer);
    searchTimer = setTimeout(function () {
      state.query = value;
      if (value) {
        state.view = 'search';
        loadItems();
      } else {
        state.view = B.view || 'files';
        state.query = '';
        renderCurrentView();
      }
    }, 280);
  });

  function boot() {
    var uploadBtn = $('#upload-btn');
    var fileInput = $('#file-input');
    if (uploadBtn && fileInput) {
      uploadBtn.addEventListener('click', function () { fileInput.click(); });
      fileInput.addEventListener('change', function () {
        uploadFiles(fileInput.files);
        fileInput.value = '';
      });
    }
    var fab = $('#fab-upload');
    if (fab && fileInput) fab.addEventListener('click', function () { fileInput.click(); });

    var scrim = $('#nav-scrim');
    function setNav(open) {
      $('#app').classList.toggle('nav-open', open);
      if (scrim) scrim.classList.toggle('show', open);
    }
    if (scrim) scrim.addEventListener('click', function () { setNav(false); });
    var menu = $('#menu-toggle');
    if (menu) menu.addEventListener('click', function (ev) {
      ev.stopPropagation();
      setNav(!$('#app').classList.contains('nav-open'));
    });

    document.addEventListener('pointerdown', function (ev) {
      var target = ev.target;
      if (!target || !target.closest) return;
      if (!target.closest('.menu') && !target.closest('[data-act="menu"]')) closeMenu();
      if ($('#app').classList.contains('nav-open') && !target.closest('.sidebar') && !target.closest('#menu-toggle')) {
        setNav(false);
      }
    }, true);

    var glowFrame = null;
    var glowCard = null;
    document.addEventListener('pointermove', function (ev) {
      var card = ev.target && ev.target.closest ? ev.target.closest('.item') : null;
      if (!card) { glowCard = null; return; }
      glowCard = card;
      if (glowFrame) return;
      glowFrame = requestAnimationFrame(function () {
        glowFrame = null;
        if (!glowCard) return;
        var r = glowCard.getBoundingClientRect();
        glowCard.style.setProperty('--mx', (ev.clientX - r.left) + 'px');
        glowCard.style.setProperty('--my', (ev.clientY - r.top) + 'px');
      });
    }, { passive: true });

    var railBtn = $('#rail-btn');
    if (railBtn) {
      railBtn.addEventListener('click', function () {
        var collapsed = $('#app').classList.toggle('rail');
        railBtn.setAttribute('aria-label', collapsed ? 'Expand sidebar' : 'Collapse sidebar');
        try { localStorage.setItem('td-rail', collapsed ? '1' : '0'); } catch (e) {}
      });
      try {
        if (localStorage.getItem('td-rail') === '1' && window.innerWidth > 900) {
          $('#app').classList.add('rail');
          railBtn.setAttribute('aria-label', 'Expand sidebar');
        }
      } catch (e) {}
    }
    window.addEventListener('resize', closeMenu);

    var dropzone = $('#dropzone');
    var dragDepth = 0;
    window.addEventListener('dragenter', function (ev) {
      if (!ev.dataTransfer || Array.prototype.indexOf.call(ev.dataTransfer.types, 'Files') < 0) return;
      dragDepth++;
      dropzone.classList.add('show');
    });
    window.addEventListener('dragover', function (ev) { ev.preventDefault(); });
    window.addEventListener('dragleave', function () {
      dragDepth = Math.max(0, dragDepth - 1);
      if (!dragDepth) dropzone.classList.remove('show');
    });
    window.addEventListener('drop', function (ev) {
      ev.preventDefault();
      dragDepth = 0;
      dropzone.classList.remove('show');
      if (ev.dataTransfer && ev.dataTransfer.files.length) uploadFiles(ev.dataTransfer.files);
    });

    refreshTg().then(function (st) {
      if (st && st.authorized === false && B.telegram_configured && state.view !== 'settings') {
        toast('Telegram is not connected. Open Connect to link your account.', 'err');
      }
    });

    startPolling();
    renderCurrentView();
  }

  boot();
})();
