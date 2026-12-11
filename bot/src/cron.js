import { KEYS, getJSON, putIfChanged } from "./store.js";
import * as ig from "./instagram.js";
import * as yt from "./youtube.js";
import * as fb from "./facebook.js";
import { problems } from "./commands.js";
import { perVideo, latestViews, twoDays } from "./analysis.js";

const MIN = 60000, HOUR = 3600000, GRACE = 120 * MIN;
const MAX_DUE = 2;        // plan entries handled per tick (<= 3 fetches each)
const IG_VIEWS_PER_TICK = 10;
const FB_VIEWS_PER_TICK = 10;
const YT_BATCHES = 3;     // ids per tick capped at 150 -> <= 3 fetches + 1 token
const RETRY_BATCH = 4;    // held videos retried per tick (<= 1 token + 4 updates)
// worst case: 6 (publish) + 5 (retry) + 4 (youtube) + 10 (instagram insights) + 10 (facebook insights) + <=5 Telegram sends = 40

const istDate = (d) => new Date(d.getTime() + 330 * MIN).toISOString().slice(0, 10);
const istTime = (d) => new Date(d.getTime() + 330 * MIN).toISOString().slice(11, 16);
const guard = async (fn) => { try { return await fn(); } catch { return undefined; } };

// built once: creating Intl formatters is expensive (10 ms CPU budget per invocation)
const ET_HOUR = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", hour: "numeric", hourCycle: "h23" });
const ET_DATE = new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York" });

// UTC instant of an America/New_York wall-clock hour on a given ET date (DST-safe).
function etToUtc(ymd, hour) {
  const [y, m, d] = ymd.split("-").map(Number);
  let t = Date.UTC(y, m - 1, d, hour + 5);
  const etHour = Number(ET_HOUR.format(t));
  return t + (hour - etHour) * HOUR;
}
const etDate = (t) => ET_DATE.format(t);

async function publishDue(env, now, notify) {
  const plan = await getJSON(env, KEYS.ig_plan, []);
  if (!plan.length) return;
  const paused = await getJSON(env, KEYS.paused, false);
  const done = await getJSON(env, KEYS.ig_done, []);
  const results = await getJSON(env, KEYS.ig_results, []);
  const alerts = await getJSON(env, KEYS.alerts, {});
  const at = now.toISOString();
  const nowMs = now.getTime();
  const configured = !!(env.IG_TOKEN && env.IG_USER_ID);
  let handled = 0, alertsChanged = false;
  const alertOnce = async (k, text) => { if (alerts[k]) return; alerts[k] = true; alertsChanged = true; await notify(text); };

  // numeric slots that already carry a published Reel (durable: ig_done + results)
  const usedSlots = new Set([...done, ...results.filter((r) => r.status === "published")]
    .map((d) => new Date(d.slot_utc).getTime()).filter(Number.isFinite));

  const mkRecord = (p) => async (extra, isDone) => {
    const slot_utc = p.slot_utc;
    results.push({ container_id: p.container_id, clip: p.clip, slot_utc, at, media_id: "", permalink: "", error: "", ...extra });
    if (isDone) { done.push({ container_id: p.container_id, clip: p.clip, slot_utc, at }); usedSlots.add(new Date(slot_utc).getTime()); await putIfChanged(env, KEYS.ig_done, done); }
    await putIfChanged(env, KEYS.ig_results, results);
  };

  // Pass 1 (no fetches): validate, drop duplicates of a slot, sort into in-grace / past-grace
  const claimed = new Set(), inGrace = [], pastGrace = [];
  for (const p of plan) {
    const slot = new Date(p.slot_utc).getTime();
    if (!Number.isFinite(slot)) { await alertOnce(`badslot:${p.container_id}`, `⚠️ Reel plan entry has an invalid slot time and was skipped: ${p.title}`); continue; }
    if (slot > nowMs) continue;
    if (done.some((d) => d.container_id === p.container_id || d.clip === p.clip)) continue;
    if (results.some((r) => r.container_id === p.container_id)) continue;
    if (usedSlots.has(slot) || claimed.has(slot)) {
      await mkRecord(p)({ status: "missed", error: "slot already used" });
      await alertOnce(`missed:${p.container_id}`, `⚠️ Reel skipped: slot already used: ${p.title}`);
      continue;
    }
    claimed.add(slot);
    (nowMs >= slot + GRACE ? pastGrace : inGrace).push({ p, slot });
  }

  // Pass 2: entries inside their grace window publish first
  for (const { p } of inGrace) {
    if (paused || handled >= MAX_DUE) break;
    handled++;
    if (!configured) { await alertOnce("nocfg:ig", "⚠️ Instagram is not configured on the bot (IG_TOKEN / IG_USER_ID missing)"); continue; }
    const record = mkRecord(p);
    try {
      const status = await ig.containerStatus(env, p.container_id);
      if (status === "FINISHED") {
        const r = await ig.publish(env, p.container_id);
        await record({ status: "published", media_id: r.media_id, permalink: r.permalink }, true);
        await notify(`📸 Reel posted: ${p.title} ${r.permalink}`.trim());
      } else if (status === "PUBLISHED") {
        await record({ status: "published" }, true);
      } else if (status === "EXPIRED" || status === "ERROR") {
        await record({ status: status === "EXPIRED" ? "expired" : "failed", error: status });
        await notify(`⚠️ Reel ${status === "EXPIRED" ? "expired" : "failed"}: ${p.title}`);
      } // IN_PROGRESS (or unknown): wait for the next tick
    } catch (e) {
      await alertOnce(`igerr:${p.container_id}`, `⚠️ Instagram error for ${p.title}: ${e.message}`);
    }
  }

  // Pass 3: past grace -> check the container once (a publish may have succeeded with lost bookkeeping), else missed
  for (const { p, slot } of pastGrace) {
    const record = mkRecord(p);
    let st = null, err = "";
    if (configured) {
      if (handled >= MAX_DUE) continue;
      handled++;
      try { st = await ig.containerStatus(env, p.container_id); } catch (e) { err = e.message; }
      // lookup failing on a young entry: retry next tick; once older than 24h the container has expired anyway
      if (err && nowMs - slot <= 24 * HOUR) continue;
    }
    if (st === "PUBLISHED") { await record({ status: "published" }, true); continue; }
    // the laptop prepared this Reel, so "laptop off" is never the reason
    const why = paused ? "paused" : !configured ? "Instagram not configured on the bot"
      : err ? `Instagram error: ${err}` : st && st !== "FINISHED" ? `not ready in time: ${st}` : "not published during its slot";
    await record({ status: "missed", error: err || why });
    await alertOnce(`missed:${p.container_id}`, `⚠️ Reel missed (${why}): ${p.title}`);
  }
  if (alertsChanged) await putIfChanged(env, KEYS.alerts, alerts);
}

