// Entscheiden (gemeinsam für Karten, Ordner-Ansicht, Detailblatt).

import * as api from './api.js';
import * as f from './fmt.js';
import { I } from './icons.js';
import { ACTION, errorText, T } from './text.js';
import { confirmSheet, h, sheet, toast, announce } from './ui.js';

/** Darstellung je Aktion (Dock, Leisten, Quick Look). */
export const ACT_UI = {
  keep: { cls: 'keep', ico: I.check, text: 'Behalten' },
  delete: { cls: 'del', ico: I.x, text: 'Löschen' },
  archive: { cls: 'arc', ico: I.up, text: 'Archiv' },
  private: { cls: 'priv', ico: I.lock, text: 'Privat', sub: 'nur NAS, nie iCloud' },
  later: { cls: 'later', ico: I.down, text: 'Später' },
};

/** „Nach oben“ ist je Wurzel Archiv oder Privat (Foto-Wurzeln: nur NAS, nie iCloud). */
export function upFor(ctx, root) {
  const r = (ctx.coll && ctx.coll.roots || []).find((x) => x.id === root);
  return r && r.up === 'private' ? 'private' : 'archive';
}

/** Die vier Aktionen in Dock-Reihenfolge für eine Wurzel. */
export const actionsFor = (ctx, root) => ['delete', upFor(ctx, root), 'later', 'keep'];

/** „laut Abgleich vom 26. Nov. 2026“ – oder leer, wenn der NAS kein Datum geschickt hat. */
export function icloudAsOf(ctx) {
  const d = ctx.coll && ctx.coll.icloud_as_of;
  return d ? `laut Abgleich vom ${f.date(Date.parse(d) / 1000) || d}` : '';
}

export function icloudLabel(it) {
  if (it.icloud === 2) return 'Geteiltes Album';
  if (it.icloud === 1) return 'iCloud';
  if (it.icloud_n) return `${f.num(it.icloud_n)} in iCloud`;
  return '';
}

/** Einmal je Sitzung: Löschen/Privat bei etwas, das in iCloud liegt. */
export function icloudHint(ctx, items, action) {
  if (action !== 'delete' && action !== 'private') return;
  if (!items.some((it) => it && (it.icloud || it.icloud_n))) return;
  const k = `tidy.icloudHint.${ctx.s}`;
  try { if (sessionStorage.getItem(k)) return; sessionStorage.setItem(k, '1'); } catch { /* privates Fenster: dann eben öfter */ }
  toast(T.icloudHint, { timeout: 11000, lead: h('span', { class: 'toast-ico', html: I.cloud }) });
}

export function target(x) {
  return { type: x.type, root: x.root, path: x.path, kind: x.kind || undefined };
}

/** POST /entscheiden. Wirft ApiError; aktualisiert Kopf (Fortschritt/Rückgängig). */
export async function decide(ctx, tgt, action, extra = {}) {
  const body = { ...tgt, ...extra };
  if (action !== undefined) body.action = action;
  const res = await api.post(`${api.coll(ctx.s)}/decide`, body);
  if (res && res.progress) ctx.setProgress(res.progress);
  if (res && res.undo_depth !== undefined) ctx.setUndo(res.undo_depth);
  return res;
}

export function confirmDelete({ name, n, b }) {
  return confirmSheet({
    title: `${f.files(n)} zum Löschen vormerken?`,
    text: [`„${name}“ · ${f.bytes(b)}`, `${T.calm} Du kannst das jederzeit rückgängig machen.`],
    confirm: 'Zum Löschen vormerken',
    cancel: 'Doch nicht',
    danger: true,
  });
}

export function showError(ctx, e, retry) {
  if (e && e.status === 401) {
    toast(T.loggedOut, { action: T.reload, onAction: () => location.reload(), error: true, timeout: 20000 });
    return;
  }
  toast(errorText(e), retry && (!e || e.status === 0 || e.status >= 500) ? { action: T.retry, onAction: retry, error: true } : { error: true });
}

const DESCR = {
  keep: 'bleibt, wo es ist',
  delete: 'erst später, in den Papierkorb',
  archive: 'bleibt, aber aus dem Weg',
  private: 'nur NAS, nie iCloud',
  later: 'kommt am Ende noch mal',
};

/**
 * Aktionsblatt für eine Zeile/Karte.
 * opts: { title, subtitle, tgt, eigene, wirksam, n, b, bestaetigen, canSplit, onScope, onDone, onSplit }
 */
