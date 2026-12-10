// Bereich „Ergebnis“: Summen, je Ordner, Notizen, Config-Download.

import * as api from './api.js';
import * as f from './fmt.js';
import { ACTION_ICON, I } from './icons.js';
import { segBar } from './folders.js';
import { icloudAsOf } from './actions.js';
import { ACTION, STATUS, T, errorText } from './text.js';
import { clear, emptyState, h, spinner } from './ui.js';

export function createResult(ctx) {
  let root;
  let gen = 0;

  function mount(el) {
    root = el;
    if (!ctx.coll.index_generated) {
      clear(root).appendChild(emptyState({ ico: I.tray, title: T.noIndexTitle, text: 'Sobald der Bestand da ist, siehst du hier, was bleibt und was weg kann.' }));
      return;
    }
    clear(root).appendChild(spinner('Ergebnis wird berechnet …'));
    load();
  }

  async function load() {
    const g = ++gen;
    try {
      const res = await api.get(`${api.coll(ctx.s)}/result`);
      if (g !== gen) return;
      ctx.setProgress(res.progress);
      render(res);
    } catch (e) {
      if (g !== gen) return;
      clear(root).appendChild(emptyState({ ico: I.info, title: 'Ergebnis konnte nicht geladen werden.', text: errorText(e),
        action: h('button', { type: 'button', class: 'btn btn-primary', onclick: () => mount(root) }, T.retry) }));
    }
  }

  function tile(k, z, fs, ic) {
    const icon = k === 'open' ? I.clock : ACTION_ICON[k];
    const label = k === 'open' ? 'Noch offen' : k === 'private' ? 'Privat · nur NAS' : STATUS[k];
    const inCloud = (k === 'delete' || k === 'private') && ic && ic[k];
    return h('li', { class: `tile tile-${k}` },
      h('span', { class: 'tile-ico', html: icon }),
      h('span', { class: 'tile-label' }, label),
      h('span', { class: 'tile-big' }, f.bytes(z.b)),
      h('span', { class: 'tile-sub' }, `${f.files(z.n)} · ${f.pct(z.b, fs.bytes)} %`),
      inCloud ? h('span', { class: 'tile-icloud' }, h('span', { html: I.cloud }), `${f.num(ic[k])} davon liegen in iCloud`) : null);
  }

  function render(res) {
    const fs = res.progress;
    const a = fs.actions;
    const out = h('div', { class: 'view view-result' });
    const pct = f.pct(fs.decided_bytes, fs.bytes);
    out.appendChild(h('p', { class: 'kicker' }, `Bestand vom ${f.indexTime(res.index_generated)} · ${f.num(res.rules)} ${res.rules === 1 ? 'Regel' : 'Regeln'}`));
    out.appendChild(h('h1', { class: 'view-title' }, 'Ergebnis'));
    out.appendChild(h('div', { class: 'giant' }, h('b', null, `${pct} %`), h('span', null, 'geklärt')));
    const w = (k) => `${(100 * a[k].b) / (fs.bytes || 1)}%`;
    // Archiv und Privat nur, wenn es eine Wurzel dafür gibt (oder schon etwas darin liegt)
    const ups = new Set((ctx.coll.roots || []).map((r) => r.up || 'archive'));
    const keys = ['keep', 'delete', 'archive', 'private'].filter((k) => k === 'keep' || k === 'delete' || ups.has(k) || a[k].n);
    const name = (k) => (k === 'private' ? 'Privat' : STATUS[k]);
    out.appendChild(h('div', { class: 'bigbar', role: 'img', 'aria-label': `${keys.map((k) => `${name(k)} ${f.pct(a[k].b, fs.bytes)} %`).join(', ')}, offen ${f.pct(a.open.b, fs.bytes)} %` },
      keys.map((k) => (a[k].b ? h('span', { class: `bb-${k}`, style: { '--w': w(k) } }) : null))));
    out.appendChild(h('p', { class: 'view-lead' }, `${f.num(fs.decided_files)} von ${f.num(fs.files)} Dateien haben eine Entscheidung. `, h('b', null, T.calm)));
    out.appendChild(h('ul', { class: 'tiles' }, [...keys, 'open'].map((k) => tile(k, a[k], fs, res.icloud))));
    const icN = res.icloud ? res.icloud.delete + res.icloud.private : 0;
    if (icN) {
      out.appendChild(h('p', { class: 'help icloud-note' }, h('span', { class: 'inline-ico', html: I.cloud }),
        ` ${f.num(icN)} davon liegen in iCloud${icloudAsOf(ctx) ? ` (${icloudAsOf(ctx)})` : ''}. Nach dem Umsetzen bekommst du auf dem NAS eine Liste, was du in iCloud entfernen musst – auf dem NAS bleibt alles erhalten.`));
    }

    // Config
    const nixHref = `${api.coll(ctx.s)}/export.nix`;
    const jsonHref = `${api.coll(ctx.s)}/export.json`;
    out.appendChild(h('section', { class: 'panel export', 'aria-labelledby': 'exp-h' },
      h('h3', { class: 'panel-h', id: 'exp-h' }, h('span', { html: I.download }), 'Config für den NAS'),
      h('p', null, 'Gelöscht oder verschoben wird erst, wenn diese Liste auf dem NAS ausgeführt wird – nach einer Sicherung, und gelöschte Dateien landen zuerst im Papierkorb.'),
      h('div', { class: 'btn-row' },
        h('a', { class: 'btn btn-primary', href: nixHref, download: `${ctx.s}.nix` }, h('span', { html: I.download }), 'Config herunterladen (.nix)'),
        h('a', { class: 'btn btn-quiet', href: jsonHref, download: `${ctx.s}.json` }, 'JSON')),
      h('ol', { class: 'next-steps', 'aria-label': 'So geht es weiter' },
        h('li', null, 'Datei im nix-config ablegen unter', h('code', null, res.location)),
        h('li', null, 'Auf dem NAS den Plan ansehen – das ändert noch nichts:', h('code', null, res.command))),
      res.orphaned ? h('p', { class: 'help' }, `${f.num(res.orphaned)} ${res.orphaned === 1 ? 'Regel betrifft' : 'Regeln betreffen'} Pfade, die es im aktuellen Bestand nicht mehr gibt (verwaist).`) : null));

    // je Ordner
    if (res.folders.length) {
      out.appendChild(h('h2', { class: 'sec-h' }, 'Nach Ordnern', h('a', { class: 'link-btn', href: '#/folders' }, 'Alle Ordner')));
      const sorted = [...res.folders].sort((x, y) => y.b - x.b);
      out.appendChild(h('ul', { class: 'rows' }, sorted.map((o) => {
        const z = o.tally;
        const total = z.keep.n + z.delete.n + z.archive.n + z.private.n + z.open.n;
        const parts = ['keep', 'delete', 'archive', 'private'].filter((k) => z[k].n).map((k) => `${STATUS[k]} ${f.bytes(z[k].b)}`);
        const meta = parts.length ? parts.join(' · ') : f.files(o.n);
        return h('li', { class: `row st-${o.status}` },
          h('button', { type: 'button', class: 'row-main', onclick: () => ctx.go('folders', o.path ? { root: o.root, path: o.path } : { root: o.root, path: '' }) },
            h('span', { class: 'row-ico', html: o.path ? I.folder : I.other }),
            h('span', { class: 'row-body' },
              h('span', { class: 'row-name' }, o.name, h('span', { class: 'row-root' }, ` · ${o.root_label}`)),
              h('span', { class: 'row-meta' }, `${f.bytes(o.b)} — ${meta}`),
              h('span', { class: 'row-state' },
                h('span', { class: 'row-status' }, h('span', { class: 'dot', 'aria-hidden': 'true' }), `${f.pct(total - z.open.n, total)} % entschieden`),
                segBar(z))),
            h('span', { class: 'row-chev', html: I.chevR })));
      })));
    }

    // Notizen
    const gnotes = res.group_notes || [];
    const nNotes = res.notes.length + gnotes.length;
    out.appendChild(h('h2', { class: 'sec-h' }, 'Notizen', nNotes ? h('small', null, f.num(nNotes)) : null));
    if (gnotes.length) {
      out.appendChild(h('ul', { class: 'notes' }, gnotes.map((n) => h('li', { class: 'note note-group' },
        h('p', { class: 'note-path' }, `Vorschlag „${n.title}“`),
        h('p', { class: 'note-text' }, n.note),
        h('p', { class: 'note-meta' }, `${n.by || ''} · ${f.indexTime(n.at)}`)))));
    }
    if (!nNotes) {
      out.appendChild(h('p', { class: 'help' }, 'Noch keine Notizen. Du kannst zu jeder Karte eine schreiben – etwa „gehört eigentlich zum Shop“.'));
    } else if (res.notes.length) {
      out.appendChild(h('ul', { class: 'notes' }, res.notes.map((n) => h('li', { class: 'note' },
        h('p', { class: 'note-path' }, `${n.root_label}/${n.path}${n.kind ? ` (${ctx.kinds[n.kind] ? ctx.kinds[n.kind][1] : n.kind})` : ''}`),
        h('p', { class: 'note-text' }, n.note),
        h('p', { class: 'note-meta' },
          n.action && ACTION[n.action] ? h('span', { class: `status-chip st-${n.action}` }, ACTION[n.action].label) : null,
          ` ${ctx.me.collections && n.by ? n.by : ''} · ${f.indexTime(n.at)}`)))));
    }
    clear(root).appendChild(out);
  }

  return { mount, unmount() { gen++; }, refresh: () => load() };
}
