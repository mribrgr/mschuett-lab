// Bereich „Zuhause“: Ringe (Heute · Gesamt · Räume), Woche & Serie, Räume,
// Abzeichen, Zu zweit. Heute/Serie/Abzeichen sind persönlich, Gesamt/Räume geteilt.

import { medal } from './celebrate.js';
import * as f from './fmt.js';
import { I, ROOM_ICON } from './icons.js';
import { showIntro } from './intro.js';
import { ringSvg, ringsSvg } from './rings.js';
import { T, errorText } from './text.js';
import * as api from './api.js';
import { clear, emptyState, h, sheet, spinner } from './ui.js';

const STATE = {
  untouched: 'Noch nicht angefangen',
  started: 'Angefangen',
  almost_done: 'Fast fertig',
  done: 'Aufgeräumt',
};
const WD = ['M', 'D', 'M', 'D', 'F', 'S', 'S'];
const WD_LONG = ['Montag', 'Dienstag', 'Mittwoch', 'Donnerstag', 'Freitag', 'Samstag', 'Sonntag'];

export function roomTile(ctx, r, onOpen) {
  const cls = { untouched: 'r-untouched', started: 'r-started', almost_done: 'r-almost', done: 'r-done' }[r.state];
  const pct = Math.round(100 * r.share);
  const status = r.state === 'done' ? 'Aufgeräumt'
    : r.state === 'untouched' ? `${f.files(r.files)} · ${f.bytes(r.bytes)}`
      : `${pct} % · noch ${f.num(r.cards)} ${r.cards === 1 ? 'Karte' : 'Karten'}`;
  const label = `${r.name}: ${STATE[r.state]}, ${pct} Prozent entschieden${r.protected ? ', geschützt' : ''}`;
  const right = r.state === 'done'
    ? h('span', { class: 'seal', html: I.check })
    : h('span', { class: 'mini-ring' }, h('span', { html: ringSvg(r.share, { kind: 'rc', size: 42, width: 5 }) }), h('b', null, `${pct}`));
  const top = h('span', { class: 'room-top' }, h('span', { class: 'room-ico', html: ROOM_ICON(r.symbol) }), right);
  const name = h('span', { class: 'room-name' }, h('span', null, r.name), r.protected ? h('span', { html: I.lock, title: 'geschützt – hier wird nie Löschen vorgeschlagen' }) : null);
  const kids = [top];
  if (r.wide && r.years && r.years.length) {
    const ys = r.years.slice(-14);
    kids.push(h('span', { class: 'years', 'aria-hidden': 'true' }, ys.map((y) => h('i', { class: 'yr', style: { '--y': String(Math.max(0.04, y.share)) } }))),
      h('span', { class: 'yr-ax', 'aria-hidden': 'true' }, h('span', null, String(ys[0].year)), h('span', null, String(ys[ys.length - 1].year))));
  }
  kids.push(name, h('span', { class: 'room-state' }, r.protected && r.state !== 'done' ? `${status} · geschützt` : status));
  return h('button', { type: 'button', class: `room rc-${r.color} ${cls}${r.wide ? ' wide' : ''}`, 'aria-label': label, onclick: onOpen }, kids);
}

