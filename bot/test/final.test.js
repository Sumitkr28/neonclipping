// Final-review fixes: pause enforced at sync, /skip ids, /state, pairing, alerts, ordering, redaction.
import test from "node:test";
import assert from "node:assert/strict";
import { fakeFetch, env as mkEnv } from "./helpers.js";
import worker, { handleSync } from "../src/index.js";
import { dispatch } from "../src/commands.js";
import { COMMANDS } from "../src/analysis.js";
import { tick } from "../src/cron.js";
import * as telegram from "../src/telegram.js";
const noAt = (o) => JSON.parse(JSON.stringify(o, (k, v) => (k === "at" ? undefined : v)));  // views carry a refresh time

const NOW = new Date("2026-11-22T10:00:00Z");
const FUT = "2026-11-23T13:00:00Z";
const iso = (ms) => new Date(ms).toISOString();
const put = (e, k, v) => e.KV.put(k, JSON.stringify(v));
const get = async (e, k) => JSON.parse(await e.KV.get(k));
const A = "a1b2c3d4e5f60718293a4b5c6d7e8f90", B = "a1b2c3d4ffff0718293a4b5c6d7e8f90", C = "cccc0000000000000000000000000000";
const sched = (clip, video_id, publish_at = FUT, o = {}) => ({ clip, video_id, publish_at, ...o });

// YouTube / Facebook stand-ins that record what they were asked to do; `fail: true` on an item makes its hold fail
function fakes() {
  const calls = { hold: [], del: [], restore: [] };
  const youtube = {
    holdScheduled: async (_e, s) => {
      calls.hold.push(...s.map((x) => x.video_id));
      const bad = s.filter((x) => x.fail);
      return { held: s.filter((x) => !x.fail).map(({ video_id, clip, publish_at }) => ({ video_id, clip, publish_at })), failed: bad.length, error: bad.length ? "quotaExceeded" : undefined };
    },
    restoreHeld: async (_e, h) => { calls.restore.push(...h.map((x) => x.clip)); return { restored: h.length, reschedule: [], remaining: [] }; },
  };
  const facebook = { deleteScheduled: async (_e, items) => { calls.del.push(...items.map((x) => x.video_id)); return { deleted: items.map(({ clip, video_id }) => ({ clip, video_id })), failed: [] }; } };
  return { calls, deps: { youtube, facebook, analysis: { COMMANDS: {} } } };
}
const syncAt = (e, deps, snapshot, at = NOW, extra = {}) => handleSync(e, { now: at.toISOString(), snapshot, ...extra }, at, deps);

test("test_sync_while_paused_holds_what_the_laptop_scheduled_since", async () => {
  const e = mkEnv(); const f = globalThis.fetch = fakeFetch(); await e.KV.put("chat_id", "42");
  const { calls, deps } = fakes();
  await put(e, "paused", true);
  await put(e, "held", [sched(A, "v1")]);
  await put(e, "fb_reupload", [{ clip: A, video_id: "f1", publish_at: FUT }]);
  const snapshot = { scheduled: [sched(A, "v1"), sched(B, "v2"), sched(C, "v0", iso(NOW - 60000))],
    fb_scheduled: [sched(A, "f1"), sched(B, "f2")] };
  const r = await syncAt(e, deps, snapshot);
  assert.deepEqual(calls.hold, ["v2"]); // v1 already held, v0 already public
  assert.deepEqual(calls.del, ["f2"]);  // f1 already removed by /pause
  assert.equal(r.paused, true);
  assert.deepEqual(r.held.map((h) => h.video_id), ["v1", "v2"]);
  assert.deepEqual((await get(e, "fb_reupload")).map((x) => x.video_id), ["f1", "f2"]);
  assert.equal(f.sent().filter((t) => /Still paused: held 1 more YouTube Shorts, removed 1 more Facebook Reels/.test(t)).length, 1);
  // the same (stale) snapshot again: nothing is touched twice, nothing said
  await syncAt(e, deps, snapshot);
  assert.deepEqual(calls.hold, ["v2"]); assert.deepEqual(calls.del, ["f2"]);
  assert.equal(f.sent().length, 1);
  // not paused: a sync holds nothing
  const e2 = mkEnv(); const k = fakes();
  await syncAt(e2, k.deps, snapshot);
  assert.deepEqual(k.calls.hold, []); assert.deepEqual(k.calls.del, []);
});

