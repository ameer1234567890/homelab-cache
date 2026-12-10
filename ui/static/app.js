(() => {
  'use strict';

  const THEME_KEY = 'registry-cache-theme';
  const TOKEN_KEY = 'registry-cache-token';
  const RANGE_KEY = 'registry-cache-range';
  const POLL_MS = 30000;
  const MAX_SEGMENTS = 16;

  const $ = (sel, root = document) => root.querySelector(sel);
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  const TAB_KEY = 'registry-cache-tab';
  const loadTab = () => { try { const t = localStorage.getItem(TAB_KEY); return t === 'apt' || t === 'devices' ? t : 'docker'; } catch (e) { return 'docker'; } };
  const state = {
    data: null,
    error: null,
    tab: loadTab(),           // 'docker' or 'apt': the two kinds of cache each have their own tab
    last: {},                 // what was selected on each tab, restored when switching back
    reg: 'all',
    q: '',
    devQ: '',
    sort: { key: 'size', dir: 'desc' },
    open: new Set(),
  };

  const RANGES = { '7d': { label: '7 days', days: 7 }, '30d': { label: '30 days', days: 30 }, all: { label: 'All time', days: 30 } };
  state.range = (() => {
    try { const r = localStorage.getItem(RANGE_KEY); return RANGES[r] ? r : '7d'; } catch (e) { return '7d'; }
  })();

  /* ------------------------------------------------------------- theme */
  const root = document.documentElement;

  function applyTheme(theme, persist) {
    root.dataset.theme = theme;
    if (persist) {
      try { localStorage.setItem(THEME_KEY, theme); } catch (e) { /* storage blocked */ }
    }
    const next = theme === 'dark' ? 'light' : 'dark';
    const btn = $('#theme');
    btn.setAttribute('aria-label', `Switch to ${next} mode`);
    btn.title = `Switch to ${next} mode`;
    $('#theme-color').content = theme === 'dark' ? '#0e1217' : '#f6f7f9';
  }

  function storedTheme() {
    try { return localStorage.getItem(THEME_KEY); } catch (e) { return null; }
  }

  /* ----------------------------------------------------------- helpers */
  function fmtParts(n) {
    const units = ['B', 'kB', 'MB', 'GB', 'TB', 'PB'];
    if (!n) return { v: '0', u: 'B' };
    const i = Math.min(Math.floor(Math.log10(n) / 3), units.length - 1);
    const v = n / Math.pow(1000, i);
    const text = i === 0 || v >= 100 ? v.toFixed(0) : v >= 10 ? v.toFixed(1) : v.toFixed(2);
    return { v: text, u: units[i] };
  }
  const fmtBytes = (n) => { const p = fmtParts(n); return `${p.v} ${p.u}`; };
  const plural = (n, word) => {
    const many = word.endsWith('y') ? `${word.slice(0, -1)}ies` : `${word}s`;
    return `${n.toLocaleString()} ${n === 1 ? word : many}`;
  };

  function ago(ts) {
    if (!ts) return 'never';
    const s = Math.max(0, Math.round(Date.now() / 1000 - ts));
    if (s < 45) return 'just now';
    if (s < 3600) return `${Math.round(s / 60)} min ago`;
    if (s < 86400) return `${Math.round(s / 3600)} h ago`;
    if (s < 86400 * 45) return `${Math.round(s / 86400)} d ago`;
    return new Date(ts * 1000).toLocaleDateString();
  }
  const absTime = (ts) => (ts ? new Date(ts * 1000).toLocaleString() : '');
  const absDate = (ts) => (ts ? new Date(ts * 1000).toLocaleDateString() : '');
  const builtAgo = (iso) => { const t = Date.parse(iso); return Number.isNaN(t) ? '' : ago(t / 1000); };
  const colorOf = (i) => `var(--c${(i % 6) + 1})`;
  const shortDigest = (d) => String(d || '').replace('sha256:', '').slice(0, 12);

  const isHub = (reg) => /docker\.io$/.test(reg.endpoint || '');

  // The command people already type: clients use the upstream's own name, DNS sends it to the cache.
  function pullRef(reg, repo, tag) {
    if (!reg.endpoint) return '';
    if (isHub(reg)) return `docker pull ${repo.replace(/^library\//, '')}:${tag}`;
    return `docker pull ${reg.endpoint}/${repo}:${tag}`;
  }

  const svg = (d, size = 15) => `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${d}</svg>`;
  const ICON_CHEVRON = svg('<path d="M9 6l6 6-6 6"/>', 14);
  const ICON_LAYERS = svg('<path d="M12 3 3 8l9 5 9-5-9-5z"/><path d="m3 12.5 9 5 9-5"/><path d="m3 17 9 5 9-5"/>');
  const ICON_COPY = svg('<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 0 1 2-2h9"/>');
  const ICON_TRASH = svg('<path d="M4 7h16M10 11v6M14 11v6M6 7l1 12a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2l1-12M9 7V4h6v3"/>');
  const ICON_WARN = svg('<path d="M12 3l10 18H2L12 3z"/><path d="M12 10v5M12 18v.01"/>', 22);

  /* ------------------------------------------------------- derived data */
  const registries = () => (state.data ? state.data.registries : []);
  const canDelete = () => !!(state.data && state.data.capabilities && state.data.capabilities.delete);
  const tracking = () => (state.data && state.data.tracking) || { enabled: false };
  const clientName = (ip) => (state.data && state.data.clients && state.data.clients[ip]) || null;
  const hostLabel = (h) => h.name || h.ip;
  const inScope = () => registries().filter((r) => state.reg === 'all' || r.id === state.reg);

  // apt mirrors are listed after the registries; their rail entries use the id `apt:<mirror id>`.
  const aptMirrors = () => (state.data && state.data.apt && state.data.apt.mirrors) || [];
  const aptBytes = () => aptMirrors().reduce((s, m) => s + m.disk_bytes, 0);
  // "All apt mirrors" is offered when it differs from the single mirror: several mirrors, or files of removed ones.
  const aptHasAll = () => aptMirrors().length > 1 || !!(state.data && state.data.apt && state.data.apt.unlisted_bytes);
  const defaultAptReg = () => (aptHasAll() || !aptMirrors().length ? 'apt:*' : `apt:${aptMirrors()[0].id}`);

  const tabOrder = () => ['docker', ...(aptMirrors().length ? ['apt'] : []), 'devices'];

  function setTab(tab) {
    if (tab === state.tab) return;
    if (state.tab !== 'devices') state.last[state.tab] = state.reg;
    state.tab = tab;
    if (tab !== 'devices') state.reg = state.last[tab] || (tab === 'apt' ? defaultAptReg() : 'all');
    state.q = '';
    try { localStorage.setItem(TAB_KEY, tab); } catch (e) { /* storage blocked */ }
    render();
  }

  function renderTabs() {
    const hasApt = aptMirrors().length > 0;
    $('#tab-apt').hidden = !hasApt;
    $('#tab-docker-n').textContent = registries().length;
    $('#tab-apt-n').textContent = aptMirrors().length;
    $('#tab-devices-n').textContent = ((state.data && state.data.devices) || []).length;
    for (const t of ['docker', 'apt', 'devices']) {
      const el = $(`#tab-${t}`);
      el.setAttribute('aria-selected', String(state.tab === t));
      el.tabIndex = state.tab === t ? 0 : -1;
    }
  }
  // `apt:*` is the combined "All apt mirrors" view: one mirror-shaped object that adds up all of them.
  // `*` cannot appear in a mirror id, so it never clashes. Built once per scan, not once per render.
  let aptAllMemo = { data: null, view: null };
  function aptAllView() {
    if (aptAllMemo.data !== state.data) {
      const ms = aptMirrors();
      const sum = (k) => ms.reduce((t, m) => t + m[k], 0);
      aptAllMemo = { data: state.data, view: {
        id: '*', all: true, name: 'All apt mirrors', host: '', files: sum('files'), disk_bytes: sum('disk_bytes'),
        pkg_count: sum('pkg_count'), pkg_bytes: sum('pkg_bytes'), other_files: sum('other_files'), other_bytes: sum('other_bytes'),
        truncated: ms.some((m) => m.truncated), mirrorCount: ms.length,
        packages: ms.flatMap((m) => m.packages.map((p) => ({ ...p, mirror: m.id, mirrorName: m.name }))),
      } };
    }
    return aptAllMemo.view;
  }
  function aptMirror() {
    if (!state.data || !String(state.reg).startsWith('apt:')) return null;
    if (state.reg === 'apt:*') return aptHasAll() ? aptAllView() : null;
    return aptMirrors().find((m) => m.id === state.reg.slice(4)) || null;
  }
  function aptRows() {
    const m = aptMirror();
    if (!m) return [];
    const q = state.q.trim().toLowerCase();
    const rows = q ? m.packages.filter((p) => p.name.toLowerCase().includes(q) || p.version.toLowerCase().includes(q)
      || (p.mirrorName || '').toLowerCase().includes(q)) : [...m.packages];
    const key = ['name', 'size', 'updated'].includes(state.sort.key) ? state.sort.key : 'size';
    const val = { name: (p) => p.name.toLowerCase(), size: (p) => p.size, updated: (p) => p.cached }[key];
    const dir = state.sort.dir === 'asc' ? 1 : -1;
    return rows.sort((a, b) => ((val(a) < val(b) ? -1 : val(a) > val(b) ? 1 : 0) * dir) || a.name.localeCompare(b.name));
  }

  function allRows() {
    const rows = [];
    registries().forEach((reg, ri) => {
      if (state.reg !== 'all' && reg.id !== state.reg) return;
      reg.repos.forEach((repo) => rows.push({ reg, ri, repo, key: `${reg.id}/${repo.name}` }));
    });
    return rows;
  }

  function filteredRows() {
    const q = state.q.trim().toLowerCase();
    let rows = allRows();
    if (q) {
      rows = rows.filter((r) => r.repo.name.toLowerCase().includes(q)
        || r.repo.tags.some((t) => t.name.toLowerCase().includes(q)));
    }
    const val = {
      name: (r) => r.repo.name.toLowerCase(),
      tags: (r) => r.repo.tags.length,
      size: (r) => r.repo.size,
      updated: (r) => r.repo.updated || 0,
    }[state.sort.key];
    const m = state.sort.dir === 'asc' ? 1 : -1;
    rows.sort((a, b) => {
      const x = val(a), y = val(b);
      return ((x < y ? -1 : x > y ? 1 : 0) * m) || a.repo.name.localeCompare(b.repo.name);
    });
    return rows;
  }

  function platformsOf(repo) {
    const set = new Set();
    repo.tags.forEach((t) => t.platforms.forEach((p) => { if (p.cached) set.add(p.platform); }));
    return [...set].sort();
  }

  function findTag(regId, repoName, tagName) {
    const reg = registries().find((r) => r.id === regId);
    const repo = reg && reg.repos.find((r) => r.name === repoName);
    const tag = repo && repo.tags.find((t) => t.name === tagName);
    return { reg, repo, tag };
  }

  /* -------------------------------------------- why something is missing */
  function statusText(code) {
    if (code === 429) return 'the upstream registry rate-limited the request (HTTP 429); logging in to it raises the limit';
    if (code === 401 || code === 403) return `the upstream registry refused access (HTTP ${code}); add credentials for this registry`;
    if (code === 404) return 'the upstream registry does not have it (HTTP 404)';
    if (code === 499) return 'the client closed the connection mid-download (HTTP 499)';
    if (code >= 500) return `the upstream registry was unreachable or failing (HTTP ${code})`;
    return `HTTP ${code}`;
  }

  function hostName(ip) {
    const n = clientName(ip);
    return n ? `${n} (${ip})` : ip;
  }

  function keepFor() {
    const ttl = state.data && state.data.ttl;
    return ttl && ttl !== '0' ? `the cache keeps items for ${ttl}, or it was deleted from disk` : 'it was deleted from disk';
  }

  function reasonText(r) {
    switch (r.code) {
      case 'foreign':
        return 'A non-distributable layer. Clients fetch it from its own source, so it can never be cached.';
      case 'failed':
        return `The last attempt to fetch it failed: ${statusText(r.status)}${r.ip ? `, requested by ${hostName(r.ip)}` : ''}, ${ago(r.t)}.`;
      case 'evicted':
        return `It was cached on ${absDate(r.t)} and has since been removed: ${keepFor()}.`;
      case 'in_progress':
        return 'A download into this repository is running right now.';
      default:
        return 'No client has requested this layer through the cache. A client skips layers it already has locally, or its pull stopped before reaching this one.';
    }
  }

  // A platform that no client has pulled is the normal state of a pull-through cache, so it is not shown.
  // Platforms missing for a real reason (a failed fetch, expiry) still are.
  const isIdle = (p) => !p.cached && (p.missing || []).every((m) => m.reason.code === 'not_requested');

  /* ------------------------------------------------------------ renderers */
  function renderHero() {
    const el = $('#hero');
    if (!state.data) {
      el.innerHTML = '<div><p class="lede">Scanning the cache…</p></div>';
      return;
    }
    const am = aptMirror();
    if (am) { renderAptHero(am); return; }
    const regs = inScope();
    const total = regs.reduce((s, r) => s + r.disk_bytes, 0);
    const images = regs.reduce((s, r) => s + r.repo_count, 0);
    const tags = regs.reduce((s, r) => s + r.tag_count, 0);
    const p = fmtParts(total);
    const d = state.data.disk;
    const lede = state.reg === 'all'
      ? `on disk across ${plural(regs.length, 'registry')}, holding ${plural(images, 'image')} and ${plural(tags, 'tag')}.`
      : `on disk for ${esc(regs[0] ? regs[0].name : '')}, holding ${plural(images, 'image')} and ${plural(tags, 'tag')}.`;
    const pct = d && d.total ? Math.min(100, (d.used / d.total) * 100) : 0;
    // The size limit applies to the whole cache, whichever registry is selected.
    const cap = state.data.limit && state.data.limit.bytes;
    const used = registries().reduce((s, r) => s + r.disk_bytes, 0);
    const limit = cap ? `
        <div class="meter limit${used > cap ? ' over' : ''}" role="img" aria-label="${Math.round((used / cap) * 100)}% of the cache size limit is used"><i style="width:${Math.min(100, (used / cap) * 100)}%"></i></div>
        <p>${fmtBytes(used)} of the ${fmtBytes(cap)} cache limit. The least recently pulled images are removed first.</p>` : '';
    el.innerHTML = `
      <div>
        <div class="figure"><span class="big">${p.v}</span><span class="unit">${p.u}</span></div>
        <p class="lede">${lede}</p>
      </div>
      ${(d || limit) ? `<div class="volume">${limit}${d ? `
        <div class="meter disk" role="img" aria-label="${pct.toFixed(0)}% of the cache volume is used"><i style="width:${pct}%"></i></div>
        <p>${fmtBytes(d.free)} free of ${fmtBytes(d.total)} on the cache volume.</p>` : ''}
      </div>` : ''}`;
  }

  function renderAptHero(m) {
    const el = $('#hero');
    const p = fmtParts(m.disk_bytes);
    const d = state.data.disk;
    const apt = state.data.apt;
    const pct = d && d.total ? Math.min(100, (d.used / d.total) * 100) : 0;
    const cap = apt.limit_bytes;
    const used = aptBytes() + (apt.unlisted_bytes || 0);
    const limit = cap ? `
        <div class="meter limit${used > cap ? ' over' : ''}" role="img" aria-label="${Math.round((used / cap) * 100)}% of the apt cache size limit is used"><i style="width:${Math.min(100, (used / cap) * 100)}%"></i></div>
        <p>${fmtBytes(used)} of the ${fmtBytes(cap)} apt cache limit, shared by all apt mirrors. The least recently used files are removed first.</p>` : '';
    el.innerHTML = `
      <div>
        <div class="figure"><span class="big">${p.v}</span><span class="unit">${p.u}</span></div>
        <p class="lede">${m.all ? `on disk across ${plural(m.mirrorCount, 'apt mirror')}` : `on disk for ${esc(m.name)} (${esc(m.host)})`}, holding ${plural(m.pkg_count, 'package')} and ${plural(m.other_files, 'index file')}.</p>
      </div>
      ${(d || limit) ? `<div class="volume">${limit}${d ? `
        <div class="meter disk" role="img" aria-label="${pct.toFixed(0)}% of the cache volume is used"><i style="width:${pct}%"></i></div>
        <p>${fmtBytes(d.free)} free of ${fmtBytes(d.total)} on the cache volume.</p>` : ''}
      </div>` : ''}`;
  }

  // Nothing cached: keep the bar's place so the page does not jump, drawn as an empty outline.
  function renderEmptyStrip(el) {
    const text = 'Nothing is cached here yet.';
    el.innerHTML = `<div class="strip blank" role="img" aria-label="Nothing cached yet"></div>
      <p class="strip-cap" id="cap" data-default="${text}">${text}</p>`;
  }

  function renderStrip() {
    const el = $('#strip');
    const am = aptMirror();
    if (am) { renderAptStrip(el, am); return; }
    const rows = allRows().filter((r) => r.repo.size > 0).sort((a, b) => b.repo.size - a.repo.size);
    const total = rows.reduce((s, r) => s + r.repo.size, 0);
    if (!total) { renderEmptyStrip(el); return; }
    const top = rows.slice(0, MAX_SEGMENTS);
    const rest = rows.slice(MAX_SEGMENTS).reduce((s, r) => s + r.repo.size, 0);
    const seg = top.map((r) => {
      const share = (r.repo.size / total) * 100;
      const short = r.repo.name.split('/').pop();
      return `<button class="seg" type="button" style="flex-grow:${r.repo.size};--c:${colorOf(r.ri)}"
        data-seg="${esc(r.key)}" data-label="${esc(r.repo.name)}" data-size="${r.repo.size}"
        aria-label="${esc(r.repo.name)}, ${fmtBytes(r.repo.size)}">${share >= 7 ? esc(short) : ''}</button>`;
    }).join('');
    const other = rest
      ? `<button class="seg other" type="button" style="flex-grow:${rest}" tabindex="-1"
          data-label="${plural(rows.length - top.length, 'smaller image')}" data-size="${rest}"></button>`
      : '';
    el.innerHTML = `<div class="strip" role="group" aria-label="Largest images by size">${seg}${other}</div>
      <p class="strip-cap" id="cap" data-default="The largest images, drawn to scale. Select a block to find it in the list.">The largest images, drawn to scale. Select a block to find it in the list.</p>`;
  }

  // apt: the largest packages, drawn to scale, coloured by mirror. The grey block is everything else on disk:
  // smaller packages and the index files apt needs.
  function renderAptStrip(el, m) {
    const sizeable = m.packages.filter((p) => p.size > 0).sort((a, b) => b.size - a.size);
    const top = sizeable.slice(0, MAX_SEGMENTS);
    const topBytes = top.reduce((t, p) => t + p.size, 0);
    const total = Math.max(m.disk_bytes, topBytes);
    if (!total) { renderEmptyStrip(el); return; }
    const rest = total - topBytes;
    const colorFor = (id) => colorOf(Math.max(0, aptMirrors().findIndex((x) => x.id === id)));
    const seg = top.map((p) => {
      const mid = p.mirror || m.id;
      const label = `${p.name} ${p.version}${m.all ? ` (${p.mirrorName})` : ''}`;
      return `<button class="seg" type="button" style="flex-grow:${p.size};--c:${colorFor(mid)}"
        data-apt-seg="${esc(p.file)}" data-label="${esc(label)}" data-size="${p.size}"
        aria-label="${esc(label)}, ${fmtBytes(p.size)}">${(p.size / total) * 100 >= 7 ? esc(p.name) : ''}</button>`;
    }).join('');
    const smaller = Math.max(0, m.pkg_count - top.length);
    const otherLabel = [smaller ? plural(smaller, 'smaller package') : '', m.other_files ? plural(m.other_files, 'index file') : ''].filter(Boolean).join(' and ');
    const other = rest > 0
      ? `<button class="seg other" type="button" style="flex-grow:${rest}" tabindex="-1"
          data-label="${esc(otherLabel || 'everything else')}" data-size="${rest}"></button>`
      : '';
    const hint = 'The largest packages, drawn to scale. Select a block to find it in the list.';
    el.innerHTML = `<div class="strip" role="group" aria-label="Largest packages by size">${seg}${other}</div>
      <p class="strip-cap" id="cap" data-default="${hint}">${hint}</p>`;
  }
  function revealApt(file) {
    state.q = '';
    $('#q').value = '';
    render();
    const row = document.querySelector(`[data-apt-row="${CSS.escape(file)}"]`);
    if (row) {
      row.scrollIntoView({ block: 'center', behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
      row.classList.add('flash');
    }
  }

  function renderRail() {
    const el = $('#rail');
    const regs = registries();
    const total = regs.reduce((s, r) => s + r.disk_bytes, 0) || 1;
    const apt = aptMirrors();
    const aptTotal = aptBytes() || 1;
    const item = (id, name, meta, size, share, color, extra = '') => `
      <button class="reg ${extra}" type="button" data-reg="${esc(id)}" style="--c:${color}"
        aria-pressed="${state.reg === id}">
        <span class="reg-top"><span>${esc(name)}</span><span class="reg-size">${fmtBytes(size)}</span></span>
        <span class="reg-meta">${meta}</span>
        <span class="share"><i style="width:${(share * 100).toFixed(1)}%"></i></span>
      </button>`;
    if (state.tab === 'apt') {
      el.innerHTML = (aptHasAll() ? item('apt:*', 'All apt mirrors', `${plural(apt.length, 'mirror')}, ${plural(apt.reduce((t, m) => t + m.pkg_count, 0), 'package')}`,
        aptBytes(), 1, 'var(--ink)', 'all') : '')
        + apt.map((m, i) => item(`apt:${m.id}`, m.name,
          `${esc(m.host)}, ${plural(m.pkg_count, 'package')}`, m.disk_bytes, m.disk_bytes / aptTotal, colorOf(i))).join('');
      return;
    }
    el.innerHTML = item('all', 'All registries',
      `${plural(regs.reduce((s, r) => s + r.repo_count, 0), 'image')}`, regs.reduce((s, r) => s + r.disk_bytes, 0), 1, 'var(--ink)', 'all')
      + regs.map((r, i) => item(r.id, r.name,
        `${esc(r.upstream || 'unknown upstream')}, ${plural(r.repo_count, 'image')}`,
        r.disk_bytes, r.disk_bytes / total, colorOf(i))).join('');
  }

  /* ---- hit and miss statistics: [hits, misses, bytes from cache, bytes from upstream, failed requests] */
  const ZERO = () => [0, 0, 0, 0, 0];
  const addArr = (a, b) => a.map((v, i) => v + (b[i] || 0));

  function statsSource() {
    const am = aptMirror();
    if (am) {
      const a = state.data.apt;
      return { apt: true, st: a.stats, enabled: !!(a.tracking && a.tracking.enabled),
        ids: am.all ? aptMirrors().map((m) => m.id) : [am.id], name: am.all ? 'all apt mirrors' : am.name };
    }
    const reg = registries().find((r) => r.id === state.reg);
    return { apt: false, st: state.data && state.data.stats, enabled: tracking().enabled, id: state.reg, name: reg ? reg.name : state.reg };
  }

  function statsData(src) {
    const st = src.st;
    if (!st) return null;
    const ids = src.apt ? src.ids : state.reg === 'all'
      ? [...new Set([...Object.keys(st.days), ...Object.keys(st.totals)])]
      : [state.reg];
    const dates = [];
    for (let i = RANGES[state.range].days - 1; i >= 0; i--) {
      dates.push(new Date(Date.now() - i * 86400000).toISOString().slice(0, 10));
    }
    const perDay = dates.map((d) => ids.reduce((acc, id) => addArr(acc, (st.days[id] || {})[d] || ZERO()), ZERO()));
    const lifetime = ids.reduce((acc, id) => addArr(acc, st.totals[id] || ZERO()), ZERO());
    return { dates, perDay, window: state.range === 'all' ? lifetime : perDay.reduce(addArr, ZERO()), since: st.since };
  }

  const dayLabel = (iso) => new Date(`${iso}T00:00:00Z`).toLocaleDateString(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' });

  function renderStats() {
    const el = $('#stats');
    const src = statsSource();
    const d = state.data && src.enabled ? statsData(src) : null;
    if (!d) { el.hidden = true; return; }
    const L = src.apt ? {
      noun: 'file',
      empty: 'No apt downloads have been recorded',
      emptyHint: 'Run apt-get update on a client that uses this cache and the savings appear here.',
      saved: 'of bandwidth saved: files served from the cache that clients would otherwise have downloaded from the mirror again.',
      upstream: 'mirror', Upstream: 'the mirror',
      fail: 'mirror errors such as timeouts or a mirror that is down',
      note: 'A request counts as a hit when the cache answered it, including index files that were re-checked with the mirror and found unchanged. Requests for files that do not exist are not counted.',
    } : {
      noun: 'layer',
      empty: 'No layer downloads have been recorded',
      emptyHint: 'Pull an image through the cache and the savings appear here.',
      saved: 'of bandwidth saved: layers served from the cache that clients would otherwise have downloaded from the upstream registry again.',
      upstream: 'upstream', Upstream: 'upstream',
      fail: 'for example rate limits',
      note: 'A layer counts as a hit when it was already in the cache when the client asked for it. The registry does not report this, so it is worked out from the request log and file times and is a close estimate that leans towards counting misses.',
    };
    el.hidden = false;
    const [hitN, missN, hitB, missB, failN] = d.window;
    const served = hitB + missB;
    const requests = hitN + missN;
    const scope = !src.apt && state.reg === 'all' ? '' : ` for ${esc(src.name)}`;
    const range = Object.entries(RANGES).map(([k, r]) =>
      `<button type="button" data-range="${k}" aria-pressed="${state.range === k}">${r.label}</button>`).join('');
    const head = `<div class="stats-head"><h2>Cache performance${scope}</h2>
      <div class="range" role="group" aria-label="Time range">${range}</div></div>`;

    if (!requests && !failN) {
      el.innerHTML = `${head}<p class="stats-empty">${L.empty}${state.range === 'all' ? ' yet' : ' in this period'}.
        ${L.emptyHint}</p>`;
      return;
    }

    const p = fmtParts(hitB);
    const byData = served ? Math.round((hitB / served) * 100) : 0;
    const byCount = requests ? Math.round((hitN / requests) * 100) : 0;
    const peak = Math.max(...d.perDay.map((a) => a[2] + a[3]), 1);
    const bars = d.perDay.map((a, i) => {
      const tip = `${dayLabel(d.dates[i])}: ${fmtBytes(a[2])} from the cache, ${fmtBytes(a[3])} from ${L.Upstream}`
        + (a[0] + a[1] ? ` (${Math.round((a[0] / (a[0] + a[1])) * 100)}% of ${L.noun}s from the cache)` : '');
      return `<div class="day" title="${esc(tip)}" role="img" aria-label="${esc(tip)}">
        <i class="b-miss" style="height:${(a[3] / peak) * 100}%"></i><i class="b-hit" style="height:${(a[2] / peak) * 100}%"></i></div>`;
    }).join('');
    const first = dayLabel(d.dates[0]);
    const last = dayLabel(d.dates[d.dates.length - 1]);

    el.innerHTML = `${head}
      <div class="stats-body">
        <div class="stats-figs">
          <div class="figure"><span class="big sm">${p.v}</span><span class="unit">${p.u}</span></div>
          <p class="lede">${L.saved}</p>
          <dl class="kv">
            <div><dt>Hit rate</dt><dd>${byData}% of data</dd><dd class="sub">${byCount}% of ${L.noun}s (${hitN.toLocaleString()} of ${requests.toLocaleString()})</dd></div>
            <div><dt>Served from the cache</dt><dd>${fmtBytes(hitB)}</dd></div>
            <div><dt>Fetched from ${L.Upstream}</dt><dd>${fmtBytes(missB)}</dd><dd class="sub">${plural(missN, L.noun)} that ${missN === 1 ? 'was' : 'were'} not cached yet</dd></div>
            <div${failN ? ' class="bad"' : ''}><dt>Failed requests</dt><dd>${failN.toLocaleString()}</dd><dd class="sub">${failN ? `${L.fail}<br><button class="linkbtn" type="button" data-failures="1">View details</button>` : 'none in this period'}</dd></div>
          </dl>
        </div>
        <div class="stats-chart">
          <div class="legend"><span><i class="b-hit"></i>From the cache</span><span><i class="b-miss"></i>From ${L.Upstream}</span>
            <span class="muted">${state.range === 'all' ? 'Daily, last 30 days' : 'Daily'}</span></div>
          <div class="bars" style="--n:${d.dates.length}">${bars}</div>
          <div class="axis"><span>${first}</span><span>busiest day ${fmtBytes(peak)}</span><span>${last}</span></div>
        </div>
      </div>
      <p class="note">${L.note}${d.since ? ` Counting started ${esc(absDate(d.since))}.` : ''}
      Statistics are kept when ${src.apt ? 'files' : 'images'} are deleted.</p>`;
  }

  function renderBulk() {
    const btn = $('#bulk');
    const am = aptMirror();
    if (am) {
      // Each tab has one button: all of that kind of cache, or the selected registry or mirror.
      const aptAnything = aptMirrors().some((m) => m.files > 0) || !!(state.data.apt && state.data.apt.unlisted_bytes);
      btn.hidden = !canDelete() || !(am.all ? aptAnything : am.files);
      btn.textContent = am.all ? 'Delete entire apt cache…' : `Delete all in ${am.name}…`;
      return;
    }
    const regs = inScope();
    const anything = regs.some((r) => r.repo_count > 0 || r.disk_bytes > 0);
    btn.hidden = !canDelete() || !state.data || !anything;
    if (btn.hidden) return;
    btn.textContent = state.reg === 'all' ? 'Delete entire docker cache…' : `Delete all in ${regs[0].name}…`;
  }

  function th(key, label, cls = '') {
    if (!key) return `<th class="${cls}">${label}</th>`;
    const active = state.sort.key === key;
    const dir = state.sort.dir === 'asc' ? 'ascending' : 'descending';
    return `<th class="${cls}" ${active ? `aria-sort="${dir}"` : ''}>
      <button class="sort" type="button" data-sort="${key}">${label}<span class="dir" aria-hidden="true">${state.sort.dir === 'asc' ? '▲' : '▼'}</span></button></th>`;
  }

  function chips(list) {
    return list.length
      ? `<span class="chips">${list.map((p) => `<span class="chip">${esc(p)}</span>`).join('')}</span>`
      : '<span class="muted">none</span>';
  }

  function deleteButton(scope, regId, repo, tag, label) {
    if (!canDelete()) return '';
    return `<button class="icon-btn small" type="button" data-del-scope="${scope}" data-del-reg="${esc(regId)}"
      data-del-repo="${esc(repo)}" data-del-tag="${esc(tag || '')}" aria-label="${esc(label)}" title="${esc(label)}">${ICON_TRASH}</button>`;
  }

  function platformCell(row, t) {
    const chips = t.platforms.filter((p) => !isIdle(p)).map((p) => {
      const gappy = p.missing && p.missing.length;
      const cls = !gappy ? 'chip' : p.cached ? 'chip partial' : 'chip ghost';
      return `<span class="${cls}">${esc(p.platform)}</span>`;
    }).join('');
    if (chips) return `<div class="chips">${chips}</div>`;
    return t.platforms.length ? '<span class="muted">none pulled yet</span>' : '<span class="chip ghost">manifest missing</span>';
  }

  // apt: who made the cache fetch this package from the mirror, and who used the cached copy afterwards.
  function aptActivityCell(mid, p) {
    const apt = state.data.apt;
    if (!(apt.tracking && apt.tracking.enabled)) return '<span class="muted">not tracked</span>';
    const a = p.activity;
    if (!a || (!a.initial && !a.later_total)) return '<span class="muted">none recorded</span>';
    const who = a.initial ? esc(hostLabel(a.initial)) : 'Not recorded';
    const more = a.later_total
      ? `${plural(a.later_total, 'later use')} from ${plural(a.later_hosts, 'host')}`
      : 'not used again';
    return `<button class="linkbtn" type="button" data-apt-hosts="${esc(`${mid}|${p.file}`)}">
      <span class="who-main">${who}</span><span class="sub">${more}</span></button>`;
  }

  function activityCell(row, t) {
    if (!tracking().enabled) return '<span class="muted">not tracked</span>';
    const a = t.activity;
    if (!a || (!a.initial && !a.later_total)) return '<span class="muted">none recorded</span>';
    const who = a.initial ? esc(hostLabel(a.initial)) : 'Not recorded';
    const more = a.later_total
      ? `${plural(a.later_total, 'later pull')} from ${plural(a.later.length, 'host')}`
      : 'no later pulls';
    return `<button class="linkbtn" type="button" data-hosts="${esc(`${row.reg.id}|${row.repo.name}|${t.name}`)}">
      <span class="who-main">${who}</span><span class="sub">${more}</span></button>`;
  }

  function tagRows(row) {
    const { reg, repo } = row;
    return repo.tags.map((t) => {
      const cmd = pullRef(reg, repo.name, t.name);
      return `<tr>
        <td class="tagname" title="${esc(t.digest)}">${esc(t.name)}</td>
        <td>${platformCell(row, t)}</td>
        <td class="num">${fmtBytes(t.size)}</td>
        <td>${activityCell(row, t)}</td>
        <td class="num hide-sm" title="${esc(t.built || '')}">${t.built ? builtAgo(t.built) : '<span class="muted">unknown</span>'}</td>
        <td class="num" title="${esc(absTime(t.updated))}">${ago(t.updated)}</td>
        <td class="num hide-md"><span class="digest" title="${esc(t.digest)}">${esc(shortDigest(t.digest))}</span></td>
        <td class="act"><button class="copy" type="button" data-layers="${esc(`${reg.id}|${repo.name}|${t.name}`)}" aria-label="Show the layers of ${esc(repo.name)}:${esc(t.name)}" title="Show layers">${ICON_LAYERS}</button>${cmd ? `<button class="copy" type="button" data-copy="${esc(cmd)}" aria-label="Copy pull command for ${esc(repo.name)}:${esc(t.name)}" title="Copy pull command">${ICON_COPY}</button>` : ''}${deleteButton('tag', reg.id, repo.name, t.name, `Delete ${repo.name}:${t.name} from the cache`)}</td>
      </tr>`;
    }).join('');
  }

  function renderAptTable(el, m) {
    const rows = aptRows();
    $('#count').textContent = m.pkg_count ? `${plural(rows.length, 'package')} shown` : '';
    if (!m.files) {
      el.innerHTML = `<div class="empty"><h2>Nothing cached yet</h2>
        <p>Run <code>apt-get update</code> and install a package on a client that uses this cache, and it will appear here after the next scan.</p>
        <button class="btn primary" type="button" data-action="connect">See how to connect a client</button></div>`;
      return;
    }
    const notes = [];
    if (m.other_files) {
      notes.push(`Plus ${plural(m.other_files, 'index file')} (${fmtBytes(m.other_bytes)}): the package lists apt reads before it installs anything. They are refreshed on their own, so they are not listed.`);
    }
    if (m.truncated) {
      notes.push(`Showing the newest ${m.packages.length.toLocaleString()} of ${m.pkg_count.toLocaleString()} cached packages${m.all ? ' (at most 2,000 per mirror)' : ''}. Use the filter to find others.`);
    }
    const noteHtml = notes.length ? `<p class="note">${notes.join(' ')}</p>` : '';
    if (!rows.length) {
      el.innerHTML = `<div class="empty"><h2>${m.pkg_count ? 'No matches' : 'No packages cached yet'}</h2>
        <p>${m.pkg_count ? `No package matches “${esc(state.q)}”.` : 'Only index files are cached so far. Install a package on a client and it appears here.'}</p></div>${noteHtml}`;
      return;
    }
    const max = Math.max(...rows.map((p) => p.size), 1);
    const colorFor = (id) => colorOf(Math.max(0, aptMirrors().findIndex((x) => x.id === id)));
    const body = rows.map((p) => {
      const mid = p.mirror || m.id;
      const color = colorFor(mid);
      return `<tr class="row" data-apt-row="${esc(p.file)}">
        <td><span class="twirl static"><span class="dot" style="--c:${color}"></span><span class="repo">${esc(p.name)}</span></span></td>
        <td><code>${esc(p.version)}</code></td>
        ${m.all ? `<td class="hide-md">${esc(p.mirrorName)}</td>` : ''}
        <td class="hide-sm">${chips([p.arch])}</td>
        <td class="num"><span class="sizecell"><span class="bar" style="--c:${color}"><i style="width:${(p.size / max) * 100}%"></i></span>${fmtBytes(p.size)}</span></td>
        <td>${aptActivityCell(mid, p)}</td>
        <td class="num" title="${esc(absTime(p.cached))}">${ago(p.cached)}</td>
        <td class="act">${deleteButton('apt_file', mid, p.file, '', `Delete ${p.name} ${p.version} from the cache`)}</td>
      </tr>`;
    }).join('');
    el.innerHTML = `<table><thead><tr>${th('name', 'Package')}<th>Version</th>${m.all ? '<th class="hide-md">Mirror</th>' : ''}<th class="hide-sm">Architecture</th>${th('size', 'Size', 'num')}<th>First requested by</th>${th('updated', 'Cached', 'num')}<th class="act"></th></tr></thead><tbody>${body}</tbody></table>${noteHtml}`;
  }

  function renderTable() {
    const el = $('#table');
    if (!state.data) {
      el.innerHTML = '<div class="empty"><p>Scanning the cache…</p></div>';
      $('#count').textContent = '';
      return;
    }
    const am = aptMirror();
    if (am) { renderAptTable(el, am); return; }
    const rows = filteredRows();
    const everything = allRows();
    $('#count').textContent = everything.length ? `${plural(rows.length, 'image')} shown` : '';

    if (!everything.length) {
      el.innerHTML = `<div class="empty"><h2>Nothing cached yet</h2>
        <p>Pull an image through the cache and it will appear here after the next scan.</p>
        <button class="btn primary" type="button" data-action="connect">See how to connect a client</button></div>`;
      return;
    }
    if (!rows.length) {
      el.innerHTML = `<div class="empty"><h2>No matches</h2><p>No image or tag matches “${esc(state.q)}”.</p></div>`;
      return;
    }

    const max = Math.max(...rows.map((r) => r.repo.size), 1);
    const body = rows.map((r) => {
      const open = state.open.has(r.key);
      return `<tr class="row" data-row="${esc(r.key)}">
        <td>
          <button class="twirl" type="button" data-toggle="${esc(r.key)}" aria-expanded="${open}">
            ${ICON_CHEVRON}<span class="dot" style="--c:${colorOf(r.ri)}"></span><span class="repo">${esc(r.repo.name)}</span>
          </button>
          ${state.reg === 'all' ? `<span class="regname">${esc(r.reg.name)}</span>` : ''}
        </td>
        <td class="num">${r.repo.tags.length}</td>
        <td class="hide-sm">${chips(platformsOf(r.repo))}</td>
        <td class="num"><span class="sizecell"><span class="bar" style="--c:${colorOf(r.ri)}"><i style="width:${(r.repo.size / max) * 100}%"></i></span>${fmtBytes(r.repo.size)}</span></td>
        <td class="num" title="${esc(absTime(r.repo.updated))}">${ago(r.repo.updated)}</td>
        <td class="act">${deleteButton('repo', r.reg.id, r.repo.name, '', `Delete all tags of ${r.repo.name} from the cache`)}</td>
      </tr>${open ? `<tr class="detail"><td colspan="6">
        <div class="table-wrap-inner"><table class="tags"><thead><tr><th>Tag</th><th>Platforms</th><th class="num">Size</th><th>First pulled by</th><th class="num hide-sm">Built</th><th class="num">Cached</th><th class="num hide-md">Digest</th><th></th></tr></thead>
        <tbody>${tagRows(r)}</tbody></table></div></td></tr>` : ''}`;
    }).join('');

    el.innerHTML = `<table><thead><tr>${th('name', 'Image')}${th('tags', 'Tags', 'num')}<th class="hide-sm">Platforms</th>${th('size', 'Size', 'num')}${th('updated', 'Cached', 'num')}<th class="act"></th></tr></thead><tbody>${body}</tbody></table>`;
  }

  function cleanupNote(d) {
    const lc = d.limit && d.limit.last_cleanup;
    if (!lc) return '';
    const did = lc.images ? `removed ${plural(lc.images, 'image')} and freed ${fmtBytes(lc.freed_bytes)}` : 'nothing removed';
    const still = lc.blocked === 'recent' ? ', but the cache is still over its limit because everything left was pulled in the last five minutes'
      : lc.blocked === 'nothing_left' ? ', but the cache is still over its limit and nothing more can be removed' : '';
    return `Last clean-up ${ago(lc.at)}: ${did}${still}. `;
  }

  function renderFoot() {
    const d = state.data || {};
    const label = d.version && (d.version_url
      ? `<a href="${esc(d.version_url)}" target="_blank" rel="noopener">${esc(d.version)}</a>` : esc(d.version));
    const ver = d.version ? `<span class="ver">Version ${label}</span>` : '';
    $('#foot').innerHTML = footNote() + ver;
  }

  function footNote() {
    if (!state.data || !state.data.scanned_at) return '';
    const d = state.data;
    if (state.tab === 'devices') {
      return 'Names set here are saved in the state folder (<code>devices.json</code>). Names from <code>clients.conf</code> are read-only defaults; a name set here wins. '
        + (d.ca_available ? '<a href="/ca.crt">Download the root certificate</a>.' : '');
    }
    return `Scanned ${ago(d.scanned_at)} in ${d.scan_seconds} s${d.scanning ? ' (rescanning now)' : ''}. `
      + (aptMirror()
        ? 'Sizes are the bytes stored on disk. Cached is when the cache stored the file. Package files are kept for a long time and checked with the mirror again when they expire; unused files are removed after 90 days. '
        : 'Sizes are the compressed bytes stored on disk; layers shared between images are counted once per image and once on disk. '
          + cleanupNote(d))
      + (d.ca_available ? '<a href="/ca.crt">Download the root certificate</a>.' : '');
  }

  function renderBanner() {
    const el = $('#banner');
    const msg = state.error || (state.data && state.data.error);
    el.hidden = !msg;
    el.textContent = msg ? `The scan failed: ${msg}. Check that the cache folder is mounted and readable, then rescan.` : '';
  }

  function render() {
    const q = $('#q');
    const label = aptMirror() ? 'Filter by package name' : 'Filter by image or tag';
    if (q.placeholder !== label) { q.placeholder = label; q.setAttribute('aria-label', label); }
    renderTabs();
    renderBanner();
    const onDevices = state.tab === 'devices';
    for (const sel of ['#hero', '#strip', '.layout']) $(sel).hidden = onDevices;
    $('#devices').hidden = !onDevices;
    if (onDevices) {
      $('#stats').hidden = true;
      renderDevices();
      renderFoot();
      return;
    }
    renderHero();
    renderStrip();
    renderStats();
    renderRail();
    renderBulk();
    renderTable();
    renderFoot();
  }

  /* ------------------------------------------------------------- loading */
  async function load(force) {
    const btn = $('#refresh');
    if (force) { btn.disabled = true; btn.textContent = 'Scanning…'; }
    try {
      const res = await fetch(force ? '/api/refresh' : '/api/cache', {
        method: force ? 'POST' : 'GET', cache: 'no-store',
      });
      if (!res.ok) throw new Error(`server answered ${res.status}`);
      state.data = await res.json();
      state.error = null;
    } catch (err) {
      state.error = err.message || String(err);
    }
    if (force) { btn.disabled = false; btn.textContent = 'Rescan'; }
    if (state.tab === 'apt' && !aptMirrors().length) { state.tab = 'docker'; state.reg = 'all'; }
    if (state.tab === 'apt') {
      if (!aptMirror()) state.reg = defaultAptReg();
    } else if (state.reg !== 'all' && !registries().some((r) => r.id === state.reg)) {
      state.reg = 'all';
    }
    render();
  }

  /* -------------------------------------------------------------- toast */
  let toastTimer;
  function toast(msg) {
    const el = $('#toast');
    el.textContent = msg;
    el.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove('show'), 3200);
  }

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
    } catch (e) {
      const ta = document.createElement('textarea');
      ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select();
      try { document.execCommand('copy'); } finally { ta.remove(); }
    }
    toast('Copied to clipboard');
  }

  /* ---------------------------------------------------------- dialogs */
  function codeBlock(text) {
    return `<div class="code"><pre>${esc(text)}</pre>
      <button class="copy" type="button" data-copy="${esc(text)}" aria-label="Copy command" title="Copy">${ICON_COPY}</button></div>`;
  }

  function showDialog(id, titleId, title, bodyHtml, headClass = '') {
    const dlg = $(id);
    dlg.innerHTML = `
      <div class="dlg-head ${headClass}"><h2 id="${titleId}">${title}</h2>
        <button class="btn" type="button" data-action="close">Close</button></div>
      <div class="dlg-body">${bodyHtml}</div>`;
    if (!dlg.open) dlg.showModal();
    return dlg;
  }

  /* ---- connect */
  function openConnect() {
    const d = state.data || {};
    const regs = registries().filter((r) => r.endpoint);
    const hosts = regs.map((r) => r.endpoint);
    const h = location.hostname.replace(/^\[|\]$/g, '');
    const ip = /^[\d.]+$/.test(h) || h.includes(':') ? h : '<server-ip>';

    const trust = d.ca_available
      ? `<p>Download the root certificate, then tell Docker to trust it for each registry name. Trusting it for the whole machine is covered in the README.
         Its SHA-256 fingerprint is <code>${esc(d.ca_fingerprint || 'unknown')}</code>.</p>
         <p><a class="btn primary" href="/ca.crt" style="display:inline-block;text-decoration:none">Download root certificate</a></p>
         ${codeBlock(`for h in ${hosts.join(' ')}; do\n  sudo install -D -m 644 registry-cache-ca.crt /etc/docker/certs.d/$h/ca.crt\ndone`)}`
      : `<p>No root certificate is published by this server, because you supplied a server certificate without <code>ca.crt</code>.
         Clients must already trust whatever issued it.</p>`;

    const examples = regs.map((r) => (isHub(r)
      ? '# Docker Hub\ndocker pull alpine:3.20'
      : `# ${r.name}\ndocker pull ${r.endpoint}/owner/image:tag`)).join('\n\n');

    // One command for Linux and macOS. The fingerprint pins the certificate, so a tampered download is refused.
    const fp = d.ca_available ? d.ca_fingerprint : null;
    const curl = location.protocol === 'https:' ? 'curl -fsSLk' : 'curl -fsSL';
    const quick = fp
      ? `<p>Run this on each client. It adds the registry names to <code>/etc/hosts</code>, trusts the root certificate and checks that
         every name works. It only accepts a certificate with the fingerprint in the command, so a download that has been tampered with is refused.</p>
         ${codeBlock(`${curl} ${location.origin}/setup.sh | sudo sh -s -- --fingerprint '${fp}'`)}`
      : `<p>This cache publishes no root certificate, because you supplied your own server certificate. This sets up only the
         <code>/etc/hosts</code> entries; clients must already trust whatever issued the certificate.</p>
         ${codeBlock(`${curl} ${location.origin}/setup.sh | sudo sh -s -- --no-trust`)}`;

    // udocker on Termux (Android): no root, no system-wide DNS or certificate store, so curl is pointed at the cache instead.
    const termux = hosts.length ? `
      <h3>udocker on Termux (Android)</h3>
      <p><a href="https://github.com/indigo-dc/udocker" target="_blank" rel="noopener">udocker</a> runs without root and has no system-wide DNS or
      certificate store to configure, so point its downloads at the cache through curl instead. Add these lines to <code>~/.curlrc</code>${ip === '<server-ip>' ? ', replacing <code>&lt;server-ip&gt;</code> with this server\'s IP address' : ''}:</p>
      ${codeBlock(`${hosts.map((x) => `resolve ${x}:443:${ip}`).join('\n')}\ninsecure`)}
      <p><code>resolve</code> sends each registry's requests to the cache, and <code>insecure</code> tells curl to accept the cache's certificate without
      verifying it. Then pull as usual:</p>
      ${codeBlock('udocker pull alpine')}
      <p class="note">There is one <code>resolve</code> line per registry; remove the ones you do not want cached. <code>insecure</code> applies to every
      curl command run by that user, not only udocker, so remove the file (or these lines) when you no longer want it.</p>` : '';

    // apt mirrors (Debian, Ubuntu, ...): cached by nginx on port 80, so no certificate is needed for http:// sources.
    const apt = (d.apt && d.apt.mirrors) || [];
    const aptPort = (d.apt && d.apt.port) || 80;
    let aptHtml = '';
    if (apt.length) {
      const aptHosts = apt.map((m) => m.host);
      const first = aptHosts[0];
      const probePath = /ubuntu/.test(first) ? '/ubuntu/dists/noble/InRelease'
        : /debian/.test(first) ? '/debian/dists/stable/InRelease' : '/';
      const probe = `curl -sI http://${first}${aptPort === 80 ? '' : ':' + aptPort}${probePath} | grep -i x-cache-status`;
      const portNote = aptPort === 80 ? ''
        : `<p class="note warn-note">The cache serves apt on port ${aptPort}, not 80. Put it in the mirror URLs in
           <code>sources.list</code>, for example <code>http://${esc(first)}:${aptPort}/debian</code>. The name itself still points at this server.</p>`;
      aptHtml = `
        <h3>Caching apt packages (Debian, Ubuntu)</h3>
        <p>This cache also keeps the packages and package lists that <code>apt</code> downloads from these mirrors.
        Keep your <code>sources.list</code> as it is and point the mirror names at this server, the same way as for the registries:</p>
        <ul>${apt.map((m) => `<li>${esc(m.name)}: <code>${esc(m.host)}</code></li>`).join('')}</ul>
        <p>On your DNS server (dnsmasq syntax shown), or in <code>/etc/hosts</code> on each client:</p>
        ${codeBlock(aptHosts.map((x) => `address=/${x}/${ip}`).join('\n'))}
        ${codeBlock(`${ip} ${aptHosts.join(' ')}`)}
        <p>If you used the quick setup script above, add this line <em>outside</em> the block the script manages, because the script rewrites its own block.</p>
        ${portNote}
        <p>Then use apt as usual. <code>http://</code> sources need no certificate. Sources that use <code>https://</code>
        need the root certificate from step 2 trusted on the client.</p>
        ${codeBlock('sudo apt-get update && sudo apt-get install -y htop')}
        <p>To check that it is working, ask for a small file twice: the first answer is <code>MISS</code>, the second <code>HIT</code>.</p>
        ${codeBlock(probe)}
        <p class="note">Does your machine use a different mirror name, such as <code>us.archive.ubuntu.com</code>? Add it to
        <code>APT_REPOSITORIES</code> in <code>docker-compose.yml</code> and restart, or it will not be cached.</p>`;
    }

    showDialog('#dlg', 'dlg-title', 'Connect a client', `
      <p>Nothing changes in image names or commands. The registries' own hostnames are pointed at this server,
      and the cache is chosen by the name the client asks for.</p>
      <h3>Quick setup for Linux and macOS</h3>
      ${quick}
      <p>Add <code>--dry-run</code> to see what it would change without changing anything, or <code>--remove</code> to undo it.
      <code>--no-system-trust</code> trusts the certificate for Docker and Podman only, not the whole machine.
      Windows is not covered by the script; use the manual steps below.</p>
      <h3>Or do it by hand</h3>
      <h4>1. Point the registry names at this server</h4>
      <p>On your DNS server (dnsmasq syntax shown), or in <code>/etc/hosts</code> on each client:</p>
      ${codeBlock(hosts.map((x) => `address=/${x}/${ip}`).join('\n'))}
      ${codeBlock(`${ip} ${hosts.join(' ')}`)}
      <h4>2. Trust the certificate</h4>${trust}
      <h4>3. Pull as usual</h4>
      ${codeBlock(examples || '# No registries are configured.')}
      ${termux}
      ${aptHtml}`);
  }

  /* ---- who pulled it */
  function openHosts(key) {
    const [regId, repoName, tagName] = key.split('|');
    const { reg, tag } = findTag(regId, repoName, tagName);
    if (!tag) return;
    const a = tag.activity || { initial: null, later: [], later_total: 0 };
    const since = tracking().since;

    const initial = a.initial
      ? `<div class="who">
           <div class="who-name">${esc(hostLabel(a.initial))}</div>
           ${a.initial.name ? `<p class="muted">${esc(a.initial.ip)}</p>` : ''}
           <p>${esc(absTime(a.initial.t))}, ${ago(a.initial.t)}${a.initial.ua ? `, using ${esc(a.initial.ua)}` : ''}</p>
         </div>`
      : `<p class="note warn-note">The request that first cached this image was not recorded. It was probably cached before tracking started${since ? ` on ${esc(absDate(since))}` : ''}, or its log entry has since been rotated away. Later pulls are still listed below.</p>`;

    const later = a.later.length
      ? `<div class="table-wrap"><table class="mini"><thead><tr><th>Host</th><th class="num">Pulls</th><th>Last pull</th><th>Client</th></tr></thead><tbody>
          ${a.later.map((h) => `<tr>
            <td>${esc(hostLabel(h))}${h.name ? `<div class="muted">${esc(h.ip)}</div>` : ''}</td>
            <td class="num">${h.n}</td>
            <td title="${esc(absTime(h.last))}">${ago(h.last)}</td>
            <td>${h.ua ? esc(h.ua) : '<span class="muted">unknown</span>'}</td></tr>`).join('')}
        </tbody></table></div>`
      : '<p class="muted">No one has pulled it again since.</p>';

    showDialog('#info', 'info-title', `Pull history for ${esc(repoName)}:${esc(tagName)}`, `
      <p>${esc(reg.name)}. A pull counts once even though the client sends several requests for it.</p>
      <h3>First pulled by</h3>${initial}
      <h3>Later pulls, served from the cache${a.later_total ? ` (${a.later_total})` : ''}</h3>${later}
      <p class="note">Hosts are the client addresses the cache saw. Behind Docker Desktop, a NAT or another proxy they can show that device's address instead.
      Give addresses friendly names on the Devices tab.${since ? ` Tracking has been recording since ${esc(absDate(since))}.` : ''}</p>`);
  }

  /* ---- apt: who requested a package, who used it later */
  async function openAptHosts(key) {
    const [mirrorId, file] = key.split('|');
    const m = aptMirrors().find((x) => x.id === mirrorId);
    const p = m && m.packages.find((x) => x.file === file);
    if (!p) return;
    const since = state.data.apt.tracking && state.data.apt.tracking.since;
    let a;
    try {
      const res = await fetch(`/api/apt/activity?file=${encodeURIComponent(file)}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      a = await res.json();
    } catch (err) {
      toast(`Could not load the request history: ${err.message}`);
      return;
    }
    const initial = a.initial
      ? `<div class="who">
           <div class="who-name">${esc(hostLabel(a.initial))}</div>
           ${a.initial.name ? `<p class="muted">${esc(a.initial.ip)}</p>` : ''}
           <p>${esc(absTime(a.initial.t))}, ${ago(a.initial.t)}${a.initial.ua ? `, using ${esc(a.initial.ua)}` : ''}</p>
         </div>`
      : `<p class="note warn-note">The request that first cached this package was not recorded. It was probably cached before tracking started${since ? ` on ${esc(absDate(since))}` : ''}, or its log entry has since been rotated away. Later uses are still listed below.</p>`;
    const later = a.later.length
      ? `<div class="table-wrap"><table class="mini"><thead><tr><th>Host</th><th class="num">Requests</th><th>Last request</th><th>Client</th></tr></thead><tbody>
          ${a.later.map((h) => `<tr>
            <td>${esc(hostLabel(h))}${h.name ? `<div class="muted">${esc(h.ip)}</div>` : ''}</td>
            <td class="num">${h.n}</td>
            <td title="${esc(absTime(h.last))}">${ago(h.last)}</td>
            <td>${h.ua ? esc(h.ua) : '<span class="muted">unknown</span>'}</td></tr>`).join('')}
        </tbody></table></div>`
      : '<p class="muted">No one has requested it again since.</p>';
    showDialog('#info', 'info-title', `Request history for ${esc(p.name)} ${esc(p.version)}`, `
      <p>${esc(m.name)}, ${esc(p.arch)}. The first request is the one that made the cache download the package from the mirror.
      Every later request was answered from the cache without contacting the mirror.</p>
      <h3>First requested by</h3>${initial}
      <h3>Later uses, served from the cache${a.later_total ? ` (${a.later_total})` : ''}</h3>${later}
      <p class="note">Hosts are the client addresses the cache saw. Behind a NAT or another proxy they can show that device's address instead.
      Give addresses friendly names on the Devices tab.${since ? ` Tracking has been recording since ${esc(absDate(since))}.` : ''}
      If the cache fetched the package again after it expired, only requests since then are listed.</p>`);
  }

  /* ---- Devices: names for client addresses */
  const devKey = (i) => i.id || (i.dataset.devInput ? `row:${i.dataset.devInput}` : '');

  function renderDevices() {
    const el = $('#devices');
    // Keep what someone is typing when the page refreshes itself.
    const drafts = {};
    el.querySelectorAll('input').forEach((i) => { if (i.value !== i.defaultValue) drafts[devKey(i)] = i.value; });
    const act = document.activeElement && el.contains(document.activeElement) ? devKey(document.activeElement) : '';

    const list = (state.data && state.data.devices) || [];
    const canEdit = !!(state.data && state.data.capabilities && state.data.capabilities.rename);
    const q = state.devQ.trim().toLowerCase();
    const rows = list.filter((d) => !q || [d.ip, d.name || '', d.docker_ua || '', d.apt_ua || ''].some((x) => x.toLowerCase().includes(q)));
    const named = list.filter((d) => d.name).length;
    const lastSeen = (d) => Math.max(d.docker_last || 0, d.apt_last || 0);
    const seenOn = (d) => [d.docker_last ? 'Docker' : '', d.apt_last ? 'apt' : ''].filter(Boolean);

    const body = rows.map((d) => {
      const last = lastSeen(d);
      const software = [d.docker_ua, d.apt_ua].filter(Boolean).join(', ');
      const src = d.source === 'ui' ? (d.file_name ? 'set here, overrides clients.conf' : 'set here')
        : d.source === 'file' ? 'from clients.conf' : '';
      const nameCell = canEdit
        ? `<div class="dev-name"><input class="fld" type="text" maxlength="60" value="${esc(d.name || '')}" placeholder="Name this device"
             aria-label="Name for ${esc(d.ip)}" data-dev-input="${esc(d.ip)}">
             <button class="btn" type="button" data-dev-save="${esc(d.ip)}">Save</button>
             ${d.source === 'ui' ? `<button class="btn" type="button" data-dev-clear="${esc(d.ip)}" title="${d.file_name ? 'Go back to the name in clients.conf' : 'Remove the name; the address is shown instead'}">Clear</button>` : ''}</div>
           ${src ? `<span class="dev-src">${src}</span>` : ''}`
        : `${d.name ? esc(d.name) : '<span class="muted">no name</span>'}${src ? `<span class="dev-src">${src}</span>` : ''}`;
      return `<tr><td><code>${esc(d.ip)}</code></td><td>${nameCell}</td>
        <td class="hide-sm">${software ? esc(software) : '<span class="muted">unknown</span>'}</td>
        <td class="hide-sm">${seenOn(d).length ? chips(seenOn(d)) : '<span class="muted">not seen</span>'}</td>
        <td class="num" ${last ? `title="${esc(absTime(last))}"` : ''}>${last ? ago(last) : '<span class="muted">never</span>'}</td></tr>`;
    }).join('');

    el.innerHTML = `
      <h2>Devices</h2>
      <p class="lede">Give the addresses of your machines a name. The name is shown instead of the address wherever the cache lists who requested something, on the Docker and apt tabs. An address without a name is shown as it is.
        ${list.length ? `${plural(named, 'device')} named out of ${list.length.toLocaleString()}.` : ''}</p>
      <div class="dev-bar">
        <input class="fld grow" id="dev-q" type="search" placeholder="Filter by name, address or software" aria-label="Filter devices" autocomplete="off" value="${esc(state.devQ)}">
        ${canEdit ? `<input class="fld" id="dev-add-ip" type="text" placeholder="IP address" aria-label="IP address of a device to add" size="16" autocomplete="off">
          <input class="fld" id="dev-add-name" type="text" maxlength="60" placeholder="Name" aria-label="Name of the device to add" autocomplete="off">
          <button class="btn" type="button" data-dev-add>Add device</button>` : ''}
      </div>
      ${rows.length ? `<div class="table-wrap"><table><thead><tr><th>Address</th><th>Name</th><th class="hide-sm">Client software</th><th class="hide-sm">Seen on</th><th class="num">Last seen</th></tr></thead><tbody>${body}</tbody></table></div>`
        : `<div class="empty"><h2>${list.length ? 'No matches' : 'No devices yet'}</h2>
            <p>${list.length ? 'No device matches the filter.' : 'Devices appear here as soon as they use the cache.'}${canEdit ? ' You can also add an address by hand above.' : ''}</p></div>`}
      ${canEdit ? '' : '<p class="note">Naming devices is switched off on this server (<code>UI_ALLOW_DELETE=false</code>). Names from <code>clients.conf</code> still apply.</p>'}`;

    el.querySelectorAll('input').forEach((i) => {
      const k = devKey(i);
      if (k in drafts) i.value = drafts[k];
      if (k && k === act) { i.focus(); try { i.setSelectionRange(i.value.length, i.value.length); } catch (e) { /* not a text field */ } }
    });
  }

  async function saveDevice(ip, name) {
    const headers = { 'Content-Type': 'application/json', 'X-Registry-Cache': '1' };
    if (state.data.capabilities && state.data.capabilities.token) {
      let token = '';
      try { token = sessionStorage.getItem(TOKEN_KEY) || ''; } catch (e) { /* storage blocked */ }
      if (!token) token = window.prompt('Admin token (UI_ADMIN_TOKEN)') || '';
      if (!token) return;
      headers.Authorization = `Bearer ${token}`;
      try { sessionStorage.setItem(TOKEN_KEY, token); } catch (e) { /* storage blocked */ }
    }
    try {
      const res = await fetch('/api/devices', { method: 'POST', headers, body: JSON.stringify({ ip, name }) });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.error || `server answered ${res.status}`);
      state.data = body.snapshot;
      render();
      toast(name ? `Saved the name for ${ip}` : `Cleared the name for ${ip}`);
    } catch (e) {
      toast(e.message || String(e));
      if (/token/i.test(e.message || '')) { try { sessionStorage.removeItem(TOKEN_KEY); } catch (x) { /* ignore */ } }
    }
  }

  function deviceClick(t) {
    const el = $('#devices');
    if (t.dataset.devAdd !== undefined) {
      const ip = $('#dev-add-ip').value.trim();
      const name = $('#dev-add-name').value.trim();
      if (!ip || !name) { toast('Enter both an address and a name.'); return; }
      saveDevice(ip, name);
    } else if (t.dataset.devClear !== undefined) {
      saveDevice(t.dataset.devClear, '');
    } else {
      const input = [...el.querySelectorAll('[data-dev-input]')].find((i) => i.dataset.devInput === t.dataset.devSave);
      if (input) saveDevice(t.dataset.devSave, input.value.trim());
    }
  }

  /* ---- why layers are missing */
  // Failed requests: what the cache could not fetch, who asked, and why it most likely failed.
  async function openFailures() {
    const apt = state.tab === 'apt' && aptMirror();
    const am = apt ? aptMirror() : null;
    const ident = apt ? (am.all ? '*' : am.id) : (state.reg === 'all' ? '*' : state.reg);
    const scopeName = apt ? am.name : (state.reg === 'all' ? 'all registries' : ((registries().find((r) => r.id === state.reg) || {}).name || state.reg));
    const src = statsSource();
    const win = statsData(src);
    const since = state.range === 'all' || !win ? 0 : Date.parse(`${win.dates[0]}T00:00:00Z`) / 1000;
    const period = state.range === 'all' ? 'since counting started' : `in the last ${RANGES[state.range].days} days`;
    let data;
    try {
      const q = new URLSearchParams({ scope: apt ? 'apt' : 'docker', id: ident, since: String(since) });
      const res = await fetch(`/api/failures?${q}`);
      data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || `server answered ${res.status}`);
    } catch (e) {
      toast(`Could not load the failed requests: ${e.message || e}`);
      return;
    }
    const counted = win ? win.window[4] : data.total;
    const sourceName = (id) => {
      const hit = apt ? aptMirrors().find((m) => m.id === id) : registries().find((r) => r.id === id);
      return hit ? hit.name : id;
    };
    const statusBlock = data.by_status.length ? `<h3>What went wrong</h3><ul class="why">${data.by_status.map((s) =>
      `<li><span class="status-pill">${s.status}</span> <b>${plural(s.count, 'request')}</b>: ${esc(s.meaning)}</li>`).join('')}</ul>` : '';
    const clientBlock = data.by_client.length ? `<h3>Who was affected</h3><ul class="why">${data.by_client.map((c) =>
      `<li><b>${esc(hostLabel(c))}</b>${c.name ? ` <span class="muted">${esc(c.ip)}</span>` : ''}: ${plural(c.count, 'request')}</li>`).join('')}</ul>` : '';
    const rows = data.items.map((f) => {
      const what = apt
        ? `<span class="path" title="${esc(f.uri)}">${esc(f.uri)}</span>${f.cache && f.cache !== '-' ? `<span class="sub">cache: ${esc(f.cache)}</span>` : ''}`
        : `<b>${esc(f.repo)}</b><span class="sub" title="${esc(f.digest)}">layer ${esc(shortDigest(f.digest))}${f.took >= 1 ? `, gave up after ${f.took} s` : ''}</span>`;
      return `<tr>
        <td title="${esc(absTime(f.t))}">${ago(f.t)}</td>
        <td>${esc(hostLabel(f))}${f.ua ? `<span class="sub">${esc(f.ua)}</span>` : ''}</td>
        <td>${what}${ident === '*' ? `<span class="sub">${esc(sourceName(f.source))}</span>` : ''}</td>
        <td class="num"><span class="status-pill" title="${esc(f.meaning)}">${f.status}</span></td></tr>`;
    }).join('');
    const missing = counted > data.items.length
      ? `<p class="note warn-note">${data.items.length ? `Showing the ${plural(data.items.length, 'most recent request')} of ${counted.toLocaleString()}. The cache keeps the latest ${apt ? 'failures per mirror' : 'failures per registry'} (up to 300).`
        : `The details of ${plural(counted, 'failed request')} were not kept: they happened before the cache started recording them. New failures are listed here.`}</p>` : '';
    const needsToken = !!(state.data.capabilities && state.data.capabilities.token);
    let savedToken = '';
    try { savedToken = sessionStorage.getItem(TOKEN_KEY) || ''; } catch (e) { /* storage blocked */ }
    const clearBlock = canDelete() && (counted > 0 || data.items.length) ? `
      <div class="clear-errors">
        <button class="btn danger-outline" type="button" id="clear-open">Clear errors…</button>
        <div id="clear-form" hidden>
          <div class="warnbox">This forgets <b>every recorded failed request</b> for <b>${esc(scopeName)}</b>, whatever the period selected, and resets its failed-request count to 0. Cached files are not touched.</div>
          ${needsToken ? `<label class="field">Admin token<input type="password" id="clear-token" autocomplete="off" value="${esc(savedToken)}"></label>` : ''}
          <p class="error" id="clear-error" role="alert" hidden></p>
          <div class="dlg-actions">
            <button class="btn" type="button" id="clear-cancel">Cancel</button>
            <button class="btn danger" type="button" id="clear-go">Clear errors</button>
          </div>
        </div>
      </div>` : '';
    const dlg = showDialog('#info', 'info-title', `Failed requests: ${esc(scopeName)}`, `
      <p>${plural(counted, 'request')} failed ${esc(period)}. ${apt ? 'A request counts as failed when the mirror answers with a server error (5xx).'
        : 'A layer download counts as failed when the upstream registry answers with an error (4xx or 5xx) or the client gives up.'}</p>
      ${missing}${statusBlock}${clientBlock}
      ${rows ? `<h3>Requests</h3><div class="table-wrap"><table class="mini"><thead><tr><th>When</th><th>Client</th><th>${apt ? 'Path' : 'Image layer'}</th><th class="num">Status</th></tr></thead><tbody>${rows}</tbody></table></div>` : ''}
      ${clearBlock}`);
    if (clearBlock) {
      const open = $('#clear-open', dlg), form = $('#clear-form', dlg);
      open.addEventListener('click', () => { open.hidden = true; form.hidden = false; const tk = $('#clear-token', dlg); if (tk) tk.focus(); });
      $('#clear-cancel', dlg).addEventListener('click', () => { form.hidden = true; open.hidden = false; $('#clear-error', dlg).hidden = true; });
      $('#clear-go', dlg).addEventListener('click', () => submitClearFailures({ scope: apt ? 'apt' : 'docker', id: ident }, dlg, scopeName));
    }
  }

  // Forget the recorded failed requests of one registry or mirror. Guarded like a delete: the admin token is required when one is set.
  async function submitClearFailures(op, dlg, scopeName) {
    const err = $('#clear-error', dlg), go = $('#clear-go', dlg);
    err.hidden = true;
    go.disabled = true;
    go.textContent = 'Clearing…';
    const headers = { 'Content-Type': 'application/json', 'X-Registry-Cache': '1' };
    const tokenInput = $('#clear-token', dlg);
    if (tokenInput) {
      headers.Authorization = `Bearer ${tokenInput.value}`;
      try { sessionStorage.setItem(TOKEN_KEY, tokenInput.value); } catch (e) { /* storage blocked */ }
    }
    try {
      const res = await fetch('/api/failures/clear', { method: 'POST', headers, body: JSON.stringify(op) });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.error || `server answered ${res.status}`);
      state.data = body.snapshot;
      dlg.close();
      render();
      toast(`Cleared the errors for ${scopeName}`);
    } catch (e) {
      err.textContent = e.message || String(e);
      err.hidden = false;
      go.disabled = false;
      go.textContent = 'Clear errors';
      if (/token/i.test(err.textContent)) { try { sessionStorage.removeItem(TOKEN_KEY); } catch (x) { /* ignore */ } }
    }
  }

  // The layers of one image: what its manifest lists, how big each is, and whether it is on disk.
  async function openLayers(key) {
    const [regId, repoName, tagName] = key.split('|');
    let data;
    try {
      const q = new URLSearchParams({ registry: regId, repo: repoName, tag: tagName });
      const res = await fetch(`/api/layers?${q}`);
      data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || `server answered ${res.status}`);
    } catch (e) {
      toast(`Could not load the layers: ${e.message || e}`);
      return;
    }
    const reg = registries().find((r) => r.id === regId);
    const blocks = data.platforms.map((p) => {
      if (!p.manifest_cached) {
        return `<h3>${esc(p.platform)}</h3><p class="note warn-note">This platform's manifest is not cached, so its layers are not known. ${esc(reasonText(p.reason))}</p>`;
      }
      const max = Math.max(...p.items.map((i) => i.size || 0), 1);
      let n = 0;
      const hasSteps = p.items.some((i) => i.step);
      const rows = p.items.map((i) => {
        const label = i.kind === 'config' ? 'config' : String(++n);
        const status = i.disk != null ? '<span class="muted">on disk</span>'
          : `<span class="warn-text">not cached</span><span class="sub">${esc(reasonText(i.reason))}</span>`;
        return `<tr>
          <td class="num">${label}</td>
          <td><span class="digest" title="${esc(i.digest)}">${esc(shortDigest(i.digest))}</span></td>
          ${hasSteps ? `<td class="step hide-sm" title="${esc(i.step || '')}">${i.step ? esc(i.step) : (i.kind === 'config' ? '<span class="muted">image config</span>' : '')}</td>` : ''}
          <td class="num">${i.size != null ? `<span class="sizecell"><span class="bar"><i style="width:${((i.size || 0) / max) * 100}%"></i></span>${fmtBytes(i.size)}</span>` : 'unknown'}</td>
          <td>${status}</td></tr>`;
      }).join('');
      const partial = p.cached_size < p.size ? `, ${fmtBytes(p.cached_size)} cached` : '';
      return `<h3>${esc(p.platform)}</h3>
        <p>${plural(p.layer_count, 'layer')}, ${fmtBytes(p.size)} in total${partial}.</p>
        <div class="table-wrap"><table class="mini"><thead><tr><th class="num">#</th><th>Digest</th>${hasSteps ? '<th class="hide-sm">Built by</th>' : ''}<th class="num">Size</th><th>Status</th></tr></thead><tbody>${rows}</tbody></table></div>`;
    }).join('') || '<p class="muted">This image has no platforms to list.</p>';
    showDialog('#info', 'info-title', `Layers of ${esc(repoName)}:${esc(tagName)}`, `
      <p>${reg ? esc(reg.name) + '. ' : ''}Layers are listed from the bottom of the image up. Sizes are the compressed sizes the registry stores,
      so they add up to what is on disk. Layers shared with other images are stored once.</p>
      ${blocks}`);
  }

  /* ---- delete */
  function describeDelete(op) {
    if (op.scope === 'apt_all') {
      const ms = aptMirrors();
      const unlisted = (state.data.apt && state.data.apt.unlisted_bytes) || 0;
      return { title: 'Delete the entire apt cache?', bulk: true,
        warn: 'Clients download these files from the mirrors again the next time they need them. Downloads running right now may fail and need a retry.',
        what: 'the entire apt cache, for every mirror',
        lead: 'This removes <b>every package and index file</b> from <b>every apt mirror</b>.',
        facts: [`<b>${plural(ms.reduce((s, m) => s + m.pkg_count, 0), 'package')}</b> and <b>${plural(ms.reduce((s, m) => s + m.other_files, 0), 'index file')}</b> across <b>${plural(ms.length, 'mirror')}</b>, <b>${fmtBytes(aptBytes() + unlisted)}</b> freed.`,
          unlisted ? `This includes ${fmtBytes(unlisted)} cached for mirrors that are no longer in <code>APT_REPOSITORIES</code>.` : 'The mirror list and your settings are kept.',
          'Docker images are not touched.'] };
    }
    if (op.scope === 'apt_file' || op.scope === 'apt_mirror') {
      const m = aptMirrors().find((x) => x.id === op.mirror);
      const mname = m ? m.name : op.mirror;
      const warn = 'Clients download these files from the mirror again the next time they need them. Downloads running right now may fail and need a retry.';
      if (op.scope === 'apt_file') {
        const p = m && m.packages.find((x) => x.file === op.file);
        const label = p ? `${p.name} ${p.version}` : 'this package';
        return { title: `Delete ${esc(p ? p.name : 'this package')}?`, bulk: false, warn,
          lead: `This removes the cached copy of <b>${esc(label)}</b> (${esc(mname)}).`,
          facts: [`<b>${fmtBytes(p ? p.size : 0)}</b> is freed.`, 'Other packages are not touched.'] };
      }
      return { title: `Delete everything cached for ${esc(mname)}?`, bulk: true, warn,
        what: `every package and index file cached for ${esc(mname)}`,
        lead: `This removes <b>every package and index file</b> cached for <b>${esc(mname)}</b>.`,
        facts: [`<b>${plural(m ? m.pkg_count : 0, 'package')}</b> and <b>${plural(m ? m.other_files : 0, 'index file')}</b>, <b>${fmtBytes(m ? m.disk_bytes : 0)}</b> freed.`,
          'Other mirrors and the registries are not touched.'] };
    }
    const regs = registries();
    const reg = regs.find((r) => r.id === op.registry);
    const note = 'Layers that other cached images also use are kept.';
    if (op.scope === 'tag') {
      const { tag } = findTag(op.registry, op.repo, op.tag);
      return { title: `Delete ${esc(op.repo)}:${esc(op.tag)}?`, bulk: false,
        lead: `This removes the tag <b>${esc(op.tag)}</b> of <b>${esc(op.repo)}</b> (${esc(reg ? reg.name : op.registry)}) from the cache.`,
        facts: [`Up to <b>${fmtBytes(tag ? tag.size : 0)}</b> is freed.`, note] };
    }
    if (op.scope === 'repo') {
      const repo = reg && reg.repos.find((r) => r.name === op.repo);
      return { title: `Delete ${esc(op.repo)}?`, bulk: false,
        lead: `This removes <b>${esc(op.repo)}</b> (${esc(reg ? reg.name : op.registry)}) and all of its tags from the cache.`,
        facts: [`<b>${plural(repo ? repo.tags.length : 0, 'tag')}</b>, up to <b>${fmtBytes(repo ? repo.size : 0)}</b> freed.`, note] };
    }
    if (op.scope === 'registry') {
      return { title: `Delete everything cached for ${esc(reg ? reg.name : op.registry)}?`, bulk: true,
        what: `every image cached for ${esc(reg ? reg.name : op.registry)}`,
        lead: `This removes <b>every image</b> cached for <b>${esc(reg ? reg.name : op.registry)}</b>.`,
        facts: [`<b>${plural(reg ? reg.repo_count : 0, 'image')}</b> and <b>${plural(reg ? reg.tag_count : 0, 'tag')}</b>, <b>${fmtBytes(reg ? reg.disk_bytes : 0)}</b> freed.`,
          'Other registries are not touched.'] };
    }
    const imgs = regs.reduce((s, r) => s + r.repo_count, 0);
    const tags = regs.reduce((s, r) => s + r.tag_count, 0);
    const bytes = regs.reduce((s, r) => s + r.disk_bytes, 0);
    return { title: 'Delete the entire docker cache?', bulk: true, what: 'the entire docker cache, for every registry',
      lead: 'This removes <b>every image</b> from <b>every registry</b>.',
      facts: [`<b>${plural(imgs, 'image')}</b> and <b>${plural(tags, 'tag')}</b> across <b>${plural(regs.length, 'registry')}</b>, <b>${fmtBytes(bytes)}</b> freed.`,
        'The registry list and your settings are kept.', 'The apt cache is not touched.'] };
  }

  function openConfirm(op) {
    const d = describeDelete(op);
    const needsToken = !!(state.data.capabilities && state.data.capabilities.token);
    let saved = '';
    try { saved = sessionStorage.getItem(TOKEN_KEY) || ''; } catch (e) { /* storage blocked */ }
    const dlg = $('#confirm');
    dlg.innerHTML = `
      <div class="dlg-head warn"><h2 id="confirm-title">${ICON_WARN}${d.title}</h2></div>
      <div class="dlg-body">
        <p class="lead">${d.lead}</p>
        <ul class="facts">${d.facts.map((f) => `<li>${f}</li>`).join('')}</ul>
        <div class="warnbox"><b>This cannot be undone.</b> ${d.warn || `Clients will fetch these images from the upstream registry again the next
        time they pull, which counts against its rate limits. Pulls running right now may fail and need a retry.`}</div>
        ${d.bulk ? `<label class="check"><input type="checkbox" id="understand"><span>I understand that this deletes ${d.what}.</span></label>` : ''}
        ${needsToken ? `<label class="field">Admin token<input type="password" id="token" autocomplete="off" value="${esc(saved)}"></label>` : ''}
        <p class="error" id="del-error" role="alert" hidden></p>
        <div class="dlg-actions">
          <button class="btn" type="button" id="cancel-delete" autofocus>Cancel</button>
          <button class="btn danger" type="button" id="do-delete" ${d.bulk ? 'disabled' : ''}>Delete</button>
        </div>
      </div>`;
    const go = $('#do-delete', dlg);
    const box = $('#understand', dlg);
    if (box) box.addEventListener('change', () => { go.disabled = !box.checked; });
    $('#cancel-delete', dlg).addEventListener('click', () => dlg.close());
    go.addEventListener('click', () => submitDelete(op, dlg, go));
    dlg.showModal();
  }

  async function submitDelete(op, dlg, go) {
    const err = $('#del-error', dlg);
    err.hidden = true;
    go.disabled = true;
    go.textContent = 'Deleting…';
    const headers = { 'Content-Type': 'application/json', 'X-Registry-Cache': '1' };
    const tokenInput = $('#token', dlg);
    if (tokenInput) {
      headers.Authorization = `Bearer ${tokenInput.value}`;
      try { sessionStorage.setItem(TOKEN_KEY, tokenInput.value); } catch (e) { /* storage blocked */ }
    }
    try {
      const res = await fetch('/api/delete', { method: 'POST', headers, body: JSON.stringify(op) });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.error || `server answered ${res.status}`);
      state.data = body.snapshot;
      state.open = new Set([...state.open].filter((k) => {
        const [r, ...rest] = k.split('/');
        return registries().some((g) => g.id === r && g.repos.some((p) => p.name === rest.join('/')));
      }));
      dlg.close();
      render();
      const freed = fmtBytes(body.result.freed_bytes);
      const what = op.scope === 'apt_file' ? 'the package' : op.scope === 'apt_mirror' ? 'that mirror'
        : op.scope === 'apt_all' ? 'the entire apt cache'
          : op.scope === 'tag' ? `${op.repo}:${op.tag}` : op.scope === 'repo' ? op.repo
            : op.scope === 'registry' ? 'that registry' : 'the entire docker cache';
      toast(`Deleted ${what}, freed ${freed}`);
    } catch (e) {
      err.textContent = e.message || String(e);
      err.hidden = false;
      go.disabled = false;
      go.textContent = 'Delete';
      if (/token/i.test(err.textContent)) { try { sessionStorage.removeItem(TOKEN_KEY); } catch (x) { /* ignore */ } }
    }
  }

  /* -------------------------------------------------------------- events */
  function reveal(key) {
    state.open.add(key);
    state.q = '';
    $('#q').value = '';
    render();
    const row = document.querySelector(`[data-row="${CSS.escape(key)}"]`);
    if (row) {
      row.scrollIntoView({ block: 'center', behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
      row.classList.add('flash');
    }
  }

  document.addEventListener('click', (e) => {
    const t = e.target.closest('[data-tab],[data-dev-save],[data-dev-clear],[data-dev-add],[data-reg],[data-toggle],[data-sort],[data-copy],[data-seg],[data-apt-seg],[data-action],[data-hosts],[data-apt-hosts],[data-layers],[data-failures],[data-del-scope],[data-range]');
    if (!t) return;
    if (t.dataset.tab) { setTab(t.dataset.tab); return; }
    if (t.dataset.devSave !== undefined || t.dataset.devClear !== undefined || t.dataset.devAdd !== undefined) { deviceClick(t); return; }
    if (t.dataset.reg !== undefined) { state.reg = t.dataset.reg; render(); }
    else if (t.dataset.toggle !== undefined) {
      const k = t.dataset.toggle;
      state.open.has(k) ? state.open.delete(k) : state.open.add(k);
      renderTable();
    } else if (t.dataset.sort) {
      const key = t.dataset.sort;
      state.sort = state.sort.key === key
        ? { key, dir: state.sort.dir === 'asc' ? 'desc' : 'asc' }
        : { key, dir: key === 'name' ? 'asc' : 'desc' };
      renderTable();
    } else if (t.dataset.copy) copyText(t.dataset.copy);
    else if (t.dataset.seg) reveal(t.dataset.seg);
    else if (t.dataset.aptSeg) revealApt(t.dataset.aptSeg);
    else if (t.dataset.range) {
      state.range = t.dataset.range;
      try { localStorage.setItem(RANGE_KEY, state.range); } catch (err) { /* storage blocked */ }
      renderStats();
    } else if (t.dataset.hosts) openHosts(t.dataset.hosts);
    else if (t.dataset.aptHosts) openAptHosts(t.dataset.aptHosts);
    else if (t.dataset.layers) openLayers(t.dataset.layers);
    else if (t.dataset.failures) openFailures();
    else if (t.dataset.delScope) {
      const sc = t.dataset.delScope;
      openConfirm(sc.startsWith('apt_')
        ? { scope: sc, mirror: t.dataset.delReg, file: t.dataset.delRepo || undefined }
        : { scope: sc, registry: t.dataset.delReg, repo: t.dataset.delRepo || undefined, tag: t.dataset.delTag || undefined });
    } else if (t.dataset.action === 'connect') openConnect();
    else if (t.dataset.action === 'close') t.closest('dialog').close();
  });

  // Caption under the strip follows hover and keyboard focus.
  function strip(e) {
    const seg = e.target.closest && e.target.closest('.seg');
    const cap = $('#cap');
    if (!cap) return;
    cap.innerHTML = seg
      ? `<b>${esc(seg.dataset.label)}</b>, ${fmtBytes(Number(seg.dataset.size))}`
      : cap.dataset.default || '';
  }
  document.addEventListener('mouseover', strip);
  document.addEventListener('focusin', strip);
  document.addEventListener('mouseout', (e) => { if (e.target.closest && e.target.closest('.seg')) strip({ target: document.body }); });

  document.querySelectorAll('dialog').forEach((dlg) => {
    dlg.addEventListener('click', (e) => { if (e.target === dlg) dlg.close(); });
  });
  $('#q').addEventListener('input', (e) => { state.q = e.target.value; renderTable(); });
  $('#refresh').addEventListener('click', () => load(true));
  $('#connect').addEventListener('click', openConnect);
  $('#devices').addEventListener('input', (e) => {
    if (e.target.id === 'dev-q') { state.devQ = e.target.value; renderDevices(); }
  });
  $('#devices').addEventListener('keydown', (e) => {
    if (e.key !== 'Enter') return;
    if (e.target.dataset.devInput) saveDevice(e.target.dataset.devInput, e.target.value.trim());
    else if (e.target.id === 'dev-add-ip' || e.target.id === 'dev-add-name') deviceClick({ dataset: { devAdd: '' } });
  });
  $('#tabs').addEventListener('keydown', (e) => {
    const order = tabOrder();
    const at = Math.max(0, order.indexOf(state.tab));
    let next = null;
    if (e.key === 'ArrowRight') next = order[(at + 1) % order.length];
    else if (e.key === 'ArrowLeft') next = order[(at + order.length - 1) % order.length];
    else if (e.key === 'Home') next = order[0];
    else if (e.key === 'End') next = order[order.length - 1];
    if (!next) return;
    e.preventDefault();
    setTab(next);
    $(`#tab-${next}`).focus();
  });
  $('#bulk').addEventListener('click', () => {
    const am = aptMirror();
    if (am) openConfirm(am.all ? { scope: 'apt_all' } : { scope: 'apt_mirror', mirror: am.id });
    else if (state.reg === 'all') openConfirm({ scope: 'all' });
    else openConfirm({ scope: 'registry', registry: state.reg });
  });
  $('#theme').addEventListener('click', () => applyTheme(root.dataset.theme === 'dark' ? 'light' : 'dark', true));

  // Follow the operating system until the person makes an explicit choice.
  if (window.matchMedia) {
    matchMedia('(prefers-color-scheme: dark)').addEventListener('change', (e) => {
      if (!storedTheme()) applyTheme(e.matches ? 'dark' : 'light', false);
    });
  }

  document.addEventListener('visibilitychange', () => { if (!document.hidden) load(false); });
  setInterval(() => { if (!document.hidden && !$('dialog[open]')) load(false); }, POLL_MS);
  setInterval(renderFoot, 10000);

  applyTheme(root.dataset.theme, false);
  render();
  load(false);
})();