export function createHome(ctx) {
  let root;
  let gen = 0;

  function mount(el) {
    root = el;
    if (!ctx.coll.index_generated) {
      clear(root).appendChild(emptyState({ ico: I.home, title: T.noIndexTitle, text: 'Sobald der Bestand da ist, siehst du hier deine Räume und Ringe.' }));
      return;
    }
    clear(root).appendChild(spinner('Zuhause wird geladen …'));
    load();
  }

  async function load() {
    const g = ++gen;
    try {
      const game = await ctx.refreshGame();
      if (g !== gen) return;
      render(game);
    } catch (e) {
      if (g !== gen) return;
      clear(root).appendChild(emptyState({ ico: I.info, title: 'Zuhause konnte nicht geladen werden.', text: errorText(e),
        action: h('button', { type: 'button', class: 'btn btn-primary', onclick: () => mount(root) }, T.retry) }));
    }
  }

  function ringCard(g) {
    const goal = ctx.goal();
    const today = g.today.decisions;
    const rFrac = g.rooms_total ? g.rooms_done / g.rooms_total : 0;
    const svg = ringsSvg({ today: goal ? today / goal : (today ? 1 : 0), total: g.total.share, rooms: rFrac }, { size: 150, cls: 'rings-big' });
    const s = g.streak;
    const todayIdx = (new Date().getDay() + 6) % 7;
    const streak = s.weeks
      ? h('div', { class: 'streak' }, h('b', null, `${f.num(s.weeks)} ${s.weeks === 1 ? 'Woche' : 'Wochen'} in Folge`),
        h('span', null, s.this_week.counts ? 'diese Woche geschafft' : 'diese Woche noch offen'))
      : h('div', { class: 'streak' }, h('b', null, 'Neue Serie'), h('span', null, `Eine Woche zählt ab ${g.constants.week_min_days} aktiven Tagen`));
    const goalBtn = h('button', { type: 'button', onclick: () => chooseGoal() }, 'Ändern');
    return h('section', { class: 'ringcard', 'aria-label': 'Ringe' },
      h('div', { class: 'rc-main' },
        h('span', { class: 'rings-big', html: svg }),
        h('div', { class: 'ring-legend' },
          h('div', null, h('span', { class: 'rl-k rl-day' }, 'Heute'), goal && today >= goal ? h('span', { class: 'done-badge' }, h('span', { html: I.check }), 'geschafft') : null,
            h('div', { class: 'rl-v' }, f.num(today), goal ? h('small', null, `/${goal}`) : null), h('div', { class: 'rl-s' }, today === 1 ? 'Entscheidung' : 'Entscheidungen')),
          h('div', null, h('span', { class: 'rl-k rl-all' }, 'Gesamt'), h('div', { class: 'rl-v' }, `${Math.round(100 * g.total.share)}`, h('small', null, ' %')),
            h('div', { class: 'rl-s' }, `${f.bytes(g.total.decided_bytes)} von ${f.bytes(g.total.bytes)}`)),
          h('div', null, h('span', { class: 'rl-k rl-room' }, 'Räume'), h('div', { class: 'rl-v' }, f.num(g.rooms_done), h('small', null, `/${g.rooms_total}`)),
            h('div', { class: 'rl-s' }, 'aufgeräumt')))),
      h('div', { class: 'rc-week' },
        h('div', { class: 'wdots', role: 'img', 'aria-label': `Aktive Tage diese Woche: ${s.this_week.active_days} von ${g.constants.week_min_days} nötig` },
          s.this_week.days.map((on, i) => h('span', { class: `wdot${on ? ' on' : ''}${i === todayIdx ? ' today' : ''}`, title: WD_LONG[i] }, WD[i]))),
        streak),
      h('div', { class: 'rc-goal' }, h('span', null, 'Tagesziel: ', h('b', null, goal ? `${goal} Entscheidungen` : 'aus')), goalBtn),
      s.best > s.weeks ? h('p', { class: 'rl-s' }, `Beste Serie: ${f.num(s.best)} Wochen`) : null);
  }

  function chooseGoal() {
    const list = h('div', { class: 'act-more' });
    const sh = sheet({ title: 'Tagesziel', subtitle: 'Wie viele Entscheidungen am Tag? Gilt nur auf diesem Gerät.', content: list });
    for (const v of [10, 20, 40, 0]) {
      const cur = ctx.goal() === v;
      list.appendChild(h('button', { type: 'button', class: `arow${cur ? ' is-current' : ''}`, 'aria-pressed': cur ? 'true' : 'false',
        onclick: () => { ctx.setGoal(v); sh.close(); load(); } },
      h('span', { class: 'arow-ico', html: v ? I.target : I.close }),
      h('span', { class: 'arow-text' }, h('span', { class: 'arow-label' }, v ? `${v} Entscheidungen` : 'Aus'),
        h('span', { class: 'arow-sub' }, v === 20 ? 'eine Runde – Standard' : v === 10 ? 'eine halbe Runde' : v === 40 ? 'zwei Runden' : 'Ring zeigt nur die Zahl')),
      cur ? h('span', { class: 'pill' }, 'aktiv') : null));
    }
  }

  function badges(g) {
    const list = h('div', { class: 'badges' });
    const newest = g.badges.filter((a) => a.earned).map((a) => a.earned).sort().pop();
    for (const a of g.badges) {
      const locked = !a.earned;
      const prog = locked && a.goal ? Math.min(1, a.current / a.goal) : null;
      const sub = locked ? (a.goal > 1 ? `${f.num(Math.min(a.current, a.goal))} / ${f.num(a.goal)}` : 'noch offen') : 'erreicht';
      list.appendChild(h('div', { class: `badge${locked ? ' locked' : ''}${a.earned && a.earned === newest ? ' new' : ''}`, role: 'img',
        'aria-label': `${a.name}: ${a.rule}. ${locked ? sub : 'Erreicht'}` },
      medal(a.id, { locked, prog }), h('span', { class: 'badge-name' }, a.name), h('span', { class: 'badge-sub' }, locked ? sub : a.rule)));
    }
    return list;
  }

  // „Orte ergänzen“ nur zeigen, wenn es dort etwas zu tun gibt (Fotos mit Zeit, ohne Ort).
  async function placesRow(slot) {
    const g = gen;
    let c;
    try {
      c = await api.get(`${api.coll(ctx.s)}/places`, { counts: 1 });
    } catch {
      return;
    }
    if (g !== gen || !(c.offen.series || c.pruefen.series)) return;
    const sub = [c.offen.series ? `${f.num(c.offen.series)} ${c.offen.series === 1 ? 'Serie' : 'Serien'} ohne Ort` : null,
      c.pruefen.series ? `${f.num(c.pruefen.series)} zum Prüfen` : null].filter(Boolean).join(' · ');
    slot.appendChild(h('a', { class: 'link-row', href: '#/places' }, h('span', { class: 'lr-ico', html: I.pin }),
      h('span', { class: 'grow' }, 'Orte ergänzen', h('small', null, sub)), h('span', { class: 'row-chev', html: I.chevR })));
  }

  function render(g) {
    const out = h('div', { class: 'view view-home' });
    out.appendChild(h('div', { class: 'sum-top' }, h('p', { class: 'kicker' }, ctx.coll.label),
      h('button', { type: 'button', class: 'gbtn', 'aria-label': 'Kurze Erklärung anzeigen', html: I.help, onclick: () => showIntro(ctx.hasPrivate()) })));
    out.appendChild(h('h1', { class: 'view-title' }, 'Zuhause'));
    out.appendChild(h('p', { class: 'view-lead' }, 'Jeder Ordner ist ein Raum. Er leuchtet, sobald alles darin eine Entscheidung hat – egal welche.'));
    out.appendChild(ringCard(g));
    out.appendChild(h('h2', { class: 'sec-h' }, 'Räume', h('small', null, `${f.num(g.rooms_done)} von ${f.num(g.rooms_total)} aufgeräumt`)));
    const sorted = [...g.rooms].sort((a, b) => (b.wide - a.wide) || (b.bytes - a.bytes));
    out.appendChild(h('div', { class: 'rooms' }, sorted.map((r) => roomTile(ctx, r, () => ctx.go('folders', { root: r.root, path: r.path })))));
    out.appendChild(h('a', { class: 'link-row', href: '#/folders' }, h('span', { class: 'lr-ico', html: I.tabTree }),
      h('span', { class: 'grow' }, 'Alle Ordner', h('small', null, 'Der ganze Baum mit Status – für Genaues')), h('span', { class: 'row-chev', html: I.chevR })));
    const places = h('div', { class: 'places-slot' });
    out.appendChild(places);
    placesRow(places);
    if (g.together && g.together.week.length) {
      const total = g.together.total || 1;
      const cols = ['#FF2D92', '#00B8FF', '#FF9500', '#1FB35A'];
      out.appendChild(h('h2', { class: 'sec-h' }, 'Zu zweit', h('small', null, 'diese Woche')));
      out.appendChild(h('section', { class: 'panel together' },
        h('p', null, h('b', null, `${f.num(g.together.total)} Entscheidungen zusammen`)),
        h('div', { class: 'tbar', 'aria-hidden': 'true' }, g.together.week.map((p, i) => h('span', { style: { '--w': `${Math.max(3, (100 * p.decisions) / total)}%`, '--c': cols[i % 4] } }))),
        h('p', { class: 'tleg' }, g.together.week.map((p, i) => h('span', { style: { '--c': cols[i % 4] } }, h('i', null), `${p.name} `, h('b', null, f.num(p.decisions)))))));
    }
    const got = g.badges.filter((a) => a.earned).length;
    out.appendChild(h('h2', { class: 'sec-h' }, 'Abzeichen', h('small', null, `${got} von ${g.badges.length}`)));
    out.appendChild(badges(g));
    out.appendChild(h('p', { class: 'calm' }, h('span', { html: I.shield }), `${T.calm} Gezählt wird das Entscheiden – nie das Löschen.`));
    clear(root).appendChild(out);
  }

  return { mount, unmount() { gen++; }, refresh: () => load() };
}