test("test_sync_hold_failure_alerted_once_and_retried_hourly", async () => {
  const e = mkEnv(); const f = globalThis.fetch = fakeFetch(); await e.KV.put("chat_id", "42");
  const { calls, deps } = fakes();
  await put(e, "paused", true);
  const snapshot = { scheduled: [sched(B, "v2", FUT, { fail: true })] };
  await syncAt(e, deps, snapshot);
  assert.deepEqual(calls.hold, ["v2"]);
  assert.equal(f.sent().filter((t) => /could not be held \(quotaExceeded\)/.test(t)).length, 1);
  await syncAt(e, deps, snapshot, new Date(NOW.getTime() + 15 * 60000));
  assert.deepEqual(calls.hold, ["v2"], "not retried within the hour");
  await syncAt(e, deps, snapshot, new Date(NOW.getTime() + 61 * 60000));
  assert.deepEqual(calls.hold, ["v2", "v2"]);
  assert.equal(f.sent().filter((t) => /could not be held/.test(t)).length, 1, "told once");
  await put(e, "paused", false);
  await syncAt(e, deps, snapshot, new Date(NOW.getTime() + 62 * 60000));
  assert.ok(!Object.keys(await get(e, "alerts")).some((x) => x.startsWith("holdfail:")));
});

test("test_state_endpoint_is_authenticated_and_read_only", async () => {
  const e = mkEnv(); await put(e, "paused", true);
  const w0 = e.KV.writes;
  const ask = (secret) => worker.fetch(new Request("https://w/state", { headers: secret ? { "X-Autopost-Secret": secret } : {} }), e, {});
  assert.equal((await ask("nope")).status, 401);
  assert.equal((await ask(null)).status, 401);
  assert.deepEqual(await (await ask("lap")).json(), { paused: true });
  await put(e, "paused", false);
  assert.deepEqual(await (await ask("lap")).json(), { paused: false });
  assert.equal(e.KV.writes, w0 + 1); // only the test's own put
});

test("test_skip_resolves_ids_and_takes_the_clip_off_worker_lists", async () => {
  const e = mkEnv(); const { deps } = fakes();
  await put(e, "snapshot", { jobs: [{ job: "j", clips: [{ clip: A, title: "Alpha" }, { clip: B, title: "Beta" }, { clip: C, title: "Gamma" }] }] });
  await put(e, "ig_plan", [{ clip: C, container_id: "k1", slot_utc: FUT, title: "Gamma" }, { clip: A, container_id: "k2", slot_utc: FUT }]);
  await put(e, "held", [sched(C, "v3")]);
  await put(e, "reschedule", [{ video_id: "v3", clip: C }]);
  await put(e, "fb_reupload", [{ clip: C, video_id: "f3" }]);
  const skip = (a) => dispatch(e, "skip", a, NOW, deps);
  assert.match(await skip("My"), /Unknown clip: My/);
  assert.match(await skip("a1b2"), /Ambiguous: a1b2 matches 2 clips/);
  assert.match(await skip("ccc"), /Unknown clip/); // under 4 characters is never a prefix
  assert.equal(await e.KV.get("commands"), null, "nothing queued for bad ids");
  assert.match(await skip("CCCC0000"), /Skipping Gamma \[cccc0000\]/);
  assert.deepEqual((await get(e, "commands")).map((c) => [c.cmd, c.args]), [["skip", [C]]]);
  assert.deepEqual((await get(e, "ig_plan")).map((p) => p.clip), [A]);
  assert.deepEqual(await get(e, "held"), []);
  assert.deepEqual(await get(e, "reschedule"), []);
  assert.deepEqual(await get(e, "fb_reupload"), []);
  // the laptop syncs before applying the skip: its plan still has the Reel, the Worker keeps it out
  await syncAt(e, deps, { jobs: [] }, NOW, { ig_plan: [{ clip: C, container_id: "k1", slot_utc: FUT }, { clip: A, container_id: "k2", slot_utc: FUT }] });
  assert.deepEqual((await get(e, "ig_plan")).map((p) => p.clip), [A]);
});

