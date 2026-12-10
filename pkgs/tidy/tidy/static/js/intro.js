// Erststart: drei kurze Schritte. Gemerkt in localStorage (falls verfügbar).

import { I } from './icons.js';
import { T } from './text.js';
import { h, sheet, store } from './ui.js';

const KEY = 'tidy.intro.v1';

const STEPS = [
  {
    scene: 'lr',
    title: 'Willkommen bei Tidy',
    text: 'Wisch dich durch deine Dateien: Jede Karte ist ein ganzer Ordner, ein Stapel gleicher Dateien oder eine Datei. Nach rechts heißt behalten, nach links löschen. 20 Karten sind eine Runde.',
  },
  {
    scene: 'ud',
    title: 'Hoch fürs Archiv, runter für später',
    text: 'Archiv heißt: bleibt erhalten, ist aber aus dem Weg. Bist du unsicher, wisch nach unten – die Karte kommt am Ende noch einmal. Mit „Einzeln ansehen“ gehst du in einen Ordner hinein.',
  },
  {
    scene: 'safe',
    title: T.calm,
    text: 'Du sammelst nur Entscheidungen, jede lässt sich rückgängig machen. Ausgeführt wird erst später auf dem NAS – nach einer Sicherung, und dann zuerst in den Papierkorb. Gezählt wird das Entscheiden, nie das Löschen.',
  },
];

function illustration(scene, priv) {
  if (scene === 'safe') {
    return h('div', { class: 'intro-art art-safe', 'aria-hidden': 'true' }, h('span', { class: 'safe-ico', html: I.shield }));
  }
  const card = h('div', { class: 'mini-card' });
  if (scene === 'lr') {
    return h('div', { class: 'intro-art art-lr', 'aria-hidden': 'true' },
      h('span', { class: 'arrow-tag tag-delete' }, h('span', { html: I.x }), 'Löschen'),
      card,
      h('span', { class: 'arrow-tag tag-keep' }, 'Behalten', h('span', { html: I.check })));
  }
  return h('div', { class: 'intro-art art-ud', 'aria-hidden': 'true' },
    h('span', { class: 'arrow-tag tag-archive' }, h('span', { html: I.up }), 'Archiv'),
    priv ? h('span', { class: 'arrow-tag tag-private' }, h('span', { html: I.lock }), 'Fotos: Privat') : null,
    card,
    h('span', { class: 'arrow-tag tag-later' }, h('span', { html: I.down }), 'Später'));
}

/** priv: Es gibt Foto-Wurzeln, in denen „hoch“ Privat heißt (nur NAS, nie iCloud). */
export function showIntro(priv = false) {
  let i = 0;
  const scene = h('div', { class: 'intro-art-box' });
  const title = h('h2', { class: 'intro-title', id: 'intro-title' });
  const text = h('p', { class: 'intro-text' });
  const dots = h('div', { class: 'dots', 'aria-hidden': 'true' }, STEPS.map(() => h('span', { class: 'dot-i' })));
  const step = h('p', { class: 'intro-step' });
  const skip = h('button', { type: 'button', class: 'btn btn-quiet' }, 'Überspringen');
  const next = h('button', { type: 'button', class: 'btn btn-primary', autofocus: true }, 'Weiter');
  const body = h('div', { class: 'intro' }, scene, step, title, text, dots);
  const s = sheet({ content: body, footer: h('div', { class: 'btn-row' }, skip, next), labelledby: 'intro-title', onClose: () => store.set(KEY, '1') });
  s.wrap.classList.add('intro-wrap');
  const show = () => {
    const st = STEPS[i];
    scene.replaceChildren(illustration(st.scene, priv));
    title.textContent = st.title;
    text.textContent = st.text + (st.scene === 'ud' && priv ? ' Bei deinen Fotos heißt hoch „Privat“: bleibt nur auf dem NAS, kommt nie in iCloud.' : '');
    step.textContent = `Schritt ${i + 1} von ${STEPS.length}`;
    [...dots.children].forEach((d, j) => d.classList.toggle('on', j === i));
    next.textContent = i === STEPS.length - 1 ? 'Los geht’s' : 'Weiter';
    skip.hidden = i === STEPS.length - 1;
  };
  next.addEventListener('click', () => {
    if (i < STEPS.length - 1) { i++; show(); next.focus(); } else s.close();
  });
  skip.addEventListener('click', () => s.close());
  show();
}

export function maybeIntro(priv = false) {
  if (store.get(KEY) !== '1') showIntro(priv);
}
