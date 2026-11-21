// Facebook Page Reels via the Graph API (Facebook Login Page token = IG_TOKEN). Never imports telegram.
const base = (env) => `https://graph.facebook.com/${env.IG_API_VERSION || "v26.0"}`;

async function call(env, path, { method = "GET", query = "" } = {}) {
  if (!env.IG_TOKEN) throw new Error("Facebook not configured (IG_TOKEN missing)");
  const url = `${base(env)}${path}?${query}${query ? "&" : ""}access_token=${encodeURIComponent(env.IG_TOKEN)}`;
  const r = await fetch(url, method === "GET" ? {} : { method });
  const j = await r.json().catch(() => ({}));
  if (j.error) { const e = new Error(j.error.message || "Facebook API error"); e.code = j.error.code; throw e; }
  if (!r.ok) throw new Error(`Facebook HTTP ${r.status}`);
  return j;
}

// Deletes only Reels whose publish_at is still in the future. Anything else is left alone and not reported.
export async function deleteScheduled(env, items, now) {
  const deleted = [], failed = [];
  for (const it of items || []) {
    if (!(new Date(it.publish_at).getTime() > now.getTime()) || !it.video_id) continue;
    try {
      const j = await call(env, `/${it.video_id}`, { method: "DELETE" });
      if (j.success !== true) throw new Error("delete not confirmed by Facebook");
      deleted.push({ clip: it.clip, video_id: it.video_id });
    } catch (e) {
      failed.push({ clip: it.clip, video_id: it.video_id, error: e.message });
    }
  }
  return { deleted, failed };
}

// blue_reels_play_count (Video Insights, lifetime): reel plays excluding replays.
export async function reelViews(env, videoId) {
  try {
    const j = await call(env, `/${videoId}/video_insights`, { query: "metric=blue_reels_play_count" });
    const v = j.data && j.data[0] && j.data[0].values && j.data[0].values[0];
    return v && typeof v.value === "number" ? v.value : null;
  } catch (e) {
    if (e.code === 10 || e.code === 200) return null;
    throw e;
  }
}
