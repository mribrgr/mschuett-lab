// Einstieg: Kopf (Runde, Sammlung, Rückgängig, Ringe), Tab-Kapsel, Router,
// Spielstand (Ringe/Räume/Abzeichen) und Feiern.

import * as api from './api.js';
import { showError } from './actions.js';
import { createCleanup } from './cleanup.js';
import * as aurora from './aurora.js';
import { createResult } from './result.js';
import * as celebrate from './celebrate.js';
import * as f from './fmt.js';
import { I } from './icons.js';
import { maybeIntro } from './intro.js';
import { createFolders } from './folders.js';
import { ringsSvg } from './rings.js';
import { createRound } from './round.js';
import { createReview } from './stack.js';
import { T } from './text.js';
import { announce, clear, emptyState, h, sheet, sheetOpen, store, toast } from './ui.js';
import { createHome } from './home.js';
import { createPlaces } from './places.js';

const TABS = [
  { id: 'review', label: 'Karten', ico: I.tabCards },
  { id: 'home', label: 'Zuhause', ico: I.home },
  { id: 'cleanup', label: 'Aufräumen', ico: I.tabClean },
  { id: 'result', label: 'Ergebnis', ico: I.tabResult },
];
const ROUTES = ['review', 'home', 'cleanup', 'result', 'folders', 'places'];

const ctx = {
  me: null,
  s: null,
  coll: null,
  kinds: {},
  undoDepth: 0,
  view: null,
  viewId: null,
  game: null,
  fs: null,
  deck: { open: 0, later: 0 },
  go,
  setProgress,
  setUndo,
  undo: () => undo(),
  refreshGame,
  onNew,
  setDeckInfo(d) { ctx.deck = d; renderSub(); },
  goal() { const v = parseInt(store.get('tidy.goal', '20'), 10); return [0, 10, 20, 40].includes(v) ? v : 20; },
  setGoal(v) { store.set('tidy.goal', String(v)); renderRings(); },
  hasPrivate: () => hasPrivate(),
  rootLabel(id) {
    const w = (ctx.coll.roots || []).find((x) => x.id === id);
    return w ? w.label : id;
  },
};
ctx.onRoundChange = () => renderSub();

const views = {};

function hasPrivate() {
  return !!(ctx.coll && (ctx.coll.roots || []).some((r) => r.up === 'private'));
}

