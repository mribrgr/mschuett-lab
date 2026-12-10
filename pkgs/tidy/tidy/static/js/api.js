// Kleine Fetch-Hülle. `Accept: application/json` sorgt dafür, dass der
// oauth2-proxy bei abgelaufener Sitzung 401 statt einer Umleitung liefert.

export class ApiError extends Error {
  constructor(status, data) {
    super((data && data.error) || `HTTP ${status}`);
    this.status = status;
    this.data = data || {};
    this.code = this.data.code || this.data.error || null;
  }
}

async function handle(r) {
  let data = null;
  const ct = r.headers.get('Content-Type') || '';
  if (ct.includes('application/json')) {
    try { data = await r.json(); } catch { data = null; }
  }
  if (!r.ok) throw new ApiError(r.status, data);
  return data;
}

async function run(path, init) {
  let r;
  try {
    r = await fetch(path, { credentials: 'same-origin', ...init });
  } catch (e) {
    throw new ApiError(0, { error: 'offline' });
  }
  return handle(r);
}

export function get(path, params) {
  const q = params ? '?' + new URLSearchParams(Object.entries(params).filter(([, v]) => v !== undefined && v !== null)).toString() : '';
  return run(path + q, { headers: { Accept: 'application/json' } });
}

export function post(path, body) {
  return run(path, {
    method: 'POST',
    headers: { Accept: 'application/json', 'Content-Type': 'application/json', 'X-Tidy': '1' },
    body: JSON.stringify(body || {}),
  });
}

export const coll = (s) => `/api/c/${encodeURIComponent(s)}`;
export const previewUrl = (s, id) => `/p/${encodeURIComponent(s)}/${id}.webp`;
export const clipUrl = (s, id) => `/p/${encodeURIComponent(s)}/${id}.mp4`;
