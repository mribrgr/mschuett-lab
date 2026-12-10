// DOM-Helfer, Blätter (Dialoge), Hinweise, Bestätigungen.
// Nutzerdaten landen nur als Text im DOM (textContent), nie als HTML.

import { I } from './icons.js';

export function h(day, props, ...kids) {
  const el = document.createElement(day);
  if (props) {
    for (const [k, v] of Object.entries(props)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === 'class') el.className = v;
      else if (k === 'style') for (const [sk, sv] of Object.entries(v)) el.style.setProperty(sk, sv);
      else if (k === 'html') el.innerHTML = v; // nur vertrauenswürdige Konstanten (Symbole)
      else if (k === 'dataset') Object.assign(el.dataset, v);
      else if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2), v);
      else if (v === true) el.setAttribute(k, '');
      else el.setAttribute(k, String(v));
    }
  }
  add(el, kids);
  return el;
}

function add(el, kids) {
  for (const kid of kids) {
    if (kid === null || kid === undefined || kid === false) continue;
    if (Array.isArray(kid)) add(el, kid);
    else if (kid instanceof Node) el.appendChild(kid);
    else el.appendChild(document.createTextNode(String(kid)));
  }
}

export const icon = (svg, cls = '') => h('span', { class: `icon ${cls}`, html: svg });

export function clear(el) {
  while (el.firstChild) el.removeChild(el.firstChild);
  return el;
}

export const reducedMotion = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches;

export function vibrate(ms = 8) {
  try { if (navigator.vibrate) navigator.vibrate(ms); } catch { /* egal */ }
}

export const store = {
  get(k, d = null) { try { const v = localStorage.getItem(k); return v === null ? d : v; } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch { /* privates Fenster o. Ä. */ } },
};

// ── Ansage für Screenreader ────────────────────────────────────────────────
let liveTimer = 0;
export function announce(text) {
  const live = document.getElementById('live');
  if (!live) return;
  live.textContent = '';
  clearTimeout(liveTimer);
  liveTimer = setTimeout(() => { live.textContent = text; }, 60);
}

// ── Hinweise (Toasts) ──────────────────────────────────────────────────────
export function toast(msg, { action, onAction, error = false, timeout, lead } = {}) {
  const box = document.getElementById('toasts');
  const t = h('div', { class: `toast${error ? ' toast-error' : ''}`, role: error ? 'alert' : 'status' },
    lead || null,
    h('span', { class: 'toast-msg' }, msg));
  let done = false;
  const close = () => {
    if (done) return;
    done = true;
    t.classList.add('out');
    setTimeout(() => t.remove(), reducedMotion() ? 0 : 220);
  };
  if (action) {
    t.appendChild(h('button', { type: 'button', class: 'toast-btn', onclick: () => { close(); onAction && onAction(); } }, action));
  }
  box.appendChild(t);
  while (box.children.length > 3) box.firstElementChild.remove();
  requestAnimationFrame(() => t.classList.add('in'));
  setTimeout(close, timeout || (action ? 7000 : 3200));
  return close;
}

// ── Blätter ────────────────────────────────────────────────────────────────
const openSheets = [];
export const sheetOpen = () => openSheets.length > 0;

/**
 * Unteres Blatt als modaler Dialog. `content` ist ein Node.
 * Schließen per Escape, Tippen auf den Hintergrund, Wischen am Griff, Schließen-Knopf.
 */
export function sheet({ title, subtitle, content, footer, onClose, wide = false, labelledby }) {
  const layer = document.getElementById('layer');
  const prevFocus = document.activeElement;
  const tid = `sheet-t-${Math.random().toString(36).slice(2, 8)}`;
  const closeBtn = h('button', { type: 'button', class: 'icon-btn sheet-close', 'aria-label': 'Schließen', html: I.close });
  const head = h('div', { class: 'sheet-head' },
    h('div', { class: 'sheet-grip', 'aria-hidden': 'true' }),
    h('div', { class: 'sheet-titles' },
      title ? h('h2', { class: 'sheet-title', id: tid }, title) : null,
      subtitle ? h('p', { class: 'sheet-sub' }, subtitle) : null),
    closeBtn);
  const body = h('div', { class: 'sheet-body' }, content);
  const panel = h('div', {
    class: `sheet${wide ? ' sheet-wide' : ''}`, role: 'dialog', 'aria-modal': 'true',
    'aria-labelledby': labelledby || (title ? tid : null), tabindex: '-1',
  }, head, body, footer ? h('div', { class: 'sheet-foot' }, footer) : null);
  const scrim = h('div', { class: 'scrim' });
  const wrap = h('div', { class: 'sheet-wrap' }, scrim, panel);
  layer.appendChild(wrap);
  document.getElementById('app').setAttribute('inert', '');
  document.body.classList.add('sheet-open');
  const api = { el: panel, body, close, wrap };
  openSheets.push(api);
  requestAnimationFrame(() => {
    wrap.classList.add('open');
    const first = panel.querySelector('[autofocus]') || panel;
    first.focus({ preventScroll: true });
  });

  let closed = false;
  function close(result) {
    if (closed) return;
    closed = true;
    const i = openSheets.indexOf(api);
    if (i >= 0) openSheets.splice(i, 1);
    wrap.classList.remove('open');
    wrap.classList.add('closing');
    document.removeEventListener('keydown', onKey, true);
    setTimeout(() => wrap.remove(), reducedMotion() ? 0 : 260);
    if (!openSheets.length) {
      document.getElementById('app').removeAttribute('inert');
      document.body.classList.remove('sheet-open');
    }
    if (prevFocus && prevFocus.focus && document.contains(prevFocus)) prevFocus.focus({ preventScroll: true });
    onClose && onClose(result);
  }

  function onKey(e) {
    if (openSheets[openSheets.length - 1] !== api) return;
    if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(); return; }
    if (e.key === 'Tab') {
      const f = [...panel.querySelectorAll('button, [href], input, textarea, select, [tabindex]:not([tabindex="-1"])')]
        .filter((x) => !x.disabled && x.offsetParent !== null);
      if (!f.length) return;
      const first = f[0];
      const last = f[f.length - 1];
      if (e.shiftKey && (document.activeElement === first || document.activeElement === panel)) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    }
  }
  document.addEventListener('keydown', onKey, true);
  const opened = performance.now();
  scrim.addEventListener('click', () => { if (performance.now() - opened > 350) close(); });
  closeBtn.addEventListener('click', () => close());

  // Am Griff/Kopf nach unten wischen schließt
  let sy = null;
  let dy = 0;
  head.addEventListener('pointerdown', (e) => {
    if (e.target.closest('button')) return;
    sy = e.clientY; dy = 0;
    head.setPointerCapture(e.pointerId);
    panel.classList.add('dragging');
  });
  head.addEventListener('pointermove', (e) => {
    if (sy === null) return;
    dy = Math.max(0, e.clientY - sy);
    panel.style.setProperty('transform', `translate3d(0, ${dy}px, 0)`);
  });
  const end = () => {
    if (sy === null) return;
    sy = null;
    panel.classList.remove('dragging');
    panel.style.removeProperty('transform');
    if (dy > 90) close();
  };
  head.addEventListener('pointerup', end);
  head.addEventListener('pointercancel', end);
  return api;
}

