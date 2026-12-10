// Feiern: Raum aufgeräumt (Vollbild), neues Abzeichen (Aufkleber-Toast),
// Tagesziel geschafft, Rundenabschluss (Kontaktbogen). Jedes Ereignis wird pro
// Gerät nur einmal gefeiert (localStorage, abgesichert). Nie wird Löschen
// besonders gefeiert — Zahlen sind immer neutral.

import { previewUrl } from './api.js';
import * as f from './fmt.js';
import { ACTION_ICON, I, ROOM_ICON, kindIcon } from './icons.js';
import { ringSvg } from './rings.js';
import { ACTION, T } from './text.js';
import { announce, h, reducedMotion, store, toast } from './ui.js';

export const BADGE_STYLE = {
  'first-step': ['#FF8A3D', '#FF2D78', 'home'],
  'first-round': ['#FF2D92', '#8B5CFF', 'tabCards'],
  'good-day': ['#FF4FA3', '#FF9A3D', 'sun'],
  hundred: ['#00B8FF', '#4F5BFF', 'star'],
  'five-hundred': ['#4F5BFF', '#A259FF', 'star'],
  thousand: ['#A259FF', '#FF2D78', 'trophy'],
  'first-room': ['#FF9500', '#FFC400', 'home'],
  'half-home': ['#FF7A1A', '#FF3B5C', 'home'],
  'all-reviewed': ['#0E9F5A', '#00B8D9', 'flag'],
  'time-travel': ['#7A5CFF', '#FF2D92', 'hourglass'],
  'later-is-now': ['#FFB800', '#FF7A1A', 'clock'],
  'system-gone': ['#5B6B80', '#00B4D8', 'system'],
  'lego-box': ['#FFC400', '#FF3B30', 'lego'],
  'stick-with-it': ['#FF2D78', '#FF9500', 'calendar'],
  'together': ['#00B4D8', '#1FB35A', 'two'],
  'big-win': ['#3D7BFF', '#00C2FF', 'bolt'],
};

export function medal(id, { locked = false, prog = null } = {}) {
  const [a, b, ico] = BADGE_STYLE[id] || ['#8B5CFF', '#FF2D92', 'star'];
  const el = h('span', { class: 'medal', style: { '--m1': a, '--m2': b } }, h('span', { html: I[ico] || I.star }));
  if (locked && prog != null) el.insertAdjacentHTML('afterbegin', ringSvg(prog, { kind: 'ink', size: 82, width: 3 }).replace('class="ring1', 'class="prog ring1'));
  return el;
}

// ── „Schon gefeiert“ ──────────────────────────────────────────────────────
function gkey(ctx) { return `tidy.celebrated.${ctx.s}.${ctx.me.user}`; }
function gload(ctx) {
  try { return JSON.parse(store.get(gkey(ctx), 'null')); } catch { return null; }
}
function gsave(ctx, o) { store.set(gkey(ctx), JSON.stringify(o)); }

/** Beim ersten Laden auf einem Gerät: Bestehendes still als gefeiert merken. */
export function seedSeen(ctx, game) {
  if (gload(ctx)) return;
  gsave(ctx, {
    badges: game.badges.filter((a) => a.earned).map((a) => a.id),
    room: game.rooms.filter((r) => r.state === 'done').map((r) => r.id),
    day: null,
  });
}

function seen(ctx, kind, id) {
  const o = gload(ctx) || { badges: [], room: [], day: null };
  if (kind === 'day') return o.day === id;
  return (o[kind] || []).includes(id);
}

function markSeen(ctx, kind, id) {
  const o = gload(ctx) || { badges: [], room: [], day: null };
  if (kind === 'day') o.day = id;
  else { o[kind] = o[kind] || []; if (!o[kind].includes(id)) o[kind].push(id); }
  gsave(ctx, o);
}

// ── Warteschlange (Feiern nacheinander) ───────────────────────────────────
let chain = Promise.resolve();
export function enqueue(fn) {
  chain = chain.then(() => fn()).catch(() => {});
  return chain;
}
export const idle = () => chain;

