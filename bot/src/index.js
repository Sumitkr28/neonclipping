import { KEYS, getJSON, putIfChanged } from "./store.js";
import * as telegram from "./telegram.js";
import * as cron from "./cron.js";

const GRACE_DAYS = 30;

export async function handleSync(env, body, now) {
  const nowIso = (body.now && !isNaN(new Date(body.now)) ? new Date(body.now) : now).toISOString();
  const acks = body.acks || {};

  if (body.snapshot) await putIfChanged(env, KEYS.snapshot, body.snapshot);
  await putIfChanged(env, KEYS.last_sync, nowIso);

  // events -> one Telegram message (saves subrequests)
  const texts = (body.events || []).map((e) => e && e.text).filter(Boolean);
  if (texts.length) await telegram.send(env, texts.join("\n\n"));

  // laptop is back: clear "blocked" alerts, tell the user once
  const alerts = await getJSON(env, KEYS.alerts, {});
  const blocked = Object.keys(alerts).filter((k) => k.startsWith("blocked:"));
  if (blocked.length) {
    for (const k of blocked) delete alerts[k];
    await putIfChanged(env, KEYS.alerts, alerts);
    await telegram.send(env, "✅ Laptop back online");
  }

  // commands / results: drop what the laptop acknowledged
  const ackC = new Set(acks.commands || []);
  const commands = (await getJSON(env, KEYS.commands, [])).filter((c) => !ackC.has(c.id));
  await putIfChanged(env, KEYS.commands, commands);
  const ackR = new Set(acks.ig_results || []);
  const results = (await getJSON(env, KEYS.ig_results, [])).filter((r) => !ackR.has(r.container_id));
  await putIfChanged(env, KEYS.ig_results, results);

  // ig_done: published containers/clips, pruned after 30 days (entries may carry `at`)
  const cutoff = new Date(nowIso).getTime() - GRACE_DAYS * 864e5;
  let done = (await getJSON(env, KEYS.ig_done, [])).filter((d) => !d.at || new Date(d.at).getTime() > cutoff);
  await putIfChanged(env, KEYS.ig_done, done);

  // ig_plan fully replaced by the laptop's, minus anything already published
  if (Array.isArray(body.ig_plan)) {
    const pub = [...done, ...results.filter((r) => r.status === "published")];
    const ids = new Set(pub.map((p) => p.container_id));
    const clips = new Set(pub.map((p) => p.clip).filter(Boolean));
    await putIfChanged(env, KEYS.ig_plan, body.ig_plan.filter((p) => !ids.has(p.container_id) && !clips.has(p.clip)));
  }

  // reschedule: keep until the snapshot shows the video at a future time LATER than the original publish_at
  // (the laptop's snapshot may still list the old time right after resume)
  const sched = new Map(((body.snapshot && body.snapshot.scheduled) || []).map((s) => [s.video_id, s.publish_at]));
  const moved = (r) => {
    if (!sched.has(r.video_id)) return false;
    const t = new Date(sched.get(r.video_id)).getTime();
    return t > new Date(nowIso).getTime() && (!r.publish_at || t > new Date(r.publish_at).getTime());
  };
  const reschedule = (await getJSON(env, KEYS.reschedule, [])).filter((r) => !moved(r));
  await putIfChanged(env, KEYS.reschedule, reschedule);

  // fb_reupload: keep until the laptop shows the clip scheduled on Facebook in the future again
  // The snapshot may still list the Reel we deleted: only a different video_id or a later publish_at counts as re-uploaded.
  const fbSched = ((body.snapshot && body.snapshot.fb_scheduled) || []).filter((s) => new Date(s.publish_at) > new Date(nowIso));
  const reuploaded = (r) => fbSched.some((s) => s.clip === r.clip && (r.video_id || r.publish_at
    ? (r.video_id && s.video_id !== r.video_id) || (r.publish_at && new Date(s.publish_at) > new Date(r.publish_at))
    : true));
  const fb_reupload = (await getJSON(env, KEYS.fb_reupload, [])).filter((r) => !reuploaded(r));
  await putIfChanged(env, KEYS.fb_reupload, fb_reupload);

  return {
    commands, ig_results: results, fb_reupload,
    paused: (await getJSON(env, KEYS.paused, false)) === true,
    held: await getJSON(env, KEYS.held, []),
    reschedule,
  };
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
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