test("test_pause_skip_resume_never_restores_the_skipped_short", async () => {
  const e = mkEnv(); globalThis.fetch = fakeFetch();
  const { calls, deps } = fakes();
  const snap = { scheduled: [sched(A, "vA")], jobs: [{ job: "j", clips: [{ clip: A, title: "Alpha" }] }] };
  await put(e, "snapshot", snap);
  await dispatch(e, "pause", "", NOW, deps);
  await dispatch(e, "skip", A.slice(0, 8), NOW, deps);
  // a sync before the laptop applied the skip still lists the Short: it must not be held again
  let r = await syncAt(e, deps, snap);
  assert.deepEqual(r.held, []);
  assert.deepEqual(calls.hold, ["vA"], "only the /pause hold");
  // the laptop applies the skip and acknowledges it
  r = await syncAt(e, deps, { scheduled: [], jobs: [] }, NOW, { acks: { commands: r.commands.map((c) => c.id) } });
  assert.match(await dispatch(e, "resume", "", NOW, deps), /0 YouTube Shorts restored/);
  assert.deepEqual(calls.restore, []);
});

test("test_second_pause_holds_nothing_again_and_reports_hold_failure_reason", async () => {
  const e = mkEnv(); const { calls, deps } = fakes();
  await put(e, "snapshot", { scheduled: [sched(A, "v1"), sched(B, "v2", FUT, { fail: true })] });
  assert.equal(await dispatch(e, "pause", "", NOW, deps), "⏸ Paused: Instagram stopped, 1 YouTube Shorts held, 1 failed to hold (quotaExceeded)");
  await dispatch(e, "pause", "", NOW, deps);
  assert.deepEqual(calls.hold, ["v1", "v2", "v2"], "the held one is not held twice; the failed one is retried");
});

test("test_queue_and_clips_show_short_ids", async () => {
  const e = mkEnv();
  await put(e, "snapshot", { scheduled: [sched(A, "v1", FUT, { title: "Alpha" })], jobs: [{ job: "job1", approved: true, clips: [{ clip: B, title: "Beta", state: "waiting" }] }] });
  await put(e, "ig_plan", [{ clip: C, container_id: "k", slot_utc: FUT, title: "Gamma" }]);
  const q = await dispatch(e, "queue", "", NOW);
  assert.match(q, /Alpha \[a1b2c3d4\]/); assert.match(q, /Gamma \[cccc0000\]/);
  assert.match(await COMMANDS.clips(e, "job1", NOW), /waiting - Beta \[a1b2c3d4\]/);
  await put(e, "snapshot", { scheduled: [], myth_scheduled: [{ day: "d", title: "Om", video_id: "m", publish_at: FUT }] });
  assert.match(await dispatch(e, "queue", "", NOW), /🕉 Mythology\n.* - Om/);
});

test("test_pairing_reply_does_not_depend_on_a_fresh_kv_read", async () => {
  const e = mkEnv(); const f = globalThis.fetch = fakeFetch();
  e.KV.put = async (k, v) => { e.KV.writes++; if (k !== "chat_id") e.KV.m.set(k, String(v)); }; // write not visible yet
  await telegram.handleUpdate(e, { message: { chat: { id: 7 }, text: "/start pair123" } }, NOW);
  assert.equal(f.sent().length, 1);
  assert.equal(f.calls[0].body.chat_id, 7);
});