// ── Konfetti ──────────────────────────────────────────────────────────────
export function confetti(host, colors, count = 46) {
  if (reducedMotion()) return;
  const cv = h('canvas', { class: 'confetti', 'aria-hidden': 'true' });
  host.appendChild(cv);
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const W = window.innerWidth;
  const H = window.innerHeight;
  cv.width = W * dpr; cv.height = H * dpr;
  const g = cv.getContext('2d');
  g.scale(dpr, dpr);
  const parts = Array.from({ length: count }, () => ({
    x: W / 2 + (Math.random() - 0.5) * W * 0.3, y: H * 0.32, vx: (Math.random() - 0.5) * 9, vy: -6 - Math.random() * 9,
    w: 6 + Math.random() * 8, hh: 4 + Math.random() * 6, r: Math.random() * 6, vr: (Math.random() - 0.5) * 0.4,
    c: colors[Math.floor(Math.random() * colors.length)], round: Math.random() < 0.3,
  }));
  const t0 = performance.now();
  const step = (t) => {
    const dt = 1;
    g.clearRect(0, 0, W, H);
    for (const p of parts) {
      p.vy += 0.32 * dt; p.vx *= 0.99; p.x += p.vx; p.y += p.vy; p.r += p.vr;
      g.save(); g.translate(p.x, p.y); g.rotate(p.r); g.fillStyle = p.c;
      if (p.round) { g.beginPath(); g.arc(0, 0, p.hh * 0.7, 0, 7); g.fill(); } else g.fillRect(-p.w / 2, -p.hh / 2, p.w, p.hh);
      g.restore();
    }
    if (t - t0 < 1700) requestAnimationFrame(step); else cv.remove();
  };
  requestAnimationFrame(step);
}

const ACTION_COLORS = ['#0E9F5A', '#FF3B5C', '#4F5BFF', '#FFB800', '#FFFFFF', '#FF2D92', '#00B8FF'];

// ── Vollbild-Ebene ────────────────────────────────────────────────────────
function overlay(cls, label) {
  const wrap = h('div', { class: `cel ${cls}`, role: 'dialog', 'aria-modal': 'true', 'aria-label': label });
  const inner = h('div', { class: 'cel-in' });
  wrap.appendChild(inner);
  document.getElementById('layer').appendChild(wrap);
  document.getElementById('app').setAttribute('inert', '');
  document.body.classList.add('cel-open');
  requestAnimationFrame(() => wrap.classList.add('open'));
  const close = () => {
    wrap.classList.remove('open');
    setTimeout(() => wrap.remove(), reducedMotion() ? 0 : 300);
    if (!document.querySelector('.cel.open')) document.body.classList.remove('cel-open');
    if (!document.querySelector('.sheet-wrap, .cel.open')) document.getElementById('app').removeAttribute('inert');
  };
  return { wrap, inner, close };
}

function splitBar(parts) {
  const total = parts.reduce((a, p) => a + p.v, 0) || 1;
  return [
    h('div', { class: 'splitbar', 'aria-hidden': 'true' }, parts.filter((p) => p.v).map((p) => h('span', { style: { '--w': `${(100 * p.v) / total}%`, '--c': p.c } }))),
    h('p', { class: 'splitleg' }, parts.filter((p) => p.v).map((p) => h('span', { style: { '--c': p.c } }, h('i', null), `${p.l} ${f.pct(p.v, total)} %`))),
  ];
}

/** Raum aufgeräumt: Vollbild in Raumfarbe. Resolve mit 'continue' | 'home'. */
export function celebrateRoom(ctx, room) {
  if (seen(ctx, 'room', room.id)) return Promise.resolve('continue');
  markSeen(ctx, 'room', room.id);
  return new Promise((resolve) => {
    const g = ctx.game || {};
    const nDone = (g.rooms_done || 0);
    const total = g.rooms_total || 0;
    const half = Math.max(1, Math.ceil(total / 2));
    const next = nDone < half ? `Noch ${f.num(half - nDone)} ${half - nDone === 1 ? 'Raum' : 'Räume'} bis „Halbe Wohnung“` : 'Weiter so – in deinem Tempo.';
    const dark = ['yellow', 'orange', 'teal', 'cyan', 'green', 'rose'].includes(room.color) ? '' : ' dark-on';
    const o = overlay(`cel-room rc-${room.color}${dark}`, `${room.name} ist aufgeräumt`);
    const a = room.actions || {};
    const continueBtn = h('button', { type: 'button', class: 'btn btn-primary btn-block' }, 'Weiter wischen');
    const home = h('button', { type: 'button', class: 'link-btn' }, 'Zum Zuhause');
    o.inner.append(
      h('div', null,
        h('div', { class: 'cel-icon', 'aria-hidden': 'true' }, h('span', { html: ROOM_ICON(room.symbol) }), h('span', { class: 'seal', html: I.check })),
        h('h2', { class: 'cel-title' }, `${room.name} ist aufgeräumt!`),
        h('p', { class: 'cel-text' }, `Alle ${f.num(room.files || 0)} Dateien haben eine Entscheidung. Der Raum leuchtet jetzt in deinem Zuhause.`),
        h('div', { class: 'cel-box' },
          ...splitBar([
            { l: 'Behalten', v: a.keep || 0, c: 'var(--keep)' },
            { l: 'Archiv', v: a.archive || 0, c: 'var(--arc)' },
            { l: 'Privat', v: a.private || 0, c: 'var(--priv)' },
            { l: 'Löschen', v: a.delete || 0, c: 'var(--del)' },
          ]),
          h('div', { class: 'rc-main' },
            h('span', { class: 'mini-ring', html: ringSvg(total ? nDone / total : 1, { kind: 'ink', size: 52, width: 6 }) }),
            h('div', null, h('b', null, `${f.num(nDone)} von ${f.num(total)} Räumen aufgeräumt`), h('p', { class: 'help' }, next))))),
      h('div', { class: 'cel-actions' }, continueBtn, home, h('p', { class: 'pause-line' }, T.calm)));
    confetti(o.wrap, ACTION_COLORS.concat(['#fff']));
    announce(`${room.name} ist aufgeräumt. ${nDone} von ${total} Räumen.`);
    const done = (v) => { document.removeEventListener('keydown', onKey, true); o.close(); resolve(v); };
    const onKey = (e) => { if (e.key === 'Escape') { e.preventDefault(); done('continue'); } };
    document.addEventListener('keydown', onKey, true);
    continueBtn.addEventListener('click', () => done('continue'));
    home.addEventListener('click', () => done('home'));
    requestAnimationFrame(() => continueBtn.focus());
  });
}