export function actionSheet(ctx, opts) {
  const own = opts.own && opts.own.action;
  const list = h('div', { class: 'act-list act-pills', role: 'group', 'aria-label': 'Entscheidung' });
  let s;
  const run = async (action) => {
    if (opts.item) icloudHint(ctx, [opts.item], action);
    if (action === 'delete' && opts.confirm && opts.tgt.type !== 'file') {
      s.close();
      const ok = await confirmDelete({ name: opts.title, n: opts.n, b: opts.b });
      if (!ok) return;
      return send(action, { confirmed: true });
    }
    s.close();
    return send(action);
  };
  const send = async (action, extra) => {
    try {
      const res = await decide(ctx, opts.tgt, action, extra);
      const label = action === 'reset' ? 'zurückgesetzt' : ACTION[action].done;
      announce(`${opts.title}: ${label}.`);
      if (action === 'reset') toast(`„${opts.title}“ ist wieder offen.`);
      if (ctx.onNew && res) ctx.onNew(res.new);
      opts.onDone && opts.onDone(action);
    } catch (e) {
      showError(ctx, e, () => send(action, extra));
    }
  };
  const glyph = { keep: I.check, delete: I.x, archive: I.up, private: I.lock, later: I.down };
  for (const a of ['keep', 'delete', upFor(ctx, opts.tgt.root), 'later']) {
    const cur = own === a;
    list.appendChild(h('button', { type: 'button', class: `apill ${a}${cur ? ' is-current' : ''}`, 'aria-pressed': cur ? 'true' : 'false', onclick: () => run(a) },
      h('span', { html: glyph[a] }),
      h('span', null, h('b', null, ACTION[a].long || ACTION[a].label), h('small', null, cur ? 'aktuell' : DESCR[a]))));
  }
  const more = h('div', { class: 'act-more' });
  const row = (ico, label, sub, fn, cls = '') => h('button', { type: 'button', class: `arow ${cls}`, onclick: fn },
    h('span', { class: 'arow-ico', html: ico }), h('span', { class: 'arow-text' }, h('span', { class: 'arow-label' }, label), h('span', { class: 'arow-sub' }, sub)));
  if (opts.canSplit) more.appendChild(row(I.split, 'Einzeln ansehen', 'Inhalt Stück für Stück entscheiden', () => { s.close(); opts.onSplit ? opts.onSplit() : run('split'); }));
  if (opts.onScope) more.appendChild(row(I.target, 'Hier durchgehen', 'Nur diesen Ordner als Karten durchgehen', () => { s.close(); opts.onScope(); }));
  more.appendChild(row(I.note, opts.own && opts.own.note ? 'Notiz ändern' : 'Notiz schreiben', 'z. B. „gehört eigentlich zum Shop“',
    () => { s.close(); noteSheet(ctx, opts.tgt, opts.title, opts.own && opts.own.note, opts.onDone); }));
  if (own) more.appendChild(row(I.reset, 'Zurücksetzen', 'Entscheidung entfernen – wieder offen', () => run('reset')));
  const inherited = opts.effective && opts.effective.inherited
    ? h('p', { class: 'sheet-note' }, `Gilt schon durch „${opts.effective.from_path.split('/').pop() || 'übergeordneten Ordner'}“: ${ACTION[opts.effective.action].label}. Eine eigene Entscheidung hier hat Vorrang.`)
    : null;
  s = sheet({ title: opts.title, subtitle: opts.subtitle, content: h('div', null, inherited, list, more) });
  return s;
}

export function noteSheet(ctx, tgt, title, current, onDone) {
  const id = `n-${Math.random().toString(36).slice(2, 7)}`;
  const ta = h('textarea', { id, class: 'note-input', rows: '4', maxlength: '2000', placeholder: 'z. B. „gehört eigentlich zum Shop“', autofocus: true });
  ta.value = current || '';
  const save = h('button', { type: 'button', class: 'btn btn-primary' }, 'Notiz speichern');
  const s = sheet({
    title: 'Notiz',
    subtitle: title,
    content: h('div', { class: 'note-form' },
      h('label', { for: id, class: 'label' }, 'Was soll mit diesem Eintrag passieren?'),
      ta,
      h('p', { class: 'help' }, 'Notizen landen im Ergebnis. Ausgeführt werden sie von Hand.')),
    footer: h('div', { class: 'btn-row' }, save),
  });
  save.addEventListener('click', async () => {
    save.disabled = true;
    try {
      await decide(ctx, tgt, undefined, { note: ta.value });
      s.close();
      toast(ta.value.trim() ? 'Notiz gespeichert.' : 'Notiz entfernt.');
      onDone && onDone('note');
    } catch (e) {
      save.disabled = false;
      showError(ctx, e);
    }
  });
  return s;
}
