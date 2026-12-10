// Karte (Ordner, Stapel, Datei) im Stil „Editorial Color“: Bilder randlos,
// darunter eine Fläche in der eigenen Farbe der Karte. Reines DOM.

import { previewUrl } from './api.js';
import * as f from './fmt.js';
import { I, ROOM_ICON, kindIcon } from './icons.js';
import { ACTION, TYPE } from './text.js';
import { applyVars, toneFor } from './tone.js';
import { icloudAsOf, icloudLabel, upFor } from './actions.js';
import { playButton } from './media.js';
import { h } from './ui.js';

export function kindLabel(ctx, kind, n = 2) {
  const l = ctx.kinds[kind] || ctx.kinds.other;
  return n === 1 ? l[0] : l[1];
}

export function where(card, max = 2) {
  const segs = card.parent ? card.parent.split('/') : [];
  const shown = segs.length > max ? ['…', ...segs.slice(-max)] : segs;
  return [card.root_label, ...shown].join(' › ');
}

export function fullWhere(card) {
  return [card.root_label, ...(card.parent ? card.parent.split('/') : [])].join(' / ');
}

export function metaLine(card) {
  if (card.type === 'folder') {
    if (card.n === 0) return card.subfolders ? 'Nur leere Unterordner' : 'Leerer Ordner';
    return [f.files(card.n), f.bytes(card.b), f.years(card.m_min, card.m_max)].filter(Boolean).join(' · ');
  }
  if (card.type === 'pile') return [f.bytes(card.b), f.years(card.m_min, card.m_max)].filter(Boolean).join(' · ');
  return [f.bytes(card.b), f.date(card.m_min)].filter(Boolean).join(' · ');
}

export function hintText(v) {
  if (!v) return null;
  const a = v.action === 'archive' ? 'ins Archiv' : ACTION[v.action].label.toLowerCase();
  if (v.group === 'duplicates' && v.original) return `Vorschlag: ${a} – Kopie von ${v.original}`;
  return `Vorschlag: ${a} – ${v.reason}`;
}

export function ariaSummary(card) {
  const typeName = card.type === 'pile' ? 'Stapel' : TYPE[card.type];
  const parts = [`${typeName}: ${card.title}`, metaLine(card), `in ${fullWhere(card)}`];
  const hint = hintText(card.suggestion);
  if (hint) parts.push(hint);
  if (card.nas_only) parts.push('Nur auf dem NAS');
  if (card.icloud || card.icloud_n) parts.push(card.icloud === 2 ? 'In einem geteilten iCloud-Album' : card.icloud ? 'In iCloud' : `${card.icloud_n} in iCloud`);
  if (card.own && card.own.note) parts.push(`Notiz: ${card.own.note}`);
  return parts.join('. ');
}

export function roomInfo(ctx, card) {
  const list = ctx.game && ctx.game.rooms;
  if (!card.room || !list) return null;
  return list.find((r) => r.id === card.room) || null;
}

function img(ctx, id, imgs) {
  const el = h('img', { class: 'pv', src: previewUrl(ctx.s, id), alt: '', decoding: 'async', draggable: 'false' });
  el.addEventListener('error', () => { el.classList.add('pv-missing'); el.removeAttribute('src'); });
  imgs.push(el);
  return el;
}

function ext(name) {
  if (!name.includes('.')) return '';
  return name.split('.').pop().toUpperCase().slice(0, 5);
}

