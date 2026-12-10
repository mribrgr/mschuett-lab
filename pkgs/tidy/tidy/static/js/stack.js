// Bereich „Karten“ (review): Kartenstapel mit Wischgesten, Knöpfen und Tastatur.
// Optimistisch: ein Wisch wirkt sofort, der POST läuft im Hintergrund.
// Runden zu 20 Karten; die Aurora dahinter antwortet auf jede Geste.

import * as api from './api.js';
import { ACT_UI, confirmDelete, decide, icloudAsOf, icloudHint, icloudLabel, showError, target, upFor } from './actions.js';
import * as aurora from './aurora.js';
import { buildCard, fullWhere, hintText, metaLine, preload } from './card.js';
import * as celebrate from './celebrate.js';
import { openFinder } from './finder.js';
import * as f from './fmt.js';
import { I, kindIcon } from './icons.js';
import { pauseAll, videoBox } from './media.js';
import { ACTION, T, errorText } from './text.js';
import { announce, clear, emptyState, h, reducedMotion, sheet, sheetOpen, spinner, toast, vibrate } from './ui.js';

// „up“ ist je Karte Archiv oder Privat (Foto-Wurzeln mit up="private")
const DIRS = ['delete', 'up', 'later', 'keep'];
const KEYMAP = { ArrowLeft: 'delete', ArrowRight: 'keep', ArrowUp: 'up', ArrowDown: 'later' };
const ACT = {
  delete: { cls: 'del', ico: I.x, pre: '←', text: 'Löschen' },
  up: { cls: 'arc sm', ico: I.up, text: 'Archiv' },
  later: { cls: 'later sm', ico: I.down, text: 'Später' },
  keep: { cls: 'keep', ico: I.check, text: 'Behalten', post: '→' },
};

