// Bereich „Ordner“: Baum mit Status, Entscheidung direkt per Aktionsblatt.

import * as api from './api.js';
import { actionSheet, upFor } from './actions.js';
import { kindLabel } from './card.js';
import * as f from './fmt.js';
import { I, ROOM_ICON, kindIcon } from './icons.js';
import { openFinder } from './finder.js';
import { ringSvg } from './rings.js';
import { ACTION, STATUS, errorText } from './text.js';
import { clear, emptyState, h, spinner } from './ui.js';

const DECIDED = ['keep', 'delete', 'archive', 'private'];
const sumN = (z) => DECIDED.reduce((a, k) => a + ((z[k] && z[k].n) || 0), 0) + z.open.n;

export function segBar(z, cls = 'segbar') {
  const total = sumN(z) || 1;
  return h('span', { class: cls, 'aria-hidden': 'true' },
    DECIDED.map((k) => (z[k] && z[k].n ? h('span', { class: `seg seg-${k}`, style: { '--w': `${(100 * z[k].n) / total}%` } }) : null)));
}

/** Legende: Behalten, Löschen, das „Oben“ der Wurzel (Archiv/Privat), offen – plus alles, was sonst vorkommt. */
export function legendKeys(z, up) {
  return ['keep', 'delete', 'archive', 'private', 'open'].filter((k) => k === 'keep' || k === 'delete' || k === 'open' || k === up || (z[k] && z[k].n));
}

export function statusText(item) {
  const z = item.tally;
  const total = sumN(z);
  const own = item.own && item.own.action;
  if (own && ACTION[own] && own !== 'split' && (own === 'later' || item.status === own)) return { cls: own, text: ACTION[own].label };
  if (item.effective && item.effective.inherited && item.status === item.effective.action) return { cls: item.status, text: `${STATUS[item.status]} · geerbt` };
  if (item.status === 'mixed' || (item.status !== 'open' && item.status !== 'empty' && z.open.n)) {
    return { cls: 'mixed', text: `${f.pct(total - z.open.n, total)} % entschieden` };
  }
  if (item.status === 'open' && own === 'split') return { cls: 'open', text: 'Wird einzeln angesehen' };
  return { cls: item.status, text: STATUS[item.status] || item.status };
}

