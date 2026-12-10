// Runden zu 20 Karten (Story-Leiste oben). Zustand pro Gerät, Sammlung und Tag.
// Später zählt als Segment (damit die Runde endet), Einzeln ansehen nicht.

import { store } from './ui.js';

export const ROUND = 20;
const CLS = { keep: 'k', delete: 'd', archive: 'a', private: 'p', later: 'l' };

const today = () => new Date().toLocaleDateString('sv-SE');

export function createRound(ctx) {
  const key = () => `tidy.round.${ctx.s}.${ctx.me.user}`;
  let st = null;

  function load() {
    let o = null;
    try { o = JSON.parse(store.get(key(), 'null')); } catch { o = null; }
    if (!o || o.day !== today()) o = { day: today(), nr: 1, start: Date.now(), items: [], rooms: [], badges: [] };
    st = o;
    return st;
  }

  function save() { store.set(key(), JSON.stringify(st)); }

  function state() { return st || load(); }

  function add(card, action) {
    const s = state();
    if (s.items.length >= ROUND) return;
    const tone = card._toneHue != null ? { h: card._toneHue, c: card._toneChroma } : null;
    s.items.push({
      k: card.key, a: action, title: card.title, type: card.type, kind: card.kind || card.file_kind || null,
      preview: card.preview || (card.previews || [])[0] || null, n: card.n || 0, b: card.b || 0, tone,
    });
    save();
    render();
  }

  function undo() {
    const s = state();
    if (s.items.length) { s.items.pop(); save(); render(); }
  }

  function noteNew(news) {
    if (!news) return;
    const s = state();
    for (const r of news.rooms_finished || []) if (!s.rooms.some((x) => x.id === r.id)) s.rooms.push({ id: r.id, name: r.name, color: r.color });
    for (const a of news.badges || []) if (!s.badges.some((x) => x.id === a.id)) s.badges.push(a);
    save();
  }

  function complete() { return state().items.length >= ROUND; }

  function next() {
    const s = state();
    st = { day: today(), nr: s.nr + 1, start: Date.now(), items: [], rooms: [], badges: [] };
    save();
    render();
  }

  function remaining() { return ROUND - state().items.length; }

  function render() {
    const bar = document.getElementById('story');
    if (!bar) return;
    const s = state();
    const segs = bar.children.length === ROUND ? [...bar.children] : null;
    if (!segs) {
      bar.replaceChildren(...Array.from({ length: ROUND }, () => {
        const i = document.createElement('i');
        i.className = 'seg';
        return i;
      }));
    }
    [...bar.children].forEach((el, i) => {
      const e = s.items[i];
      el.className = `seg${e ? ` ${CLS[e.a]}` : i === s.items.length ? ' now' : ''}`;
    });
    if (ctx.onRoundChange) ctx.onRoundChange();
  }

  return { load, state, add, undo, noteNew, complete, next, remaining, render };
}