/** Neue Abzeichen: EIN Aufkleber-Toast (mehrere werden zusammengefasst),
 *  einmal pro Gerät, nach laufenden Vollbild-Feiern. */
export function celebrateBadges(ctx, badges) {
  const fresh = (badges || []).filter((b) => !seen(ctx, 'badges', b.id));
  if (!fresh.length) return;
  for (const b of fresh) markSeen(ctx, 'badges', b.id);
  enqueue(async () => {
    const first = fresh[0];
    const more = fresh.length - 1;
    const sub = more ? `${first.rule} · und ${more === 1 ? 'noch eins' : `${more} weitere`}` : first.rule;
    const title = fresh.length > 1 ? `${fresh.length} neue Abzeichen` : 'Neues Abzeichen';
    toast(h('span', null, h('span', { class: 'toast-k' }, title), h('span', { class: 'toast-n' }, fresh.map((b) => b.name).join(' · ')), h('span', { class: 'toast-s' }, sub)),
      { lead: h('span', { class: 'toast-medal' }, medal(first.id)), action: 'Ansehen', onAction: () => ctx.go('home', {}), timeout: 5600 });
    announce(`${title}: ${fresh.map((b) => b.name).join(', ')}.`);
  });
}

export const celebrateBadge = (ctx, badge) => celebrateBadges(ctx, [badge]);

/** Tagesziel erreicht (einmal pro Tag und Gerät). */
export function celebrateGoal(ctx, n, goal) {
  const day = new Date().toLocaleDateString('sv-SE');
  if (!goal || seen(ctx, 'day', day)) return;
  markSeen(ctx, 'day', day);
  toast(h('span', null, h('span', { class: 'toast-k' }, 'Heute'), h('span', { class: 'toast-n' }, 'Tagesziel geschafft'), h('span', { class: 'toast-s' }, `${f.num(n)} Entscheidungen – der Ring ist zu.`)),
    { lead: h('span', { class: 'toast-medal' }, medal('good-day')), timeout: 4200 });
  announce(`Tagesziel geschafft: ${n} Entscheidungen.`);
}