test("test_send_redacts_secrets_in_every_message", async () => {
  const e = mkEnv({ IG_TOKEN: "IG-SECRET-123", GEMINI_KEY: "GEM-SECRET-456" }); const f = globalThis.fetch = fakeFetch();
  await e.KV.put("chat_id", "42");
  await telegram.send(e, "token IG-SECRET-123 and GEM-SECRET-456");
  assert.equal(f.sent()[0], "token *** and ***");
});

test("test_no_blocked_alerts_while_paused_and_missed_says_why", async () => {
  const e = mkEnv({ IG_TOKEN: "t", IG_USER_ID: "u" });
  const now = new Date("2026-11-22T15:00:00Z"); // 12:00 ET slot within 2 h, 20:30 IST (no summary)
  await put(e, "paused", true);
  await put(e, "last_sync", iso(now - 7 * 3600000));
  await put(e, "snapshot", { youtube: { backlog_until: iso(now.getTime() + 3600000) }, instagram: { connected: true }, posts: [] });
  await put(e, "ig_plan", [{ slot_utc: iso(now - 5 * 3600000), container_id: "c1", clip: "x", title: "T" }]);
  globalThis.fetch = fakeFetch([["status_code", { status_code: "FINISHED" }]]);
  const sent = []; await tick(e, now, async (t) => { sent.push(t); });
  assert.deepEqual(sent, ["⚠️ Reel missed (paused): T"]);
  // not paused, container never finished
  const e2 = mkEnv({ IG_TOKEN: "t", IG_USER_ID: "u" });
  await put(e2, "ig_plan", [{ slot_utc: iso(now - 5 * 3600000), container_id: "c1", clip: "x", title: "T" }]);
  globalThis.fetch = fakeFetch([["status_code", { status_code: "IN_PROGRESS" }]]);
  const sent2 = []; await tick(e2, now, async (t) => { sent2.push(t); });
  assert.deepEqual(sent2, ["⚠️ Reel missed (not ready in time: IN_PROGRESS): T"]);
});

test("test_resume_and_retry_write_reschedule_before_held", async () => {
  for (const how of ["resume", "retry"]) {
    const e = mkEnv({ YT_CLIENT_ID: "c", YT_CLIENT_SECRET: "s", YT_REFRESH_TOKEN: "r" });
    await put(e, "held", [sched("a", "v1", iso(NOW - 60000))]);
    const order = []; const real = e.KV.put.bind(e.KV);
    e.KV.put = async (k, v) => { order.push(k); return real(k, v); };
    globalThis.fetch = fakeFetch();
    if (how === "resume") {
      await dispatch(e, "resume", "", NOW, { youtube: { restoreHeld: async () => ({ restored: 0, reschedule: [{ video_id: "v1", clip: "a" }], remaining: [] }) } });
    } else await tick(e, NOW, async () => {});
    assert.ok(order.indexOf("reschedule") >= 0 && order.indexOf("reschedule") < order.indexOf("held"), `${how}: ${order}`);
  }
});

test("test_status_and_summary_list_token_problems", async () => {
  const e = mkEnv();
  await put(e, "snapshot", { youtube: { connected: false, error: "YouTube not connected: run connect-youtube" },
    instagram: { connected: false, error: "Instagram token rejected: reconnect Instagram" }, facebook: { error: "upload failed for x" } });
  const s = await dispatch(e, "status", "", NOW);
  assert.match(s, /⚠️ YouTube not connected: run connect-youtube/);
  assert.match(s, /⚠️ Instagram token rejected/);
  assert.match(s, /⚠️ Facebook: upload failed for x/);
});