async function blockedAlerts(env, now, notify) {
  if (await getJSON(env, KEYS.paused, false)) return; // paused on purpose: nothing is "blocked"
  const snap = await getJSON(env, KEYS.snapshot, {});
  if (snap.snipx_on === false) return; // SnipX posting is off (user, 11 Dec): no Reel/backlog alerts
  const alerts = await getJSON(env, KEYS.alerts, {});
  let changed = false;
  const alert = async (key, text) => { if (alerts[key]) return; alerts[key] = true; changed = true; await notify(text); };

  const lastSync = await getJSON(env, KEYS.last_sync, null);
  const stale = lastSync && now.getTime() - new Date(lastSync).getTime() > 6 * HOUR;
  if (stale && (!snap.instagram || snap.instagram.connected !== false)) {
    const plan = await getJSON(env, KEYS.ig_plan, []);
    const d0 = new Date(now.getTime());
    const days = [etDate(d0), etDate(d0.getTime() + 24 * HOUR)];
    const slots = days.flatMap((d) => [8, 12, 21].map((h) => etToUtc(d, h)))
      .filter((s) => s > now.getTime() && s <= now.getTime() + 2 * HOUR).sort((a, b) => a - b);
    const next = slots[0];
    if (next && !plan.some((p) => Math.abs(new Date(p.slot_utc).getTime() - next) < 30 * MIN)) {
      await alert(`blocked:ig:${new Date(next).toISOString()}`, `⚠️ Laptop offline: no Reel ready for the ${istTime(new Date(next))} IST slot`);
    }
  }
  const bu = snap.youtube && snap.youtube.backlog_until;
  // only while the laptop is silent: every sync clears blocked: keys, so an unconditional alert would repeat
  if (stale && bu && new Date(bu).getTime() < now.getTime() + 24 * HOUR) {
    await alert(`blocked:yt:${istDate(now)}`, "⚠️ YouTube backlog is under 24h: laptop must run to schedule more Shorts");
  }
  if (changed) await putIfChanged(env, KEYS.alerts, alerts);
}

