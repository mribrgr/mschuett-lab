/* BrickLink Insights — Content-Skript auf www./store.bricklink.com.
 *
 * Erkennt Item-Verweise auf der Seite und hängt ein kleines Badge daneben:
 *   [78 16× ⚠]  = Score 0–100 (Farbe = Ampel), eigene Stück in 365 Tagen, Signale.
 * Hover zeigt Details. Auf Detailseiten (catalogitem.page, catalogPG.asp) kommt ein Panel
 * mit allen Farben/Zuständen dazu, auf Setinventaren eine Zusammenfassung „lohnt sich das".
 *
 * Woran Items erkannt werden (gemessen auf den echten Seiten, 2026-11-29):
 *   * Links auf catalogitem.page?P=3001[&idColor=11] (Suche, Kategorien, Setinventar),
 *     catalogPG.asp?P=3001&ColorID=11 (Farbliste der Detailseite)
 *   * Bilder img.bricklink.com/ItemImage/PT/11/3001.t1.png (Store-Seiten sind React und
 *     haben KEINE Item-Links; Typ, Farbe und Nummer stecken nur in der Bild-URL)
 * Netzwerk macht ausschließlich das Hintergrundskript.
 */
(() => {
  if (window.__bliLoaded) return;
  window.__bliLoaded = true;
  const ext = globalThis.browser ?? globalThis.chrome;
  const TYPES = "PSMBGCIO";
  const FLAG_ICON = { nachkaufen: "⚠", ausverkauft: "⛔", ladenhueter: "💤", marktrenner: "🔥", teuer: "€↑", guenstig: "€↓" };
  const FLAG_TEXT = {
    nachkaufen: "Nachkaufen: Lager reicht < 45 Tage",
    ausverkauft: "Ausverkauft, verkauft sich aber",
    ladenhueter: "Ladenhüter: > 1 Jahr kein Verkauf",
    marktrenner: "Markt-Renner, nicht im Lager",
    teuer: "Dein Preis ≥ 140 % des Markt-Ø",
    guenstig: "Dein Preis ≤ 70 % des Markt-Ø",
  };
  const results = new Map(); // key -> summary | null
  const waiting = new Map(); // key -> [badge elements]
  let authProblem = null;

  // ── Nachrichten an den Hintergrund ─────────────────────────────────────────
  function send(msg) {
    return new Promise((resolve, reject) => {
      try {
        ext.runtime.sendMessage(msg, (resp) => {
          const err = ext.runtime.lastError;
          if (err) return reject({ code: "ext", message: err.message });
          if (!resp) return reject({ code: "ext", message: "keine Antwort" });
          resp.ok ? resolve(resp.data) : reject(resp.error);
        });
      } catch (e) {
        reject({ code: "ext", message: String(e) });
      }
    });
  }

  // ── Erkennung ──────────────────────────────────────────────────────────────
  function lowerParams(search) {
    const out = {};
    for (const [k, v] of new URLSearchParams(search)) out[k.toLowerCase()] = v;
    return out;
  }

  function hashColor(hash) {
    const m = /(?:^|[#&])C=(\d+)/.exec(hash || "");
    return m ? parseInt(m[1], 10) : null;
  }

  function parseItemUrl(href, base) {
    let u;
    try {
      u = new URL(href, base || location.href);
    } catch (_) {
      return null;
    }
    if (!/(^|\.)bricklink\.com$/i.test(u.hostname)) return null;
    if (!/\/(catalogitem\.page|catalogpg\.asp)$/i.test(u.pathname)) return null;
    const p = new URLSearchParams(u.search);
    let t = null;
    let no = null;
    for (const [k, v] of p) {
      if (k.length === 1 && TYPES.includes(k.toUpperCase()) && v) {
        t = k.toUpperCase();
        no = v;
        break;
      }
    }
    if (!t) return null;
    const lp = lowerParams(u.search);
    let c = lp.idcolor ?? lp.colorid ?? null;
    c = c !== null && /^-?\d+$/.test(c) ? parseInt(c, 10) : hashColor(u.hash);
    if (c !== null && c < 0) c = null;
    if (t !== "P") c = null; // Sets/Minifigs haben keine Farbe
    return { t, no, c };
  }

  const IMG_RE = /\/ItemImage\/([A-Z])[A-Z]\/(\d+)\/([^/?#]+?)(?:\.t\d+)?\.(?:png|jpg|gif|webp)/i;
  function parseImg(src) {
    const m = IMG_RE.exec(src || "");
    if (!m) return null;
    const t = m[1].toUpperCase();
    if (!TYPES.includes(t)) return null;
    let no;
    try {
      no = decodeURIComponent(m[3]);
    } catch (_) {
      no = m[3];
    }
    const c = t === "P" ? parseInt(m[2], 10) : null;
    return { t, no, c };
  }

  const keyOf = (it) => `${it.t}:${it.no}` + (it.c !== null && it.c !== undefined ? `:${it.c}` : "");

  function pageItem() {
    const path = location.pathname.toLowerCase();
    if (!/(catalogitem\.page|catalogpg\.asp|catalogiteminv\.asp)$/.test(path)) return null;
    const p = new URLSearchParams(location.search);
    for (const [k, v] of p) {
      if (k.length === 1 && TYPES.includes(k.toUpperCase()) && v) {
        const lp = lowerParams(location.search);
        let c = lp.colorid ?? lp.idcolor ?? null;
        c = c !== null && /^\d+$/.test(c) ? parseInt(c, 10) : hashColor(location.hash);
        return { t: k.toUpperCase(), no: v, c: k.toUpperCase() === "P" ? c : null, kind: path.split("/").pop() };
      }
    }
    return null;
  }

  // ── Badges ─────────────────────────────────────────────────────────────────
  function rowOf(el) {
    return el.closest("tr, li, article, .table-row, .pspItemTypeContentsNew, .IV_ITEM, .pciSelectColorColorItem") || el.parentElement;
  }

  function makeBadge(it) {
    const b = document.createElement("span");
    b.className = "bli-badge bli-loading";
    b.dataset.bliKey = keyOf(it);
    b.textContent = "…";
    b.title = "";
    return b;
  }

  function attach(el, it, where) {
    const key = keyOf(it);
    const row = rowOf(el);
    if (row) {
      row.__bliKeys = row.__bliKeys || new Set();
      if (row.__bliKeys.has(key)) return null;
      row.__bliKeys.add(key);
    }
    const b = makeBadge(it);
    if (where === "append") el.appendChild(b);
    else el.insertAdjacentElement("afterend", b);
    if (results.has(key)) render(b, results.get(key));
    else {
      if (!waiting.has(key)) waiting.set(key, []);
      waiting.get(key).push(b);
    }
    return b;
  }

  function scan(root) {
    const page = pageItem();
    const pageKeyNoColor = page ? `${page.t}:${page.no}` : null;
    const anchors = root.querySelectorAll ? root.querySelectorAll("a[href]") : [];
    for (const a of anchors) {
      if (a.__bliDone || a.closest(".bli-host, .bli-badge, #js-blp-header, header, .blButton, button, [role=button]")) continue;
      a.__bliDone = true;
      const it = parseItemUrl(a.getAttribute("href"));
      if (!it) continue;
      // Reine Bild-Links überspringen: der Text-Link derselben Zeile bekommt das Badge.
      if (!a.textContent.trim()) continue;
      // Auf der eigenen Detailseite: Links aufs selbe Item ohne Farbe (Brotkrumen) weglassen.
      if (pageKeyNoColor && keyOf(it) === pageKeyNoColor) continue;
      attach(a, it, "after");
    }
    // Store-Seiten (React, keine Item-Links): über die Bild-URL im Angebots-Artikel.
    const imgs = root.querySelectorAll ? root.querySelectorAll('article img[src*="ItemImage/"], .table-row img[src*="ItemImage/"]') : [];
    for (const img of imgs) {
      if (img.__bliDone) continue;
      img.__bliDone = true;
      const it = parseImg(img.getAttribute("src"));
      if (!it) continue;
      const row = img.closest("article, .table-row, tr, li");
      if (!row) continue;
      // Hat die Zeile für dieses Item schon ein Badge (über den Link, z.B. Wanted List), kein zweites.
      if (row.__bliKeys && [...row.__bliKeys].some((k) => k === `${it.t}:${it.no}` || k.startsWith(`${it.t}:${it.no}:`))) continue;
      const target = row.querySelector(".description p strong:last-of-type, .description strong, .description") || img.parentElement;
      attach(target, it, target.matches("strong") ? "after" : "append");
    }
    scheduleFlush();
  }

  let flushTimer = null;
  function scheduleFlush() {
    if (flushTimer) return;
    flushTimer = setTimeout(flush, 150);
  }

  async function flush() {
    flushTimer = null;
    const keys = [...waiting.keys()].filter((k) => !results.has(k));
    if (!keys.length) return;
    const items = keys.map((k) => {
      const [t, no, c] = k.split(":");
      return { t, no, c: c === undefined ? null : parseInt(c, 10) };
    });
    try {
      const data = await send({ type: "lookup", items });
      for (const k of keys) {
        const d = (data.items || {})[k] ?? null;
        results.set(k, d);
        (waiting.get(k) || []).forEach((b) => render(b, d));
        waiting.delete(k);
      }
      authProblem = null;
      updateSetSummary();
    } catch (e) {
      authProblem = e;
      for (const k of keys) (waiting.get(k) || []).forEach((b) => renderError(b, e));
      showAuthHint(e);
    }
  }

  function scoreClass(s) {
    if (s === null || s === undefined) return "bli-none";
    return s >= 65 ? "bli-high" : s >= 40 ? "bli-mid" : "bli-low";
  }

  function render(b, d) {
    b.classList.remove("bli-loading");
    b.textContent = "";
    if (!d) {
      b.classList.add("bli-none", "bli-empty");
      b.textContent = "–";
      b.__bliData = null;
      return;
    }
    b.classList.add(scoreClass(d.score));
    const s = document.createElement("span");
    s.className = "bli-score";
    s.textContent = d.score === null || d.score === undefined ? "–" : Math.round(d.score);
    b.appendChild(s);
    const own = document.createElement("span");
    own.className = "bli-own";
    own.textContent = `${n(d.qty_365, "0")}×`;
    b.appendChild(own);
    const flags = (d.flags || []).filter((f) => FLAG_ICON[f]);
    if (flags.length) {
      const f = document.createElement("span");
      f.className = "bli-flags";
      f.textContent = flags.map((x) => FLAG_ICON[x]).join("");
      b.appendChild(f);
    }
    b.__bliData = d;
  }

  function renderError(b, e) {
    b.classList.remove("bli-loading");
    b.classList.add("bli-none", "bli-error");
    b.textContent = e && e.code === "login" ? "🔒" : "!";
    b.__bliError = e;
  }

  // ── DOM-Bau ohne innerHTML ─────────────────────────────────────────────────
  // Alle Werte gehen als Textknoten ins DOM — nichts aus der API wird je als HTML gelesen.
  function h(tag, attrs, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "style") el.style.cssText = v;
      else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else el.setAttribute(k, String(v));
    }
    for (const kid of kids.flat(Infinity)) {
      if (kid === null || kid === undefined || kid === false || kid === "") continue;
      el.append(kid instanceof Node ? kid : String(kid));
    }
    return el;
  }

  function shadowWith(host, ...kids) {
    const root = host.attachShadow({ mode: "open" });
    root.append(h("style", null, SHADOW_CSS), ...kids);
    return root;
  }

  // ── Tooltip (Shadow DOM, damit BrickLinks CSS nicht hineinfunkt) ──────────
  let tipHost = null;
  let tipRoot = null;
  function tip() {
    if (tipHost) return tipRoot;
    tipHost = h("div", { class: "bli-host", style: "position:fixed;z-index:2147483646;top:0;left:0;display:none;" });
    tipRoot = shadowWith(tipHost, h("div", { class: "tip" }));
    document.documentElement.appendChild(tipHost);
    return tipRoot;
  }

  const fmtDate = (s) => (s ? s.slice(8, 10) + "." + s.slice(5, 7) + "." + s.slice(0, 4) : "–");
  const pct = (x) => (x === null || x === undefined || !isFinite(Number(x)) ? "–" : Math.round(Number(x) * 100) + " %");
  const n = (x, dflt = "–") => (x === null || x === undefined || !isFinite(Number(x)) ? dflt : String(Number(x)));
  const r0 = (x) => (x === null || x === undefined || !isFinite(Number(x)) ? "–" : String(Math.round(Number(x))));

  function showTip(b) {
    const box = tip().querySelector(".tip");
    const d = b.__bliData;
    const e = b.__bliError;
    let content;
    if (e) {
      content = [h("b", null, "BrickLink Insights"), h("div", null, e.message)];
    } else if (!d) {
      content = [h("b", null, b.dataset.bliKey), h("div", null, "Noch nie verkauft, nicht im Lager, keine Marktdaten.")];
    } else {
      const basis = { both: "eigene Verkäufe + Markt", own: "nur eigene Verkäufe", market: "nur Markt" }[d.score_basis] || "–";
      const extra = (d.best_color ? ", beste Farbe: " + d.best_color : "") + (d.best_cond ? " " + d.best_cond : "");
      const tr = (k, v) => h("tr", null, h("td", null, k), h("td", null, v));
      content = [
        h("b", null, b.dataset.bliKey),
        h("div", { class: "big " + scoreClass(d.score) }, `Score ${r0(d.score)}`, h("small", null, ` (${basis}${extra})`)),
        h("table", null,
          tr("Bei dir verkauft (365 T)", `${n(d.qty_365, "0")} Stk in ${n(d.orders_365, "0")} Best.`),
          tr("Gesamt", `${n(d.qty_all, "0")} Stk`),
          tr("Zuletzt verkauft", fmtDate(d.last_sold)),
          tr("Lager", `${n(d.stock_qty, "0")} Stk`),
          tr("Markt: Verkäufe 6 M", n(d.market_sold_times)),
          tr("Markt: Sell-Through", pct(d.market_sell_through))),
        (d.flags || []).map((f) => h("div", { class: "flag" }, `${FLAG_ICON[f] || ""} ${FLAG_TEXT[f] || f}`)),
      ];
    }
    box.replaceChildren(...content.flat());
    tipHost.style.display = "block";
    const r = b.getBoundingClientRect();
    const w = 290;
    const left = Math.min(window.innerWidth - w - 8, Math.max(8, r.left));
    const top = r.bottom + 6;
    tipHost.style.left = left + "px";
    tipHost.style.top = top + "px";
    const hh = box.getBoundingClientRect().height;
    if (top + hh > window.innerHeight - 8) tipHost.style.top = Math.max(8, r.top - hh - 6) + "px";
  }

  function hideTip() {
    if (tipHost) tipHost.style.display = "none";
  }

  document.addEventListener("mouseover", (ev) => {
    const b = ev.target && ev.target.closest && ev.target.closest(".bli-badge");
    if (b && !b.classList.contains("bli-loading")) showTip(b);
  });
  document.addEventListener("mouseout", (ev) => {
    const b = ev.target && ev.target.closest && ev.target.closest(".bli-badge");
    if (b && !(ev.relatedTarget && b.contains(ev.relatedTarget))) hideTip();
  });

  // ── Detail-Panel ───────────────────────────────────────────────────────────
  let panelHost = null;
  let panelRoot = null;
  let panelState = { item: null, data: null, polls: 0, timer: null };

  function panelAnchor() {
    // Eigene Tabellenzeile UNTER der Titelzeile: in der Titelzelle selbst sitzen die Buttons
    // „View Price Guide"/„Buy" absolut positioniert unten rechts und würden das Panel überdecken.
    // Preis-Guide/Setinventar (alte Seiten): oben in den Inhalt.
    const title = document.querySelector("#item-name-title");
    if (title) {
      const tr = title.closest("tr");
      if (tr) {
        const td = h("td", { style: "padding:0 10px;" });
        td.colSpan = 2;
        tr.insertAdjacentElement("afterend", h("tr", { class: "bli-row" }, td));
        return { el: td, where: "afterbegin" };
      }
      return { el: title, where: "afterend" };
    }
    // Setinventar: direkt über die Teiletabelle, da gehört die „lohnt sich das Set"-Zeile hin.
    const invRow = document.querySelector("tr.IV_ITEM");
    const invTable = invRow && invRow.closest("table");
    if (invTable) return { el: invTable, where: "beforebegin" };
    // Alte Seiten (Preis-Guide …): in den Hauptinhalt, NICHT an den Anfang von <body> — dort
    // stünde das Panel über BrickLinks Kopfzeile (live 2026-11-29 so gesehen).
    const main = document.querySelector("#id-main-legacy-table td, .tb-main-content td, #content .innercontent, #content");
    if (main) return { el: main, where: "afterbegin" };
    return { el: document.body, where: "afterbegin" };
  }

  function ensurePanel() {
    if (panelHost && panelHost.isConnected) return panelRoot;
    panelHost = h("div", { class: "bli-host bli-panel-host", id: "bli-panel" });
    panelRoot = shadowWith(panelHost, h("div", { class: "panel" }, h("div", { class: "head" }, "BrickLink Insights …")));
    const a = panelAnchor();
    if (a.el) a.el.insertAdjacentElement(a.where, panelHost);
    return panelRoot;
  }

  async function loadPanel(item, { market = true } = {}) {
    const root = ensurePanel();
    clearTimeout(panelState.timer);
    panelState.item = item;
    try {
      const data = await send({ type: "item", t: item.t, no: item.no, color: item.c, market });
      if (panelState.item !== item) return;
      panelState.data = data;
      drawPanel(root, item, data);
      // Marktdaten angefordert → nachladen, bis sie da sind (max. ~45 s)
      if ((data.pending_market || []).length && panelState.polls < 9) {
        panelState.polls++;
        panelState.timer = setTimeout(() => loadPanel(item, { market: false }), 5000);
      } else {
        panelState.polls = 0;
      }
    } catch (e) {
      root.querySelector(".panel").replaceChildren(
        h("div", { class: "head" }, h("span", { class: "brand" }, "BrickLink Insights")),
        h("div", { class: "err" }, e.message || String(e), " ",
          e.code === "login" ? h("a", { href: loginUrl(), target: "_blank", rel: "noopener" }, "Jetzt anmelden") : null)
      );
    }
  }

  let cachedBase = "https://chat.steinaberfein.de";
  const loginUrl = () => cachedBase + "/";
  send({ type: "settings" }).then((s) => (cachedBase = s.baseUrl), () => {});

  function money(x) {
    if (x === null || x === undefined || !isFinite(Number(x))) return "–";
    x = Number(x);
    return x >= 10 ? x.toFixed(2) : x >= 1 ? x.toFixed(3) : x.toFixed(4);
  }

  function spark(months) {
    if (!months || !months.length) return null;
    const max = Math.max(...months.map((m) => Number(m.qty) || 0), 1);
    return h("span", { class: "spark", title: "Eigene Verkäufe pro Monat (Stück)" },
      months.slice(-12).map((m) => h("i", {
        style: `height:${Math.max(2, Math.round((18 * (Number(m.qty) || 0)) / max))}px`,
        title: `${m.month}: ${n(m.qty)} Stk / ${n(m.orders)} Best.`,
      })));
  }

  const TH = [
    ["Farbe / Zust.", null, "l"], ["Score"], ["Verk. 30/90/365", "Eigene Verkäufe: Stück in 30/90/365 Tagen"],
    ["Best.", "Bestellungen in 365 Tagen"], ["Lager", "Lagerbestand (Reichweite in Tagen)"],
    ["Markt 6 M", "BrickLink-weit, letzte 6 Monate: Verkäufe / Stück"], ["Sell-Through", "verkauft ÷ (verkauft + angeboten)"],
    ["Ø Markt", "6-Monats-Durchschnitt pro Verkauf im jeweiligen Zustand (BrickLink „Avg Price“, EUR ohne MwSt.)"], ["Dein Preis", "Dein Listenpreis (in % des Markt-Ø)"],
    ["Trend", "Markt-Trend: letzte 2 Monate gegen die 4 davor"], ["Signale", null, "l"],
  ];

  function drawPanel(root, item, d) {
    const tot = d.totals || {};
    const sel = item.c;
    const variants = [...(d.variants || [])].sort((a, b) => {
      const as = a.color_id === sel ? 1 : 0;
      const bs = b.color_id === sel ? 1 : 0;
      return bs - as || (b.score ?? -1) - (a.score ?? -1);
    });
    const best = tot.best_score;
    const pend = (d.pending_market || []).length;
    const fr = d.freshness || {};
    const rows = variants.map((v) => {
      const s = v.sales || {};
      const st = v.stock || {};
      const m = v.market || {};
      const trend = v.market_trend && v.market_trend.label ? { steigend: "↗", fallend: "↘", stabil: "→" }[v.market_trend.label] || "" : "";
      return h("tr", { class: v.color_id === sel ? "sel" : "", "data-color": n(v.color_id), "data-cond": v.cond },
        h("td", { class: "l" }, v.color || (v.color_id ? "#" + n(v.color_id) : "–"), " ", h("b", null, v.cond)),
        h("td", null, h("span", { class: "pill " + scoreClass(v.score) }, r0(v.score))),
        h("td", null, `${n(s.qty_30)}/${n(s.qty_90)}/${n(s.qty_365)}`),
        h("td", null, n(s.orders_365)),
        h("td", null, n(st.qty, "0"), st.coverage_days !== null && st.coverage_days !== undefined ? h("small", null, ` (${r0(st.coverage_days)} T)`) : null),
        h("td", null, n(m.sold_times_6m), m.sold_qty_6m !== undefined && m.sold_qty_6m !== null ? h("small", null, ` / ${n(m.sold_qty_6m)} Stk`) : null),
        h("td", null, pct(m.sell_through)),
        h("td", { title: m.sold_avg_price !== undefined ? `Ø pro Verkauf (BrickLink „Avg Price"), 6 Monate, ${v.cond === "N" ? "neu" : "gebraucht"}` +
            (m.sold_qty_avg_price !== undefined && m.sold_qty_avg_price !== null ? ` · mengengewichtet (Qty Avg): ${money(m.sold_qty_avg_price)}` : "") +
            (m.sold_fx === "spot" ? " · ≈ zum heutigen Kurs umgerechnet (BrickLink-Seite rechnet je Verkauf um, Abweichung einige %)" : "") : null },
          m.sold_fx === "spot" ? "≈" : null, money(m.sold_avg_price), m.sold_avg_basis === "Stück" ? h("small", null, " (Qty)") : null),
        h("td", null, money(st.price), v.price_position ? h("small", null, ` (${r0(v.price_position * 100)} %)`) : null),
        h("td", null, trend),
        h("td", { class: "l" }, (v.flags || []).map((f) => h("span", { class: "chip", title: FLAG_TEXT[f] || f }, `${FLAG_ICON[f] || ""} ${f}`))));
    });
    const keepSetsum = root.querySelector(".setsum");
    root.querySelector(".panel").replaceChildren(
      ...(keepSetsum ? [keepSetsum] : []),
      h("div", { class: "head" },
        h("span", { class: "brand" }, "BrickLink Insights"),
        h("span", { class: "store" }, d.store),
        h("span", { class: "big " + scoreClass(best), title: "Bester Score über alle Farben/Zustände" }, r0(best))),
      h("div", { class: "sum" },
        h("span", null, "Bei dir: ", h("b", null, `${n(tot.qty_365, "0")} Stk`), " in ", h("b", null, n(tot.orders_365, "0")), " Bestellungen (365 T)"),
        h("span", null, `gesamt ${n(tot.qty_all, "0")} Stk / ${n(tot.orders_all, "0")} Best.`),
        h("span", null, "Lager ", h("b", null, n(tot.stock_qty, "0")), " Stk"),
        spark(d.own_monthly)),
      variants.length
        ? h("table", { class: "grid" },
            h("thead", null, h("tr", null, TH.map(([t, title, cls]) => h("th", { title, class: cls }, t)))),
            h("tbody", null, rows))
        : h("div", { class: "muted" }, "Keine eigenen Verkäufe, kein Lager und noch keine Marktdaten für dieses Item."),
      h("div", { class: "foot" },
        pend ? h("span", { class: "loading" }, `Marktdaten werden geholt (${n(pend)})…`) : null,
        h("span", { class: "muted" }, `Bestellungen vor ${n(fr.orders_age_hours)} h · Lager vor ${n(fr.inventory_age_hours)} h · Score ≥65 gut · 40–64 mittel · <40 schwach`))
    );
  }

  // ── Setinventar: lohnt sich das Set? ───────────────────────────────────────
  function updateSetSummary() {
    const page = pageItem();
    if (!page || page.kind !== "catalogiteminv.asp") return;
    const badges = [...document.querySelectorAll(".bli-badge")].filter((b) => b.__bliData !== undefined && !b.classList.contains("bli-loading"));
    if (!badges.length) return;
    const datas = badges.map((b) => b.__bliData);
    const lots = datas.length;
    const selling = datas.filter((d) => d && d.orders_365 > 0).length;
    const scored = datas.filter((d) => d && d.score !== null && d.score !== undefined);
    const avg = scored.length ? Math.round(scored.reduce((a, d) => a + Number(d.score), 0) / scored.length) : null;
    const good = scored.filter((d) => d.score >= 65).length;
    const restock = datas.filter((d) => d && (d.flags || []).some((f) => f === "nachkaufen" || f === "ausverkauft")).length;
    const root = ensurePanel();
    let box = root.querySelector(".setsum");
    if (!box) {
      box = h("div", { class: "setsum" });
      root.querySelector(".panel").prepend(box);
    }
    box.replaceChildren(
      h("b", null, "Teile dieses Sets bei dir:"),
      ` ${selling} von ${lots} Lots in 365 T verkauft (${Math.round((100 * selling) / lots)} %) · ` +
        `Ø-Score ${n(avg)} (${scored.length} mit Score) · ${good} Lots ≥65 · ${restock} zum Nachkaufen/ausverkauft`
    );
  }

  // ── Login-Hinweis ──────────────────────────────────────────────────────────
  let hintShown = false;
  function showAuthHint(e) {
    if (hintShown || !e || (e.code !== "login" && e.code !== "forbidden")) return;
    hintShown = true;
    const host = h("div", { class: "bli-host", id: "bli-auth-hint", style: "position:fixed;z-index:2147483646;right:12px;bottom:12px;" });
    shadowWith(host, h("div", { class: "hint" },
      h("b", null, "BrickLink Insights"),
      h("div", null, e.message),
      e.code === "login" ? h("a", { href: loginUrl(), target: "_blank", rel: "noopener" }, "Chat öffnen und anmelden") : null,
      h("button", { onclick: () => host.remove() }, "×")));
    document.documentElement.appendChild(host);
  }

  // ── Start ──────────────────────────────────────────────────────────────────
  const SHADOW_CSS = `
    :host { all: initial; }
    * { box-sizing: border-box; font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
    .tip { width: 290px; background: #fff; color: #222; border: 1px solid #c8c8c8; border-radius: 6px;
      box-shadow: 0 4px 14px rgba(0,0,0,.18); padding: 8px 10px; font-size: 12px; line-height: 1.4; }
    .tip table { width: 100%; border-collapse: collapse; margin-top: 4px; }
    .tip td { padding: 1px 0; font-size: 12px; } .tip td:last-child { text-align: right; font-weight: 600; }
    .big { font-size: 15px; font-weight: 700; margin: 2px 0; } .big small { font-size: 11px; font-weight: 400; color: #555; }
    .flag { margin-top: 3px; color: #8a4b00; }
    .bli-high { color: #0a7a2f; } .bli-mid { color: #a86b00; } .bli-low { color: #b3261e; } .bli-none { color: #777; }
    .panel { margin: 8px 0 10px; border: 1px solid #cfd8e3; border-radius: 8px; background: #f8fbff; padding: 8px 10px; color: #1d2733; font-size: 12px; }
    .head { display: flex; align-items: center; gap: 10px; margin-bottom: 4px; }
    .brand { font-weight: 700; font-size: 13px; color: #2c6ea5; }
    .store { color: #555; background: #e8eef5; padding: 1px 6px; border-radius: 10px; font-size: 11px; }
    .head .big { margin-left: auto; font-size: 20px; }
    .sum { display: flex; flex-wrap: wrap; gap: 14px; align-items: flex-end; margin: 2px 0 6px; }
    .grid { width: 100%; border-collapse: collapse; font-size: 12px; background: #fff; }
    .grid th { text-align: right; font-weight: 600; color: #444; border-bottom: 1px solid #d9e1ea; padding: 3px 5px; white-space: nowrap; }
    .grid td { text-align: right; padding: 3px 5px; border-bottom: 1px solid #eef2f6; white-space: nowrap; }
    .grid .l { text-align: left; } .grid small { color: #666; }
    .grid tr.sel td { background: #fff7d6; }
    .pill { display: inline-block; min-width: 26px; text-align: center; padding: 0 5px; border-radius: 9px; color: #fff; font-weight: 700; }
    .pill.bli-high { background: #1e8e3e; color: #fff; } .pill.bli-mid { background: #e0a100; color: #fff; }
    .pill.bli-low { background: #c5221f; color: #fff; } .pill.bli-none { background: #9aa3ad; color: #fff; }
    .chip { display: inline-block; background: #fff1e0; color: #8a4b00; border-radius: 9px; padding: 0 6px; margin-right: 3px; font-size: 11px; }
    .foot { margin-top: 5px; display: flex; gap: 12px; flex-wrap: wrap; }
    .muted { color: #6b7785; font-size: 11px; } .loading { color: #2c6ea5; font-weight: 600; }
    .err { color: #b3261e; margin-top: 4px; } a { color: #2c6ea5; }
    .spark { display: inline-flex; align-items: flex-end; gap: 1px; height: 18px; }
    .spark i { display: inline-block; width: 5px; background: #2c6ea5; opacity: .8; }
    .setsum { background: #eef7ee; border: 1px solid #cfe6cf; border-radius: 6px; padding: 5px 8px; margin-bottom: 6px; }
    .hint { background: #fff; border: 1px solid #c8c8c8; border-radius: 8px; box-shadow: 0 4px 14px rgba(0,0,0,.2);
      padding: 10px 28px 10px 12px; font-size: 12px; max-width: 320px; position: relative; color: #222; }
    .hint button { position: absolute; top: 4px; right: 6px; border: 0; background: none; font-size: 16px; cursor: pointer; }
  `;

  function start() {
    // AWS-WAF-Challenge-Seite (store.bricklink.com antwortet zuerst mit 202): nichts tun,
    // nach der Challenge lädt die Seite neu und das Skript läuft erneut.
    if (!document.body || document.title === "" && document.querySelector("script[src*='awswaf']")) return;
    const page = pageItem();
    if (page) loadPanel(page);
    scan(document);
    let t = null;
    new MutationObserver(() => {
      clearTimeout(t);
      t = setTimeout(() => scan(document), 250);
    }).observe(document.body, { childList: true, subtree: true });
    window.addEventListener("hashchange", () => {
      const p = pageItem();
      if (p && (!panelState.item || keyOf(p) !== keyOf(panelState.item))) {
        panelState.polls = 0;
        loadPanel(p);
      }
    });
  }

  start();
})();
