// Bereich „Aufräumen“: Vorschläge, je Gruppe „Ansehen“ und „Alle übernehmen“.
// Einzelne Einträge (oder alle mit einem Namen / alles in einem Ordner) lassen
// sich aus dem Vorschlag nehmen („Nicht vorschlagen“), Gruppen kommentieren und ausblenden. Das ist
// keine Entscheidung – der Eintrag bleibt offen, bis man ihn anders entscheidet.

import * as api from './api.js';
import { decide, noteSheet, showError } from './actions.js';
import * as f from './fmt.js';
import { I, kindIcon } from './icons.js';
import { T, errorText } from './text.js';
import { clear, confirmSheet, emptyState, h, sheet, spinner, toast, announce } from './ui.js';

const GROUP_ICON = {
  system: I.system,
  installer: I.installer,
  empty: I.tray,
  duplicates: I.stack,
  game_saves: I.game,
  device_backups: I.device,
};
const GROUP_COLOR = { system: 'slate', installer: 'orange', empty: 'graphite', duplicates: 'violet', game_saves: 'purple', device_backups: 'cyan' };

function groupMeta(g) {
  const parts = [];
  if (g.n) parts.push(f.files(g.n));
  if (g.folders) parts.push(g.folders === 1 ? '1 leerer Ordner' : `${f.num(g.folders)} leere Ordner`);
  if (g.b) parts.push(f.bytes(g.b));
  if (!parts.length) parts.push('nichts mehr offen');
  return parts.join(' · ');
}

function ruleLabel(r, rootLabel) {
  if (r.scope === 'name') return `Alle „${r.path}“`;
  const name = r.path ? r.path.split('/').pop() : rootLabel(r.root);
  return r.scope === 'folder' ? `Alles in „${name}“` : `„${name}“`;
}

