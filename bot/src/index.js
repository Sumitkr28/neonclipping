import { KEYS, getJSON, putIfChanged } from "./store.js";
import * as telegram from "./telegram.js";
import * as cron from "./cron.js";
import * as youtubeMod from "./youtube.js";
import * as facebookMod from "./facebook.js";
import { holdAll, pendingSkips } from "./commands.js";

const GRACE_DAYS = 30;
const HOUR = 3600000;

export async function handleSync(env, body, now, deps = { youtube: youtubeMod, facebook: facebookMod }) {
  const nowIso = (body.now && !isNaN(new Date(body.now)) ? new Date(body.now) : now).toISOString();
  const at = new Date(nowIso);
  const acks = body.acks || {};
  const out = []; // Telegram texts, sent as one message at the end (saves subrequests)

  if (body.snapshot) await putIfChanged(env, KEYS.snapshot, body.snapshot);
  await putIfChanged(env, KEYS.last_sync, nowIso);

  out.push(...(body.events || []).map((e) => e && e.text).filter(Boolean));

  // laptop is back: clear "blocked" alerts, tell the user once
  const alerts = await getJSON(env, KEYS.alerts, {});
  const blocked = Object.keys(alerts).filter((k) => k.startsWith("blocked:"));
  for (const k of blocked) delete alerts[k];
  if (blocked.length) out.push("✅ Laptop back online");

  // commands / results: drop what the laptop acknowledged
  const ackC = new Set(acks.commands || []);
  const commands = (await getJSON(env, KEYS.commands, [])).filter((c) => !ackC.has(c.id));
  await putIfChanged(env, KEYS.commands, commands);
  const skipping = pendingSkips(commands); // /skip sent, laptop has not applied it yet
  const ackR = new Set(acks.ig_results || []);
  const results = (await getJSON(env, KEYS.ig_results, [])).filter((r) => !ackR.has(r.container_id));
  await putIfChanged(env, KEYS.ig_results, results);

  // ig_done: published containers/clips, pruned after 30 days (entries may carry `at`)
  const cutoff = at.getTime() - GRACE_DAYS * 864e5;
  let done = (await getJSON(env, KEYS.ig_done, [])).filter((d) => !d.at || new Date(d.at).getTime() > cutoff);
  await putIfChanged(env, KEYS.ig_done, done);

  // ig_plan fully replaced by the laptop's, minus anything already published or being skipped
  if (Array.isArray(body.ig_plan)) {
    const pub = [...done, ...results.filter((r) => r.status === "published")];
    const ids = new Set(pub.map((p) => p.container_id));
    const clips = new Set(pub.map((p) => p.clip).filter(Boolean));
    await putIfChanged(env, KEYS.ig_plan, body.ig_plan.filter((p) => !ids.has(p.container_id) && !clips.has(p.clip) && !skipping.has(p.clip)));
  }

  // Paused: the laptop may have scheduled posts before it heard of the pause. Hold them now, like /pause did.
  // A failed hold is retried at most hourly (a YouTube call costs quota even when it fails).
  const paused = (await getJSON(env, KEYS.paused, false)) === true;
  const retryLater = new Set(Object.keys(alerts).filter((k) => k.startsWith("holdfail:")
    && at.getTime() - new Date(alerts[k]).getTime() < HOUR).map((k) => k.slice(9)));
  if (paused && body.snapshot) {
    try {
      // Worker clock, not the laptop's run-start time: a post that went public during the run must not be held.
      const h = await holdAll(env, body.snapshot, now, deps.youtube, deps.facebook, new Set([...skipping, ...retryLater]));
      if (h.heldNow || h.fbNow) out.push(`⏸ Still paused: held ${h.heldNow} more YouTube Shorts, removed ${h.fbNow} more Facebook Reels`);
      const failed = [...h.ytFailed, ...h.fbFailed.map((f) => f.clip)];
      const fresh = failed.filter((c) => !(`holdfail:${c}` in alerts));
      for (const c of failed) alerts[`holdfail:${c}`] = nowIso;
      const why = h.ytError || (h.fbFailed[0] || {}).error;
      if (fresh.length) out.push(`⚠️ Paused, but ${fresh.length} new post(s) could not be held${why ? ` (${why})` : ""}: they may still publish. Retrying hourly.`);
    } catch (e) { console.log("hold while paused failed"); }
  } else if (!paused) for (const k of Object.keys(alerts)) if (k.startsWith("holdfail:")) delete alerts[k];
  await putIfChanged(env, KEYS.alerts, alerts);

  // reschedule: keep until the snapshot shows the video at a future time LATER than the original publish_at
  // (the laptop's snapshot may still list the old time right after resume)
  const sched = new Map(((body.snapshot && body.snapshot.scheduled) || []).map((s) => [s.video_id, s.publish_at]));
  const moved = (r) => {
    if (!sched.has(r.video_id)) return false;
    const t = new Date(sched.get(r.video_id)).getTime();
    return t > at.getTime() && (!r.publish_at || t > new Date(r.publish_at).getTime());
  };
  const reschedule = (await getJSON(env, KEYS.reschedule, [])).filter((r) => !moved(r));
  await putIfChanged(env, KEYS.reschedule, reschedule);

  // fb_reupload: keep until the laptop shows the clip scheduled on Facebook in the future again
  // The snapshot may still list the Reel we deleted: only a different video_id or a later publish_at counts as re-uploaded.
  const fbSched = ((body.snapshot && body.snapshot.fb_scheduled) || []).filter((s) => new Date(s.publish_at) > at);
  const reuploaded = (r) => fbSched.some((s) => s.clip === r.clip && (r.video_id || r.publish_at
    ? (r.video_id && s.video_id !== r.video_id) || (r.publish_at && new Date(s.publish_at) > new Date(r.publish_at))
    : true));
  const fb_reupload = (await getJSON(env, KEYS.fb_reupload, [])).filter((r) => !reuploaded(r));
  await putIfChanged(env, KEYS.fb_reupload, fb_reupload);

  if (out.length) await telegram.send(env, out.join("\n\n"));
  return {
    commands, ig_results: results, fb_reupload, paused,
    held: await getJSON(env, KEYS.held, []),
    reschedule,
    chat_id: await getJSON(env, KEYS.chat_id, null), // the laptop sends story videos to this chat (user, 11 Dec)
  };
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    // the laptop asks this before it posts anything (read-only: one KV read, no writes)
    if (url.pathname === "/state") {
      if (!telegram.safeEqual(request.headers.get("X-Autopost-Secret"), env.LAPTOP_SECRET)) return new Response("forbidden", { status: 401 });
      return Response.json({ paused: (await getJSON(env, KEYS.paused, false)) === true });
    }
    if (request.method !== "POST") return new Response("ok");
    if (url.pathname === "/telegram") {
      if (!telegram.safeEqual(request.headers.get("X-Telegram-Bot-Api-Secret-Token"), env.WEBHOOK_SECRET)) return new Response("forbidden", { status: 401 });
      let update = null;
      try { update = await request.json(); } catch { /* ignore */ }
      const work = telegram.handleUpdate(env, update, new Date()).catch(() => console.log("update failed"));
      ctx && ctx.waitUntil ? ctx.waitUntil(work) : await work;
      return new Response("ok");
    }
    if (url.pathname === "/sync") {
      if (!telegram.safeEqual(request.headers.get("X-Autopost-Secret"), env.LAPTOP_SECRET)) return new Response("forbidden", { status: 401 });
      let body;
      try { body = await request.json(); } catch { return new Response("bad json", { status: 400 }); }
      return Response.json(await handleSync(env, body || {}, new Date()));
    }
    return new Response("not found", { status: 404 });
  },

  async scheduled(event, env, ctx) {
    ctx.waitUntil(cron.tick(env, new Date(), (text) => telegram.send(env, text)));
  },
};
