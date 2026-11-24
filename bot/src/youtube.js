// YouTube Data API v3 via OAuth refresh token. Never imports telegram.
const API = "https://www.googleapis.com/youtube/v3";
const MAX_VIDEOS = 35; // keeps one invocation under 40 fetches (token + N updates)
const tokens = new WeakMap(); // env -> {token, exp}

export async function accessToken(env) {
  const c = tokens.get(env);
  if (c && c.exp > Date.now()) return c.token;
  if (!env.YT_CLIENT_ID || !env.YT_CLIENT_SECRET || !env.YT_REFRESH_TOKEN) throw new Error("YouTube not configured (YT_* secrets missing)");
  const r = await fetch("https://oauth2.googleapis.com/token", {
    method: "POST", headers: { "content-type": "application/json" },
    body: JSON.stringify({ grant_type: "refresh_token", client_id: env.YT_CLIENT_ID, client_secret: env.YT_CLIENT_SECRET, refresh_token: env.YT_REFRESH_TOKEN }),
  });
  const j = await r.json().catch(() => ({}));
  if (!j.access_token) throw new Error(`YouTube token refresh failed: ${j.error || r.status}`);
  tokens.set(env, { token: j.access_token, exp: Date.now() + ((j.expires_in || 3600) - 60) * 1000 });
  return j.access_token;
}

async function api(env, path, init = {}) {
  const t = await accessToken(env);
  const r = await fetch(`${API}${path}`, { ...init, headers: { authorization: `Bearer ${t}`, "content-type": "application/json" } });
  const j = await r.json().catch(() => ({}));
  if (j.error) throw new Error(j.error.message || "YouTube API error");
  if (!r.ok) throw new Error(`YouTube HTTP ${r.status}`);
  return j;
}

const setStatus = (env, id, publishAt) => api(env, "/videos?part=status", {
  method: "PUT",
  body: JSON.stringify({ id, status: { privacyStatus: "private", selfDeclaredMadeForKids: false, ...(publishAt ? { publishAt } : {}) } }),
});

// Make scheduled videos private with no publishAt so nothing goes live while paused.
export async function holdScheduled(env, scheduled, now) {
  const future = scheduled.filter((s) => new Date(s.publish_at) > now);
  const held = []; let failed = 0, error;
  try { await accessToken(env); } catch (e) { return { held, failed: future.length, error: e.message }; }
  for (const s of future.slice(0, MAX_VIDEOS)) {
    try { await setStatus(env, s.video_id, null); held.push({ video_id: s.video_id, clip: s.clip, publish_at: s.publish_at }); }
    catch (e) { failed++; error = error || e.message; }
  }
  failed += Math.max(0, future.length - MAX_VIDEOS);
  return { held, failed, error };
}

export async function restoreHeld(env, held, now) {
  const min = now.getTime() + 20 * 60000;
  const reschedule = [], remaining = []; let restored = 0, calls = 0;
  const ok = (h) => Number.isFinite(new Date(h.publish_at).getTime()) && new Date(h.publish_at).getTime() >= min;
  let authErr = false;
  if (held.some(ok)) { try { await accessToken(env); } catch { authErr = true; } }
  for (const h of held) {
    if (authErr && ok(h)) { remaining.push(h); continue; }
    if (!ok(h)) { reschedule.push({ video_id: h.video_id, clip: h.clip }); continue; }
    if (calls >= MAX_VIDEOS) { remaining.push(h); continue; }
    calls++;
    try { await setStatus(env, h.video_id, h.publish_at); restored++; } catch { remaining.push(h); }
  }
  return { restored, reschedule, remaining };
}

export async function statistics(env, ids) {
  const out = {};
  for (let i = 0; i < ids.length; i += 50) {
    const j = await api(env, `/videos?part=statistics&id=${ids.slice(i, i + 50).join(",")}`);
    for (const v of j.items || []) out[v.id] = Number(v.statistics && v.statistics.viewCount) || 0;
  }
  return out;
}

export async function searchTrending(env, query, afterIso) {
  const q = `/search?part=snippet&type=video&order=viewCount&videoDuration=medium&maxResults=10&q=${encodeURIComponent(query)}&publishedAfter=${encodeURIComponent(afterIso)}`;
  const items = ((await api(env, q)).items || []).filter((x) => x.id && x.id.videoId);
  if (!items.length) return [];
  const views = await statistics(env, items.map((x) => x.id.videoId));
  return items.map((x) => ({ id: x.id.videoId, title: x.snippet.title, channel: x.snippet.channelTitle, views: views[x.id.videoId] || 0 }));
}
