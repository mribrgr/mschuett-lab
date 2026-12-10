// Bereich „Orte ergänzen“ (#/places): Fotos ohne sicheren Ort, gebündelt zu Serien (ohne KI:
// neue Serie nach > 3 h Pause, Server). Je Serie: Fotostreifen (antippen = nicht dabei),
// Karte mit den nächsten Fotos MIT Ort davor/danach und dem Vorschlag von gps-enrich,
// Pin per Tippen, Freitext. Gespeichert wird nur die Entscheidung; den Ort setzt später der
// Mac in Fotos (photos-geotag manuell). Karte: Leaflet (eigene Auslieferung), Kacheln von
// OpenStreetMap (CSP: nur dieser Host für Bilder).

import * as api from './api.js';
import * as f from './fmt.js';
import { I } from './icons.js';
import { errorText, T } from './text.js';
import { clear, emptyState, h, spinner, toast } from './ui.js';

const TILE = 'https://tile.openstreetmap.org/{z}/{x}/{y}.png';
const ATTR = '© <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a>';
const STRIP_MAX = 30;
const HINT_MAX_M = 5000; // gröbere Vermutungen nur zeigen, nicht anbieten

// Aufnahmezeit als Uhrzeit AM ORT (Zonenversatz z aus der Mediathek), unabhängig vom Gerät.
const fDay = new Intl.DateTimeFormat('de-DE', { timeZone: 'UTC', weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' });
const fTime = new Intl.DateTimeFormat('de-DE', { timeZone: 'UTC', hour: '2-digit', minute: '2-digit' });
const local = (a, z) => new Date((a + (z || 0)) * 1000);
const day = (a, z) => fDay.format(local(a, z));
const time = (a, z) => fTime.format(local(a, z));

function gap(sec) {
  const m = Math.round(sec / 60);
  if (m < 60) return `${m} min`;
  const hh = sec / 3600;
  if (hh < 48) return `${hh < 10 ? f.num(Math.round(hh * 10) / 10) : f.num(Math.round(hh))} h`;
  return `${f.num(Math.round(hh / 24))} Tage`;
}

const km = (m) => (m < 1000 ? `${f.num(Math.round(m / 10) * 10)} m` : `${f.num(Math.round(m / 100) / 10)} km`);

const APPLE = /iPhone|iPad|iPod|Macintosh/.test(navigator.userAgent);
function mapsUrl(la, lo) {
  return APPLE ? `https://maps.apple.com/?ll=${la},${lo}&q=${la},${lo}`
    : `https://www.google.com/maps/search/?api=1&query=${la},${lo}`;
}

let leaflet = null;
function loadLeaflet() {
  if (leaflet) return leaflet;
  leaflet = new Promise((resolve, reject) => {
    document.head.appendChild(h('link', { rel: 'stylesheet', href: '/vendor/leaflet/leaflet.css' }));
    const s = h('script', { src: '/vendor/leaflet/leaflet.js' });
    s.onload = () => (window.L ? resolve(window.L) : reject(new Error('Leaflet fehlt')));
    s.onerror = () => { leaflet = null; reject(new Error('Karte konnte nicht geladen werden')); };
    document.head.appendChild(s);
  });
  return leaflet;
}

export function createPlaces(ctx) {
  let root;
  let gen = 0;
  let mode = 'offen';
  let cursor = 0; // übersprungen „für jetzt“ (nur diese Sitzung)
  let map = null;
  let s = null; // aktuelle Serie
  let pick = null; // {la, lo}
  let pin = null;
  let off = new Set(); // ausgenommene Fotos (Schlüssel r|p)
  let busy = false;
  let cardEl = null;

  const key = (it) => `${it.r}|${it.p}`;

  function mount(el, params) {
    root = el;
    mode = params.mode === 'pruefen' ? 'pruefen' : 'offen';
    cursor = 0;
    if (!ctx.coll.index_generated) {
      clear(root).appendChild(emptyState({ ico: I.pin, title: T.noIndexTitle, text: 'Sobald der Bestand da ist, kannst du hier Orte ergänzen.' }));
      return;
    }
    load();
  }

  async function load() {
    const g = ++gen;
    dropMap();
    clear(root).appendChild(spinner('Serien werden geladen …'));
    try {
      const res = await api.get(`${api.coll(ctx.s)}/places`, { mode, offset: cursor, limit: 1 });
      if (g !== gen) return;
      render(res);
    } catch (e) {
      if (g !== gen) return;
      clear(root).appendChild(emptyState({ ico: I.info, title: 'Orte konnten nicht geladen werden.', text: errorText(e),
        action: h('button', { type: 'button', class: 'btn btn-primary', onclick: () => load() }, T.retry) }));
    }
  }

  function dropMap() {
    if (map) { map.remove(); map = null; }
    pin = null;
  }

  function header(res) {
    const c = res.counts;
    const chip = (m, label, n) => h('button', { type: 'button', class: `chip-btn pl-chip${mode === m ? ' on' : ''}`, 'aria-pressed': mode === m ? 'true' : 'false',
      onclick: () => { if (mode !== m) ctx.go('places', { mode: m }); } }, label, h('span', { class: 'pl-n' }, f.num(n)));
    return [
      h('div', { class: 'sum-top' }, h('p', { class: 'kicker' }, ctx.coll.label),
        h('a', { class: 'gbtn', href: '#/home', 'aria-label': 'Zurück nach Zuhause', html: I.back })),
      h('h1', { class: 'view-title' }, 'Orte ergänzen'),
      h('p', { class: 'view-lead' }, mode === 'offen'
        ? 'Fotos ohne sicheren Ort, gebündelt nach Ausflügen. Ein Ort gilt für die ganze Serie – tipp Fotos an, die woanders entstanden sind.'
        : 'Diese Orte hat die Automatik mit mittlerer Sicherheit gesetzt. Bestätige sie oder korrigiere sie.'),
      h('div', { class: 'pl-chips', role: 'group', 'aria-label': 'Auswahl' },
        chip('offen', 'Ohne Ort', c.offen), chip('pruefen', 'Prüfen', c.pruefen),
        c.erledigt ? h('span', { class: 'pl-done' }, h('span', { html: I.check }), `${f.num(c.erledigt)} erledigt`) : null),
    ];
  }

  function render(res) {
    const out = h('div', { class: 'view view-places' }, header(res));
    s = res.series[0] || null;
    off = new Set();
    pick = null;
    if (!s) {
      out.appendChild(emptyState({ ico: I.check,
        title: cursor ? 'Keine weiteren Serien.' : (mode === 'offen' ? 'Alles verortet.' : 'Nichts mehr zu prüfen.'),
        text: cursor ? 'Du hast die übrigen Serien für jetzt übersprungen.' : 'Neue Fotos ohne Ort tauchen hier nach dem nächsten Abgleich auf.',
        action: cursor ? h('button', { type: 'button', class: 'btn btn-primary', onclick: () => { cursor = 0; load(); } }, 'Von vorn') : null }));
      clear(root).appendChild(out);
      return;
    }
    if (mode === 'pruefen' && s.cur) pick = { la: s.cur[0], lo: s.cur[1] };
    out.appendChild(card(res));
    clear(root).appendChild(out);
    drawMap();
  }

  function card(res) {
    const pos = `Serie ${f.num(cursor + 1)} von ${f.num(res.total)}`;
    const span = s.end - s.start > 60 ? `${time(s.start, s.z)}–${time(s.end, s.z)}` : time(s.start, s.z);
    const items = s.items;
    const strip = h('div', { class: 'pl-strip', role: 'list', 'aria-label': 'Fotos dieser Serie' });
    items.slice(0, STRIP_MAX).forEach((it) => strip.appendChild(thumb(it)));
    if (items.length > STRIP_MAX) strip.appendChild(h('span', { class: 'pl-more' }, `+${f.num(items.length - STRIP_MAX)}`));
    const text = h('input', { class: 'note-input pl-text', type: 'text', maxlength: '200', autocomplete: 'off', enterkeyhint: 'done',
      placeholder: 'Ort als Text, z. B. „Strandbar Barceloneta“', 'aria-label': 'Ort als Text',
      oninput: () => sync(), onkeydown: (e) => { if (e.key === 'Enter') { e.preventDefault(); save(); } } });
    const status = h('p', { class: 'pl-status', 'aria-live': 'polite' });
    const saveBtn = h('button', { type: 'button', class: 'btn btn-primary pl-save', onclick: () => save() }, h('span', { html: I.pin }), 'Ort speichern');
    const confirmBtn = mode === 'pruefen' ? h('button', { type: 'button', class: 'btn btn-quiet', onclick: () => confirmCur() }, h('span', { html: I.check }), 'Passt so') : null;
    const skipBtn = h('button', { type: 'button', class: 'btn btn-quiet', title: 'Kein Ort bekannt – nicht mehr anzeigen', onclick: () => skip() }, 'Weiß ich nicht');
    const nav = h('div', { class: 'pl-nav' },
      h('button', { type: 'button', class: 'link-btn', disabled: cursor === 0, onclick: () => { cursor = Math.max(0, cursor - 1); load(); } }, '‹ Vorherige'),
      h('span', null, pos),
      h('button', { type: 'button', class: 'link-btn', disabled: cursor + 1 >= res.total, onclick: () => { cursor += 1; load(); } }, 'Später ›'));
    const box = h('section', { class: 'panel pl-card', 'aria-label': `${day(s.start, s.z)}, ${span}, ${s.n} Fotos` },
      h('div', { class: 'pl-head' },
        h('div', null, h('h2', { class: 'pl-day' }, day(s.start, s.z)), h('p', { class: 'pl-sub' }, `${span} · ${s.n === 1 ? '1 Foto' : `${f.num(s.n)} Fotos`}`)),
        h('span', { class: 'pl-sel', id: 'pl-sel' })),
      strip,
      h('div', { class: 'pl-map', id: 'pl-map', role: 'application', 'aria-label': 'Karte: tippen setzt den Ort' }),
      h('p', { class: 'pl-maphint' }, 'Auf die Karte tippen setzt den Ort.'),
      neighbours(),
      text,
      status,
      h('div', { class: 'pl-actions' }, saveBtn, confirmBtn, skipBtn),
      nav);
    box._text = text;
    box._status = status;
    box._save = saveBtn;
    cardEl = box;
    setTimeout(sync);
    return box;
  }

  function thumb(it) {
    const k = key(it);
    const b = h('button', { type: 'button', class: 'pl-thumb', role: 'listitem', 'aria-pressed': 'true',
      'aria-label': `${it.n}, ${time(it.a, it.z)} – dabei. Antippen nimmt es aus der Serie.`, title: `${it.n} · ${time(it.a, it.z)}`,
      onclick: () => {
        if (off.has(k)) off.delete(k); else off.add(k);
        const on = !off.has(k);
        b.classList.toggle('off', !on);
        b.setAttribute('aria-pressed', on ? 'true' : 'false');
        b.setAttribute('aria-label', `${it.n}, ${time(it.a, it.z)} – ${on ? 'dabei' : 'nicht dabei'}.`);
        sync();
      } },
    it.t ? h('img', { src: api.previewUrl(ctx.s, it.t), alt: '', loading: 'lazy', decoding: 'async' }) : h('span', { class: 'pl-noimg', html: I.image }),
    it.v ? h('span', { class: 'pl-play', html: I.play }) : null,
    h('span', { class: 'pl-x', html: I.x }));
    return b;
  }

  function neighbours() {
    const row = (a, dir) => h('div', { class: 'pl-nb' },
      a.t ? h('img', { src: api.previewUrl(ctx.s, a.t), alt: '', loading: 'lazy' }) : h('span', { class: 'pl-noimg', html: I.image }),
      h('span', { class: 'pl-nb-text' },
        h('b', null, `${time(a.a, a.z)} · ${gap(a.d)} ${dir}`),
        h('small', null, a.x ? `„${a.x}“` : (a.h === 'm' ? 'von dir gesetzt' : a.h === 'k' ? 'Ort aus der Kamera' : 'Ort abgeleitet'))),
      h('button', { type: 'button', class: 'chip-btn', onclick: () => setPick(a.la, a.lo, true) }, 'Übernehmen'));
    const kids = [];
    if (s.before.length) kids.push(h('p', { class: 'pl-nbh' }, 'Davor mit Ort'), ...s.before.slice(0, 2).map((a) => row(a, 'davor')));
    if (s.after.length) kids.push(h('p', { class: 'pl-nbh' }, 'Danach mit Ort'), ...s.after.slice(0, 2).map((a) => row(a, 'danach')));
    if (s.hint) {
      kids.push(h('p', { class: 'pl-nbh' }, 'Vermutung der Automatik'),
        h('div', { class: 'pl-nb pl-hint' }, h('span', { class: 'pl-noimg', html: I.target }),
          h('span', { class: 'pl-nb-text' }, h('b', null, `± ${km(s.hint.e)}`), h('small', null, `Sicherheit: ${s.hint.c || 'gering'} – zu ungenau für automatisch`)),
          s.hint.e <= HINT_MAX_M ? h('button', { type: 'button', class: 'chip-btn', onclick: () => setPick(s.hint.la, s.hint.lo, true) }, 'Übernehmen') : null));
    }
    if (!kids.length) kids.push(h('p', { class: 'pl-nbh' }, 'Keine Fotos mit Ort in der Nähe – such den Ort auf der Karte oder schreib ihn auf.'));
    return h('div', { class: 'pl-nbs' }, kids);
  }

  async function drawMap() {
    const el = document.getElementById('pl-map');
    if (!el) return;
    const g = gen;
    let L;
    try {
      L = await loadLeaflet();
    } catch (e) {
      el.classList.add('pl-map-off');
      el.textContent = 'Karte nicht verfügbar – schreib den Ort als Text.';
      return;
    }
    if (g !== gen || !document.contains(el)) return;
    map = L.map(el, { zoomControl: true, attributionControl: true, worldCopyJump: true });
    L.tileLayer(TILE, { maxZoom: 19, attribution: ATTR, referrerPolicy: 'strict-origin-when-cross-origin' }).addTo(map);
    map.attributionControl.setPrefix(false);
    const pts = [];
    const dot = (a, cls, label) => {
      L.circleMarker([a.la, a.lo], { radius: 8, weight: 3, className: cls }).bindTooltip(label).addTo(map);
      pts.push([a.la, a.lo]);
    };
    s.before.forEach((a) => dot(a, 'pl-m-before', `${time(a.a, a.z)} · ${gap(a.d)} davor`));
    s.after.forEach((a) => dot(a, 'pl-m-after', `${time(a.a, a.z)} · ${gap(a.d)} danach`));
    if (s.hint) {
      L.circle([s.hint.la, s.hint.lo], { radius: Math.min(s.hint.e, 50000), weight: 2, dashArray: '4 6', className: 'pl-m-hint' }).addTo(map);
      pts.push([s.hint.la, s.hint.lo]);
    }
    if (pick) pts.push([pick.la, pick.lo]);
    if (pts.length > 1) map.fitBounds(pts, { padding: [36, 36], maxZoom: 15 });
    else if (pts.length === 1) map.setView(pts[0], 13);
    else map.setView([51.1, 10.4], 5);
    map.on('click', (e) => setPick(e.latlng.lat, e.latlng.lng, false));
    if (pick) placePin();
  }

  function placePin() {
    if (!map || !pick) return;
    const L = window.L;
    if (!pin) {
      pin = L.marker([pick.la, pick.lo], { draggable: true, keyboard: true, title: 'Gewählter Ort',
        icon: L.divIcon({ className: 'pl-pin', html: I.pin, iconSize: [36, 36], iconAnchor: [18, 34] }) }).addTo(map);
      pin.on('dragend', () => { const p = pin.getLatLng(); pick = { la: p.lat, lo: p.lng }; sync(); });
    } else {
      pin.setLatLng([pick.la, pick.lo]);
    }
  }

  function setPick(la, lo, fly) {
    pick = { la, lo };
    placePin();
    if (fly && map) map.setView([la, lo], Math.max(map.getZoom(), 14));
    sync();
  }

  function selected() {
    return s ? s.items.filter((it) => !off.has(key(it))) : [];
  }

  function sync() {
    if (!cardEl) return;
    const n = selected().length;
    const txt = cardEl._text.value.trim();
    const sel = document.getElementById('pl-sel');
    if (sel) sel.textContent = off.size ? `${f.num(n)} von ${f.num(s.n)} ausgewählt` : '';
    cardEl._save.disabled = busy || !n || (!pick && !txt);
    const parts = [];
    if (pick) parts.push(h('span', null, `Pin: ${pick.la.toFixed(5)}, ${pick.lo.toFixed(5)} `),
      h('a', { href: mapsUrl(pick.la.toFixed(6), pick.lo.toFixed(6)), target: '_blank', rel: 'noopener' }, APPLE ? 'In Apple Karten öffnen' : 'In Google Maps öffnen'));
    else if (!txt) parts.push('Noch kein Ort gewählt.');
    clear(cardEl._status);
    parts.forEach((p) => cardEl._status.appendChild(typeof p === 'string' ? document.createTextNode(p) : p));
  }

  async function send(body, done) {
    const items = selected().map((it) => [it.r, it.p]);
    if (!items.length || busy) return;
    busy = true;
    sync();
    try {
      await api.post(`${api.coll(ctx.s)}/places`, { items, ...body });
      toast(done(items.length), { action: 'Rückgängig', onAction: () => undo(items) });
      load(); // die erledigte Serie fällt weg, die nächste rückt an dieselbe Stelle
    } catch (e) {
      toast(errorText(e), { error: true });
    } finally {
      busy = false;
      sync();
    }
  }

  function save() {
    const text = cardEl ? cardEl._text.value.trim() : '';
    const body = {};
    if (pick) { body.lat = pick.la; body.lon = pick.lo; }
    if (text) body.text = text;
    if (!pick && !text) return;
    send(body, (n) => `Ort für ${n === 1 ? '1 Foto' : `${f.num(n)} Fotos`} gespeichert`);
  }

  function confirmCur() {
    if (!s || !s.cur) return;
    send({ lat: s.cur[0], lon: s.cur[1] }, (n) => `${n === 1 ? '1 Ort' : `${f.num(n)} Orte`} bestätigt`);
  }

  function skip() {
    send({ skip: true }, (n) => `${n === 1 ? '1 Foto' : `${f.num(n)} Fotos`} ohne Ort abgelegt`);
  }

  async function undo(items) {
    try {
      await api.post(`${api.coll(ctx.s)}/places-undo`, { items });
      toast('Rückgängig gemacht');
      load();
    } catch (e) {
      toast(errorText(e), { error: true });
    }
  }

  function onKey(e) {
    if (!s) return false;
    if (e.key === 'ArrowRight') { cursor += 1; load(); return true; }
    if (e.key === 'ArrowLeft' && cursor > 0) { cursor -= 1; load(); return true; }
    return false;
  }

  return { mount, unmount() { gen++; dropMap(); cardEl = null; }, refresh: () => load(), onKey };
}
