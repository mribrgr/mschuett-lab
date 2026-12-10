// Kartenton aus den Vorschaubildern: Canvas-Mittelwert → OKLCH → CSS-Variablen.
// Bilder sind same-origin (/p/…), das Canvas bleibt also lesbar (CSP 'self' reicht).

const KIND_HEX = {
  image: '#FF8A3D', video: '#A259FF', audio: '#FF2D78', document: '#3D7BFF', spreadsheet: '#20B45A', text: '#7C7C92',
  code: '#00A3C4', lego: '#FFC400', archive: '#B87A3D', installer: '#FF7A1A', system: '#7E7E92', other: '#6E6E80',
};
const ROOM_HEX = {
  pink: '#D6005A', brown: '#8F5A28', slate: '#5B6B80', blue: '#2563EB', purple: '#8A3DF0', violet: '#6E56FF', yellow: '#FFC400',
  orange: '#FF7A2E', teal: '#12B8A6', indigo: '#4F5BFF', graphite: '#3A3A46', cyan: '#00B4D8', green: '#1FB35A', rose: '#FF6FA8',
  red: '#D41A3E', sky: '#0A6FBF',
};

const mem = new Map();
const clamp = (v, a, b) => Math.min(b, Math.max(a, v));

function lin(c) {
  c /= 255;
  return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
}

function oklab(r, g, b) {
  const R = lin(r); const G = lin(g); const B = lin(b);
  const l = Math.cbrt(0.4122214708 * R + 0.5363325363 * G + 0.0514459929 * B);
  const m = Math.cbrt(0.2119034982 * R + 0.6806995451 * G + 0.1073969566 * B);
  const s = Math.cbrt(0.0883024619 * R + 0.2817188376 * G + 0.6299787005 * B);
  return [0.2104542553 * l + 0.793617785 * m - 0.0040720468 * s, 1.9779984951 * l - 2.428592205 * m + 0.4505937099 * s, 0.0259040371 * l + 0.7827717662 * m - 0.808675766 * s];
}

function toLch(L, a, b) {
  const C = Math.hypot(a, b);
  let h = (Math.atan2(b, a) * 180) / Math.PI;
  if (h < 0) h += 360;
  return { L, C, h };
}

export function hexLch(hex) {
  const n = parseInt(hex.slice(1), 16);
  const [L, a, b] = oklab((n >> 16) & 255, (n >> 8) & 255, n & 255);
  return toLch(L, a, b);
}

/** CSS-Variablen aus Farbton/Chroma — mit Schutz gegen schlammiges Braun/Oliv. */
export function toneVars({ h, C }) {
  let hue = h;
  let c = C;
  // Braun/Oliv wird bei L .43 schlammig → nach Rot-Orange bzw. Grün schieben
  if (hue >= 50 && hue <= 112) { hue = hue < 80 ? 28 : 148; c += 0.02; }
  const r = (x) => x.toFixed(3);
  return {
    '--tone': `oklch(0.43 ${r(clamp(c * 1.25, 0.085, 0.16))} ${hue.toFixed(1)})`,
    '--tint': `oklch(0.955 ${r(Math.min(c * 0.5, 0.035))} ${hue.toFixed(1)})`,
    '--tint-2': `oklch(0.86 ${r(Math.min(c, 0.085))} ${hue.toFixed(1)})`,
    '--glow': `oklch(0.64 ${r(clamp(c * 1.3, 0.11, 0.2))} ${hue.toFixed(1)})`,
    hue,
    chroma: c,
  };
}

export function fallbackTone(card, room) {
  if (room && room.color && ROOM_HEX[room.color]) return hexLch(ROOM_HEX[room.color]);
  if (card.type === 'file') return hexLch(KIND_HEX[card.file_kind] || KIND_HEX.other);
  if (card.type === 'pile') return hexLch(KIND_HEX[card.kind] || KIND_HEX.other);
  const top = (card.kinds || [])[0];
  return hexLch(KIND_HEX[top ? top[0] : 'other']);
}

export const roomHex = (color) => ROOM_HEX[color] || '#6E6E80';
export const kindHex = (k) => KIND_HEX[k] || KIND_HEX.other;

function cacheGet(key) {
  if (mem.has(key)) return mem.get(key);
  try {
    const v = sessionStorage.getItem(`tidy.tone.${key}`);
    if (v) { const o = JSON.parse(v); mem.set(key, o); return o; }
  } catch { /* privates Fenster */ }
  return null;
}

function cacheSet(key, v) {
  mem.set(key, v);
  try { sessionStorage.setItem(`tidy.tone.${key}`, JSON.stringify(v)); } catch { /* egal */ }
}

let canvas = null;
function sample(imgs) {
  if (!canvas) { canvas = document.createElement('canvas'); canvas.width = 16; canvas.height = 16; }
  const g = canvas.getContext('2d', { willReadFrequently: true });
  let wa = 0; let wb = 0; let wl = 0; let wsum = 0;
  for (const im of imgs) {
    try {
      g.clearRect(0, 0, 16, 16);
      g.drawImage(im, 0, 0, 16, 16);
      const d = g.getImageData(0, 0, 16, 16).data;
      for (let i = 0; i < d.length; i += 4) {
        const [L, a, b] = oklab(d[i], d[i + 1], d[i + 2]);
        const C = Math.hypot(a, b);
        const w = C * C * (1 - Math.abs(L - 0.6)) + 1e-6;
        wa += a * w; wb += b * w; wl += L * w; wsum += w;
      }
    } catch { /* nicht lesbar */ }
  }
  if (!wsum) return null;
  const t = toLch(wl / wsum, wa / wsum, wb / wsum);
  return t.C < 0.02 ? null : t;
}

/** Ton für eine Karte: sofort aus Cache/Fallback, später aus den Bildern. */
export function toneFor(card, imgs, apply, room = null) {
  const key = card.key;
  const cached = cacheGet(key);
  if (cached) { apply(toneVars(cached)); return; }
  apply(toneVars(fallbackTone(card, room)));
  const list = (imgs || []).filter(Boolean);
  if (!list.length) return;
  let pending = list.length;
  const done = () => {
    pending -= 1;
    if (pending > 0) return;
    const t = sample(list.filter((im) => im.complete && im.naturalWidth));
    if (t) { cacheSet(key, { h: t.h, C: t.C }); apply(toneVars(t)); }
  };
  for (const im of list) {
    if (im.complete && im.naturalWidth) done();
    else { im.addEventListener('load', done, { once: true }); im.addEventListener('error', done, { once: true }); }
  }
}

export function applyVars(el, vars) {
  for (const k of ['--tone', '--tint', '--tint-2', '--glow']) el.style.setProperty(k, vars[k]);
}