function parseHash() {
  const raw = location.hash.replace(/^#\/?/, '');
  const [path, query] = raw.split('?');
  const id = ROUTES.includes(path) ? path : 'review';
  return { id, params: Object.fromEntries(new URLSearchParams(query || '')) };
}

function go(id, params = {}) {
  const q = new URLSearchParams(Object.entries(params).filter(([, v]) => v !== undefined && v !== null));
  const qs = q.toString();
  const next = `#/${id}${qs ? '?' + qs : ''}`;
  if (location.hash === next) route();
  else location.hash = next;
}

function route() {
  if (!ctx.me) return;
  const { id, params } = parseHash();
  if (ctx.view && ctx.view.unmount) ctx.view.unmount();
  ctx.viewId = id;
  ctx.view = views[id];
  const tabId = id === 'folders' || id === 'places' ? 'home' : id;
  for (const b of document.querySelectorAll('.tab')) {
    const on = b.dataset.tab === tabId;
    b.classList.toggle('on', on);
    if (on) b.setAttribute('aria-current', 'page'); else b.removeAttribute('aria-current');
  }
  document.body.dataset.view = id;
  document.getElementById('story').hidden = id !== 'review';
  if (id !== 'review') aurora.setBrand();
  const main = document.getElementById('main');
  clear(main);
  main.scrollTop = 0;
  const holder = h('div', { class: 'view-holder' });
  main.appendChild(holder);
  ctx.view.mount(holder, params);
  renderSub();
  document.title = `${(TABS.find((t) => t.id === tabId) || TABS[0]).label} · Tidy`;
}

// ── Kopf ─────────────────────────────────────────────────────────────────
function renderColl() {
  const box = clear(document.getElementById('coll'));
  const list = ctx.me.collections;
  const label = ctx.coll.label;
  if (list.length > 1) {
    box.appendChild(h('button', { type: 'button', class: 'coll-btn', 'aria-haspopup': 'dialog', 'aria-label': `Sammlung: ${label}. Wechseln`, onclick: chooseColl },
      h('span', { class: 'coll-name' }, label), h('span', { class: 'coll-chev', html: I.chevD })));
  } else {
    box.appendChild(h('h1', { class: 'coll-name' }, label));
  }
  box.appendChild(h('p', { class: 'coll-sub', id: 'coll-sub' }));
  renderSub();
}

function renderSub() {
  const el = document.getElementById('coll-sub');
  if (!el || !ctx.me) return;
  if (ctx.viewId === 'review' && ctx.coll.index_generated) {
    const r = ctx.round.state();
    const left = ctx.round.remaining();
    el.replaceChildren(h('b', null, `Runde ${r.nr}`), ` · noch ${left} ${left === 1 ? 'Karte' : 'Karten'}`);
    return;
  }
  const fs = ctx.fs;
  if (!fs || !fs.files) { el.textContent = ctx.coll.own ? '' : `gehört ${ctx.coll.owner_name}`; return; }
  el.replaceChildren('Tidy · ', h('b', null, `${f.pct(fs.decided_bytes, fs.bytes)} % geklärt`), ` · ${f.files(fs.files)}`);
}

function chooseColl() {
  const content = h('div', { class: 'act-more' });
  const s = sheet({ title: 'Welche Dateien?', content });
  for (const c of ctx.me.collections) {
    const cur = c.id === ctx.s;
    content.appendChild(h('button', {
      type: 'button', class: `arow${cur ? ' is-current' : ''}`, 'aria-pressed': cur ? 'true' : 'false',
      onclick: () => { s.close(); selectColl(c.id); },
    },
    h('span', { class: 'arow-ico', html: I.folder }),
    h('span', { class: 'arow-text' }, h('span', { class: 'arow-label' }, c.label),
      h('span', { class: 'arow-sub' }, c.index_generated ? `${f.files(c.files)} · ${f.bytes(c.bytes)} · Stand ${f.indexTime(c.index_generated)}` : 'Noch kein Bestand')),
    cur ? h('span', { class: 'pill' }, 'aktiv') : null));
  }
}

function selectColl(id) {
  ctx.s = id;
  ctx.coll = ctx.me.collections.find((c) => c.id === id);
  ctx.game = null;
  ctx.fs = null;
  store.set('tidy.collection', id);
  ctx.round.load();
  renderColl();
  setUndo(0);
  renderRings();
  refreshGame().catch(() => {});
  go('review', {});
}

function setProgress(fs) {
  if (fs) ctx.fs = fs;
  if (ctx.game && fs && fs.bytes) ctx.game.total.share = fs.decided_bytes / fs.bytes;
  renderSub();
  renderRings();
}

function renderRings() {
  const b = document.getElementById('rings');
  if (!b) return;
  const g = ctx.game;
  if (!g || !ctx.coll.index_generated) { b.hidden = true; return; }
  b.hidden = false;
  const goal = ctx.goal();
  const today = g.today.decisions;
  const rooms = g.rooms_total ? g.rooms_done / g.rooms_total : 0;
  b.classList.toggle('closed', !!goal && today >= goal);
  b.replaceChildren();
  b.insertAdjacentHTML('afterbegin', ringsSvg({ today: goal ? today / goal : (today ? 1 : 0), total: g.total.share, rooms: rooms }, { size: 38 }));
  b.appendChild(h('span', { class: 'ringbtn-n' }, f.num(today), goal ? h('small', null, `/${goal}`) : null));
  b.setAttribute('aria-label', `Zuhause öffnen. Heute ${today}${goal ? ` von ${goal}` : ''} Entscheidungen, ${Math.round(100 * g.total.share)} Prozent geklärt, ${g.rooms_done} von ${g.rooms_total} Räumen aufgeräumt`);
}

async function refreshGame() {
  const g = await api.get(`${api.coll(ctx.s)}/game`);
  const first = !ctx.game;
  ctx.game = g;
  if (first) celebrate.seedSeen(ctx, g);
  renderRings();
  celebrate.celebrateBadges(ctx, (g.new_badges || []).concat(g.badges.filter((x) => x.earned))); // auch von anderen Geräten
  return g;
}

let gameTimer = 0;
function onNew(news) {
  if (!news) return;
  const g = ctx.game;
  const goal = ctx.goal();
  const before = g ? g.today.decisions : 0;
  if (g) {
    g.today.decisions = news.today;
    g.rooms_done = news.rooms.done;
    g.rooms_total = news.rooms.total;
    g.total.share = news.total_share;
  }
  renderRings();
  ctx.round.noteNew(news);
  if (goal && before < goal && news.today >= goal) celebrate.celebrateGoal(ctx, news.today, goal);
  for (const r of news.rooms_finished || []) {
    celebrate.enqueue(async () => {
      const res = await celebrate.celebrateRoom(ctx, r);
      if (res === 'home') go('home', {});
    });
  }
  celebrate.celebrateBadges(ctx, news.badges);
  clearTimeout(gameTimer);
  gameTimer = setTimeout(() => refreshGame().catch(() => {}), (news.rooms_finished || []).length ? 200 : 4000);
}

function setUndo(n) {
  ctx.undoDepth = n || 0;
  const b = document.getElementById('undo');
  b.disabled = !ctx.undoDepth;
  b.setAttribute('aria-label', ctx.undoDepth ? `Rückgängig (${ctx.undoDepth} Schritte möglich, Taste Z)` : 'Rückgängig – noch nichts entschieden');
}

let undoBusy = false;
async function undo() {
  if (undoBusy || !ctx.undoDepth) return;
  undoBusy = true;
  const b = document.getElementById('undo');
  b.classList.add('busy');
  try {
    if (ctx.view && ctx.view.settle) await ctx.view.settle();
    const res = await api.post(`${api.coll(ctx.s)}/undo`, {});
    setProgress(res.progress);
    setUndo(res.undo_depth);
    const last = ctx.round.state().items.slice(-1)[0];
    if (last && (res.keys || []).includes(last.k)) ctx.round.undo();
    if (res.new) onNew(res.new);
    const msg = res.count ? `Rückgängig: ${res.title}` : 'Schon von jemand anderem geändert – nichts zurückgenommen.';
    toast(msg);
    announce(msg);
    if (ctx.view && ctx.view.refresh) await ctx.view.refresh({ undone: res.keys });
  } catch (e) {
    if (e.code === 'empty') { setUndo(0); toast('Nichts mehr rückgängig zu machen.'); } else showError(ctx, e, undo);
  } finally {
    undoBusy = false;
    b.classList.remove('busy');
  }
}

function renderChrome() {
  const undoBtn = document.getElementById('undo');
  undoBtn.innerHTML = I.undo;
  undoBtn.addEventListener('click', undo);
  document.getElementById('rings').addEventListener('click', () => go('home', {}));
  const tabs = document.getElementById('tabs');
  for (const t of TABS) {
    tabs.appendChild(h('a', { class: 'tab', href: `#/${t.id}`, dataset: { tab: t.id } }, h('span', { class: 'tab-ico', html: t.ico }), h('span', { class: 'tab-label' }, t.label)));
  }
}

function onKey(e) {
  if (sheetOpen() || document.querySelector('.cel.open')) return;
  const t = e.target;
  const typing = t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable);
  if (typing || e.metaKey || e.ctrlKey || e.altKey) return;
  if (ctx.view && ctx.view.onKey && ctx.view.onKey(e)) return;
  if (e.key === 'z' || e.key === 'Z' || (e.key === 'Backspace' && ctx.viewId === 'review')) {
    e.preventDefault();
    undo();
  }
}

