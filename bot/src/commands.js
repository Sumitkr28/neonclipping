import { KEYS, getJSON, putIfChanged } from "./store.js";
import * as youtubeMod from "./youtube.js";
import * as facebookMod from "./facebook.js";
import * as analysisMod from "./analysis.js";
import { snipxOff, storyLines } from "./analysis.js";

const HELP = `🤖 SnipX bot
/now - what I'm doing right now (or just send any message)
/status - laptop, queue and backlog
/queue - upcoming posts (IST)
/pause - hold all posting
/resume - restore posting
/add <url> [campaign] - queue a video
/live <url> - watch a live stream and clip its big moments
/livenow - clip the last 45 seconds
/livestop - stop watching; the whole recording becomes clips too
/approve <job> - approve a job
/skip <clip id> - skip a clip (id from /queue or /clips <job>)
/story [idea] - make a 50 s story video, upload it to AI Maker and schedule it (next free 8 AM IST)
/schedule <link> [time] - only if the auto-upload failed: schedule your own unlisted upload (default 8 AM IST)
/top /report /earnings /views /clips /trending /ask <question>`;

// while SnipX gaming + Instagram posting is off (user, 11 Dec): only the Mythology and AI Maker channels
const HELP_CHANNELS = `🤖 Mythology + AI Maker bot
/now - what I'm doing right now (or just send any message)
/status - laptop, Mythology and AI Maker
/queue - upcoming Shorts on both channels (IST)
/views - views on both channels
/story [idea] - make a 50 s story video, upload it to AI Maker and schedule it (next free 8 AM IST)
/schedule <link> [time] - only if the auto-upload failed: schedule your own unlisted upload (default 8 AM IST)
/ask <question>`;
const SNIPX_ONLY = new Set(["pause", "resume", "add", "live", "livenow", "livestop", "approve", "skip", "top", "report",
  "earnings", "clips", "trending"]);
const OFF = `⏸ SnipX gaming and Instagram are switched off for now: this bot covers Mythology and AI Maker.\n\n${HELP_CHANNELS}`;

// built once: creating Intl formatters is expensive (10 ms CPU budget per invocation)
const IST = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Kolkata", weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hour12: false,
});
const ist = (iso) => IST.format(new Date(iso)).replace(",", "");
export const id8 = (clip) => String(clip || "").slice(0, 8);

function ago(iso, now) {
  const min = Math.max(0, Math.round((now - new Date(iso)) / 60000));
  if (min < 60) return `${min} min ago`;
  if (min < 48 * 60) return `${Math.round(min / 60)} h ago`;
  return `${Math.round(min / 1440)} days ago`;
}

// token / permission problems the laptop reported (snapshot.<platform>.error)
export const problems = (snap) => [["YouTube", snap.youtube], ["Instagram", snap.instagram],
  ...(snap.facebook && snap.facebook.enabled === false ? [] : [["Facebook", snap.facebook]])]
  .filter(([, x]) => x && x.error).map(([name, x]) => (String(x.error).startsWith(name) ? String(x.error) : `${name}: ${x.error}`));

async function status(env, now) {
  const snap = await getJSON(env, KEYS.snapshot, {});
  const last = await getJSON(env, KEYS.last_sync, null);
  const plan = await getJSON(env, KEYS.ig_plan, []);
  const paused = await getJSON(env, KEYS.paused, false);
  if (snipxOff(snap)) {
    const myth = (snap.myth_scheduled || []).filter((s) => new Date(s.publish_at) > now).sort((a, b) => a.publish_at.localeCompare(b.publish_at))[0];
    return [`💻 Laptop ${last ? `last seen ${ago(last, now)}` : "never seen"}`,
      `🕉 Mythology next: ${myth ? `${ist(myth.publish_at)} - ${myth.title}` : "none scheduled"}`,
      ...(snap.story ? storyLines(snap.story, now) : ["🎬 AI Maker: no numbers yet"])].join("\n");
  }
  const yt = snap.youtube || {};
  const waiting = (snap.jobs || []).filter((j) => !j.approved).length;
  return [
    `💻 Laptop ${last ? `last seen ${ago(last, now)}` : "never seen"}`,
    paused ? "⏸ Paused" : "▶️ Running",
    `▶️ YouTube backlog until: ${yt.backlog_until ? ist(yt.backlog_until) : "empty"}${yt.paused_reason ? ` (${yt.paused_reason})` : ""}`,
    `📸 Instagram Reels ready: ${plan.length}`,
    `📝 Jobs waiting for approval: ${waiting}`,
    ...problems(snap).map((p) => `⚠️ ${p}`),
  ].join("\n");
}

