// Finder: Vollbild-Raster über einen Ordner oder Stapel — virtualisiert (nur
// sichtbare Kacheln im DOM) und seitenweise geladen, damit auch Ordner mit
// 5.000+ Dateien flüssig bleiben. „Auswählen“ → Sammelentscheidung (EIN
// Rückgängig-Schritt), Tippen auf eine Datei → Quick Look zum Durchblättern.

import * as api from './api.js';
import { ACT_UI, actionsFor, confirmDelete, decide, icloudAsOf, icloudHint, icloudLabel, noteSheet, showError } from './actions.js';
import { kindLabel } from './card.js';
import * as f from './fmt.js';
import { I, kindIcon } from './icons.js';
import { pauseAll, videoBox } from './media.js';
import { ACTION, errorText } from './text.js';
import { announce, clear, h, overlay, reducedMotion, spinner, toast, vibrate } from './ui.js';

const PAGE = 120;
const PAGE_ALL = 500;
const MAX_SELECT = 10000;
const PAD = 16;
const GAP = 8;
const MIN_TILE = 104;
const LABEL_H = 50;
const SORTS = [['size', 'Größe'], ['name', 'Name'], ['date', 'Datum']];
const GLYPH = { keep: I.check, delete: I.x, archive: I.up, private: I.lock, later: I.down, mixed: '' };
const EFFECTIVE = ['keep', 'delete', 'archive', 'private'];

function ext(name) {
  if (!name || !name.includes('.')) return '';
  return name.split('.').pop().toUpperCase().slice(0, 5);
}

/** Zustand eines Eintrags für das Abzeichen: keep/delete/archive/later/mixed oder null. */
export function stateOf(it) {
  if (!it) return null;
  if (it.own && it.own.action === 'later') return 'later';
  if (it.type === 'folder') {
    if (it.own && EFFECTIVE.includes(it.own.action)) return it.own.action;
    if (EFFECTIVE.includes(it.status)) return it.status;
    return it.status === 'mixed' ? 'mixed' : null;
  }
  return it.effective ? it.effective.action : null;
}

const inheritedOf = (it) => !!(it && it.effective && it.effective.inherited && !(it.own && it.own.action));

/** Lokale Nachführung nach einer Entscheidung (Server hat sie schon gespeichert). */
function markLocal(it, action, user) {
  const now = new Date().toISOString();
  if (action === 'reset') { it.own = null; return; }
  it.own = { ...(it.own || {}), action, by: user, at: now };
  if (EFFECTIVE.includes(action)) {
    it.effective = { action, type: it.type, from_path: it.path, inherited: false };
    if (it.type === 'folder') it.status = action;
  }
}

/**
 * Finder öffnen. `start`: { type: 'folder'|'pile', root, path, kind?, title }.
 * opts.onClose(changed, { split }) — nach dem Schließen (z. B. Kartenstapel neu laden).
 * opts.onSplit() — optional: „Als Karten durchgehen“ (alter Weg).
 */