test("test_views_snapshot_marks_insights_permission_denied", async () => {
  const e = mkEnv({ IG_TOKEN: "t", IG_USER_ID: "u" });
  await put(e, "snapshot", { posts: [{ clip: "a", instagram_id: "m1", instagram_at: iso(NOW - 3600000) }] });
  globalThis.fetch = fakeFetch([["insights", { error: { message: "no permission", code: 10 } }]]);
  await tick(e, NOW, async () => {});
  assert.deepEqual(noAt(await get(e, "views:2026-11-22")), { a: { youtube: null, instagram: null, facebook: null, ig_denied: true } });
  assert.match(await COMMANDS.views(e, "", NOW, { youtube: { statistics: async () => ({}) } }), /reconnecting with insights permission/);
});

test("test_views_wording_and_facebook_hidden_when_off", async () => {
  const e = mkEnv();
  await put(e, "snapshot", { facebook: { enabled: false }, posts: [] });
  const v = await COMMANDS.views(e, "", NOW, { youtube: { statistics: async () => ({}) } });
  assert.match(v, /YouTube: 0 views/);
  assert.doesNotMatch(v, /Facebook/);
  await put(e, "snapshot", { posts: [] });
  assert.match(await COMMANDS.views(e, "", NOW, { youtube: { statistics: async () => ({}) } }), /Facebook: 0 views/);
});

test("test_live_commands_queue_for_the_laptop", async () => {
  const e = mkEnv();
  assert.match(await dispatch(e, "live", "", NOW), /Usage: \/live/);
  assert.match(await dispatch(e, "live", "https://www.twitch.tv/kaicenat", NOW), /queued/);
  await dispatch(e, "livenow", "", NOW); await dispatch(e, "livestop", "", NOW);
  assert.deepEqual((await get(e, "commands")).map((c) => [c.cmd, c.args]),
    [["live", ["https://www.twitch.tv/kaicenat"]], ["livenow", []], ["livestop", []]]);
});

test("test_views_are_live_and_split_per_youtube_channel", async () => {
  const e = mkEnv();
  const at = new Date(NOW.getTime() - 3600000).toISOString();
  await put(e, "snapshot", { facebook: { enabled: false }, posts: [
    { clip: "a", youtube_id: "Y1", youtube_at: at, channel: "GTA 6", instagram_id: "M1", instagram_at: at },
    { clip: "myth-x", youtube_id: "Y2", youtube_at: at, channel: "Myth Stories" }] });
  const v = await COMMANDS.views(e, "", NOW, { youtube: { statistics: async (_e, ids) => ({ Y1: 120, Y2: 45 }) },
                                               instagram: { insightsViews: async () => 33 } });
  assert.match(v, /YouTube · GTA 6: 120 views\n1\. a - 120 views/);
  assert.match(v, /YouTube · Myth Stories: 45 views\n1\. myth-x - 45 views/);
  assert.match(v, /Instagram: 33 views/);
  assert.match(v, /\(live\)/);
});

test("test_views_list_only_today_and_yesterday", async () => {
  const e = mkEnv();
  const ago = (d) => new Date(NOW.getTime() - d * 86400000 - 3600000).toISOString();
  await put(e, "snapshot", { facebook: { enabled: false }, posts: [
    { clip: "new", title: "Fresh", youtube_id: "Y1", youtube_at: ago(0), channel: "C" },
    { clip: "old", title: "Old one", youtube_id: "Y2", youtube_at: ago(3), channel: "C" }] });
  const v = await COMMANDS.views(e, "", NOW, { youtube: { statistics: async () => ({ Y1: 5, Y2: 9 }) } });
  assert.match(v, /today and yesterday/);
  assert.match(v, /1\. Fresh - 5 views/);
  assert.doesNotMatch(v, /Old one/);
});