// user (26 Nov): "what are you doing?" -> live answer from the laptop's last sync (every 5 min while it is on)
async function doingNow(env, now) {
  const snap = await getJSON(env, KEYS.snapshot, {});
  const last = await getJSON(env, KEYS.last_sync, null);
  if (!last || now - new Date(last) > 20 * 60000) {
    return `💤 Nothing right now: the laptop is off or asleep (last seen ${last ? ago(last, now) : "never"}). Scheduled posts still go out.`;
  }
  const d = snap.doing || [];
  if (!d.length) return `😴 I'm doing nothing right now. (Laptop checked in ${ago(last, now)}.)`;
  return ["🟢 Yes, I'm working right now:",
    ...d.map((x) => `• ${x.text}${x.since ? ` (started ${ago(x.since, now)})` : ""}`),
    `(Laptop checked in ${ago(last, now)}.)`].join("\n");
}

async function queue(env, now) {
  const snap = await getJSON(env, KEYS.snapshot, {});
  const myth = (snap.myth_scheduled || []).filter((s) => new Date(s.publish_at) > now).sort((a, b) => a.publish_at.localeCompare(b.publish_at));
  if (snipxOff(snap)) {
    const st = snap.story || {};
    const story = (st.videos || []).filter((v) => v.publish_at && new Date(v.publish_at) > now).sort((a, b) => a.publish_at.localeCompare(b.publish_at));
    return ["🕉 Mythology", ...(myth.length ? myth.map((s) => `${ist(s.publish_at)} - ${s.title}`) : ["none scheduled"]),
      "", "🎬 AI Maker", ...(story.length ? story.map((v) => `${ist(v.publish_at)} - ${v.name}`) : ["none scheduled"]),
      ...(st.waiting && st.waiting.length ? [`⏳ Waiting for your /schedule: ${st.waiting.join(", ")}`] : [])].join("\n");
  }
  const plan = await getJSON(env, KEYS.ig_plan, []);
  const yt = (snap.scheduled || []).filter((s) => new Date(s.publish_at) > now).sort((a, b) => a.publish_at.localeCompare(b.publish_at));
  const okSlot = (s) => Number.isFinite(new Date(s.slot_utc).getTime());
  const bad = plan.filter((s) => !okSlot(s));
  const ig = plan.filter(okSlot).sort((a, b) => new Date(a.slot_utc) - new Date(b.slot_utc));
  const name = (s) => `${s.title || s.clip} [${id8(s.clip)}]`;
  const out = ["▶️ YouTube", ...(yt.length ? yt.map((s) => `${ist(s.publish_at)} - ${name(s)}`) : ["none scheduled"]),
    "", "📸 Instagram", ...(ig.length ? ig.map((s) => `${ist(s.slot_utc)} - ${name(s)}`) : ["none planned"]),
    ...bad.map((s) => `invalid time - ${name(s)}`)];
  if (myth.length) out.push("", "🕉 Mythology", ...myth.map((s) => `${ist(s.publish_at)} - ${s.title}`));
  return out.join("\n");
}

async function enqueue(env, cmd, args) {
  const q = await getJSON(env, KEYS.commands, []);
  q.push({ id: crypto.randomUUID().slice(0, 8), cmd, args });
  await putIfChanged(env, KEYS.commands, q);
  return "⏳ queued, runs when the laptop is on";
}

// clips of /skip commands the laptop has not acknowledged yet
export const pendingSkips = (commands) => new Set(commands.filter((c) => c.cmd === "skip").map((c) => (c.args || [])[0]));

