export const KEYS = {
  chat_id: "chat_id", snapshot: "snapshot", last_sync: "last_sync", commands: "commands",
  ig_plan: "ig_plan", ig_results: "ig_results", ig_done: "ig_done", paused: "paused",
  held: "held", reschedule: "reschedule", alerts: "alerts", summary_sent: "summary_sent",
  trending: "trending", fb_reupload: "fb_reupload", views: (day) => `views:${day}`,
};

export async function getJSON(env, key, fallback) {
  const v = await env.KV.get(key);
  if (v == null) return fallback;
  try { return JSON.parse(v); } catch { return fallback; }
}

// KV writes are budgeted: skip when the serialized value is unchanged.
export async function putIfChanged(env, key, value) {
  const s = JSON.stringify(value);
  if ((await env.KV.get(key)) === s) return false;
  await env.KV.put(key, s);
  return true;
}
