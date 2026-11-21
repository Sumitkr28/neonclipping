import { KEYS, getJSON, putIfChanged } from "./store.js";
import * as youtubeMod from "./youtube.js";
import * as facebookMod from "./facebook.js";
import * as analysisMod from "./analysis.js";

const HELP = `🤖 SnipX bot
/status - laptop, queue and backlog
/queue - upcoming posts (IST)
/pause - hold all posting
/resume - restore posting
/add <url> [campaign] - queue a video
/approve <job> - approve a job
/skip <clip> - skip a clip
/top /report /earnings /views /clips /trending /ask <question>`;

const ist = (iso) => new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Kolkata", weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hour12: false,
}).format(new Date(iso)).replace(",", "");

function ago(iso, now) {
  const min = Math.max(0, Math.round((now - new Date(iso)) / 60000));
  if (min < 60) return `${min} min ago`;
  if (min < 48 * 60) return `${Math.round(min / 60)} h ago`;
  return `${Math.round(min / 1440)} days ago`;
}

async function status(env, now) {
  const snap = await getJSON(env, KEYS.snapshot, {});
  const last = await getJSON(env, KEYS.last_sync, null);
  const plan = await getJSON(env, KEYS.ig_plan, []);
  const paused = await getJSON(env, KEYS.paused, false);
  const yt = snap.youtube || {};
  const waiting = (snap.jobs || []).filter((j) => !j.approved).length;
  return [
    `💻 Laptop ${last ? `last seen ${ago(last, now)}` : "never seen"}`,
    paused ? "⏸ Paused" : "▶️ Running",
    `▶️ YouTube backlog until: ${yt.backlog_until ? ist(yt.backlog_until) : "empty"}${yt.paused_reason ? ` (${yt.paused_reason})` : ""}`,
    `📸 Instagram Reels ready: ${plan.length}`,
    `📝 Jobs waiting for approval: ${waiting}`,
  ].join("\n");
}

async function queue(env, now) {
  const snap = await getJSON(env, KEYS.snapshot, {});
  const plan = await getJSON(env, KEYS.ig_plan, []);
  const yt = (snap.scheduled || []).filter((s) => new Date(s.publish_at) > now).sort((a, b) => a.publish_at.localeCompare(b.publish_at));
  const okSlot = (s) => Number.isFinite(new Date(s.slot_utc).getTime());
  const bad = plan.filter((s) => !okSlot(s));
  const ig = plan.filter(okSlot).sort((a, b) => new Date(a.slot_utc) - new Date(b.slot_utc));
  const out = ["▶️ YouTube", ...(yt.length ? yt.map((s) => `${ist(s.publish_at)} - ${s.title || s.clip}`) : ["none scheduled"]),
    "", "📸 Instagram", ...(ig.length ? ig.map((s) => `${ist(s.slot_utc)} - ${s.title || s.clip}`) : ["none planned"]),
    ...bad.map((s) => `invalid time - ${s.title || s.clip}`)];
  return out.join("\n");
}

async function enqueue(env, cmd, args) {
  const q = await getJSON(env, KEYS.commands, []);
  q.push({ id: crypto.randomUUID().slice(0, 8), cmd, args });
  await putIfChanged(env, KEYS.commands, q);
  return "⏳ queued, runs when the laptop is on";
}

async function pause(env, now, youtube, facebook) {
  const snap = await getJSON(env, KEYS.snapshot, {});
  const future = (snap.scheduled || []).filter((s) => new Date(s.publish_at) > now);
  await putIfChanged(env, KEYS.paused, true);
  const r = future.length ? await youtube.holdScheduled(env, future, now) : { held: [], failed: 0 };
  const held = await getJSON(env, KEYS.held, []);
  for (const h of r.held) if (!held.some((x) => x.video_id === h.video_id)) held.push(h);
  await putIfChanged(env, KEYS.held, held);
  // Facebook Reels scheduled in the future are deleted; the laptop re-uploads them after resume.
  // Clips already in fb_reupload were deleted by an earlier pause (the snapshot may still list them): never delete twice.
  const re = await getJSON(env, KEYS.fb_reupload, []);
  const fbAll = (snap.fb_scheduled || []).filter((s) => new Date(s.publish_at) > now);
  const already = fbAll.filter((s) => re.some((x) => x.clip === s.clip && (!x.video_id || x.video_id === s.video_id)));
  const fbItems = fbAll.filter((s) => !already.includes(s));
  let fb = { deleted: [], failed: [] };
  if (fbItems.length) {
    fb = await facebook.deleteScheduled(env, fbItems, now);
    for (const d of fb.deleted) {
      const src = fbItems.find((s) => s.video_id === d.video_id) || {};
      re.push({ clip: d.clip, video_id: d.video_id, publish_at: src.publish_at });
    }
    if (fb.deleted.length) await putIfChanged(env, KEYS.fb_reupload, re);
  }
  let fbLine = "";
  if (fbAll.length) {
    const reason = !env.IG_TOKEN ? "Facebook not configured" : (fb.failed[0] || {}).error;
    fbLine = `
${fb.deleted.length + already.length} Facebook Reels removed (re-uploaded after resume)${fb.failed.length ? `, ${fb.failed.length} failed to remove${reason ? ` (${reason})` : ""}` : ""}`;
  }
  return `⏸ Paused: Instagram stopped, ${r.held.length} YouTube Shorts held${r.failed ? `, ${r.failed} failed to hold` : ""}${fbLine}`;
}

async function resume(env, now, youtube) {
  const held = await getJSON(env, KEYS.held, []);
  await putIfChanged(env, KEYS.paused, false);
  const r = held.length ? await youtube.restoreHeld(env, held, now) : { restored: 0, reschedule: [] };
  // entries restoreHeld could not handle stay held (it may return them as `remaining`)
  await putIfChanged(env, KEYS.held, r.remaining || []);
  const rs = await getJSON(env, KEYS.reschedule, []);
  for (const x of r.reschedule) if (!rs.some((y) => y.video_id === x.video_id)) rs.push({ ...x, publish_at: (held.find((h) => h.video_id === x.video_id) || {}).publish_at });
  await putIfChanged(env, KEYS.reschedule, rs);
  return `▶️ Resumed: ${r.restored} YouTube Shorts restored, ${r.reschedule.length} to re-slot when the laptop is on${(r.remaining || []).length ? `, ${r.remaining.length} could not be restored yet (retrying automatically)` : ""}`;
}

export async function dispatch(env, name, args, now, deps = { youtube: youtubeMod, analysis: analysisMod }) {
  const a = (args || "").trim();
  const words = a.split(/\s+/).filter(Boolean);
  switch (name) {
    case "start": case "help": return HELP;
    case "status": return status(env, now);
    case "queue": return queue(env, now);
    case "pause": return pause(env, now, deps.youtube, deps.facebook || facebookMod);
    case "resume": return resume(env, now, deps.youtube);
    case "add":
      if (!/^https?:\/\/\S+$/.test(words[0] || "")) return "Usage: /add <url> [campaign words]";
      return enqueue(env, "add", words.length > 1 ? [words[0], words.slice(1).join(" ")] : [words[0]]);
    case "approve": case "skip":
      if (!words[0]) return `Usage: /${name} <${name === "approve" ? "job" : "clip"}>`;
      return enqueue(env, name, [words[0]]);
  }
  const fn = deps.analysis && deps.analysis.COMMANDS && deps.analysis.COMMANDS[name];
  return fn ? fn(env, a, now) : HELP;
}