export function createReview(ctx) {
  const st = { q: [], open: 0, later: 0, scope: null, inflight: new Map(), busy: false, loaded: false, gen: 0, els: new Map() };
  let root;
  let deck;
  let scopeEl;
  let dockEl;
  let reassure;
  let kbdHint;
  let upAct = 'archive';
  const btns = {};

  function mount(el, params) {
    root = el;
    st.scope = params.root ? { root: params.root, path: params.path || '' } : null;
    st.q = [];
    st.els.clear();
    st.loaded = false;
    st.laterShown = false;
    clear(root);
    scopeEl = h('div', { class: 'scope-bar', hidden: true });
    deck = h('div', { class: 'deck', role: 'region', 'aria-label': 'Kartenstapel' });
    reassure = h('p', { class: 'reassure', 'aria-hidden': 'true' }, h('span', { html: I.shield }), 'Nur vorgemerkt – nichts wird sofort gelöscht');
    for (const a of DIRS) {
      const d = ACT[a];
      btns[a] = h('button', {
        type: 'button', class: `act ${d.cls}`,
        'aria-label': `${(ACTION[a] || ACTION.archive).long || (ACTION[a] || ACTION.archive).label} (Taste ${(ACTION[a] || ACTION.archive).key})`,
        onclick: () => commit(a, 'button'),
      }, h('span', { class: 'act-b', html: d.ico }),
      h('span', { class: 'act-l', 'aria-hidden': 'true' }, d.pre ? h('span', { class: 'arr' }, d.pre) : null, d.text, d.post ? h('span', { class: 'arr' }, d.post) : null));
    }
    dockEl = h('div', { class: 'dock' }, DIRS.map((a) => btns[a]));
    kbdHint = h('p', { class: 'kbd-hint', 'aria-hidden': 'true' });
    root.appendChild(h('section', { class: 'view-review', 'aria-label': 'Karten' },
      scopeEl,
      h('div', { class: 'deck-wrap' }, reassure, deck),
      dockEl,
      kbdHint));
    upAct = '';
    syncUp('archive');
    renderScope();
    ctx.round.render();
    if (!ctx.coll.index_generated) return showNoIndex();
    deck.appendChild(spinner('Karten werden geladen …'));
    load(true);
  }

  function unmount() { st.gen++; aurora.setDrag(null, 0); pauseAll(deck); }

  /** Den „nach oben“-Knopf auf Archiv bzw. Privat (Foto-Wurzel) umstellen. */
  function syncUp(act) {
    if (act === upAct) return;
    upAct = act;
    const u = ACT_UI[act];
    const b = btns.up;
    b.className = `act ${u.cls} sm`;
    b.setAttribute('aria-label', `${ACTION[act].long || ACTION[act].label}${u.sub ? ` – ${u.sub}` : ''} (Taste ↑)`);
    b.querySelector('.act-b').innerHTML = u.ico;
    b.querySelector('.act-l').textContent = u.text;
    b.querySelectorAll('.act-sub').forEach((x) => x.remove());
    if (u.sub) b.appendChild(h('span', { class: 'act-sub', 'aria-hidden': 'true' }, u.sub));
    kbdHint.textContent = `← löschen · → behalten · ↑ ${act === 'private' ? 'privat (nur NAS)' : 'Archiv'} · ↓ später · Enter einzeln ansehen · Leertaste Details · Z rückgängig`;
  }
  const real = (a, card) => (a === 'up' ? upFor(ctx, card.root) : a);

  function renderScope() {
    clear(scopeEl);
    if (!st.scope) { scopeEl.hidden = true; return; }
    scopeEl.hidden = false;
    const full = [ctx.rootLabel(st.scope.root), ...(st.scope.path ? st.scope.path.split('/') : [])].join(' / ');
    const name = st.scope.path ? st.scope.path.split('/').pop() : ctx.rootLabel(st.scope.root);
    scopeEl.append(
      h('span', { class: 'inline-ico', html: I.target }),
      h('span', { class: 'scope-text', title: full }, 'Nur ', h('strong', null, `„${name}“`)),
      h('button', { type: 'button', class: 'link-btn', onclick: () => ctx.go('review', {}) }, 'Alles durchgehen'));
  }

  function showNoIndex() {
    dockEl.hidden = true;
    clear(deck).appendChild(emptyState({ ico: I.tray, title: T.noIndexTitle, text: T.noIndexText }));
  }

  function showDone() {
    dockEl.hidden = true;
    aurora.setBrand();
    const action = st.scope
      ? h('div', { class: 'btn-row center' },
        h('button', { type: 'button', class: 'btn btn-quiet', onclick: () => ctx.go('folders', st.scope) }, 'Zum Ordner'),
        h('button', { type: 'button', class: 'btn btn-primary', onclick: () => ctx.go('review', {}) }, 'Alles durchgehen'))
      : h('button', { type: 'button', class: 'btn btn-primary', onclick: () => ctx.go('result') }, 'Zum Ergebnis');
    clear(deck).appendChild(emptyState({
      ico: st.scope ? I.check : I.party,
      title: st.scope ? T.scopeDoneTitle : T.doneTitle,
      text: st.scope ? T.scopeDoneText : T.doneText,
      action,
    }));
    deck.querySelector('.empty').classList.add('celebrate');
    ctx.setDeckInfo({ open: 0, later: 0 });
    // Stapel leer, bevor 20 Karten voll sind: die Runde endet kürzer
    if (ctx.round.state().items.length && !st.finishing) finishRound();
  }

  async function load(full) {
    const gen = ++st.gen;
    const params = { limit: 24 };
    if (st.scope) { params.root = st.scope.root; params.path = st.scope.path; }
    try {
      const res = await api.get(`${api.coll(ctx.s)}/queue`, params);
      if (gen !== st.gen) return;
      ctx.setProgress(res.progress);
      ctx.setUndo(res.undo_depth);
      const fresh = res.cards.filter((k) => !st.inflight.has(k.key));
      if (full || !st.loaded) st.q = fresh;
      else {
        const keep = st.q.slice(0, 3);
        const keys = new Set(keep.map((k) => k.key));
        st.q = keep.concat(fresh.filter((k) => !keys.has(k.key)));
      }
      st.open = Math.max(0, res.open - countInflight('open'));
      st.later = res.later;
      st.loaded = true;
      renderDeck(full);
    } catch (e) {
      if (gen !== st.gen) return;
      if (e.code === 'no_index') return showNoIndex();
      clear(deck).appendChild(emptyState({
        ico: I.info, title: 'Karten konnten nicht geladen werden.', text: errorText(e),
        action: h('button', { type: 'button', class: 'btn btn-primary', onclick: () => { clear(deck).appendChild(spinner()); load(true); } }, T.retry),
      }));
    }
  }

  function countInflight(section) {
    let n = 0;
    for (const v of st.inflight.values()) if (v.card.section === section) n++;
    return n;
  }

  function onTone(card) {
    return (el, vars) => {
      card._toneHue = vars.hue;
      card._toneChroma = vars.chroma;
      if (el.dataset.pos === '0') aurora.setHue(vars.hue, vars.chroma);
    };
  }

  function renderDeck(entering = false) {
    if (!st.q.length) { st.els.clear(); return showDone(); }
    dockEl.hidden = false;
    deck.querySelectorAll('.empty, .loading').forEach((x) => x.remove());
    const want = st.q.slice(0, 3);
    const wantKeys = new Set(want.map((k) => k.key));
    for (const [key, el] of st.els) {
      if (!wantKeys.has(key) && !el.classList.contains('flying')) { el.remove(); st.els.delete(key); }
    }
    want.forEach((card, pos) => {
      let el = st.els.get(card.key);
      if (!el) {
        el = buildCard(card, ctx, { onSplit: () => split(), onDetails: () => openDetails(card), onTone: onTone(card) });
        if (entering && pos === 0 && !reducedMotion()) el.classList.add('enter');
        st.els.set(card.key, el);
        deck.appendChild(el);
      }
      el.dataset.pos = String(pos);
      el.setAttribute('aria-hidden', pos === 0 ? 'false' : 'true');
      el.tabIndex = pos === 0 ? 0 : -1;
      el.querySelectorAll('button').forEach((b) => { b.tabIndex = pos === 0 ? 0 : -1; });
    });
    [...want].reverse().forEach((card) => deck.appendChild(st.els.get(card.key)));
    const top = st.els.get(want[0].key);
    syncUp(upFor(ctx, want[0].root));
    attachDrag(top, want[0]);
    if (top._tone) aurora.setHue(top._tone.hue, top._tone.chroma);
    const k = want[0];
    if (k.section === 'later' && !st.laterShown) { st.laterShown = true; toast(T.later); }
    ctx.setDeckInfo({ open: st.open, later: st.later });
    for (const c of st.q.slice(1, 6)) preload(c, ctx);
    if (st.q.length < 8 && st.loaded && !st.refilling) refill();
  }

  async function refill() {
    st.refilling = true;
    try { await load(false); } finally { st.refilling = false; }
  }

  // ── Ziehen ────────────────────────────────────────────────────────────
  function setHot(d, p) {
    for (const a of DIRS) {
      btns[a].classList.toggle('hot', !!d && a === d && p >= 0.4);
      btns[a].classList.toggle('dim', !!d && a !== d && p >= 0.15);
    }
    reassure.classList.toggle('on', d === 'delete' && p > 0.25);
  }

  function attachDrag(el, card) {
    if (el._dragBound) return;
    el._dragBound = true;
    let sx = 0, sy = 0, dx = 0, dy = 0, t0 = 0, lx = 0, ly = 0, lt = 0, vx = 0, vy = 0;
    let active = false;
    let tapped = false;
    let onVideo = false; // Ziehen über einem laufenden Video: erst ab 10 px greifen
    let pid = null;
    let raf = 0;
    let armed = null;
    const thresholds = () => ({ x: Math.min(130, el.offsetWidth * 0.3), y: Math.min(140, el.offsetHeight * 0.22) });
    const dirOf = (x, y) => (Math.abs(x) > Math.abs(y) ? (x > 0 ? 'keep' : 'delete') : (y < 0 ? 'up' : 'later'));
    const progress = (x, y) => {
      const th = thresholds();
      const d = dirOf(x, y);
      const p = d === 'keep' || d === 'delete' ? Math.abs(x) / th.x : Math.abs(y) / th.y;
      return { d, p: Math.min(1.25, p) };
    };
    const apply = () => {
      raf = 0;
      const red = reducedMotion() ? 0 : Math.max(-14, Math.min(14, dx * 0.06));
      el.style.setProperty('transform', `translate3d(${dx}px, ${dy}px, 0) rotate(${red}deg)`);
      const { d, p } = progress(dx, dy);
      if (p >= 0.4) el.dataset.stamp = real(d, card); else delete el.dataset.stamp;
      deck.style.setProperty('--lift', String(Math.min(1, p)));
      aurora.setDrag(real(d, card), p < 0.15 ? 0 : (p - 0.15) / 0.85);
      setHot(d, p);
      const now = p >= 1 ? d : null;
      if (now && now !== armed) vibrate(8);
      armed = now;
    };
    el.addEventListener('pointerdown', (e) => {
      if (st.busy || el.dataset.pos !== '0' || (e.pointerType === 'mouse' && e.button !== 0)) return;
      active = true;
      sx = lx = e.clientX; sy = ly = e.clientY; t0 = lt = performance.now();
      dx = dy = 0; vx = vy = 0; armed = null;
      pid = e.pointerId;
      onVideo = !!(e.target.closest && e.target.closest('video'));
      if (!onVideo) {
        el.setPointerCapture(e.pointerId);
        el.classList.add('dragging');
      }
    });
    el.addEventListener('pointermove', (e) => {
      if (!active) return;
      if (onVideo && !el.classList.contains('dragging')) {
        if (Math.hypot(e.clientX - sx, e.clientY - sy) < 10) return;
        try { el.setPointerCapture(pid); } catch { /* egal */ }
        el.classList.add('dragging');
      }
      const now = performance.now();
      const dt = Math.max(1, now - lt);
      vx = 0.8 * ((e.clientX - lx) / dt) + 0.2 * vx;
      vy = 0.8 * ((e.clientY - ly) / dt) + 0.2 * vy;
      lx = e.clientX; ly = e.clientY; lt = now;
      dx = e.clientX - sx; dy = e.clientY - sy;
      if (!raf) raf = requestAnimationFrame(apply);
    });
    const end = (e, cancelled) => {
      if (!active) return;
      active = false;
      if (raf) { cancelAnimationFrame(raf); raf = 0; }
      el.classList.remove('dragging');
      const dist = Math.hypot(dx, dy);
      if (!cancelled && dist < 8 && performance.now() - t0 < 450) {
        tapped = !onVideo; // Details erst beim folgenden click (sonst Geister-Klick); Tippen aufs Video gehört dem Video
        springBack(el);
        return;
      }
      const { d, p } = progress(dx, dy);
      const fling = (d === 'keep' && vx > 0.6) || (d === 'delete' && vx < -0.6) || (d === 'up' && vy < -0.6) || (d === 'later' && vy > 0.6);
      if (!cancelled && (p >= 1 || (fling && dist > 40))) commit(d, 'swipe', { dx, dy, vx, vy });
      else springBack(el);
    };
    el.addEventListener('click', () => {
      if (tapped && el.dataset.pos === '0') openDetails(card);
      tapped = false;
    });
    el.addEventListener('pointerup', (e) => end(e, false));
    el.addEventListener('pointercancel', (e) => end(e, true));
    // nur die eigene Erfassung zählt – bei Touch hält zuerst das <video> sie (implizit) und gibt sie ab
    el.addEventListener('lostpointercapture', (e) => { if (e.target === el) end(e, false); });
  }

  function springBack(el) {
    el.classList.add('spring');
    el.style.removeProperty('transform');
    delete el.dataset.stamp;
    deck.style.setProperty('--lift', '0');
    aurora.setDrag(null, 0);
    setHot(null, 0);
    setTimeout(() => el.classList.remove('spring'), 520);
  }

  function flyOut(el, action, from) {
    return new Promise((resolve) => {
      el.dataset.stamp = action;
      setHot(null, 0);
      if (reducedMotion()) {
        el.classList.add('flying', 'fade');
        setTimeout(resolve, 160);
        return;
      }
      const w = window.innerWidth;
      const hgt = window.innerHeight;
      const dy0 = from ? from.dy : 0;
      const dx0 = from ? from.dx : 0;
      const tr = {
        keep: `translate3d(${w * 1.25}px, ${dy0 + 60}px, 0) rotate(28deg)`,
        delete: `translate3d(${-w * 1.25}px, ${dy0 + 60}px, 0) rotate(-28deg)`,
        archive: `translate3d(${dx0}px, ${-hgt * 1.15}px, 0) rotate(${dx0 * 0.03}deg)`,
        private: `translate3d(${dx0}px, ${-hgt * 1.15}px, 0) rotate(${dx0 * 0.03}deg)`,
        later: `translate3d(${dx0}px, ${hgt * 1.15}px, 0) rotate(${dx0 * 0.03}deg)`,
      }[action];
      el.classList.add('flying');
      const delay = from ? 0 : 140; // Knopf/Taste: erst den Aufkleber zeigen
      setTimeout(() => {
        el.style.setProperty('transform', tr);
        el.style.setProperty('opacity', '0');
      }, delay);
      setTimeout(resolve, 290 + delay);
    });
  }

  // ── Entscheiden ──────────────────────────────────────────────────────
  async function commit(action, via, from) {
    const card = st.q[0];
    if (!card || st.busy) return;
    action = real(action, card);
    const el = st.els.get(card.key);
    let extra = {};
    if (action === 'delete' && card.confirm && card.type !== 'file') {
      if (el) springBack(el);
      st.busy = true;
      const ok = await confirmDelete({ name: card.title, n: card.n, b: card.b });
      st.busy = false;
      if (!ok) return;
      extra = { confirmed: true };
    }
    st.busy = true;
    vibrate(8);
    if (el) pauseAll(el);
    st.q.shift();
    if (card.section === 'open') {
      st.open = Math.max(0, st.open - 1);
      if (action === 'later') st.later += 1;
    } else if (action !== 'later') st.later = Math.max(0, st.later - 1);
    deck.style.setProperty('--lift', '0');
    aurora.pulse(action);
    const anim = el ? flyOut(el, action, from) : Promise.resolve();
    requestAnimationFrame(() => renderDeck());
    announce(`${card.title}: ${ACTION[action].done}.${st.q[0] ? ' Nächste Karte: ' + st.q[0].title : ''}`);
    ctx.round.add(card, action);
    send(card, action, extra);
    icloudHint(ctx, [card], action);
    await anim;
    if (el) { el.remove(); st.els.delete(card.key); }
    st.busy = false;
    if (action === 'later' && card.section === 'later' && !st.q.length) load(true);
    const top = deck.querySelector('.card[data-pos="0"]');
    if (top && via === 'key') top.focus({ preventScroll: true });
    if (ctx.round.complete()) finishRound();
  }

  async function finishRound() {
    if (st.finishing) return;
    st.finishing = true;
    st.busy = true;
    await settle();
    await celebrate.idle();
    await celebrate.enqueue(async () => {
      if (!ctx.round.state().items.length) return;
      const r = await celebrate.roundSummary(ctx, ctx.round);
      ctx.round.next();
      if (r === 'pause') ctx.go('home', {});
    });
    st.busy = false;
    st.finishing = false;
  }

  function send(card, action, extra) {
    const p = decide(ctx, target(card), action, extra)
      .then((res) => {
        st.inflight.delete(card.key);
        if (res && res.new) ctx.onNew(res.new);
      })
      .catch((e) => {
        if (e.status === 409 && e.code === 'confirm_required') {
          st.inflight.delete(card.key);
          st.q.unshift(card);
          ctx.round.undo();
          renderDeck(true);
          return;
        }
        if (e.status === 409 && e.code === 'gone') {
          st.inflight.delete(card.key);
          toast(`„${card.title}“ gibt es nicht mehr im Bestand – übersprungen.`);
          return;
        }
        if (e.status === 0 || e.status >= 500) {
          showError(ctx, e, () => send(card, action, extra));
          return;
        }
        st.inflight.delete(card.key);
        showError(ctx, e);
      });
    st.inflight.set(card.key, { card, p });
    return p;
  }

  async function settle() {
    await Promise.allSettled([...st.inflight.values()].map((v) => v.p));
  }

  /** „Einzeln ansehen“: Finder über dem Stapel; danach geht es mit den Karten weiter. */
  function split() {
    const card = st.q[0];
    if (!card || st.busy || card.type === 'file' || sheetOpen()) return;
    pauseAll(deck);
    openFinder(ctx, { type: card.type, root: card.root, path: card.path, kind: card.kind || undefined, title: card.title }, {
      onClose: (changed, info) => { if (changed && !(info && info.split)) refresh(); },
      onSplit: () => splitAsCards(card),
    });
  }

  /** Der alte Weg: Inhalt als einzelne Karten in den Stapel legen. */
  async function splitAsCards(card) {
    if (!card || st.busy || !st.q[0] || st.q[0].key !== card.key) return;
    const el = st.els.get(card.key);
    st.busy = true;
    if (el && !reducedMotion()) el.classList.add('opening');
    try {
      await settle();
      await decide(ctx, target(card), 'split');
      announce(`${card.title} wird einzeln angesehen.`);
      st.busy = false;
      await load(true);
    } catch (e) {
      st.busy = false;
      if (el) el.classList.remove('opening');
      showError(ctx, e, () => splitAsCards(card));
    }
  }

  // ── Detailblatt ──────────────────────────────────────────────────────
  function openDetails(card) {
    if (sheetOpen()) return;
    const tgt = target(card);
    const content = h('div', { class: 'details' });
    const facts = h('dl', { class: 'facts' });
    const fact = (k, v) => v && facts.append(h('dt', null, k), h('dd', null, v));
    if (card.type !== 'file') fact('Dateien', f.num(card.n));
    fact('Größe', f.bytes(card.b));
    fact(card.type === 'file' ? 'Geändert' : 'Zeitraum', card.type === 'file' ? f.date(card.m_min) : f.years(card.m_min, card.m_max));
    fact('Ort', fullWhere(card));
    const icl = icloudLabel(card);
    if (icl) fact(card.type === 'file' ? 'iCloud' : 'In iCloud', [card.type === 'file' ? (card.icloud === 2 ? 'in einem geteilten Album' : 'in der iCloud-Mediathek') : icl.replace(' in iCloud', ' Dateien'), icloudAsOf(ctx)].filter(Boolean).join(' – '));
    if (card.nas_only) fact('Speicherort', 'Nur auf dem NAS – nie in iCloud');
    const hint = hintText(card.suggestion);
    const list = h('div', { class: 'content-list' });
    const gallery = h('div', { class: 'gallery' });
    const hintEl = hint ? h('p', { class: `hint-line ${card.suggestion.action}` }, h('i', null), hint) : null;
    content.append(...[gallery, facts, hintEl, list].filter(Boolean));
    const noteId = `dn-${Math.random().toString(36).slice(2, 7)}`;
    const ta = h('textarea', { id: noteId, class: 'note-input', rows: '2', maxlength: '2000', placeholder: 'z. B. „gehört eigentlich zum Shop“' });
    ta.value = (card.own && card.own.note) || '';
    const saveBtn = h('button', { type: 'button', class: 'btn btn-quiet btn-small' }, 'Notiz speichern');
    saveBtn.addEventListener('click', async () => {
      saveBtn.disabled = true;
      try {
        const res = await decide(ctx, tgt, undefined, { note: ta.value });
        card.own = res.own;
        toast(ta.value.trim() ? 'Notiz gespeichert.' : 'Notiz entfernt.');
        const el = st.els.get(card.key);
        if (el && el.dataset.pos === '0') { el.remove(); st.els.delete(card.key); renderDeck(); }
      } catch (e) {
        showError(ctx, e);
      } finally {
        saveBtn.disabled = false;
      }
    });
    content.insertBefore(h('div', { class: 'note-form inline-note' },
      h('label', { for: noteId, class: 'label' }, 'Notiz'), ta,
      h('div', { class: 'note-row' }, h('p', { class: 'help' }, 'Landet im Ergebnis. Ausgeführt wird sie von Hand.'), saveBtn)), list);
    let footer = null;
    if (card.type !== 'file' && !(card.type === 'folder' && card.n === 0 && !card.subfolders)) {
      footer = h('div', { class: 'btn-row' },
        h('button', { type: 'button', class: 'btn btn-primary', onclick: () => { s.close(); split(); } }, h('span', { html: I.split }), 'Einzeln ansehen'));
    }
    const s = sheet({ title: card.title, subtitle: metaLine(card), content, footer });
    fillDetails(card, gallery, list);
  }

  async function fillDetails(card, gallery, list) {
    const top = st.els.get(card.key);
    if (top && top._tone) gallery.style.setProperty('--tone', top._tone['--tone']);
    if (card.type === 'file') {
      if (card.preview && card.clip) gallery.append(videoBox(ctx, card.preview, card.title, 'vbox big-pv'));
      else if (card.preview) gallery.append(h('img', { class: 'big-pv', src: api.previewUrl(ctx.s, card.preview), alt: `Vorschau von ${card.title}` }));
      else gallery.append(h('div', { class: 'big-ico-box', html: kindIcon(card.file_kind) }));
      if (card.text) gallery.append(h('pre', { class: 'excerpt-full' }, card.text));
      return;
    }
    const ids = card.previews || [];
    if (ids.length) {
      gallery.classList.add('gallery-grid');
      for (const id of ids.slice(0, 6)) gallery.append(h('img', { class: 'pv', src: api.previewUrl(ctx.s, id), alt: '', loading: 'lazy' }));
    } else gallery.remove();
    list.append(spinner('Inhalt wird geladen …'));
    let offset = 0;
    const more = async () => {
      try {
        const res = await api.get(`${api.coll(ctx.s)}/contents`, { type: card.type, root: card.root, path: card.path, kind: card.kind || undefined, offset, limit: 60 });
        list.querySelectorAll('.loading, .more-btn').forEach((x) => x.remove());
        if (offset === 0) {
          if (res.folders && res.folders.length) {
            list.append(h('h3', { class: 'list-h' }, `Ordner (${f.num(res.folders_total)})`));
            list.append(h('ul', { class: 'mini-list' }, res.folders.map((o) => h('li', null,
              h('span', { class: 'mini-ico', html: I.folder }), h('span', { class: 'mini-name' }, o.name),
              h('span', { class: 'mini-meta' }, o.empty ? 'leer' : `${f.files(o.n)} · ${f.bytes(o.b)}`)))));
          }
          if (res.total) list.append(h('h3', { class: 'list-h' }, `Dateien (${f.num(res.total)})`));
          list.append(h('ul', { class: 'mini-list files' }));
        }
        const ul = list.querySelector('ul.files');
        for (const d of res.files) {
          ul.append(h('li', null,
            d.preview ? h('img', { class: 'mini-pv', src: api.previewUrl(ctx.s, d.preview), alt: '', loading: 'lazy' }) : h('span', { class: 'mini-ico', html: kindIcon(d.kind) }),
            h('span', { class: 'mini-name' }, d.name),
            h('span', { class: 'mini-meta' }, `${f.bytes(d.s)} · ${f.date(d.m)}`)));
        }
        offset += res.files.length;
        if (offset < res.total) list.append(h('button', { type: 'button', class: 'btn btn-quiet more-btn', onclick: more }, `Weitere laden (${f.num(res.total - offset)})`));
      } catch (e) {
        list.querySelectorAll('.loading').forEach((x) => x.remove());
        list.append(h('p', { class: 'help' }, errorText(e)));
      }
    };
    more();
  }

  // ── Tastatur ─────────────────────────────────────────────────────────
  function onKey(e) {
    if (!st.q.length || sheetOpen() || document.querySelector('.cel.open')) return false;
    const t = e.target;
    if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable)) return false;
    if (e.metaKey || e.ctrlKey || e.altKey) return false;
    const a = KEYMAP[e.key];
    if (a) { e.preventDefault(); commit(a, 'key'); return true; }
    if (e.key === 'Enter' && (!t || !t.closest || !t.closest('button, a'))) { e.preventDefault(); split(); return true; }
    if (e.key === ' ' && (!t || !t.closest || !t.closest('button, a'))) { e.preventDefault(); openDetails(st.q[0]); return true; }
    return false;
  }

  async function refresh() {
    await settle();
    await load(true);
  }

  return { mount, unmount, onKey, refresh, settle };
}
