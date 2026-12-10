/* BrickLink Insights — Hintergrundskript (Chrome: Service Worker, Firefox: Event-Page).
 *
 * Einzige Stelle mit Netzwerkzugriff auf die Insights-API. Die Content-Skripte fragen per
 * Nachricht; hier wird gebündelt, gecacht und angemeldet.
 *
 * Anmeldung = Chat-Anmeldung: OpenWebUI setzt beim Login auf chat.steinaberfein.de das
 * Cookie `token` (JWT, 4 Wochen). Das wird gelesen (cookies-API) und als Bearer geschickt;
 * die API prüft es bei OpenWebUI. Kein eigenes Passwort, kein Token in der Erweiterung.
 *
 * ⚠️ Kein DOM, kein window: läuft in Chrome als Service Worker.
 */
const ext = globalThis.browser ?? globalThis.chrome;

const DEFAULTS = { baseUrl: "https://chat.steinaberfein.de", store: "" };
const LOOKUP_TTL_MS = 5 * 60 * 1000;
const cache = new Map(); // key -> {ts, data}
let pending = new Map(); // key -> [resolve]
let flushTimer = null;

async function settings() {
  const s = await ext.storage.local.get(DEFAULTS);
  return { baseUrl: (s.baseUrl || DEFAULTS.baseUrl).replace(/\/+$/, ""), store: s.store || "" };
}

class ApiError extends Error {
  constructor(code, message, status) {
    super(message);
    this.code = code;
    this.status = status;
  }
}

async function authToken(baseUrl) {
  const cookie = await ext.cookies.get({ url: baseUrl + "/", name: "token" });
  return cookie && cookie.value ? cookie.value : null;
}

async function call(path, { method = "GET", body, params = {} } = {}) {
  const { baseUrl, store } = await settings();
  const token = await authToken(baseUrl);
  if (!token) {
    throw new ApiError("login", `Nicht angemeldet: bitte ${baseUrl.replace(/^https?:\/\//, "")} öffnen und einloggen.`);
  }
  const url = new URL(baseUrl + "/bricklink-insights/api/v1" + path);
  if (store) url.searchParams.set("store", store);
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null) url.searchParams.set(k, v);
  let resp;
  // 502/503/504 ohne eigene Fehlermeldung kommen vom Gateway (z.B. kurz während eines
  // Deploys) — einmal nach 1,5 s wiederholen, bevor ein Fehler angezeigt wird.
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      resp = await fetch(url.toString(), {
        method,
        credentials: "omit",
        headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
        body: body ? JSON.stringify(body) : undefined,
      });
    } catch (e) {
      if (attempt === 0) {
        await new Promise((r) => setTimeout(r, 1500));
        continue;
      }
      throw new ApiError("network", `Server nicht erreichbar (${e.message || e}).`);
    }
    if (![502, 503, 504].includes(resp.status) || attempt === 1) break;
    await new Promise((r) => setTimeout(r, 1500));
  }
  let data = null;
  try {
    data = await resp.json();
  } catch (_) {
    /* leer */
  }
  if (resp.status === 401) throw new ApiError("login", (data && data.error) || "Chat-Anmeldung abgelaufen.", 401);
  if (resp.status === 403) throw new ApiError("forbidden", (data && data.error) || "Kein Zugriff.", 403);
  if (!resp.ok) {
    const msg = (data && data.error) ||
      ([502, 503, 504].includes(resp.status)
        ? `Server gerade kurz nicht erreichbar (HTTP ${resp.status}) — bitte gleich nochmal versuchen.`
        : `HTTP ${resp.status}`);
    throw new ApiError("server", msg, resp.status);
  }
  return data;
}

// ── Gebündelte Lookups für Listen-Badges ─────────────────────────────────────
function keyOf(it) {
  return `${it.t}:${it.no}` + (it.c !== null && it.c !== undefined ? `:${it.c}` : "");
}

function lookup(items) {
  const now = Date.now();
  const result = {};
  const wait = [];
  for (const it of items) {
    const k = keyOf(it);
    const hit = cache.get(k);
    if (hit && now - hit.ts < LOOKUP_TTL_MS) {
      result[k] = hit.data;
      continue;
    }
    wait.push(
      new Promise((resolve, reject) => {
        if (!pending.has(k)) pending.set(k, { item: it, waiters: [] });
        pending.get(k).waiters.push({ resolve, reject });
      }).then((d) => {
        result[k] = d;
      })
    );
  }
  if (wait.length && !flushTimer) flushTimer = setTimeout(flush, 120);
  return Promise.all(wait).then(() => result);
}

async function flush() {
  flushTimer = null;
  const batch = pending;
  pending = new Map();
  const entries = [...batch.entries()];
  for (let i = 0; i < entries.length; i += 400) {
    const chunk = entries.slice(i, i + 400);
    try {
      const data = await call("/lookup", { method: "POST", body: { items: chunk.map(([, v]) => v.item) } });
      const now = Date.now();
      for (const [k, v] of chunk) {
        const d = (data.items || {})[k] ?? null;
        cache.set(k, { ts: now, data: d });
        v.waiters.forEach((w) => w.resolve(d));
      }
    } catch (e) {
      for (const [, v] of chunk) v.waiters.forEach((w) => w.reject(e));
    }
  }
}

// ── Nachrichten ──────────────────────────────────────────────────────────────
async function handle(msg) {
  switch (msg && msg.type) {
    case "lookup":
      return { items: await lookup(msg.items || []) };
    case "item":
      return await call(`/item/${encodeURIComponent(msg.t)}/${encodeURIComponent(msg.no)}`, {
        params: { color: msg.color ?? undefined, market: msg.market === false ? "0" : undefined },
      });
    case "me":
      return await call("/me");
    case "top":
      return await call("/top", { params: { metric: msg.metric, days: msg.days, limit: msg.limit, type: msg.itemType } });
    case "signals":
      return await call("/signals", { params: { flag: msg.flag, limit: msg.limit } });
    case "overview":
      return await call("/overview");
    case "settings":
      return await settings();
    case "saveSettings": {
      await ext.storage.local.set({ baseUrl: msg.baseUrl || DEFAULTS.baseUrl, store: msg.store || "" });
      cache.clear();
      return await settings();
    }
    case "clearCache":
      cache.clear();
      return { ok: true };
    default:
      throw new ApiError("bad", "Unbekannte Nachricht");
  }
}

ext.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  handle(msg).then(
    (data) => sendResponse({ ok: true, data }),
    (e) => sendResponse({ ok: false, error: { code: e.code || "error", message: e.message || String(e), status: e.status } })
  );
  return true; // asynchrone Antwort
});
