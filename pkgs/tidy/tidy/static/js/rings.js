// Aktivitätsringe (Heute · Gesamt · Räume) und Einzelringe als SVG.
// Farben kommen über CSS-Klassen (CSP erlaubt keine Inline-Styles; var() in
// SVG-Attributen ist nicht überall verlässlich). Nur Zahlen im Markup.

let gid = 0;

function arc(c, r, w, frac, kind, n) {
  const C = 2 * Math.PI * r;
  const f = Math.max(0, Math.min(1, frac));
  const id = `rg-${kind}-${n}`;
  return `<circle class="rtrack" cx="${c}" cy="${c}" r="${r.toFixed(2)}" fill="none" stroke-width="${w.toFixed(2)}"/>`
    + `<defs><linearGradient id="${id}" class="g-${kind}" x1="0" y1="0" x2="1" y2="1"><stop offset="0"/><stop offset="1"/></linearGradient></defs>`
    + (f > 0.001 ? `<circle class="rarc" cx="${c}" cy="${c}" r="${r.toFixed(2)}" fill="none" stroke="url(#${id})" stroke-width="${w.toFixed(2)}" stroke-linecap="round" stroke-dasharray="${(f * C).toFixed(2)} ${C.toFixed(2)}" transform="rotate(-90 ${c} ${c})"/>` : '');
}

/** Drei konzentrische Ringe. werte: { heute, gesamt, raeume } jeweils 0…1. */
export function ringsSvg(werte, { size = 150, cls = '' } = {}) {
  const n = ++gid;
  const w = size * 0.105;
  const gap = w * 0.28;
  const c = size / 2;
  const r1 = c - w / 2 - 1;
  const r2 = r1 - w - gap;
  const r3 = r2 - w - gap;
  return `<svg class="rings ${cls}" viewBox="0 0 ${size} ${size}" aria-hidden="true" focusable="false">`
    + arc(c, r1, w, Math.min(1, werte.today || 0), 'day', n)
    + arc(c, r2, w, werte.total || 0, 'all', n)
    + arc(c, r3, w, werte.rooms || 0, 'room', n)
    + '</svg>';
}

/** Einzelring; kind: 'room' (Raumfarbe --rc), 'day', 'all', 'ink'. */
export function ringSvg(frac, { kind = 'rc', size = 42, width = 5 } = {}) {
  const c = size / 2;
  const r = c - width / 2 - 0.5;
  const C = 2 * Math.PI * r;
  const f = Math.max(0, Math.min(1, frac));
  return `<svg class="ring1 ring-${kind}" viewBox="0 0 ${size} ${size}" aria-hidden="true" focusable="false">`
    + `<circle class="rtrack" cx="${c}" cy="${c}" r="${r.toFixed(2)}" fill="none" stroke-width="${width}"/>`
    + (f > 0.001 ? `<circle class="rarc" cx="${c}" cy="${c}" r="${r.toFixed(2)}" fill="none" stroke-width="${width}" stroke-linecap="round" stroke-dasharray="${(f * C).toFixed(2)} ${C.toFixed(2)}" transform="rotate(-90 ${c} ${c})"/>` : '')
    + '</svg>';
}