export function createCleanup(ctx) {
  let root;
  let gen = 0;

  function mount(el) {
    root = el;
    if (!ctx.coll.index_generated) {
      clear(root).appendChild(emptyState({ ico: I.tray, title: T.noIndexTitle, text: 'Sobald der Bestand da ist, findest du hier Vorschläge zum schnellen Aufräumen.' }));
      return;
    }
    clear(root).appendChild(spinner('Vorschläge werden gesucht …'));
    load();
  }

  async function load() {
    const g = ++gen;
    try {
      const res = await api.get(`${api.coll(ctx.s)}/suggestions`);
      if (g !== gen) return;
      render(res.groups, res.hidden || []);
    } catch (e) {
      if (g !== gen) return;
      clear(root).appendChild(emptyState({ ico: I.info, title: 'Vorschläge konnten nicht geladen werden.', text: errorText(e),
        action: h('button', { type: 'button', class: 'btn btn-primary', onclick: () => mount(root) }, T.retry) }));
    }
  }

  function render(groups, hidden) {
    const out = h('div', { class: 'view view-clean' },
      h('p', { class: 'kicker' }, 'Vorschläge'),
      h('h1', { class: 'view-title' }, 'Schnell aufräumen'),
      h('p', { class: 'view-lead' }, 'Dateien, die meistens weg können oder ins Archiv gehören. Erst „Alle übernehmen“ entscheidet – und auch das lässt sich als Ganzes rückgängig machen. Unter „Ansehen“ kannst du einzelne Einträge mit „Nicht vorschlagen“ herausnehmen – sie bleiben dann offen.'));
    if (!groups.length) {
      out.appendChild(emptyState({ ico: I.sparkle, title: 'Keine Vorschläge offen.', text: 'Sieht aufgeräumt aus. Neue Vorschläge tauchen auf, wenn der NAS neue Dateien meldet.' }));
    } else {
      out.appendChild(h('ul', { class: 'groups' }, groups.map((g) => groupCard(g))));
    }
    out.appendChild(h('p', { class: 'help center' }, h('span', { class: 'inline-ico', html: I.shield }),
      ' Nie vorgeschlagen: alles unter secrets/ und documents/ (kein Löschen), Code-Projekte (Ordner mit .git, pyproject.toml, package.json …) und Dateien wie __init__.py, .gitkeep oder LICENSE.'));
    if (hidden.length) {
      out.appendChild(h('h2', { class: 'sec-h' }, 'Ausgeblendet', h('small', null, f.num(hidden.length))));
      out.appendChild(h('ul', { class: 'rows hidden-groups' }, hidden.map((g) => h('li', { class: 'row' },
        h('div', { class: 'row-main static' },
          h('span', { class: 'row-ico', html: GROUP_ICON[g.id] || I.sparkle }),
          h('span', { class: 'row-body' }, h('span', { class: 'row-name' }, g.title), h('span', { class: 'row-meta' }, groupMeta(g)))),
        h('button', { type: 'button', class: 'btn btn-quiet btn-small row-btn', onclick: () => setHidden(g, false) }, 'Einblenden')))));
    }
    clear(root).appendChild(out);
  }

  function groupCard(g) {
    const verb = g.action === 'archive' ? 'Archiv' : 'Löschen';
    const big = g.b ? f.bytes(g.b) : f.num(g.n + (g.folders || 0));
    const open = g.n + (g.folders || 0);
    return h('li', { class: `group rc-${GROUP_COLOR[g.id] || 'slate'}` },
      h('div', { class: 'group-field' },
        h('div', { class: 'group-big' }, big, h('small', null, groupMeta(g))),
        h('span', { class: 'group-ico', html: GROUP_ICON[g.id] || I.sparkle })),
      h('div', { class: 'group-body' },
        h('h2', { class: 'group-title' }, g.title, h('span', { class: `status-chip st-${g.action}` }, `Vorschlag: ${verb}`)),
        h('p', { class: 'group-text' }, g.explanation),
        g.note ? h('p', { class: 'group-note' }, h('span', { html: I.note }), h('span', null, g.note)) : null,
        g.examples && g.examples.length ? h('ul', { class: 'group-ex', 'aria-label': 'Beispiele' }, g.examples.map((b, i) => h('li', { style: { '--r': `${[-1.5, 1, -0.5][i % 3]}deg` } }, b.split('/').pop() || b))) : null,
        h('div', { class: 'btn-row group-btns' },
          h('button', { type: 'button', class: 'btn btn-quiet', onclick: () => openList(g) }, 'Ansehen'),
          h('button', { type: 'button', class: 'btn btn-primary dotbtn', disabled: !open, style: { '--c': g.action === 'archive' ? 'var(--arc)' : 'var(--del)' }, onclick: () => applyGroup(g) }, 'Alle übernehmen')),
        h('div', { class: 'group-links' },
          g.excluded ? h('button', { type: 'button', class: 'link-btn group-excl', onclick: () => openExcluded(g) },
            `${f.num(g.excluded)} nicht vorgeschlagen · anzeigen`) : null,
          h('button', { type: 'button', class: 'link-btn group-link', onclick: () => groupNote(g) }, g.note ? 'Notiz ändern' : 'Notiz schreiben'),
          h('button', { type: 'button', class: 'link-btn group-link', 'aria-label': `Vorschlag „${g.title}“ ausblenden`, onclick: () => setHidden(g, true) }, 'Ausblenden'))));
  }

  function groupNote(g, after) {
    const id = `gn-${g.id}`;
    const ta = h('textarea', { id, class: 'note-input', rows: '4', maxlength: '2000', placeholder: 'z. B. „__init__.py in Python-Projekten nicht löschen“', autofocus: true });
    ta.value = g.note || '';
    const save = h('button', { type: 'button', class: 'btn btn-primary' }, 'Notiz speichern');
    const s = sheet({
      title: 'Notiz zur Gruppe',
      subtitle: g.title,
      content: h('div', { class: 'note-form' }, h('label', { for: id, class: 'label' }, 'Was ist bei diesem Vorschlag wichtig?'), ta,
        h('p', { class: 'help' }, 'Die Notiz steht bei der Gruppe und im Ergebnis.')),
      footer: h('div', { class: 'btn-row' }, save),
    });
    save.addEventListener('click', async () => {
      save.disabled = true;
      try {
        await api.post(`${api.coll(ctx.s)}/suggestions/${g.id}/note`, { note: ta.value });
        g.note = ta.value.trim() || null;
        s.close();
        toast(g.note ? 'Notiz gespeichert.' : 'Notiz entfernt.');
        load();
        after && after();
      } catch (e) {
        save.disabled = false;
        showError(ctx, e);
      }
    });
  }

  async function setHidden(g, hidden) {
    try {
      const res = await api.post(`${api.coll(ctx.s)}/suggestions/${g.id}/hide`, { hidden });
      ctx.setUndo(res.undo_depth);
      const msg = hidden ? `„${g.title}“ ausgeblendet.` : `„${g.title}“ wieder eingeblendet.`;
      toast(msg, hidden ? { action: 'Rückgängig', onAction: () => ctx.undo() } : {});
      announce(msg);
      load();
    } catch (e) {
      showError(ctx, e, () => setHidden(g, hidden));
    }
  }

  async function exclude(g, rule, on) {
    const res = await api.post(`${api.coll(ctx.s)}/suggestions/${g.id}/exclude`, { ...rule, on });
    ctx.setUndo(res.undo_depth);
    return res;
  }

  async function applyGroup(g) {
    const what = g.action === 'archive' ? 'ins Archiv geben' : 'zum Löschen vormerken';
    const ok = await confirmSheet({
      title: `${g.title}: ${what}?`,
      text: [groupMeta(g), g.excluded ? `${f.num(g.excluded)} nicht vorgeschlagene Einträge bleiben offen.` : null, `${T.calm} Du kannst das als Ganzes rückgängig machen.`].filter(Boolean),
      confirm: 'Alle übernehmen',
      cancel: 'Doch nicht',
      danger: g.action === 'delete',
      tone: g.action === 'archive' ? 'archive' : null,
    });
    if (!ok) return;
    try {
      const res = await api.post(`${api.coll(ctx.s)}/suggestions/${g.id}/apply`, {});
      ctx.setProgress(res.progress);
      ctx.setUndo(res.undo_depth);
      if (res.new) ctx.onNew(res.new);
      const msg = `${g.title}: ${f.files(res.files || g.n)} übernommen.`;
      toast(msg, { action: 'Rückgängig', onAction: () => ctx.undo() });
      announce(msg);
      load();
    } catch (e) {
      if (e.code === 'empty') { toast('In dieser Gruppe ist nichts mehr offen.'); load(); return; }
      showError(ctx, e, () => applyGroup(g));
    }
  }

  // ── Liste einer Gruppe ──────────────────────────────────────────────
  function openList(g) {
    let dirty = false;
    const list = h('ul', { class: 'rows rows-compact sugg-list' });
    const noteBox = h('div', { class: 'group-note-box' });
    const box = h('div', null, h('p', { class: 'sheet-note' }, g.explanation),
      h('p', { class: 'sheet-note' }, '„Nicht vorschlagen“ nimmt eine Datei aus diesem Vorschlag – sie wird bei „Alle übernehmen“ übersprungen und bleibt offen. „Behalten“ entscheidet sie.'),
      noteBox, list);
    const footer = h('div', { class: 'btn-row' }, h('button', { type: 'button', class: 'btn btn-primary dotbtn', style: { '--c': g.action === 'archive' ? 'var(--arc)' : 'var(--del)' }, onclick: () => { s.close(); applyGroup(g); } }, 'Alle übernehmen'));
    const s = sheet({ title: g.title, subtitle: groupMeta(g), content: box, footer, wide: true, onClose: () => { if (dirty) load(); } });
    renderNote();
    let offset = 0;
    const more = async () => {
      box.querySelectorAll('.more-btn').forEach((x) => x.remove());
      box.appendChild(spinner());
      try {
        const res = await api.get(`${api.coll(ctx.s)}/suggestions/${g.id}`, { offset, limit: 100 });
        box.querySelectorAll('.loading').forEach((x) => x.remove());
        if (offset === 0 && !res.items.length) list.appendChild(h('li', { class: 'help' }, 'Nichts mehr offen in dieser Gruppe.'));
        for (const e of res.items) list.appendChild(item(g, e, s, () => { dirty = true; }));
        offset += res.items.length;
        if (offset < res.total) box.appendChild(h('button', { type: 'button', class: 'btn btn-quiet more-btn', onclick: more }, `Weitere laden (${f.num(res.total - offset)})`));
      } catch (e) {
        box.querySelectorAll('.loading').forEach((x) => x.remove());
        box.appendChild(h('p', { class: 'help' }, errorText(e)));
      }
    };
    more();

    function renderNote() {
      clear(noteBox).appendChild(h('button', { type: 'button', class: `link-btn group-note-btn${g.note ? ' has-note' : ''}`, onclick: () => groupNote(g, renderNote) },
        h('span', { html: I.note }), g.note ? g.note : 'Notiz zur Gruppe schreiben'));
    }
  }

  function item(g, e, s, onChange) {
    const name = e.path.split('/').pop() || e.root_label;
    const dir = e.path.includes('/') ? e.path.split('/').slice(0, -1) : [];
    const tgt = { type: e.type, root: e.root, path: e.path };
    const state = { excluded: false, kept: false, note: e.note || null };
    const noteEl = h('span', { class: 'row-meta row-note' });
    const exBtn = h('button', { type: 'button', class: 'chip-btn ex-btn', 'aria-pressed': 'false', onclick: toggleExclude }, h('span', { html: I.close }), 'Nicht vorschlagen');
    const keepBtn = h('button', { type: 'button', class: 'chip-btn keep-btn', onclick: keep }, h('span', { html: I.check }), 'Behalten');
    const moreBtn = h('button', { type: 'button', class: 'chip-btn', 'aria-label': `Mehr zu ${name}`, onclick: menu }, h('span', { html: I.more }));
    let body;
    if (e.type === 'folder') {
      const meta = e.n !== undefined && e.n !== null ? `${f.files(e.n)} offen · ${f.bytes(e.b)}` : 'leerer Ordner';
      body = h('span', { class: 'row-body' },
        h('span', { class: 'row-name' }, [e.root_label, ...e.path.split('/')].join(' › ')),
        h('span', { class: 'row-meta' }, meta), noteEl);
    } else {
      body = h('span', { class: 'row-body' },
        h('span', { class: 'row-name' }, name),
        h('span', { class: 'row-meta' }, [e.root_label, ...dir].join(' › ')),
        h('span', { class: 'row-meta' }, [f.bytes(e.s), f.date(e.m)].filter(Boolean).join(' · ')),
        e.original ? h('span', { class: 'row-meta row-keep' }, `Original bleibt: ${e.original}`) : null,
        noteEl);
    }
    const li = h('li', { class: 'row sugg-row' },
      h('div', { class: 'row-main static' },
        e.preview ? h('img', { class: 'row-thumb', src: api.previewUrl(ctx.s, e.preview), alt: '', loading: 'lazy' })
          : h('span', { class: 'row-ico', html: e.type === 'folder' ? I.folder : kindIcon(e.kind) }),
        body),
      h('div', { class: 'sugg-acts' }, exBtn, keepBtn, moreBtn));
    paint();
    return li;

    function paint() {
      li.classList.toggle('is-excluded', state.excluded);
      li.classList.toggle('is-kept', state.kept);
      exBtn.setAttribute('aria-pressed', state.excluded ? 'true' : 'false');
      exBtn.lastChild.textContent = state.excluded ? 'Wieder vorschlagen' : 'Nicht vorschlagen';
      keepBtn.disabled = state.kept;
      keepBtn.lastChild.textContent = state.kept ? 'Behalten ✓' : 'Behalten';
      noteEl.textContent = state.note ? `Notiz: ${state.note}` : '';
      noteEl.hidden = !state.note;
    }

    async function toggleExclude() {
      exBtn.disabled = true;
      try {
        await exclude(g, { scope: 'item', root: e.root, path: e.path }, !state.excluded);
        state.excluded = !state.excluded;
        onChange();
        paint();
        announce(`${name}: ${state.excluded ? 'wird nicht mehr vorgeschlagen' : 'wird wieder vorgeschlagen'}.`);
      } catch (err) {
        showError(ctx, err);
      } finally {
        exBtn.disabled = false;
      }
    }

    async function keep() {
      keepBtn.disabled = true;
      try {
        const res = await decide(ctx, tgt, 'keep');
        if (res && res.new) ctx.onNew(res.new);
        state.kept = true;
        onChange();
        paint();
        announce(`${name}: behalten.`);
      } catch (err) {
        keepBtn.disabled = false;
        showError(ctx, err);
      }
    }

    function menu() {
      const folder = dir.join('/');
      const folderName = dir.length ? dir[dir.length - 1] : e.root_label;
      const run = (rule, msg) => async () => {
        m.close();
        try {
          const res = await exclude(g, rule, true);
          onChange();
          toast(res.changed ? msg : 'Wurde schon nicht vorgeschlagen.', res.changed ? { action: 'Rückgängig', onAction: () => ctx.undo() } : {});
          s.close();
        } catch (err) {
          showError(ctx, err);
        }
      };
      const row = (ico, label, sub, fn) => h('button', { type: 'button', class: 'arow', onclick: fn },
        h('span', { class: 'arow-ico', html: ico }), h('span', { class: 'arow-text' }, h('span', { class: 'arow-label' }, label), h('span', { class: 'arow-sub' }, sub)));
      const m = sheet({
        title: name,
        subtitle: g.title,
        content: h('div', { class: 'act-more' },
          row(I.note, state.note ? 'Notiz ändern' : 'Notiz schreiben', 'Landet im Ergebnis', () => {
            m.close();
            noteSheet(ctx, tgt, name, state.note, () => {
              api.get(`${api.coll(ctx.s)}/contents`, { type: e.type, root: e.root, path: e.path }).then((r) => {
                state.note = r.note || null;
                paint();
              }, () => {});
            });
          }),
          e.type === 'file' ? row(I.close, `Alle „${name}“ nicht vorschlagen`, 'In dieser Gruppe – überall, wo die Datei so heißt',
            run({ scope: 'name', path: name }, `Alle „${name}“ werden nicht mehr vorgeschlagen.`)) : null,
          e.type === 'file' || dir.length ? row(I.folder, `Nichts aus „${folderName}“ vorschlagen`, 'Auch Unterordner',
            run({ scope: 'folder', root: e.root, path: e.type === 'file' ? folder : e.path }, `Aus „${folderName}“ wird nichts mehr vorgeschlagen.`)) : null),
      });
    }
  }

  // ── Ausgeschlossenes ────────────────────────────────────────────────
  function openExcluded(g) {
    let dirty = false;
    const rulesEl = h('ul', { class: 'rows rows-compact' });
    const itemsEl = h('ul', { class: 'rows rows-compact' });
    const box = h('div', null,
      h('p', { class: 'sheet-note' }, 'Nicht Vorgeschlagenes bleibt offen und ist nie Teil von „Alle übernehmen“. Entscheiden kannst du es trotzdem – auf den Karten oder im Ordner.'),
      h('h3', { class: 'list-h' }, 'Regeln'), rulesEl,
      h('h3', { class: 'list-h' }, 'Betroffene Einträge'), itemsEl);
    const s = sheet({ title: `${g.title}: nicht vorgeschlagen`, content: box, wide: true, onClose: () => { if (dirty) load(); } });
    const fill = async () => {
      clear(rulesEl).appendChild(spinner());
      clear(itemsEl);
      try {
        const res = await api.get(`${api.coll(ctx.s)}/suggestions/${g.id}`, { show: 'excluded', offset: 0, limit: 100 });
        clear(rulesEl);
        if (!res.rules.length) rulesEl.appendChild(h('li', { class: 'help' }, 'Keine Ausschlüsse mehr.'));
        for (const r of res.rules) {
          rulesEl.appendChild(h('li', { class: 'row' },
            h('div', { class: 'row-main static' },
              h('span', { class: 'row-ico', html: r.scope === 'folder' ? I.folder : r.scope === 'name' ? I.other : I.close }),
              h('span', { class: 'row-body' },
                h('span', { class: 'row-name' }, ruleLabel(r, ctx.rootLabel)),
                h('span', { class: 'row-meta' }, r.scope === 'item' ? [ctx.rootLabel(r.root), ...r.path.split('/').slice(0, -1)].join(' › ') : `${f.num(r.n)} ${r.n === 1 ? 'Eintrag' : 'Einträge'}`))),
            h('button', { type: 'button', class: 'btn btn-quiet btn-small row-btn', onclick: async () => {
              try {
                await exclude(g, { scope: r.scope, root: r.root, path: r.path }, false);
                dirty = true;
                toast('Wieder aufgenommen.', { action: 'Rückgängig', onAction: () => ctx.undo() });
                fill();
              } catch (err) { showError(ctx, err); }
            } }, 'Wieder vorschlagen')));
        }
        for (const e of res.items) {
          itemsEl.appendChild(h('li', { class: 'row' }, h('div', { class: 'row-main static' },
            e.preview ? h('img', { class: 'row-thumb', src: api.previewUrl(ctx.s, e.preview), alt: '', loading: 'lazy' })
              : h('span', { class: 'row-ico', html: e.type === 'folder' ? I.folder : kindIcon(e.kind) }),
            h('span', { class: 'row-body' },
              h('span', { class: 'row-name' }, e.path.split('/').pop() || e.root_label),
              h('span', { class: 'row-meta' }, [e.root_label, ...e.path.split('/').slice(0, -1)].join(' › '))))));
        }
        if (res.total > res.items.length) itemsEl.appendChild(h('li', { class: 'help' }, `… und ${f.num(res.total - res.items.length)} weitere.`));
        if (!res.items.length) itemsEl.appendChild(h('li', { class: 'help' }, 'Gerade betrifft das keine offenen Einträge.'));
      } catch (e) {
        clear(rulesEl).appendChild(h('li', { class: 'help' }, errorText(e)));
      }
    };
    fill();
    return s;
  }

  return { mount, unmount() { gen++; }, refresh: () => load() };
}