async function boot() {
  renderChrome();
  try {
    ctx.me = await api.get('/api/me');
  } catch (e) {
    const main = clear(document.getElementById('main'));
    main.appendChild(emptyState({
      ico: I.lock,
      title: e.status === 401 ? T.loggedOut : 'Tidy ist gerade nicht erreichbar.',
      text: e.status === 401 ? 'Lade die Seite neu, um dich wieder anzumelden.' : 'Prüfe die Verbindung und versuch es gleich noch einmal.',
      action: h('button', { type: 'button', class: 'btn btn-primary', onclick: () => location.reload() }, T.reload),
    }));
    return;
  }
  ctx.kinds = ctx.me.kinds;
  if (!ctx.me.collections.length) {
    clear(document.getElementById('main')).appendChild(emptyState({ ico: I.lock, title: 'Hier ist noch nichts für dich freigegeben.', text: 'Frag Mauritius, ob er dir einen Bestand zuweist.' }));
    return;
  }
  const saved = store.get('tidy.collection');
  const pick = ctx.me.collections.find((c) => c.id === saved) || ctx.me.collections.find((c) => c.own) || ctx.me.collections[0];
  ctx.s = pick.id;
  ctx.coll = pick;
  ctx.round = createRound(ctx);
  ctx.round.load();
  views.review = createReview(ctx);
  views.home = createHome(ctx);
  views.cleanup = createCleanup(ctx);
  views.result = createResult(ctx);
  views.folders = createFolders(ctx);
  views.places = createPlaces(ctx);
  renderColl();
  document.body.classList.add('ready');
  window.addEventListener('hashchange', route);
  document.addEventListener('keydown', onKey);
  if (ctx.coll.index_generated) refreshGame().catch(() => {});
  route();
  maybeIntro(hasPrivate());
}

boot();