export function openFinder(ctx, start, opts = {}) {
  const stack = [{ ...start }];
  let loc = stack[0];
  let st;
  let changed = false;
  let selecting = false;
  const sel = new Map(); // key → item
  const tiles = new Map(); // index → element
  let cols = 3;
  let tile = 110;
  let rowH = tile + LABEL_H;
  let raf = 0;
  let ql = null;
  let splitRequested = false;
  // gleiche Reihenfolge und Farben wie das Dock; „oben“ ist je Wurzel Archiv oder Privat
  const ACTS = actionsFor(ctx, start.root).map((a) => ({ a, ...ACT_UI[a] }));

  const ov = overlay({ label: 'Finder', cls: 'fd', onKey, onClose: () => { pauseAll(ov.el); opts.onClose && opts.onClose(changed, { split: splitRequested }); } });

  // ── Gerüst ───────────────────────────────────────────────────────────
  const backBtn = h('button', { type: 'button', class: 'icon-btn fd-back', 'aria-label': 'Zurück', html: I.back, onclick: back });
  const titleEl = h('h2', { class: 'fd-title' });
  const subEl = h('p', { class: 'fd-sub' });
  const undoBtn = h('button', { type: 'button', class: 'icon-btn fd-undo', 'aria-label': 'Rückgängig (Taste Z)', html: I.undo, onclick: () => undo() });
  const selBtn = h('button', { type: 'button', class: 'fd-selbtn', 'aria-pressed': 'false', onclick: () => setSelecting(!selecting) }, 'Auswählen');
  const sortBtns = SORTS.map(([id, label]) => h('button', { type: 'button', class: 'fd-sort-btn', 'aria-pressed': 'false', dataset: { sort: id }, onclick: () => setSort(id) }, label));
  const countEl = h('p', { class: 'fd-count' });
  const splitLink = opts.onSplit
    ? h('button', { type: 'button', class: 'link-btn fd-cards', onclick: () => { splitRequested = true; ov.close(); opts.onSplit(); } }, h('span', { html: I.tabCards }), 'Als Karten')
    : null;
  const head = h('header', { class: 'fd-head' },
    h('div', { class: 'fd-row' }, backBtn, h('div', { class: 'fd-titles' }, titleEl, subEl), undoBtn, selBtn),
    h('div', { class: 'fd-tools' },
      h('div', { class: 'fd-sort', role: 'group', 'aria-label': 'Sortieren nach' }, sortBtns),
      countEl, splitLink));
  const grid = h('div', { class: 'fd-grid', role: 'group', 'aria-label': 'Inhalt' });
  const scroll = h('div', { class: 'fd-scroll' }, grid);
  const selCount = h('p', { class: 'fd-selcount', 'aria-live': 'polite' });
  const allBtn = h('button', { type: 'button', class: 'link-btn', onclick: toggleAll }, 'Alle');
  const barBtns = ACTS.map((x) => h('button', {
    type: 'button', class: `bact ${x.cls}`, disabled: true, onclick: () => runBatch(x.a),
    'aria-label': `${ACTION[x.a].long || ACTION[x.a].label}${x.sub ? ` – ${x.sub}` : ''}: Auswahl`,
  }, h('span', { class: 'bact-b', html: x.ico }), h('span', { class: 'bact-l' }, x.text), x.sub ? h('span', { class: 'act-sub' }, x.sub) : null));
  const bar = h('footer', { class: 'fd-bar', hidden: true },
    h('div', { class: 'fd-bar-row' }, selCount, allBtn),
    h('div', { class: 'fd-bar-acts' }, barBtns));
  ov.el.append(head, scroll, bar);

  grid.addEventListener('click', onTileClick);
  scroll.addEventListener('scroll', () => schedule(), { passive: true });
  const ro = new ResizeObserver(() => layout());
  ro.observe(scroll);

  show(loc);

  // ── Ort wechseln ─────────────────────────────────────────────────────
  function show(next, keepScroll = 0) {
    loc = next;
    st = { items: [], loaded: new Set(), pending: new Map(), total: 0, foldersTotal: 0, filesTotal: 0, sort: loc.sort || 'size', gen: (st ? st.gen : 0) + 1, meta: null };
    sel.clear();
    setSelecting(false);
    for (const el of tiles.values()) el.remove();
    tiles.clear();
    grid.querySelectorAll('.loading, .empty').forEach((x) => x.remove());
    grid.style.setProperty('height', '0px');
    titleEl.textContent = loc.title || '';
    subEl.textContent = '';
    countEl.textContent = '';
    backBtn.setAttribute('aria-label', stack.length > 1 ? 'Zurück zum übergeordneten Ordner' : 'Finder schließen');
    backBtn.innerHTML = stack.length > 1 ? I.back : I.close;
    for (const b of sortBtns) b.setAttribute('aria-pressed', b.dataset.sort === st.sort ? 'true' : 'false');
    syncUndo();
    const holder = spinner('Inhalt wird geladen …');
    scroll.appendChild(holder);
    fetchPage(0).then(() => {
      holder.remove();
      renderHead();
      layout();
      scroll.scrollTop = keepScroll;
      schedule();
      if (!st.total) scroll.appendChild(h('div', { class: 'empty fd-empty' }, h('div', { class: 'empty-ico', html: I.folder }), h('p', { class: 'empty-title' }, 'Hier ist nichts drin.')));
    }).catch((e) => {
      holder.remove();
      scroll.appendChild(h('div', { class: 'empty fd-empty' }, h('p', { class: 'empty-title' }, 'Inhalt konnte nicht geladen werden.'), h('p', { class: 'empty-text' }, errorText(e))));
    });
  }

  function renderHead() {
    const m = st.meta;
    if (!m) return;
    titleEl.textContent = loc.type === 'pile' ? m.title : (m.title || loc.title);
    const segs = m.path ? m.path.split('/') : [];
    if (loc.type === 'pile') {
      // Titel nennt schon die Anzahl („12 Videos“) – hier nur der Ort
      subEl.textContent = `Stapel in ${segs.length ? segs[segs.length - 1] : m.root_label}`;
      subEl.title = [m.root_label, ...segs].join(' › ');
      countEl.textContent = '';
    } else {
      const dir = segs.slice(0, -1);
      const shown = dir.length > 2 ? ['…', ...dir.slice(-2)] : dir;
      subEl.textContent = [m.root_label, ...shown].join(' › ');
      subEl.title = [m.root_label, ...dir].join(' › ');
      const parts = [];
      if (st.foldersTotal) parts.push(`${f.num(st.foldersTotal)} Ordner`);
      if (st.filesTotal || !st.foldersTotal) parts.push(f.files(st.filesTotal));
      countEl.textContent = parts.join(' · ');
    }
  }

  function back() {
    if (ql) return;
    if (selecting) { setSelecting(false); return; }
    if (stack.length > 1) {
      stack.pop();
      const prev = stack[stack.length - 1];
      show(prev, prev.scroll || 0);
      return;
    }
    ov.close();
  }

  function enter(it) {
    loc.scroll = scroll.scrollTop;
    loc.sort = st.sort;
    const next = { type: 'folder', root: loc.root, path: it.path, title: it.name, sort: st.sort };
    stack.push(next);
    show(next);
  }

  function setSort(id) {
    if (id === st.sort) return;
    loc.sort = id;
    show({ ...loc, sort: id });
    stack[stack.length - 1] = loc;
  }

  // ── Daten ────────────────────────────────────────────────────────────
  function params(offset, limit) {
    return { view: 'finder', type: loc.type, root: loc.root, path: loc.path, kind: loc.kind || undefined, sort: st.sort, offset, limit };
  }

  function take(res, offset) {
    st.total = res.total;
    st.foldersTotal = res.folders_total;
    st.filesTotal = res.files_total;
    st.meta = res;
    res.items.forEach((it, i) => { st.items[offset + i] = it; });
  }

  function fetchPage(p, force = false) {
    if (!force && st.loaded.has(p)) return Promise.resolve();
    if (st.pending.has(p)) return st.pending.get(p);
    const gen = st.gen;
    const pr = api.get(`${api.coll(ctx.s)}/contents`, params(p * PAGE, PAGE))
      .then((res) => {
        if (gen !== st.gen) return;
        take(res, p * PAGE);
        st.loaded.add(p);
      })
      .finally(() => { if (gen === st.gen) st.pending.delete(p); });
    st.pending.set(p, pr);
    return pr;
  }

  async function ensure(i) {
    if (!st.items[i]) await fetchPage(Math.floor(i / PAGE));
    return st.items[i];
  }

  async function loadAll() {
    const gen = st.gen;
    for (let off = 0; off < st.total; off += PAGE_ALL) {
      let missing = false;
      for (let i = off; i < Math.min(st.total, off + PAGE_ALL); i++) if (!st.items[i]) { missing = true; break; }
      if (!missing) continue;
      const res = await api.get(`${api.coll(ctx.s)}/contents`, params(off, PAGE_ALL));
      if (gen !== st.gen) return false;
      take(res, off);
    }
    for (let p = 0; p * PAGE < st.total; p++) st.loaded.add(p);
    return true;
  }

  async function reloadLoaded() {
    const pages = [...st.loaded];
    st.loaded.clear();
    try {
      await Promise.all(pages.map((p) => fetchPage(p, true)));
    } catch (e) {
      showError(ctx, e);
    }
    renderHead();
    layout();
  }

  // ── Raster (virtualisiert) ───────────────────────────────────────────
  function layout() {
    const W = scroll.clientWidth;
    if (!W) return;
    const inner = W - 2 * PAD;
    cols = Math.max(3, Math.min(8, Math.floor((inner + GAP) / (MIN_TILE + GAP))));
    tile = Math.floor((inner - GAP * (cols - 1)) / cols);
    rowH = tile + LABEL_H;
    const rows = Math.ceil(st.total / cols);
    grid.style.setProperty('--tile', `${tile}px`);
    grid.style.setProperty('height', `${rows * rowH + PAD * 2}px`);
    for (const el of tiles.values()) el.remove();
    tiles.clear();
    paint();
  }

  function schedule() {
    if (!raf) raf = requestAnimationFrame(() => { raf = 0; paint(); });
  }

  function paint() {
    if (!st.total) return;
    const y0 = scroll.scrollTop;
    const H = scroll.clientHeight || 600;
    const rows = Math.ceil(st.total / cols);
    const r0 = Math.max(0, Math.floor((y0 - PAD) / rowH) - 2);
    const r1 = Math.min(rows - 1, Math.ceil((y0 + H) / rowH) + 2);
    const i0 = r0 * cols;
    const i1 = Math.min(st.total - 1, (r1 + 1) * cols - 1);
    for (const [i, el] of tiles) {
      if (i < i0 || i > i1) { el.remove(); tiles.delete(i); }
    }
    const want = new Set();
    for (let i = i0; i <= i1; i++) {
      const it = st.items[i];
      let el = tiles.get(i);
      if (el && el._it !== it) { el.remove(); tiles.delete(i); el = null; }
      if (!el) {
        el = it ? tileFor(it, i) : h('div', { class: 'ft ft-skel', 'aria-hidden': 'true' }, h('span', { class: 'ft-thumb' }));
        el._it = it;
        const r = Math.floor(i / cols);
        const c = i % cols;
        el.style.setProperty('transform', `translate3d(${PAD + c * (tile + GAP)}px, ${PAD + r * rowH}px, 0)`);
        grid.appendChild(el);
        tiles.set(i, el);
      }
      if (!it) want.add(Math.floor(i / PAGE));
    }
    for (const p of want) fetchPage(p).then(schedule, () => {});
  }

  function keyOf(it) { return `${it.type}|${it.path}`; }

  function metaOf(it) {
    if (it.type === 'folder') return it.empty ? 'leer' : [st.sort === 'date' && it.m ? f.date(it.m) : f.bytes(it.b), it.icloud_n ? `☁ ${f.num(it.icloud_n)}` : null].filter(Boolean).join(' · ');
    return st.sort === 'date' ? f.date(it.m) : f.bytes(it.s);
  }

  function ariaOf(it) {
    const s = stateOf(it);
    const what = it.type === 'folder' ? `Ordner ${it.name}, ${it.empty ? 'leer' : f.files(it.n)}` : `${it.name}, ${f.bytes(it.s)}`;
    const state = s && s !== 'mixed' ? `, ${ACTION[s].label}${inheritedOf(it) ? ' (geerbt)' : ''}` : s === 'mixed' ? ', teilweise entschieden' : '';
    const icl = icloudLabel(it);
    return what + state + (icl ? `, ${icl}` : '') + (it.nas_only ? ', nur auf dem NAS' : '');
  }

  function thumbOf(it) {
    if (it.type === 'folder') {
      const pv = (it.previews || []).filter(Boolean).slice(0, 4);
      return h('span', { class: 'ft-thumb ft-folder' },
        pv.length ? h('span', { class: `ft-mini m${pv.length >= 4 ? 4 : pv.length === 3 ? 2 : pv.length}` },
          pv.slice(0, pv.length === 3 ? 2 : 4).map((id) => h('img', { src: api.previewUrl(ctx.s, id), alt: '', loading: 'lazy', decoding: 'async', draggable: 'false' }))) : null,
        h('span', { class: 'ft-fico', html: I.folder }),
        h('span', { class: 'ft-count' }, it.empty ? 'leer' : f.num(it.n)));
    }
    if (it.preview) {
      const im = h('img', { class: 'ft-img', src: api.previewUrl(ctx.s, it.preview), alt: '', loading: 'lazy', decoding: 'async', draggable: 'false' });
      im.addEventListener('error', () => im.classList.add('pv-missing'), { once: true });
      return h('span', { class: `ft-thumb k-${it.kind}` }, im,
        it.kind === 'video' ? h('span', { class: `ft-play${it.clip ? ' has-clip' : ''}`, html: I.play }) : null,
        where(it));
    }
    if (it.text) return h('span', { class: 'ft-thumb ft-paper' }, h('span', null, it.text), where(it));
    return h('span', { class: `ft-thumb ft-poster k-${it.kind}` },
      h('span', { class: 'ft-ext' }, ext(it.name) || kindLabel(ctx, it.kind, 1)),
      h('span', { class: 'ft-kico', html: kindIcon(it.kind) }), where(it));
  }

  /** Kleines Abzeichen unten rechts: iCloud / geteiltes Album / nur NAS. */
  function where(it) {
    if (it.nas_only) return h('span', { class: 'ft-where nas', title: 'Nur auf dem NAS', html: I.lock });
    if (it.icloud) return h('span', { class: `ft-where${it.icloud === 2 ? ' shared' : ''}`, title: `${icloudLabel(it)} ${icloudAsOf(ctx)}`.trim(), html: I.cloud });
    return null;
  }

  function tileFor(it, i) {
    const s = stateOf(it);
    return h('button', {
      type: 'button',
      class: `ft ft-${it.type}${sel.has(keyOf(it)) ? ' is-sel' : ''}`,
      dataset: { i: String(i) },
      'aria-label': ariaOf(it),
      'aria-pressed': selecting ? (sel.has(keyOf(it)) ? 'true' : 'false') : null,
    },
    thumbOf(it),
    s ? h('span', { class: `ft-badge b-${s}${inheritedOf(it) ? ' inh' : ''}`, html: GLYPH[s] }) : null,
    h('span', { class: 'ft-check', 'aria-hidden': 'true', html: I.check }),
    h('span', { class: 'ft-name' }, it.name),
    h('span', { class: 'ft-meta' }, metaOf(it)));
  }

  function repaintTile(i) {
    const el = tiles.get(i);
    if (!el) return;
    el.remove();
    tiles.delete(i);
    schedule();
  }

  function onTileClick(e) {
    const el = e.target.closest('.ft');
    if (!el || !el.dataset.i) return;
    const i = Number(el.dataset.i);
    const it = st.items[i];
    if (!it) return;
    if (selecting) { toggle(it, el); return; }
    if (it.type === 'folder') { enter(it); return; }
    openQuickLook(i);
  }

  // ── Auswahl ──────────────────────────────────────────────────────────
  function setSelecting(on) {
    selecting = on;
    if (!on) sel.clear();
    ov.el.classList.toggle('selecting', on);
    selBtn.textContent = on ? 'Fertig' : 'Auswählen';
    selBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
    bar.hidden = !on;
    for (const el of tiles.values()) {
      el.classList.remove('is-sel');
      if (el.classList.contains('ft-skel')) continue;
      if (on) el.setAttribute('aria-pressed', 'false'); else el.removeAttribute('aria-pressed');
    }
    syncBar();
  }

  function toggle(it, el) {
    const k = keyOf(it);
    if (sel.has(k)) sel.delete(k); else sel.set(k, it);
    if (el) {
      el.classList.toggle('is-sel', sel.has(k));
      el.setAttribute('aria-pressed', sel.has(k) ? 'true' : 'false');
    }
    vibrate(5);
    syncBar();
  }

  async function toggleAll() {
    if (sel.size && sel.size >= Math.min(st.total, MAX_SELECT)) {
      sel.clear();
      for (const el of tiles.values()) { el.classList.remove('is-sel'); if (!el.classList.contains('ft-skel')) el.setAttribute('aria-pressed', 'false'); }
      syncBar();
      return;
    }
    if (st.total > MAX_SELECT) { toast(`Zu viele für eine Auswahl (${f.num(st.total)}). Entscheide lieber den ganzen Ordner.`); return; }
    allBtn.disabled = true;
    allBtn.textContent = 'Lädt …';
    try {
      if (!(await loadAll())) return;
      for (let i = 0; i < st.total; i++) { const it = st.items[i]; if (it) sel.set(keyOf(it), it); }
      for (const el of tiles.values()) { if (!el.classList.contains('ft-skel')) { el.classList.add('is-sel'); el.setAttribute('aria-pressed', 'true'); } }
      schedule();
    } catch (e) {
      showError(ctx, e);
    } finally {
      allBtn.disabled = false;
      syncBar();
    }
  }

  function syncBar() {
    const n = sel.size;
    selCount.textContent = n ? `${f.num(n)} ausgewählt` : 'Tippe Einträge an';
    allBtn.textContent = n && n >= Math.min(st.total, MAX_SELECT) ? 'Keine' : 'Alle';
    for (const b of barBtns) b.disabled = !n;
  }

  function syncUndo() {
    undoBtn.disabled = !ctx.undoDepth;
  }

  async function runBatch(action, confirmed = false) {
    const list = [...sel.values()];
    if (!list.length) return;
    const items = list.map((it) => ({ type: it.type, root: loc.root, path: it.path }));
    for (const b of barBtns) b.disabled = true;
    if (!confirmed) icloudHint(ctx, list, action);
    try {
      const body = { items, action };
      if (confirmed) body.confirmed = true;
      const res = await api.post(`${api.coll(ctx.s)}/decide-batch`, body);
      ctx.setProgress(res.progress);
      ctx.setUndo(res.undo_depth);
      if (res.new) ctx.onNew(res.new);
      const done = new Set(res.keys || []);
      for (const it of list) {
        if (done.has(`${loc.root}|${it.path}|${it.type}|`)) markLocal(it, action, ctx.me && ctx.me.user);
      }
      changed = true;
      setSelecting(false);
      for (const el of tiles.values()) el.remove();
      tiles.clear();
      paint();
      syncUndo();
      vibrate(10);
      const msg = `${f.num(res.count)} ${res.count === 1 ? 'Eintrag' : 'Einträge'}: ${ACTION[action].done}`;
      toast(msg, { action: 'Rückgängig', onAction: () => undo() });
      announce(msg);
    } catch (e) {
      syncBar();
      if (e.status === 409 && e.code === 'confirm_required') {
        const ok = await confirmDelete({ name: `${f.num(list.length)} ausgewählte Einträge`, n: e.data.n, b: e.data.b });
        if (ok) await runBatch(action, true);
        return;
      }
      if (e.code === 'gone') { toast('Davon ist nichts mehr im Bestand.'); reloadLoaded(); return; }
      showError(ctx, e, () => runBatch(action, confirmed));
    }
  }

  async function undo() {
    if (!ctx.undoDepth) { toast('Nichts mehr rückgängig zu machen.'); return; }
    await ctx.undo();
    changed = true;
    syncUndo();
    await reloadLoaded();
    if (ql) ql.refresh();
  }

  // ── Tastatur ─────────────────────────────────────────────────────────
  function onKey(e) {
    if (e.key === 'Escape') { back(); return true; }
    if (e.key === 'z' || e.key === 'Z') { undo(); return true; }
    if (e.key === 'Backspace' && stack.length > 1) { back(); return true; }
    return false;
  }

  // ── Quick Look ───────────────────────────────────────────────────────
  function openQuickLook(start) {
    let i = start;
    let busy = false;
    const first = () => st.foldersTotal;
    const last = () => st.total - 1;
    const q = overlay({ label: 'Vorschau', cls: 'ql', onKey: qlKey, onClose: () => { pauseAll(q.el); ql = null; scrollTo(i); } });
    const counter = h('p', { class: 'ql-count', 'aria-live': 'polite' });
    const closeBtn = h('button', { type: 'button', class: 'icon-btn ql-close', 'aria-label': 'Vorschau schließen', html: I.close, onclick: () => q.close() });
    const prevBtn = h('button', { type: 'button', class: 'ql-nav ql-prev', 'aria-label': 'Vorherige (←)', html: I.back, onclick: () => go(-1) });
    const nextBtn = h('button', { type: 'button', class: 'ql-nav ql-next', 'aria-label': 'Nächste (→)', html: I.chevR, onclick: () => go(1) });
    const track = h('div', { class: 'ql-track' });
    const stage = h('div', { class: 'ql-stage' }, track, prevBtn, nextBtn);
    const info = h('div', { class: 'ql-info' });
    q.el.append(h('div', { class: 'ql-head' }, closeBtn, counter), stage, info);
    ql = { refresh: () => render() };
    render();
    attachSwipe();

    function slideFor(k) {
      const box = h('div', { class: 'ql-slide' });
      if (k < first() || k > last()) return box;
      const it = st.items[k];
      if (!it) {
        box.appendChild(spinner());
        ensure(k).then(() => { if (Math.abs(k - i) <= 1) render(); }, () => {});
        return box;
      }
      box.appendChild(mediaOf(it));
      return box;
    }

    function mediaOf(it) {
      if (it.kind === 'video' && it.clip && it.preview) return videoBox(ctx, it.preview, it.name, 'vbox ql-media');
      if (it.preview) {
        return h('img', { class: 'ql-img ql-media', src: api.previewUrl(ctx.s, it.preview), alt: `Vorschau von ${it.name}`, decoding: 'async', draggable: 'false' });
      }
      if (it.text) return h('div', { class: 'ql-paper ql-media' }, h('p', null, it.text));
      return h('div', { class: `ql-poster ql-media k-${it.kind}` },
        h('span', { class: 'ql-ext' }, ext(it.name) || kindLabel(ctx, it.kind, 1)),
        h('span', { class: 'ql-kico', html: kindIcon(it.kind) }),
        h('span', { class: 'ql-nopv' }, 'Keine Vorschau'));
    }

    function render() {
      pauseAll(track);
      clear(track);
      track.classList.remove('anim');
      track.style.removeProperty('transform');
      track.append(slideFor(i - 1), slideFor(i), slideFor(i + 1));
      const n = st.total - st.foldersTotal;
      counter.textContent = `${f.num(i - st.foldersTotal + 1)} / ${f.num(n)}`;
      prevBtn.disabled = i <= first();
      nextBtn.disabled = i >= last();
      renderInfo();
    }

    function renderInfo() {
      clear(info);
      const it = st.items[i];
      if (!it) return;
      const s = stateOf(it);
      const where = [st.meta.root_label, ...(it.path.includes('/') ? it.path.split('/').slice(0, -1) : [])].join(' / ');
      const noteId = `qln-${i}`;
      info.append(...[
        h('div', { class: 'ql-titles' },
          h('h2', { class: 'ql-name' }, it.name),
          h('p', { class: 'ql-meta' }, [f.bytes(it.s), f.date(it.m), kindLabel(ctx, it.kind, 1)].filter(Boolean).join(' · ')),
          h('p', { class: 'ql-path' }, where),
          it.icloud || it.nas_only ? h('p', { class: 'ql-chips' },
            it.icloud ? h('span', { class: `qchip${it.icloud === 2 ? ' shared' : ''}` }, h('span', { html: I.cloud }), icloudLabel(it)) : null,
            it.icloud && icloudAsOf(ctx) ? h('span', { class: 'qchip-note' }, icloudAsOf(ctx)) : null,
            it.nas_only ? h('span', { class: 'qchip nas' }, h('span', { html: I.lock }), 'Nur NAS') : null) : null),
        s ? h('p', { class: `ql-state b-${s}` }, h('span', { html: GLYPH[s] }),
          s === 'mixed' ? 'Teilweise entschieden' : `${ACTION[s].label}${inheritedOf(it) ? ' · gilt durch den Ordner' : ''}`) : null,
        h('div', { class: 'ql-acts', role: 'group', 'aria-label': 'Entscheidung' },
          ACTS.map((x) => {
            const cur = it.own && it.own.action === x.a;
            return h('button', {
              type: 'button', class: `qact ${x.cls}${cur ? ' is-current' : ''}`, 'aria-pressed': cur ? 'true' : 'false',
              onclick: () => act(x.a),
            }, h('span', { class: 'qact-b', html: x.ico }), h('span', { class: 'qact-l' }, x.text), x.sub ? h('span', { class: 'act-sub' }, x.sub) : null);
          })),
        h('button', {
          type: 'button', class: 'link-btn ql-note', id: noteId,
          onclick: () => noteSheet(ctx, { type: 'file', root: loc.root, path: it.path }, it.name, it.own && it.own.note, () => { changed = true; reloadLoaded().then(() => renderInfo()); }),
        }, h('span', { html: I.note }), it.own && it.own.note ? `Notiz: ${it.own.note}` : 'Notiz schreiben')].filter(Boolean));
    }

    async function act(action) {
      const it = st.items[i];
      if (!it || busy) return;
      busy = true;
      try {
        const res = await decide(ctx, { type: 'file', root: loc.root, path: it.path }, action);
        if (res && res.new) ctx.onNew(res.new);
        icloudHint(ctx, [it], action);
        markLocal(it, action, ctx.me && ctx.me.user);
        if (res && res.own) it.own = res.own;
        changed = true;
        syncUndo();
        repaintTile(i);
        vibrate(8);
        announce(`${it.name}: ${ACTION[action].done}.`);
        const nxt = await nextOpen(i);
        busy = false;
        if (nxt === null) {
          renderInfo();
          toast('Alles hier hat eine Entscheidung.');
          return;
        }
        if (nxt === i + 1) go(1); else { i = nxt; render(); }
      } catch (e) {
        busy = false;
        showError(ctx, e, () => act(action));
      }
    }

    async function nextOpen(from) {
      for (let k = from + 1; k <= last(); k++) {
        const it = await ensure(k);
        if (it && !stateOf(it)) return k;
      }
      return null;
    }

    async function go(d) {
      const j = i + d;
      if (busy) return;
      if (j < first() || j > last()) { bounce(d); return; }
      busy = true;
      try { await ensure(j); } catch (e) { busy = false; showError(ctx, e); return; }
      pauseAll(track);
      if (reducedMotion()) { i = j; busy = false; render(); return; }
      track.classList.add('anim');
      track.style.setProperty('transform', `translate3d(${-d * 100}%, 0, 0)`);
      setTimeout(() => { i = j; busy = false; render(); }, 230);
    }

    function bounce(d) {
      if (reducedMotion()) return;
      track.classList.add('anim');
      track.style.setProperty('transform', `translate3d(${-d * 6}%, 0, 0)`);
      setTimeout(() => { track.style.setProperty('transform', 'translate3d(0, 0, 0)'); }, 160);
    }

    function attachSwipe() {
      let sx = 0, sy = 0, dx = 0, active = false, horiz = null, pid = null, captured = false, t0 = 0;
      stage.addEventListener('pointerdown', (e) => {
        if (busy || (e.pointerType === 'mouse' && e.button !== 0) || e.target.closest('button')) return;
        active = true; horiz = null; captured = false; dx = 0;
        sx = e.clientX; sy = e.clientY; pid = e.pointerId; t0 = performance.now();
      });
      stage.addEventListener('pointermove', (e) => {
        if (!active || e.pointerId !== pid) return;
        const mx = e.clientX - sx;
        const my = e.clientY - sy;
        if (horiz === null) {
          if (Math.hypot(mx, my) < 10) return;
          horiz = Math.abs(mx) > Math.abs(my);
          if (!horiz) { active = false; return; }
          try { stage.setPointerCapture(pid); captured = true; } catch { /* egal */ }
          track.classList.remove('anim');
        }
        dx = mx;
        const atEdge = (dx > 0 && i <= first()) || (dx < 0 && i >= last());
        track.style.setProperty('transform', `translate3d(${atEdge ? dx * 0.3 : dx}px, 0, 0)`);
      });
      const end = () => {
        if (!active) return;
        active = false;
        if (captured) { try { stage.releasePointerCapture(pid); } catch { /* egal */ } }
        if (!horiz) return;
        const w = stage.clientWidth || 1;
        const fast = Math.abs(dx) / Math.max(1, performance.now() - t0) > 0.5;
        if (dx < -w * 0.22 || (fast && dx < -40)) return go(1);
        if (dx > w * 0.22 || (fast && dx > 40)) return go(-1);
        track.classList.add('anim');
        track.style.setProperty('transform', 'translate3d(0, 0, 0)');
      };
      stage.addEventListener('pointerup', end);
      stage.addEventListener('pointercancel', end);
    }

    function qlKey(e) {
      if (e.key === 'ArrowRight') { go(1); return true; }
      if (e.key === 'ArrowLeft') { go(-1); return true; }
      if (e.key === 'z' || e.key === 'Z') { undo(); return true; }
      if (e.key === ' ' && !(e.target && e.target.closest && e.target.closest('button, video'))) {
        const v = track.querySelector('.ql-slide:nth-child(2) video');
        if (v) { if (v.paused) v.play().catch(() => {}); else v.pause(); return true; }
        const pb = track.querySelector('.ql-slide:nth-child(2) .play-btn');
        if (pb) { pb.click(); return true; }
      }
      return false;
    }
  }

  function scrollTo(i) {
    const r = Math.floor(i / cols);
    const y = PAD + r * rowH;
    if (y < scroll.scrollTop || y + rowH > scroll.scrollTop + scroll.clientHeight) {
      scroll.scrollTop = Math.max(0, y - scroll.clientHeight / 3);
    }
    schedule();
  }

  return { close: () => ov.close() };
}
