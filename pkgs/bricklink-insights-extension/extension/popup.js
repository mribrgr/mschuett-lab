/* Popup: Anmeldestatus, schnelle Ranglisten (Top 10 / Nachkaufen / Ladenhüter / Markt-Renner),
 * Einstellungen. Jede Zeile verlinkt auf die BrickLink-Katalogseite. DOM nur über
 * textContent/createElement — keine API-Werte als HTML. */
const ext = globalThis.browser ?? globalThis.chrome;
const $ = (s) => document.querySelector(s);
let view = "top";

function send(msg) {
  return new Promise((resolve, reject) => {
    ext.runtime.sendMessage(msg, (resp) => {
      const err = ext.runtime.lastError;
      if (err) return reject({ message: err.message });
      if (!resp) return reject({ message: "keine Antwort" });
      resp.ok ? resolve(resp.data) : reject(resp.error);
    });
  });
}

function itemUrl(r) {
  const t = encodeURIComponent(r.item_type);
  const no = encodeURIComponent(r.item_no);
  const color = r.item_type === "P" && r.color_id !== null && r.color_id !== undefined ? `#T=C&C=${Number(r.color_id)}` : "";
  return `https://www.bricklink.com/v2/catalog/catalogitem.page?${t}=${no}${color}`;
}

function pillClass(s) {
  if (s === null || s === undefined) return "pill";
  return "pill " + (s >= 65 ? "high" : s >= 40 ? "mid" : "low");
}

function row(r, value) {
  const li = document.createElement("li");
  const pill = document.createElement("span");
  pill.className = pillClass(r.score);
  pill.textContent = r.score === null || r.score === undefined ? "–" : String(Math.round(Number(r.score)));
  const a = document.createElement("a");
  a.href = itemUrl(r);
  a.target = "_blank";
  a.rel = "noopener";
  a.textContent = `${r.item_no}${r.color ? " " + r.color : ""} ${r.cond || ""} – ${r.name || ""}`.trim();
  const v = document.createElement("span");
  v.className = "val";
  v.textContent = value;
  li.append(pill, a, v);
  return li;
}

async function load() {
  const list = $("#list");
  list.textContent = "";
  $("#controls").style.display = view === "top" ? "flex" : "none";
  try {
    if (view === "top") {
      const metric = $("#metric").value;
      const data = await send({ type: "top", metric, days: $("#days").value, limit: 10 });
      for (const r of data.rows || []) {
        const val =
          metric === "revenue" ? `${Number(r.revenue || 0).toFixed(2)} €` :
          metric === "orders" ? `${Number(r.orders || 0)} Best.` :
          metric === "score" ? `${Number(r.qty_365 || 0)} Stk/J` : `${Number(r.qty || 0)} Stk`;
        list.append(row(r, val));
      }
    } else {
      const data = await send({ type: "signals", flag: view, limit: 25 });
      for (const r of data.rows || []) {
        const val =
          view === "ladenhueter" ? `${Number(r.stock_qty || 0)} Stk` :
          view === "marktrenner" ? `${Number(r.stock_qty || 0)} im Lager` :
          `${Number(r.orders_365 || 0)} Best./J · Lager ${Number(r.stock_qty || 0)}`;
        list.append(row(r, val));
      }
      if (!(data.rows || []).length) list.textContent = "Keine Einträge.";
    }
    if (!list.children.length && view === "top") list.textContent = "Noch keine Verkäufe in der Datenbank.";
  } catch (e) {
    list.textContent = e.message || String(e);
  }
}

async function status() {
  const st = $("#status");
  try {
    const me = await send({ type: "me" });
    $("#who").textContent = `${me.email} · ${me.store}`;
    const f = me.freshness || {};
    st.className = "status";
    st.textContent = `Bestellungen vor ${f.orders_age_hours ?? "–"} h · Lager vor ${f.inventory_age_hours ?? "–"} h · ${f.market_items ?? 0} Teile mit Marktdaten`;
    const sel = $("#store");
    const settings = await send({ type: "settings" });
    for (const s of me.stores || []) {
      const o = document.createElement("option");
      o.value = s;
      o.textContent = s;
      if (settings.store === s) o.selected = true;
      sel.append(o);
    }
    return true;
  } catch (e) {
    st.className = "status err";
    st.textContent = e.message || String(e);
    if (e.code === "login") {
      const s = await send({ type: "settings" }).catch(() => ({ baseUrl: "https://chat.steinaberfein.de" }));
      const a = document.createElement("a");
      a.href = s.baseUrl + "/";
      a.target = "_blank";
      a.textContent = " Jetzt anmelden";
      st.append(a);
    }
    return false;
  }
}

document.querySelectorAll("nav button").forEach((b) =>
  b.addEventListener("click", () => {
    document.querySelectorAll("nav button").forEach((x) => x.classList.remove("active"));
    b.classList.add("active");
    view = b.dataset.view;
    load();
  })
);
$("#metric").addEventListener("change", load);
$("#days").addEventListener("change", load);
$("#save").addEventListener("click", async () => {
  await send({ type: "saveSettings", baseUrl: $("#baseUrl").value.trim(), store: $("#store").value });
  location.reload();
});

(async () => {
  const s = await send({ type: "settings" }).catch(() => ({}));
  $("#baseUrl").value = s.baseUrl || "";
  if (new URLSearchParams(location.search).get("options")) $("#settings").open = true;
  if (await status()) load();
})();