export function createFolders(ctx) {
  let root;
  let cur = { root: '', path: '' };
  let gen = 0;

  function mount(el, params) {
    root = el;
    cur = { root: params.root || '', path: params.path || '' };
    clear(root).appendChild(spinner('Ordner wird geladen …'));
    if (!ctx.coll.index_generated) {
      clear(root).appendChild(emptyState({ ico: I.tray, title: 'Noch kein Bestand da – der NAS meldet sich stündlich.', text: 'Sobald die erste Liste angekommen ist, siehst du hier alle Ordner.' }));
      return;
    }
    load();
  }

  async function load() {
    const g = ++gen;
    try {
      const res = await api.get(`${api.coll(ctx.s)}/node`, cur.root ? { root: cur.root, path: cur.path } : {});
      if (g !== gen) return;
      render(res);
    } catch (e) {
      if (g !== gen) return;
      clear(root).appendChild(emptyState({
        ico: I.info, title: e.status === 404 ? 'Diesen Ordner gibt es nicht mehr.' : 'Ordner konnte nicht geladen werden.',
        text: e.status === 404 ? 'Vielleicht wurde er seit dem letzten Abgleich verschoben.' : errorText(e),
        action: h('button', { type: 'button', class: 'btn btn-primary', onclick: () => ctx.go('folders', {}) }, 'Zur Übersicht'),
      }));
    }
  }

  function crumbs(res) {
    const nav = h('nav', { class: 'crumbs', 'aria-label': 'Pfad' });
    const ol = h('ol', null);
    const items = [{ label: ctx.coll.label, root: '', path: '' }, ...(res.crumbs || [])];
    items.forEach((c, i) => {
      const last = i === items.length - 1;
      ol.appendChild(h('li', null,
        last
          ? h('span', { class: 'crumb cur', 'aria-current': 'page' }, c.label)
          : h('a', { class: 'crumb', href: `#/folders?${new URLSearchParams(c.root ? { root: c.root, path: c.path } : {})}` }, c.label),
        last ? null : h('span', { class: 'crumb-sep', 'aria-hidden': 'true', html: I.chevR })));
    });
    nav.appendChild(ol);
    requestAnimationFrame(() => { nav.scrollLeft = nav.scrollWidth; });
    return nav;
  }

  function summary(res) {
    const z = res.tally;
    const st = statusText(res);
    const total = res.n;
    const legend = h('ul', { class: 'legend' },
      legendKeys(z, upFor(ctx, res.root)).map((k) => h('li', { class: `lg lg-${k}` },
        h('span', { class: 'lg-dot', 'aria-hidden': 'true' }), `${STATUS[k]} `, h('strong', null, `${f.pct(z[k].n, total)} %`))));
    const actions = h('div', { class: 'btn-row' });
    if (!res.is_root) {
      actions.appendChild(h('button', { type: 'button', class: 'btn btn-quiet', onclick: () => openActions({ ...res, type: 'folder', name: res.name }) },
        h('span', { html: I.more }), 'Entscheiden'));
    }
    if (res.n > 0) {
      actions.appendChild(h('button', { type: 'button', class: 'btn btn-primary', onclick: () => ctx.go('review', { root: res.root, path: res.path }) },
        h('span', { html: I.target }), 'Hier durchgehen'));
    }
    return h('section', { class: 'panel summary', 'aria-label': 'Dieser Ordner' },
      h('div', { class: 'sum-head' },
        h('span', { class: 'sum-ico', html: I.folder }),
        h('div', null,
          h('h2', { class: 'sum-title' }, res.name),
          h('p', { class: 'sum-meta' }, `${f.files(res.n)} · ${f.bytes(res.b)}`)),
        h('span', { class: `status-chip st-${st.cls}` }, st.text)),
      segBar(z, 'segbar segbar-lg'),
      legend,
      res.effective && res.effective.inherited
        ? h('p', { class: 'sheet-note' }, `Gilt durch „${res.effective.from_path.split('/').pop()}“: ${ACTION[res.effective.action].label}.`)
        : null,
      actions);
  }

  function roomFor(root, path) {
    const list = ctx.game && ctx.game.rooms;
    if (!list) return null;
    return list.find((r) => r.root === root && r.path === path) || null;
  }

  function roomHero(res, r) {
    const pct = Math.round(100 * r.share);
    const sub = r.state === 'done' ? `Aufgeräumt · ${f.files(res.n)} · ${f.bytes(res.b)}`
      : `${pct} % geklärt · noch ${f.num(r.cards || 0)} ${r.cards === 1 ? 'Karte' : 'Karten'}`;
    const z = res.tally;
    const total = res.n || 1;
    const btns = h('div', { class: 'btn-row' });
    if (r.state !== 'done' && res.n > 0) {
      btns.appendChild(h('button', { type: 'button', class: 'btn btn-primary', onclick: () => ctx.go('review', { root: res.root, path: res.path }) },
        h('span', { html: I.tabCards }), r.cards ? `${f.num(r.cards)} ${r.cards === 1 ? 'Karte' : 'Karten'} durchgehen` : 'Hier durchgehen'));
    }
    if (!res.is_root) btns.appendChild(h('button', { type: 'button', class: 'btn btn-quiet', onclick: () => openActions({ ...res, type: 'folder', name: res.name }) }, 'Entscheiden'));
    return h('section', { class: `room-hero rc-${r.color}`, 'aria-label': `Raum ${r.name}` },
      h('div', { class: 'rh-top' },
        h('span', { class: 'rh-ring', html: ringSvg(r.share, { kind: 'on', size: 92, width: 9 }) }),
        h('div', null, h('p', { class: 'kicker' }, r.protected ? 'Raum · geschützt' : 'Raum'), h('h2', { class: 'rh-name' }, r.name), h('p', { class: 'rh-sub' }, sub))),
      segBar(z, 'segbar segbar-lg'),
      h('ul', { class: 'legend' }, legendKeys(z, upFor(ctx, res.root)).map((k) => h('li', { class: `lg lg-${k}` },
        h('span', { class: 'lg-dot', 'aria-hidden': 'true' }), `${STATUS[k]} `, h('strong', null, `${f.pct(z[k].n, total)} %`)))),
      btns.children.length ? btns : null);
  }

  function row({ ico, name, meta, item, onOpen, onMore, thumb, navigates, rc }) {
    const st = statusText(item);
    return h('li', { class: `row st-${st.cls}${rc ? ` rc-${rc}` : ''}` },
      h('button', { type: 'button', class: 'row-main', onclick: onOpen },
        thumb ? h('img', { class: 'row-thumb', src: thumb, alt: '', loading: 'lazy' }) : h('span', { class: 'row-ico', html: ico }),
        h('span', { class: 'row-body' },
          h('span', { class: 'row-name' }, name),
          h('span', { class: 'row-meta' }, meta),
          h('span', { class: 'row-state' },
            h('span', { class: 'row-status' }, h('span', { class: 'dot', 'aria-hidden': 'true' }), st.text),
            segBar(item.tally))),
        navigates ? h('span', { class: 'row-chev', html: I.chevR }) : null),
      onMore ? h('button', { type: 'button', class: 'row-more', 'aria-label': `Entscheiden: ${name}`, html: I.more, onclick: onMore }) : null);
  }

  function render(res) {
    const out = h('div', { class: 'view view-ordner' });
    out.appendChild(crumbs(res));
    if (res.level === 'collection') {
      out.appendChild(h('h1', { class: 'view-title' }, 'Alle Ordner'));
      out.appendChild(h('p', { class: 'view-lead' }, 'Tippe auf einen Bereich, um hineinzugehen. Über ', h('span', { class: 'inline-ico', html: I.more }), ' entscheidest du einen Ordner direkt.'));
      out.appendChild(h('ul', { class: 'rows' }, res.children.map((k) => row({
        ico: ['photos', 'fotos'].includes(k.root) ? I.image : I.folder,
        name: k.name, meta: `${f.files(k.n)} · ${f.bytes(k.b)}`, item: k, navigates: true,
        onOpen: () => ctx.go('folders', { root: k.root, path: '' }),
      }))));
      clear(root).appendChild(out);
      return;
    }
    const room = roomFor(res.root, res.path);
    out.appendChild(room ? roomHero(res, room) : summary(res));
    if (res.children.length) {
      out.appendChild(h('h3', { class: 'section-h' }, `Ordner`, h('span', { class: 'section-n' }, f.num(res.children_total))));
      out.appendChild(h('ul', { class: 'rows' }, res.children.map((k) => {
        const kr = res.is_root ? roomFor(k.root, k.path) : null;
        return row({
        ico: kr ? ROOM_ICON(kr.symbol) : I.folder, rc: kr ? kr.color : null, name: k.name, item: k, navigates: true,
        meta: k.empty ? 'leer' : [f.files(k.n), f.bytes(k.b), k.icloud_n ? `${f.num(k.icloud_n)} in iCloud` : null, k.nas_only ? 'nur NAS' : null].filter(Boolean).join(' · '),
        onOpen: () => ctx.go('folders', { root: k.root, path: k.path }),
        onMore: () => openActions({ ...k, type: 'folder' }),
      });
      })));
      if (res.children_total > res.children.length) out.appendChild(h('p', { class: 'help' }, `… und ${f.num(res.children_total - res.children.length)} kleinere Ordner.`));
    }
    if (res.piles.length) {
      out.appendChild(h('h3', { class: 'section-h' }, 'Stapel', h('span', { class: 'section-n' }, f.num(res.piles.length))));
      out.appendChild(h('ul', { class: 'rows' }, res.piles.map((sp) => row({
        ico: kindIcon(sp.kind), name: sp.title, item: sp,
        thumb: sp.previews && sp.previews[0] ? api.previewUrl(ctx.s, sp.previews[0]) : null,
        meta: f.bytes(sp.b),
        onOpen: () => openPile(res, sp),
        onMore: () => openActions({ ...sp, type: 'pile', root: res.root, path: res.path, name: `${sp.title} in ${res.name}` }, res),
      }))));
    }
    if (res.files.length) {
      out.appendChild(h('h3', { class: 'section-h' }, 'Dateien', h('span', { class: 'section-n' }, f.num(res.files_total))));
      out.appendChild(h('ul', { class: 'rows' }, res.files.map((d) => fileRow(d))));
      if (res.files_total > res.files.length) out.appendChild(h('p', { class: 'help' }, `… und ${f.num(res.files_total - res.files.length)} weitere Dateien.`));
    }
    if (!res.children.length && !res.piles.length && !res.files.length) {
      out.appendChild(emptyState({ ico: I.folder, title: 'Dieser Ordner ist leer.', text: 'Du kannst ihn trotzdem entscheiden – zum Beispiel löschen.' }));
    }
    clear(root).appendChild(out);
  }

  function fileItem(d) {
    const own = d.own && d.own.action;
    const eff = d.effective && d.effective.action;
    const status = eff || 'open';
    const n = 1;
    const z = { keep: { n: 0 }, delete: { n: 0 }, archive: { n: 0 }, private: { n: 0 }, open: { n: 0 } };
    z[status].n = n;
    return { tally: z, status, own: d.own, effective: d.effective ? { ...d.effective, inherited: d.effective.type !== 'file' } : null, own };
  }

  function fileRow(d, after) {
    const item = fileItem(d);
    const open = () => openActions({ type: 'file', root: cur.root, path: d.path, name: d.name, n: 1, b: d.s, own: d.own, effective: item.effective, icloud: d.icloud }, null, after);
    return row({
      ico: kindIcon(d.kind), name: d.name, item,
      thumb: d.preview ? api.previewUrl(ctx.s, d.preview) : null,
      meta: [f.bytes(d.s), f.date(d.m), d.icloud === 2 ? 'Geteiltes Album' : d.icloud ? 'iCloud' : null, d.nas_only ? 'nur NAS' : null].filter(Boolean).join(' · '),
      onOpen: open, onMore: open,
    });
  }

  function openActions(item, parent, after) {
    const isFolder = item.type === 'folder';
    actionSheet(ctx, {
      title: item.name,
      subtitle: item.type === 'file' ? f.bytes(item.b) : `${f.files(item.n)} · ${f.bytes(item.b)}`,
      tgt: { type: item.type, root: item.root, path: item.path, kind: item.kind },
      own: item.own,
      effective: item.effective,
      n: item.n,
      b: item.b,
      confirm: item.confirm,
      item: { icloud: item.icloud, icloud_n: item.icloud_n },
      canSplit: item.type === 'pile' || (isFolder && item.n > 0 && !cur.listOnly),
      onSplit: item.type === 'pile' ? () => openPile(parent, item) : isFolder ? () => ctx.go('folders', { root: item.root, path: item.path }) : undefined,
      onScope: isFolder && item.n > 0 ? () => ctx.go('review', { root: item.root, path: item.path }) : undefined,
      onDone: () => { load(); after && after(); },
    });
  }

  function openPile(dir, sp) {
    openFinder(ctx, { type: 'pile', root: dir.root, path: dir.path, kind: sp.kind, title: sp.title }, {
      onClose: (changed) => { if (changed) load(); },
    });
  }

  return { mount, unmount() { gen++; }, refresh: () => load() };
}

export { kindLabel };