// views:<IST date> = {<clip>: {youtube: n|null, instagram: n|null, facebook: n|null}}, merged across ticks.
// A clip with an entry is done; pending clips are taken in order until the per-tick caps.
async function viewsSnapshot(env, now) {
  const snap = await getJSON(env, KEYS.snapshot, {});
  const cutoff = now.getTime() - 14 * 24 * HOUR;
  const posts = (snap.posts || []).filter((p) => p.clip && Math.max(new Date(p.youtube_at || 0), new Date(p.instagram_at || 0), new Date(p.facebook_at || 0)) >= cutoff);
  const key = KEYS.views(istDate(now));
  const v = await getJSON(env, key, {});
  const sel = []; let igN = 0, ytN = 0, fbN = 0;
  for (const p of posts) {
    if (p.clip in v && now - (v[p.clip].at || now) < VIEWS_REFRESH) continue;  // refreshed every 2 h (user: live numbers)
    const i = p.instagram_id ? 1 : 0, y = p.youtube_id ? 1 : 0;
    const f = p.facebook_id ? 1 : 0;
    if (igN + i > IG_VIEWS_PER_TICK || fbN + f > FB_VIEWS_PER_TICK || ytN + y > 50 * YT_BATCHES) break;
    igN += i; ytN += y; fbN += f; sel.push(p);
  }
  if (!sel.length) return;
  const ytIds = sel.map((p) => p.youtube_id).filter(Boolean);
  let stats = {};
  if (ytIds.length && env.YT_REFRESH_TOKEN) {
    stats = await guard(() => yt.statistics(env, ytIds));
    if (!stats) return; // API failed: leave clips pending, retry next tick
  }
  for (const p of sel) {
    let instagram = null, denied = false;
    if (p.instagram_id && env.IG_TOKEN) {
      try { instagram = (await ig.insightsViews(env, p.instagram_id)) ?? null; } catch (e) { denied = ig.isPermissionError(e); }
    }
    let facebook = null;
    if (p.facebook_id && env.IG_TOKEN) facebook = (await guard(() => fb.reelViews(env, p.facebook_id))) ?? null;
    v[p.clip] = { youtube: p.youtube_id && p.youtube_id in stats ? stats[p.youtube_id] : null, instagram, facebook, ...(denied ? { ig_denied: true } : {}), at: now.getTime() };
  }
  const first = await putIfChanged(env, key, v);
  // ponytail: no KV list in the fakes; drop days 31-33 back when a day's snapshot is first written
  if (first && Object.keys(v).length === sel.length) {
    for (const n of [31, 32, 33]) await env.KV.delete(KEYS.views(istDate(new Date(now.getTime() - n * 24 * HOUR))));
  }
}

// Retry restoring held videos once the bot is no longer paused (resume may have partly failed).
async function retryHeld(env, now, notify) {
  if (await getJSON(env, KEYS.paused, false)) return;
  const held = await getJSON(env, KEYS.held, []);
  if (!held.length) return;
  const nowMs = now.getTime();
  const restorable = (h) => Number.isFinite(new Date(h.publish_at).getTime()) && new Date(h.publish_at).getTime() >= nowMs + 20 * MIN;
  // entries that go to reschedule cost no fetch; real retries are limited to once an hour per entry
  const eligible = (h) => !restorable(h) || !h.last_try || nowMs - new Date(h.last_try).getTime() >= HOUR;
  const retry = [], untouched = [];
  let n = 0;
  for (const h of held) {
    if (eligible(h) && (!restorable(h) || n < RETRY_BATCH)) { retry.push(h); if (restorable(h)) n++; } else untouched.push(h);
  }
  if (!retry.length) return;
  const r = await yt.restoreHeld(env, retry, now);
  const failed = r.remaining.map((h) => ({ ...h, last_try: now.toISOString() })); // failures go to the back
  const remaining = untouched.concat(failed);
  // reschedule first: a failure before `held` is written leaves the video held (retried), never lost
  const rs = await getJSON(env, KEYS.reschedule, []);
  for (const x of r.reschedule) if (!rs.some((y) => y.video_id === x.video_id)) rs.push({ ...x, publish_at: (retry.find((h) => h.video_id === x.video_id) || {}).publish_at });
  await putIfChanged(env, KEYS.reschedule, rs);
  await putIfChanged(env, KEYS.held, remaining);
  if (!remaining.length) await notify(`▶️ Held Shorts handled: ${r.restored} restored, ${r.reschedule.length} to re-slot when the laptop is on`);
}

const VIEWS_REFRESH = 2 * HOUR;