// Holds every future Short and removes every future Facebook Reel that is not held / removed yet.
// /pause runs it, and so does every laptop sync while paused (the laptop may upload before it hears of the pause).
// Already-held videos and already-removed Reels are never touched again (a hold costs 50 quota units).
// `skip`: clips to leave alone (a pending /skip, or a failure that is retried later).
export async function holdAll(env, snap, now, youtube, facebook, skip = new Set()) {
  const held = await getJSON(env, KEYS.held, []);
  const yt = (snap.scheduled || []).filter((s) => new Date(s.publish_at) > now && !skip.has(s.clip));
  const todo = yt.filter((s) => !held.some((h) => h.video_id === s.video_id));
  const r = todo.length ? await youtube.holdScheduled(env, todo, now) : { held: [], failed: 0 };
  if (r.held.length) { held.push(...r.held); await putIfChanged(env, KEYS.held, held); }
  // Reels already in fb_reupload were deleted earlier (the snapshot may still list them): never delete twice.
  const re = await getJSON(env, KEYS.fb_reupload, []);
  const fbAll = (snap.fb_scheduled || []).filter((s) => new Date(s.publish_at) > now && !skip.has(s.clip));
  const fbTodo = fbAll.filter((s) => !re.some((x) => x.clip === s.clip && (!x.video_id || x.video_id === s.video_id)));
  let fb = { deleted: [], failed: [] };
  if (fbTodo.length) {
    fb = await facebook.deleteScheduled(env, fbTodo, now);
    for (const d of fb.deleted) re.push({ clip: d.clip, video_id: d.video_id, publish_at: (fbTodo.find((s) => s.video_id === d.video_id) || {}).publish_at });
    if (fb.deleted.length) await putIfChanged(env, KEYS.fb_reupload, re);
  }
  const ytFailed = todo.filter((s) => !r.held.some((h) => h.video_id === s.video_id)).map((s) => s.clip);
  return {
    heldNow: r.held.length, heldTotal: yt.length - todo.length + r.held.length, ytFailed, ytError: r.error,
    fbNow: fb.deleted.length, fbTotal: fbAll.length - fbTodo.length + fb.deleted.length, fbFailed: fb.failed, fbAny: fbAll.length,
  };
}

async function pause(env, now, youtube, facebook) {
  await putIfChanged(env, KEYS.paused, true);
  const snap = await getJSON(env, KEYS.snapshot, {});
  const h = await holdAll(env, snap, now, youtube, facebook, pendingSkips(await getJSON(env, KEYS.commands, [])));
  let fbLine = "";
  if (h.fbAny) {
    const reason = !env.IG_TOKEN ? "Facebook not configured" : (h.fbFailed[0] || {}).error;
    fbLine = `
${h.fbTotal} Facebook Reels removed (re-uploaded after resume)${h.fbFailed.length ? `, ${h.fbFailed.length} failed to remove${reason ? ` (${reason})` : ""}` : ""}`;
  }
  const ytFail = h.ytFailed.length ? `, ${h.ytFailed.length} failed to hold${h.ytError ? ` (${h.ytError})` : ""}` : "";
  return `⏸ Paused: Instagram stopped, ${h.heldTotal} YouTube Shorts held${ytFail}${fbLine}`;
}

async function resume(env, now, youtube) {
  const held = await getJSON(env, KEYS.held, []);
  await putIfChanged(env, KEYS.paused, false);
  const r = held.length ? await youtube.restoreHeld(env, held, now) : { restored: 0, reschedule: [] };
  // reschedule is written before held: a failure in between leaves the video held (retried), never lost
  const rs = await getJSON(env, KEYS.reschedule, []);
  for (const x of r.reschedule) if (!rs.some((y) => y.video_id === x.video_id)) rs.push({ ...x, publish_at: (held.find((h) => h.video_id === x.video_id) || {}).publish_at });
  await putIfChanged(env, KEYS.reschedule, rs);
  // entries restoreHeld could not handle stay held (it may return them as `remaining`)
  await putIfChanged(env, KEYS.held, r.remaining || []);
  return `▶️ Resumed: ${r.restored} YouTube Shorts restored, ${r.reschedule.length} to re-slot when the laptop is on${(r.remaining || []).length ? `, ${r.remaining.length} could not be restored yet (retrying automatically)` : ""}`;
}