/** Rundenabschluss im Stil eines Kontaktbogens. Resolve 'next' | 'pause'. */
export function roundSummary(ctx, round) {
  return new Promise((resolve) => {
    const s = round.state();
    const es = s.items;
    const decided = es.filter((e) => e.a !== 'later');
    const n = decided.reduce((a, e) => a + (e.n || 0), 0);
    const b = decided.reduce((a, e) => a + (e.b || 0), 0);
    const mins = Math.max(1, Math.round((Date.now() - s.start) / 60000));
    const o = overlay('cel-sum', 'Runde geschafft');
    const count = (k) => es.filter((e) => e.a === k).length;
    const sheet = h('div', { class: 'contact', role: 'list', 'aria-label': 'Karten dieser Runde' });
    es.forEach((e, i) => {
      const tile = h('div', { class: `ct ${e.a}`, role: 'listitem', 'aria-label': `${e.title}: ${ACTION[e.a].label}`, style: { '--i': String(i) } });
      if (e.tone) tile.style.setProperty('--tone', `oklch(0.5 ${Math.min(0.16, Math.max(0.06, e.tone.c)).toFixed(3)} ${e.tone.h.toFixed(1)})`);
      if (e.preview) tile.appendChild(h('img', { class: 'pv', src: previewUrl(ctx.s, e.preview), alt: '', loading: 'lazy' }));
      else {
        const label = e.type === 'file' && e.title.includes('.') ? e.title.split('.').pop().toUpperCase().slice(0, 4) : null;
        tile.appendChild(h('span', { class: 'ct-mini' }, label || h('span', { html: e.type === 'folder' ? I.folder : kindIcon(e.kind) })));
      }
      tile.appendChild(h('b', { html: ACTION_ICON[e.a] }));
      sheet.appendChild(tile);
    });
    for (let i = es.length; i < 20; i++) sheet.appendChild(h('div', { class: 'ct empty-slot', 'aria-hidden': 'true' }));
    const g = ctx.game || {};
    const today = (g.today && g.today.decisions) || 0;
    const goal = ctx.goal();
    const cards = [];
    if (s.badges.length) {
      const a = s.badges[s.badges.length - 1];
      cards.push(h('div', { class: 'sumcard' }, h('p', { class: 'kicker' }, 'Neu im Album'), h('b', null, a.name), h('p', null, a.rule), medal(a.id)));
    } else {
      const nx = nextBadge(g);
      if (nx) cards.push(h('div', { class: 'sumcard' }, h('p', { class: 'kicker' }, 'Nächstes Abzeichen'), h('b', null, nx.name), h('p', null, `${f.num(nx.current)} von ${f.num(nx.goal)} · ${nx.rule}`), medal(nx.id)));
    }
    const pct = Math.round(100 * ((g.total && g.total.share) || 0));
    cards.push(h('div', { class: 'sumcard' },
      h('p', { class: 'kicker' }, goal ? 'Tagesziel' : 'Gesamt'),
      h('b', null, goal ? (today >= goal ? 'Geschafft für heute' : `Noch ${f.num(goal - today)} bis zum Ziel`) : `${pct} % geklärt`),
      h('div', { class: 'pbar' }, h('i', { style: { '--w': `${goal ? Math.min(100, (100 * today) / goal) : pct}%` } })),
      h('p', null, `${pct} % des Bestands sind entschieden`)));
    const next = h('button', { type: 'button', class: 'btn btn-primary btn-block' }, 'Nächste Runde');
    const close = h('button', { type: 'button', class: 'icon-btn', 'aria-label': 'Schließen', html: I.close });
    o.inner.append(
      h('div', { class: 'sum-top' }, h('p', { class: 'kicker' }, `Runde ${s.nr} · ${mins} ${mins === 1 ? 'Minute' : 'Minuten'}`), close),
      h('h2', { class: 'sum-title-big' }, 'Runde geschafft.'),
      sheet,
      h('div', { class: 'stats3' },
        h('div', null, h('div', { class: 'stat-n' }, f.num(n)), h('div', { class: 'stat-l' }, 'Dateien')),
        h('div', null, h('div', { class: 'stat-n' }, f.bytes(b)), h('div', { class: 'stat-l' }, 'geklärt')),
        h('div', null, h('div', { class: 'stat-n' }, f.num(s.rooms.length)), h('div', { class: 'stat-l' }, s.rooms.length === 1 ? 'Raum fertig' : 'Räume fertig'))),
      ...splitBar([
        { l: 'Behalten', v: count('keep'), c: 'var(--keep)' },
        { l: 'Archiv', v: count('archive'), c: 'var(--arc)' },
        { l: 'Privat', v: count('private'), c: 'var(--priv)' },
        { l: 'Löschen', v: count('delete'), c: 'var(--del)' },
        { l: 'Später', v: count('later'), c: 'var(--later)' },
      ]),
      h('div', { class: 'sumcards' }, cards),
      h('div', { class: 'sum-actions' }, next, h('p', { class: 'pause-line' }, 'Gute Stelle für eine Pause – alles ist gespeichert.')));
    confetti(o.wrap, ACTION_COLORS, 34);
    announce(`Runde geschafft. ${decided.length} Entscheidungen, ${f.bytes(b)} geklärt.`);
    const done = (v) => { document.removeEventListener('keydown', onKey, true); o.close(); resolve(v); };
    const onKey = (e) => { if (e.key === 'Escape') { e.preventDefault(); done('pause'); } };
    document.addEventListener('keydown', onKey, true);
    next.addEventListener('click', () => done('next'));
    close.addEventListener('click', () => done('pause'));
    requestAnimationFrame(() => next.focus());
  });
}

export function nextBadge(g) {
  const open = (g.badges || []).filter((a) => !a.earned && a.goal);
  open.sort((x, y) => (y.current / y.goal) - (x.current / x.goal));
  return open[0] || null;
}
