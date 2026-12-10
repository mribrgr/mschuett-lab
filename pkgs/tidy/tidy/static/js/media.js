// Videoclips (720p30 vom NAS): Standbild mit Abspielknopf, das <video> entsteht
// erst beim Tippen. Nie Autoplay mit Ton; preload="none", damit ein Stapel
// voller Videos keine Daten zieht, bevor jemand wirklich abspielt.

import { clipUrl, previewUrl } from './api.js';
import { I } from './icons.js';
import { h } from './ui.js';

/** Alle Videos unterhalb von `root` anhalten (Karte fliegt weg, Blatt zu …). */
export function pauseAll(root) {
  if (!root) return;
  for (const v of root.querySelectorAll('video')) {
    try { v.pause(); } catch { /* egal */ }
  }
}

/** <video> für einen Clip; spielt sofort (nach Nutzergeste aufgerufen). */
export function makeVideo(ctx, id, { label, cls = 'inline-video' } = {}) {
  const v = h('video', {
    class: cls,
    playsinline: true,
    'webkit-playsinline': true,
    controls: true,
    preload: 'none',
    poster: previewUrl(ctx.s, id),
    'aria-label': label ? `Video: ${label}` : 'Video',
  });
  v.src = clipUrl(ctx.s, id);
  return v;
}

/**
 * Abspielknopf über einem Standbild. Beim Tippen wird `container` um ein
 * <video> ergänzt, das sofort startet. Der Knopf schluckt pointerdown, damit
 * ein umgebender Kartenstapel daraus keinen Wisch macht.
 */
export function playButton(ctx, container, id, { label, onPlay } = {}) {
  const btn = h('button', {
    type: 'button', class: 'play-btn', 'aria-label': label ? `Video abspielen: ${label}` : 'Video abspielen',
    onpointerdown: (e) => e.stopPropagation(),
    onclick: (e) => {
      e.stopPropagation();
      const v = makeVideo(ctx, id, { label });
      v.addEventListener('error', () => {
        container.classList.remove('is-playing');
        container.classList.add('clip-missing');
        v.remove();
        btn.remove();
        container.appendChild(h('p', { class: 'clip-note' }, 'Clip noch nicht da – nur das Standbild.'));
      }, { once: true });
      container.classList.add('is-playing', 'no-fade');
      container.appendChild(v);
      btn.remove();
      const p = v.play();
      if (p && p.catch) p.catch(() => { /* z. B. Energiesparmodus: Steuerung bleibt sichtbar */ });
      if (onPlay) onPlay(v);
    },
  }, h('span', { class: 'play-btn-b', html: I.play }));
  return btn;
}

/** Standbild + Abspielknopf als eigene Box (Quick Look, Detailblatt). */
export function videoBox(ctx, id, label, cls = 'vbox') {
  const box = h('div', { class: cls });
  box.appendChild(h('img', { class: 'vbox-poster', src: previewUrl(ctx.s, id), alt: `Standbild von ${label}`, decoding: 'async', draggable: 'false' }));
  box.appendChild(playButton(ctx, box, id, { label }));
  return box;
}