// Resolves an id, or a unique prefix of 4+ characters, against what the laptop last sent. Then the clip is taken
// off everything the Worker acts on by itself: the Instagram plan, held Shorts (so resume never restores it),
// re-slots and Facebook re-uploads. The laptop gets the full id for YouTube and Facebook.
async function skip(env, arg) {
  const snap = await getJSON(env, KEYS.snapshot, {});
  const plan = await getJSON(env, KEYS.ig_plan, []);
  const titles = new Map();
  for (const x of [...(snap.jobs || []).flatMap((j) => j.clips || []), ...(snap.scheduled || []),
    ...(snap.fb_scheduled || []), ...(snap.posts || []), ...plan]) {
    if (x && x.clip && !titles.get(x.clip)) titles.set(x.clip, x.title || "");
  }
  const key = arg.toLowerCase();
  const hits = titles.has(arg) ? [arg] : key.length < 4 ? [] : [...titles.keys()].filter((c) => c.toLowerCase().startsWith(key));
  if (!hits.length) return `Unknown clip: ${arg}\nUse the id in [brackets] from /queue or /clips <job>.`;
  if (hits.length > 1) return `Ambiguous: ${arg} matches ${hits.length} clips. Type more of the id.`;
  const clip = hits[0];
  for (const k of [KEYS.ig_plan, KEYS.held, KEYS.reschedule, KEYS.fb_reupload]) {
    const list = k === KEYS.ig_plan ? plan : await getJSON(env, k, []);
    await putIfChanged(env, k, list.filter((x) => x.clip !== clip));
  }
  await enqueue(env, "skip", [clip]);
  return `⏭ Skipping ${titles.get(clip) || clip} [${id8(clip)}]: off the Instagram plan now. YouTube and Facebook follow when the laptop is on.`;
}

export async function dispatch(env, name, args, now, deps = { youtube: youtubeMod, analysis: analysisMod }) {
  const a = (args || "").trim();
  const words = a.split(/\s+/).filter(Boolean);
  const off = snipxOff(await getJSON(env, KEYS.snapshot, {}));
  if (off && SNIPX_ONLY.has(name)) return OFF;
  switch (name) {
    case "start": case "help": return off ? HELP_CHANNELS : HELP;
    case "now": case "doing": case "what": return doingNow(env, now);
    case "status": return status(env, now);
    case "queue": return queue(env, now);
    case "pause": return pause(env, now, deps.youtube, deps.facebook || facebookMod);
    case "resume": return resume(env, now, deps.youtube);
    case "add":
      if (!/^https?:\/\/\S+$/.test(words[0] || "")) return "Usage: /add <url> [campaign words]";
      return enqueue(env, "add", words.length > 1 ? [words[0], words.slice(1).join(" ")] : [words[0]]);
    case "live":
      if (!/^https?:\/\/\S+$/.test(words[0] || "")) return "Usage: /live <live stream link>";
      return enqueue(env, "live", [words[0]]);
    case "livenow": return enqueue(env, "livenow", []);
    case "livestop": return enqueue(env, "livestop", []);
    case "approve":
      if (!words[0]) return "Usage: /approve <job>";
      return enqueue(env, "approve", [words[0]]);
    case "skip":
      if (!words[0]) return "Usage: /skip <clip id>";
      return skip(env, words[0]);
    case "story": return enqueue(env, "story", a ? [a] : []);
    case "schedule":
      if (!/^https?:\/\/\S*youtu\S+$/.test(words[0] || "")) return "Usage: /schedule <YouTube link> [time, e.g. 19:00]";
      return enqueue(env, "schedule", words.slice(0, 2));
  }
  const fn = deps.analysis && deps.analysis.COMMANDS && deps.analysis.COMMANDS[name];
  return fn ? fn(env, a, now) : off ? HELP_CHANNELS : HELP;
}
