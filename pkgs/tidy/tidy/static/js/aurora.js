// Reaktive Aurora hinter dem Deck: Farben aus dem Kartenton, Flut beim Ziehen.

const dark = () => window.matchMedia('(prefers-color-scheme: dark)').matches;
let el = null;

function root() {
  if (!el) el = document.getElementById('aurora');
  return el;
}

/** Vier Flecken um den Farbton der obersten Karte (hell zart, dunkel Glühen). */
export function setHue(hue, chroma = 0.12) {
  const a = root();
  if (!a) return;
  const d = dark();
  const L = d ? 0.56 : 0.88;
  const c = Math.min(d ? 0.22 : 0.11, Math.max(d ? 0.14 : 0.07, chroma * 1.3));
  const al = d ? 0.7 : 0.9;
  const col = (dh, dl = 0, dc = 1) => `oklch(${(L + dl).toFixed(3)} ${(c * dc).toFixed(3)} ${((hue + dh + 360) % 360).toFixed(1)} / ${al})`;
  a.style.setProperty('--au1', col(0));
  a.style.setProperty('--au2', col(48, d ? -0.04 : 0.01, 0.9));
  a.style.setProperty('--au3', col(-52, d ? -0.08 : 0.02, 0.8));
  a.style.setProperty('--au4', col(150, d ? -0.12 : 0.03, 0.6));
}

/** Markenfarben (Magenta, Violett, Cyan, Sonne) für Seiten ohne Karte. */
export function setBrand() {
  const a = root();
  if (!a) return;
  const d = dark();
  const L = d ? 0.48 : 0.9;
  const al = d ? 0.55 : 0.8;
  const c = d ? 0.17 : 0.07;
  a.style.setProperty('--au1', `oklch(${L} ${c} 350 / ${al})`);
  a.style.setProperty('--au2', `oklch(${L} ${c} 240 / ${al})`);
  a.style.setProperty('--au3', `oklch(${L} ${c} 160 / ${al})`);
  a.style.setProperty('--au4', `oklch(${L} ${c} 80 / ${al})`);
}

/** Ziehen: Richtung + Fortschritt 0…1 färben den Hintergrund. */
export function setDrag(dir, p) {
  const a = root();
  if (!a) return;
  if (!dir || p <= 0) {
    a.style.setProperty('--p', '0');
    return;
  }
  a.dataset.dir = dir;
  a.style.setProperty('--p', String(Math.min(1, p)));
}

/** Kurzer Puls nach einer Entscheidung, klingt weich ab. */
export function pulse(dir) {
  const a = root();
  if (!a) return;
  a.dataset.dir = dir;
  a.style.transition = 'none';
  a.style.setProperty('--p', '1');
  requestAnimationFrame(() => {
    a.style.transition = '--p .55s cubic-bezier(.22,1,.36,1), --au1 .7s, --au2 .7s, --au3 .7s, --au4 .7s';
    a.style.setProperty('--p', '0');
  });
}