function media(card, ctx, imgs) {
  if (card.type === 'file') {
    const kind = card.file_kind;
    if (card.preview) {
      const fit = kind === 'image' || kind === 'video' ? 'cover' : 'contain';
      const box = h('div', { class: `card-media single fit-${fit}` }, img(ctx, card.preview, imgs));
      if (kind === 'video') {
        // Abspielen nur über den Knopf – Ziehen auf der Karte bleibt ein Wisch
        box.appendChild(card.clip ? playButton(ctx, box, card.preview, { label: card.title }) : h('span', { class: 'play', html: I.video }));
      }
      return box;
    }
    if (card.text) return h('div', { class: 'card-media' }, h('div', { class: 'paper' }, h('p', null, card.text)));
    return h('div', { class: 'card-media' }, h('div', { class: 'poster' },
      h('span', { class: 'poster-ext', 'aria-hidden': 'true' }, ext(card.title) || kindLabel(ctx, kind, 1)),
      h('span', { class: 'pglyph', html: kindIcon(kind) })));
  }
  const ids = (card.previews || []).filter(Boolean);
  if (card.type === 'pile') {
    if (ids.length) {
      const n = ids.length >= 9 ? 9 : ids.length >= 6 ? 6 : ids.length >= 4 ? 4 : ids.length >= 2 ? 2 : 1;
      return h('div', { class: 'card-media' }, h('div', { class: `sheet9 g${n}` }, ids.slice(0, n).map((id) => img(ctx, id, imgs))));
    }
    return h('div', { class: 'card-media' }, h('div', { class: 'poster' },
      h('span', { class: 'poster-big' }, f.num(card.n)),
      h('span', { class: 'poster-cap' }, kindLabel(ctx, card.kind, card.n)),
      h('span', { class: 'pglyph', html: kindIcon(card.kind) })));
  }
  if (ids.length) {
    const use = ids.slice(0, 6);
    return h('div', { class: 'card-media' }, h('div', { class: `mosaic m${use.length}` }, use.map((id) => img(ctx, id, imgs))));
  }
  if (!card.n) {
    return h('div', { class: 'card-media' }, h('div', { class: 'poster' },
      h('span', { class: 'poster-ext' }, 'leer'), h('span', { class: 'pglyph', html: I.folder })));
  }
  const kinds = (card.kinds || []).slice(0, 4);
  return h('div', { class: 'card-media' }, h('div', { class: 'poster' },
    h('div', { class: 'ptiles', 'aria-hidden': 'true' }, kinds.map(([k, n]) => h('div', { class: 'ptile', style: { '--kl': `var(--kl-${k})` } },
      h('span', { html: kindIcon(k) }), h('b', null, f.num(n)), h('span', null, kindLabel(ctx, k, n))))),
    h('span', { class: 'pglyph', html: I.folder })));
}

function kindBar(card, ctx) {
  const kinds = card.kinds || [];
  if (card.type !== 'folder' || !kinds.length) return [];
  const total = kinds.reduce((a, x) => a + x[2], 0) || 1;
  const top = kinds.slice(0, 2);
  const restB = kinds.slice(2).reduce((a, x) => a + x[2], 0);
  const legend = top.map(([k, , b]) => h('span', { style: { '--kl': `var(--kl-${k})` } }, h('b', null), `${kindLabel(ctx, k)} ${f.pct(b, total)} %`));
  if (restB > 0) legend.push(h('span', { style: { '--kl': 'var(--kl-other)' } }, h('b', null), `Rest ${f.pct(restB, total)} %`));
  return [
    h('div', { class: 'kbar', 'aria-hidden': 'true' }, kinds.slice(0, 6).map(([k, , b]) => h('i', { style: { '--w': `${Math.max(2, (100 * b) / total)}%`, '--kl': `var(--kl-${k})` } }))),
    h('p', { class: 'klegend' }, legend),
  ];
}

function titleClass(t) {
  const n = [...t].length;
  return n <= 10 ? '' : n <= 15 ? 'long' : 'xlong';
}