// the AI Maker story channel as the laptop last read it (user, 11 Dec: its news instead of SnipX's)
function storyLines(s, now) {
  const out = [`🎬 AI Maker: ${s.subs ?? "?"} subscribers · ${s.views ?? "?"} views`];
  for (const v of s.videos || []) {
    const at = v.publish_at && new Date(v.publish_at);
    out.push(at && at > now ? `• ${v.name}: goes public ${istDate(at).slice(5)} ${istTime(at)} IST` : `• ${v.name}: ${v.views} views`);
  }
  if (s.waiting && s.waiting.length) out.push(`⏳ Waiting for your /schedule: ${s.waiting.join(", ")}`);
  if (s.limit_until) out.push(`⏳ The next story video waits for the Gemini limit (looks again ${istTime(new Date(s.limit_until))} IST)`);
  return out;
}

async function summary(env, now, notify) {
  const today = istDate(now);
  if (istTime(now) < "21:00" || (await getJSON(env, KEYS.summary_sent, null)) === today) return;
  const snap = await getJSON(env, KEYS.snapshot, {});
  const views = await latestViews(env, now);  // newest number per clip from the last 8 days (as /views)
  const posts = snap.posts || [];
  const todays = posts.filter((p) => (p.youtube_at && istDate(new Date(p.youtube_at)) === today) || (p.instagram_at && istDate(new Date(p.instagram_at)) === today) || (p.facebook_at && istDate(new Date(p.facebook_at)) === today));
  const by = (k) => Object.values(views).reduce((a, x) => a + (x[k] || 0), 0);
  const yv = by("youtube"), iv = by("instagram"), fv = by("facebook");
  const total = yv + iv + fv;
  // one line per video, per channel and Instagram (user), for the last 7 days
  const week = posts.filter((p) => { const t = [p.youtube_at, p.instagram_at, p.facebook_at].filter(Boolean).sort()[0]; return t && now - new Date(t) <= 7 * 24 * HOUR; })
    .map((p) => ({ ...p, yt: views[p.clip]?.youtube ?? null, ig: views[p.clip]?.instagram ?? null, fb: views[p.clip]?.facebook ?? null }));
  const fbOff = snap.facebook && snap.facebook.enabled === false;
  const snipx = snap.snipx_on !== false;  // off (user, 11 Dec): only the other channels' lines
  const videos = perVideo(snipx ? week : week.filter((p) => p.job === "mythology"), now, snipx && !fbOff, 8, twoDays(now), snipx).join("\n");  // today and yesterday only (user)
  const plan = await getJSON(env, KEYS.ig_plan, []);
  const results = await getJSON(env, KEYS.ig_results, []);
  const ready = plan.filter((p) => Number.isFinite(new Date(p.slot_utc).getTime()) && !results.some((r) => r.container_id === p.container_id)).length;
  const bad = results.filter((r) => r.status !== "published").length;
  const bu = snap.youtube && snap.youtube.backlog_until;
  const backlog = bu ? `${Math.max(0, Math.round((new Date(bu) - now) / HOUR))}h` : "?";
  const attention = [];
  if (snipx) {
    if (bad) attention.push(`${bad} Reel(s) missed/failed`);
    if (snap.youtube && snap.youtube.paused_reason) attention.push(`YouTube: ${snap.youtube.paused_reason}`);
    attention.push(...problems(snap));
  }
  const ls = await getJSON(env, KEYS.last_sync, null);
  const seen = ls ? `${istTime(new Date(ls))} IST (${Math.round((now - new Date(ls)) / HOUR)}h ago)` : "never";
  // free space as the laptop last measured it (it sends C:/D: with every sync; the Worker cannot see the PC)
  const disks = Object.entries(snap.disks || {}).map(([k, v]) => `${k}: ${v.free_gb}/${v.total_gb} GB free`).join(" · ") || "?";
  const lines = [`Laptop last seen: ${seen}`, ...(snap.story ? storyLines(snap.story, now) : []),
    ...(snipx ? [`Posts today: ${todays.length}`, `Views tracked: ${total}`] : []), videos,
    ...(snipx ? [`YouTube backlog: ${backlog}`, `Reels ready: ${ready}`] : []),
    `PC storage (laptop's last check): ${disks}`, `Needs attention: ${attention.length ? attention.join("; ") : "nothing"}`];
  await notify(`🌙 Daily summary\n${lines.join("\n")}`);
  await putIfChanged(env, KEYS.summary_sent, today);
}

export async function tick(env, now, notify) {
  // each step is isolated: a failure in one must not stop the others
  for (const step of [publishDue, retryHeld, blockedAlerts, viewsSnapshot, summary]) {
    try { await step(env, now, notify); } catch { /* next tick retries */ }
  }
}