test("test_summary_is_only_todays_videos_and_views_of_both_channels", async () => {  // user, 21 Dec
  const e = mkEnv();
  const story = { subs: 120, views: 5400, waiting: ["The Father's Red Thread"], limit_until: "",
    videos: [{ name: "Tailor", views: 0, publish_at: "2026-11-23T02:30:00Z" }, { name: "Chair", views: 812, publish_at: "2026-11-22T02:30:00Z" },
      { name: "Old", views: 99, publish_at: "2026-11-20T02:30:00Z" },
      { name: "Public", views: 239, publish_at: "", published: "2026-11-22T02:30:00Z" },  // went public today: YouTube dropped publishAt
      { name: "Earlier", views: 50, publish_at: "", published: "2026-11-21T02:30:00Z" }] };
  await put(e, "snapshot", { snipx_on: false, story, youtube: { backlog_until: "2026-11-22T10:00:00Z" }, posts: [
    { clip: "m1", job: "mythology", title: "Why Ganga?", youtube_id: "Y1", youtube_at: "2026-11-22T02:00:00Z", channel: "Sumit" },
    { clip: "m0", job: "mythology", title: "Yesterday one", youtube_id: "Y0", youtube_at: "2026-11-21T02:00:00Z", channel: "Sumit" }] });
  await put(e, "views:2026-11-22", { m1: { youtube: 340, instagram: null, facebook: null }, m0: { youtube: 77, instagram: null, facebook: null } });
  await put(e, "last_sync", "2026-11-21T00:00:00Z");  // laptop silent for long: SnipX would alert
  globalThis.fetch = fakeFetch();
  const sent = []; await tick(e, new Date("2026-11-22T15:30:00Z"), async (t) => { sent.push(t); });
  assert.equal(sent.length, 1);
  assert.match(sent[0], /1\. Why Ganga\? - 340 views/);
  assert.match(sent[0], /🎬 AI Maker: 1,051 views\n1\. Chair - 812 views\n2\. Public - 239 views/);
  assert.doesNotMatch(sent[0], /Yesterday|Tailor|Old|Earlier|subscribers|Waiting|last seen|storage|attention|backlog|Instagram/);
});

test("test_summary_says_so_when_no_video_went_public_today", async () => {  // user, 21 Dec
  const e = mkEnv();
  await put(e, "snapshot", { snipx_on: false, posts: [], story: { subs: 1, views: 1, videos: [] } });
  globalThis.fetch = fakeFetch();
  const sent = []; await tick(e, new Date("2026-11-22T15:30:00Z"), async (t) => { sent.push(t); });
  assert.equal(sent[0], "🌙 Today's views\nNo video went public today.");
});

test("test_commands_cover_only_mythology_and_ai_maker_while_snipx_is_off", async () => {  // user, 11 Dec
  const e = mkEnv();
  const story = { subs: 282, views: 155588, waiting: [], limit_until: "",
    videos: [{ name: "Tailor", views: 3, publish_at: "2026-11-23T02:30:00Z" }] };
  await put(e, "snapshot", { snipx_on: false, story, scheduled: [sched(A, "y1")], posts: [],
    myth_scheduled: [{ day: "2026-11-24", title: "Ganga", video_id: "m1", publish_at: "2026-11-24T02:00:00Z" }] });
  await put(e, "last_sync", NOW.toISOString());
  const status = await dispatch(e, "status", "", NOW);
  assert.match(status, /Mythology next: .* - Ganga/);
  assert.match(status, /AI Maker: 282 subscribers · 155,588 views/);
  const queue = await dispatch(e, "queue", "", NOW);
  assert.match(queue, /🕉 Mythology\n.* - Ganga\n\n🎬 AI Maker\n.* - Tailor/);
  for (const t of [status, queue, await dispatch(e, "help", "", NOW)]) assert.doesNotMatch(t, /Instagram|backlog|approve|SnipX bot/);
  assert.match(await dispatch(e, "approve", "job1", NOW), /switched off/);
  assert.equal(await get(e, "commands"), null);  // nothing queued for SnipX
  const views = await COMMANDS.views(e, "", NOW, { youtube: { statistics: async () => ({}) } });
  assert.match(views, /AI Maker: 282 subscribers/);
  assert.doesNotMatch(views, /Instagram|Facebook/);
});