/**
 * Vollbild-Ebene (Finder, Quick Look) als modaler Dialog. Zählt wie ein Blatt
 * (sheetOpen() ist wahr), damit Kartenstapel und Kopf keine Tasten bekommen.
 * `onKey(e)` sieht Tasten nur, solange die Ebene oben liegt; liefert es true,
 * ist die Taste verbraucht. Escape schließt sonst.
 */
export function overlay({ label, cls = '', onKey, onClose }) {
  const layer = document.getElementById('layer');
  const prevFocus = document.activeElement;
  const el = h('div', { class: `overlay ${cls}`, role: 'dialog', 'aria-modal': 'true', 'aria-label': label, tabindex: '-1' });
  layer.appendChild(el);
  document.getElementById('app').setAttribute('inert', '');
  document.body.classList.add('sheet-open');
  const api = { el, close, isTop: () => openSheets[openSheets.length - 1] === api };
  openSheets.push(api);
  requestAnimationFrame(() => {
    el.classList.add('open');
    el.focus({ preventScroll: true });
  });
  let closed = false;
  function close(result) {
    if (closed) return;
    closed = true;
    const i = openSheets.indexOf(api);
    if (i >= 0) openSheets.splice(i, 1);
    document.removeEventListener('keydown', key, true);
    el.classList.remove('open');
    el.classList.add('closing');
    setTimeout(() => el.remove(), reducedMotion() ? 0 : 220);
    if (!openSheets.length) {
      document.getElementById('app').removeAttribute('inert');
      document.body.classList.remove('sheet-open');
    }
    if (prevFocus && prevFocus.focus && document.contains(prevFocus)) prevFocus.focus({ preventScroll: true });
    onClose && onClose(result);
  }
  function key(e) {
    if (!api.isTop()) return;
    const t = e.target;
    const typing = t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable);
    if (!typing && !e.metaKey && !e.ctrlKey && !e.altKey && onKey && onKey(e)) { e.preventDefault(); e.stopPropagation(); return; }
    if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(); return; }
    if (e.key === 'Tab') {
      const f = [...el.querySelectorAll('button, [href], input, textarea, select, video[controls], [tabindex]:not([tabindex="-1"])')]
        .filter((x) => !x.disabled && x.offsetParent !== null);
      if (!f.length) return;
      const first = f[0];
      const last = f[f.length - 1];
      if (e.shiftKey && (document.activeElement === first || document.activeElement === el)) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    }
  }
  document.addEventListener('keydown', key, true);
  return api;
}

/** Bestätigung als Blatt. Liefert Promise<boolean>. */
export function confirmSheet({ title, text, confirm, cancel = 'Zurück', danger = false, tone }) {
  return new Promise((resolve) => {
    let result = false;
    // Bei Gefahr liegt der Fokus auf der sicheren Wahl (Enter bestätigt nichts aus Versehen)
    const yes = h('button', { type: 'button', class: `btn btn-primary${danger ? ' btn-danger' : ''}${tone ? ' btn-' + tone : ''}`, autofocus: !danger }, confirm);
    const no = h('button', { type: 'button', class: 'btn btn-quiet', autofocus: danger }, cancel);
    const s = sheet({
      title,
      content: h('div', { class: 'confirm' }, Array.isArray(text) ? text.map((t) => h('p', null, t)) : h('p', null, text)),
      footer: h('div', { class: 'btn-row' }, no, yes),
      onClose: () => resolve(result),
    });
    s.el.setAttribute('role', 'alertdialog');
    yes.addEventListener('click', () => { result = true; s.close(); });
    no.addEventListener('click', () => s.close());
  });
}

export function emptyState({ ico, title, text, action }) {
  return h('div', { class: 'empty' },
    h('div', { class: 'empty-ico', html: ico }),
    h('h2', { class: 'empty-title' }, title),
    text ? h('p', { class: 'empty-text' }, text) : null,
    action || null);
}

export function spinner(label = 'Lädt …') {
  return h('div', { class: 'loading', role: 'status' }, h('span', { class: 'spin', 'aria-hidden': 'true' }), h('span', null, label));
}
