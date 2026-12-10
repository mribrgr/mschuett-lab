// Deutsche Zahlen-, Byte- und Datumsformate.

const nf = new Intl.NumberFormat('de-DE');
const nf1 = new Intl.NumberFormat('de-DE', { maximumFractionDigits: 1, minimumFractionDigits: 1 });
const nf0 = new Intl.NumberFormat('de-DE', { maximumFractionDigits: 0 });
const df = new Intl.DateTimeFormat('de-DE', { day: 'numeric', month: 'short', year: 'numeric' });
const dtf = new Intl.DateTimeFormat('de-DE', { day: 'numeric', month: 'numeric', hour: '2-digit', minute: '2-digit' });

export const num = (n) => nf.format(n || 0);

/** „3,4 GB“, „486 MB“, „812 Byte“ (dezimal, wie Finder/Explorer es zeigen). */
export function bytes(b) {
  b = b || 0;
  if (b < 1000) return `${nf.format(b)} Byte`;
  const units = ['KB', 'MB', 'GB', 'TB', 'PB'];
  let v = b / 1000;
  let i = 0;
  while (v >= 1000 && i < units.length - 1) { v /= 1000; i++; }
  return `${v < 10 ? nf1.format(v) : nf0.format(v)} ${units[i]}`;
}

export const files = (n) => (n === 1 ? '1 Datei' : `${num(n)} Dateien`);

export function year(m) {
  return m ? new Date(m * 1000).getFullYear() : null;
}

/** „2015–2019“ bzw. „2019“. */
export function years(mmin, mmax) {
  const a = year(mmin);
  const b = year(mmax);
  if (!a && !b) return '';
  if (!a || !b || a === b) return String(a || b);
  return `${a}–${b}`;
}

export const date = (m) => (m ? df.format(new Date(m * 1000)) : '');

export function indexTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const today = new Date();
  const same = d.toDateString() === today.toDateString();
  const hm = d.toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' });
  return same ? `heute, ${hm} Uhr` : `${dtf.format(d)} Uhr`;
}

export function pct(part, whole) {
  if (!whole) return 0;
  const p = (100 * part) / whole;
  if (p > 0 && p < 1) return 1;
  if (p < 100 && p > 99) return 99;
  return Math.round(p);
}

export function plural(n, one, many) {
  return n === 1 ? `1 ${one}` : `${num(n)} ${many}`;
}
