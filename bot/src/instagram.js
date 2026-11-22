// Instagram Graph API (Facebook Login Page token). Never imports telegram.
const base = (env) => `https://graph.facebook.com/${env.IG_API_VERSION || "v26.0"}`;

async function call(env, path, { method = "GET", body, query = "" } = {}) {
  if (!env.IG_TOKEN || !env.IG_USER_ID) throw new Error("Instagram not configured (IG_TOKEN / IG_USER_ID missing)");
  const tok = encodeURIComponent(env.IG_TOKEN);
  const url = `${base(env)}${path}${path.includes("?") ? "&" : "?"}${query}${query ? "&" : ""}access_token=${tok}`;
  const init = method === "GET" ? {} : { method, headers: { "content-type": "application/json" }, body: JSON.stringify(body) };
  const r = await fetch(url, init);
  const j = await r.json().catch(() => ({}));
  if (j.error) { const e = new Error(j.error.message || "Instagram API error"); e.code = j.error.code; throw e; }
  if (!r.ok) throw new Error(`Instagram HTTP ${r.status}`);
  return j;
}

export async function containerStatus(env, id) {
  const j = await call(env, `/${id}?fields=status_code`);
  return j.status_code;
}

export async function publish(env, containerId) {
  const j = await call(env, `/${env.IG_USER_ID}/media_publish`, { method: "POST", body: { creation_id: containerId } });
  if (!j.id) throw new Error("Instagram publish returned no media id");
  let permalink = "";
  try { permalink = (await call(env, `/${j.id}?fields=permalink`)).permalink || ""; } catch { /* media is published regardless */ }
  return { media_id: j.id, permalink };
}

// Meta codes 10 / 200: the token lacks a permission (instagram_manage_insights for views)
export const isPermissionError = (e) => !!e && (e.code === 10 || e.code === 200);

// null = no number yet. Throws on errors; a permission error tells /views to ask for a reconnect.
export async function insightsViews(env, mediaId) {
  const j = await call(env, `/${mediaId}/insights?metric=views`);
  const v = j.data && j.data[0] && j.data[0].values && j.data[0].values[0];
  return v && typeof v.value === "number" ? v.value : null;
}