export function buildCard(card, ctx, handlers = {}) {
  const imgs = [];
  const typeIco = card.type === 'folder' ? I.folder : card.type === 'pile' ? I.stack : kindIcon(card.file_kind);
  const typeLabel = card.type === 'file' ? (card.text ? 'Text' : kindLabel(ctx, card.file_kind, 1)) : TYPE[card.type];
  const room = roomInfo(ctx, card);
  const hint = hintText(card.suggestion);
  const note = card.own && card.own.note;
  let eyebrow;
  if (card.type === 'folder') eyebrow = [where(card), card.subfolders ? `${f.num(card.subfolders)} Unterordner` : null].filter(Boolean).join(' · ');
  else if (card.type === 'pile') eyebrow = `Stapel in ${[card.root_label, ...(card.parent ? card.parent.split('/').slice(-2) : [])].join(' › ')}`;
  else eyebrow = where(card, 3);
  const canSplit = (card.type === 'folder' && (card.n > 0 || card.subfolders)) || card.type === 'pile';
  const stop = (e) => e.stopPropagation();
  const splitBtn = canSplit ? h('button', { type: 'button', class: 'pbtn', onpointerdown: stop, onclick: (e) => { e.stopPropagation(); handlers.onSplit && handlers.onSplit(); } },
    h('span', { html: I.split }), 'Einzeln ansehen') : null;
  const detailBtn = h('button', { type: 'button', class: 'pbtn', onpointerdown: stop, onclick: (e) => { e.stopPropagation(); handlers.onDetails && handlers.onDetails(); } },
    h('span', { html: I.info }), 'Details');
  const el = h('article', {
    class: `card card-${card.type}${card.section === 'later' ? ' is-later' : ''}`,
    'aria-roledescription': 'Karte',
    'aria-label': ariaSummary(card),
    dataset: { key: card.key },
  },
  media(card, ctx, imgs),
  h('div', { class: 'card-top' },
    h('span', { class: 'cchip' }, h('span', { html: typeIco }), typeLabel),
    room ? h('span', { class: `cchip cchip-room rc-${room.color}` }, h('span', { class: 'rdot', html: ROOM_ICON(room.symbol) }), room.name) : null,
    card.section === 'later' ? h('span', { class: 'cchip later' }, h('span', { html: I.clock }), 'Später') : null,
    card.nas_only ? h('span', { class: 'cchip cchip-nas', title: 'Liegt schon nur auf dem NAS' }, h('span', { html: I.lock }), 'Nur NAS') : null,
    icloudLabel(card) ? h('span', { class: `cchip cchip-icloud${card.icloud === 2 ? ' shared' : ''}`, title: icloudAsOf(ctx) || null },
      h('span', { html: I.cloud }), icloudLabel(card)) : null),
  h('div', { class: 'card-panel' },
    h('p', { class: 'eyebrow' }, eyebrow),
    h('h2', { class: `ctitle ${titleClass(card.title)}` }, card.title),
    h('p', { class: 'cmeta' }, metaLine(card)),
    kindBar(card, ctx),
    hint ? h('p', { class: `chint ${card.suggestion.action}` }, h('i', null), h('span', null, hint)) : null,
    note ? h('p', { class: 'cnote' }, h('span', { html: I.note }), h('span', null, note)) : null,
    h('div', { class: 'prow' }, splitBtn, detailBtn)),
  ['keep', 'delete', upFor(ctx, card.root), 'later'].map((a) => h('span', { class: `stamp stamp-${a}`, 'aria-hidden': 'true' },
    h('span', { html: { keep: I.check, delete: I.x, archive: I.up, private: I.lock, later: I.down }[a] }), ACTION[a].stamp)));
  toneFor(card, imgs, (vars) => {
    applyVars(el, vars);
    el._tone = vars;
    if (handlers.onTone) handlers.onTone(el, vars);
  }, room);
  return el;
}

export function preload(card, ctx) {
  const ids = card.type === 'file' ? (card.preview ? [card.preview] : []) : (card.previews || []).slice(0, card.type === 'pile' ? 9 : 6);
  for (const id of ids) {
    const im = new Image();
    im.decoding = 'async';
    im.src = previewUrl(ctx.s, id);
  }
}
