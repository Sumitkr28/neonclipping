import test from "node:test";
import assert from "node:assert/strict";
import { fakeFetch, env } from "./helpers.js";
import worker from "../src/index.js";
import { putIfChanged, getJSON } from "../src/store.js";
import * as telegram from "../src/telegram.js";
import { dispatch } from "../src/commands.js";

const NOW = new Date("2026-11-22T10:00:00Z");
const ctx = () => { const p = []; return { p, waitUntil: (x) => p.push(x) }; };

async function tg(e, update, secret = "wh") {
  const c = ctx();
  const headers = secret === null ? {} : { "X-Telegram-Bot-Api-Secret-Token": secret };
  const r = await worker.fetch(new Request("https://w/telegram", { method: "POST", headers, body: JSON.stringify(update) }), e, c);
  await Promise.all(c.p);
  return r;
}
const msg = (chat, text) => ({ update_id: 1, message: { chat: { id: chat }, text } });
const sync = (e, body, secret = "lap") => worker.fetch(new Request("https://w/sync", {
  method: "POST", headers: secret === null ? {} : { "X-Autopost-Secret": secret }, body: JSON.stringify(body) }), e, ctx());
const paired = async (e) => { await e.KV.put("chat_id", "42"); };

test("test_rejects_wrong_webhook_secret", async () => {
  const e = env(); const f = globalThis.fetch = fakeFetch();
  await tg(e, msg(1, "/start pair123"), "bad");
  await tg(e, msg(1, "/start pair123"), null);
  assert.equal(await e.KV.get("chat_id"), null);
  assert.equal(f.calls.length, 0);
});

test("test_rejects_unpaired_and_other_chats", async () => {
  const e = env(); const f = globalThis.fetch = fakeFetch();
  await tg(e, msg(1, "/status"));
  await tg(e, msg(1, "/start wrong"));
  assert.equal(f.calls.length, 0);
  await paired(e);
  const r = await tg(e, msg(99, "/pause"));
  assert.equal(r.status, 200);
  assert.equal(f.calls.length, 0);
  assert.equal(await e.KV.get("paused"), null);
});

test("test_pairing_once", async () => {
  const e = env(); const f = globalThis.fetch = fakeFetch();
  await tg(e, msg(7, "/start pair123"));
  assert.equal(await e.KV.get("chat_id"), "7");
  assert.equal(f.sent().length, 1);
  assert.ok(!f.sent()[0].includes("pair123"));
  await tg(e, msg(8, "/start pair123"));
  assert.equal(await e.KV.get("chat_id"), "7");
  assert.equal(f.sent().length, 1);
});

test("test_sync_requires_secret", async () => {
  const e = env(); globalThis.fetch = fakeFetch();
  assert.equal((await sync(e, {}, "nope")).status, 401);
  assert.equal((await sync(e, {}, null)).status, 401);
  assert.equal((await sync(env({ LAPTOP_SECRET: undefined }), {}, null)).status, 401);
  assert.equal((await sync(e, { now: NOW.toISOString() })).status, 200);
});

test("test_sync_merges_plan_and_returns_commands_results", async () => {
  const e = env(); globalThis.fetch = fakeFetch();
  await e.KV.put("commands", JSON.stringify([{ id: "c1", cmd: "skip", args: ["x"] }]));
  await e.KV.put("ig_results", JSON.stringify([{ container_id: "oldc", clip: "old", status: "published", slot_utc: "2026-11-21T00:00:00Z" }]));
  await e.KV.put("ig_done", JSON.stringify([{ container_id: "doneC", clip: "doneclip" }]));
  await e.KV.put("ig_plan", JSON.stringify([{ container_id: "stale", clip: "s", slot_utc: "2026-11-22T12:00:00Z" }]));
  await e.KV.put("paused", "true");
  const slot = (c, clip) => ({ slot_utc: "2026-11-22T13:00:00Z", container_id: c, clip, title: "t" });
  const r = await sync(e, {
    now: NOW.toISOString(), snapshot: { jobs: [] }, events: [],
    ig_plan: [slot("n1", "a"), slot("doneC", "z"), slot("oldc", "q"), slot("n2", "doneclip"), slot("n3", "old")],
  });
  const j = await r.json();
  assert.deepEqual(j.commands, [{ id: "c1", cmd: "skip", args: ["x"] }]);
  assert.equal(j.ig_results[0].container_id, "oldc");
  assert.equal(j.paused, true);
  assert.deepEqual(j.held, []);
  assert.deepEqual(j.reschedule, []);
  const plan = JSON.parse(await e.KV.get("ig_plan"));
  assert.deepEqual(plan.map((p) => p.container_id), ["n1"]);
  assert.ok(await e.KV.get("last_sync"));
});

test("test_sync_ack_removes", async () => {
  const e = env(); globalThis.fetch = fakeFetch();
  await e.KV.put("commands", JSON.stringify([{ id: "c1", cmd: "skip", args: [] }, { id: "c2", cmd: "add", args: [] }]));
  await e.KV.put("ig_results", JSON.stringify([{ container_id: "a" }, { container_id: "b" }]));
  const j = await (await sync(e, { now: NOW.toISOString(), acks: { commands: ["c1"], ig_results: ["a"] } })).json();
  assert.deepEqual(j.commands.map((c) => c.id), ["c2"]);
  assert.deepEqual(j.ig_results.map((c) => c.container_id), ["b"]);
  assert.deepEqual(JSON.parse(await e.KV.get("commands")).map((c) => c.id), ["c2"]);
});

test("test_events_forwarded_to_telegram", async () => {
  const e = env(); const f = globalThis.fetch = fakeFetch(); await paired(e);
  await sync(e, { now: NOW.toISOString(), events: [{ kind: "added", text: "Added job A" }, { kind: "failed", text: "Upload B failed" }] });
  const all = f.sent().join("\n");
  assert.ok(all.includes("Added job A") && all.includes("Upload B failed"));
  assert.equal(f.calls[0].body.chat_id, 42);
});

test("test_status_text_from_snapshot", async () => {
  const e = env();
  await e.KV.put("last_sync", JSON.stringify("2026-11-22T07:00:00Z"));
  await e.KV.put("ig_plan", JSON.stringify([{ container_id: "a" }, { container_id: "b" }]));
  await e.KV.put("snapshot", JSON.stringify({ paused: false,
    youtube: { connected: true, backlog_until: "2026-11-24T12:30:00Z" },
    jobs: [{ job: "j1", title: "T1", approved: false }, { job: "j2", title: "T2", approved: true }] }));
  const s = await dispatch(e, "status", "", NOW);
  assert.match(s, /Laptop last seen 3 h ago/);
  assert.match(s, /Reels ready: 2/);
  assert.match(s, /waiting for approval: 1/);
  assert.match(s, /18:00/); // 12:30Z = 18:00 IST
});

test("test_now_says_what_the_laptop_is_doing", async () => {
  const e = env();
  await e.KV.put("last_sync", JSON.stringify("2026-11-22T09:57:00Z"));
  await e.KV.put("snapshot", JSON.stringify({ doing: [{ text: "🔴 Watching CarryisLive's live stream: 2 clips so far", since: "2026-11-22T09:00:00Z" }] }));
  const busy = await dispatch(e, "now", "", NOW);
  assert.match(busy, /Yes, I'm working right now/);
  assert.match(busy, /CarryisLive.*started 1 h ago/);
  await e.KV.put("snapshot", JSON.stringify({ doing: [] }));
  assert.match(await dispatch(e, "now", "", NOW), /doing nothing right now/);
  await e.KV.put("last_sync", JSON.stringify("2026-11-22T08:00:00Z"));
  assert.match(await dispatch(e, "now", "", NOW), /laptop is off or asleep \(last seen 2 h ago\)/);
});

test("test_plain_message_answers_what_im_doing", async () => {
  const e = env(); const f = globalThis.fetch = fakeFetch();
  await e.KV.put("chat_id", "7");
  await e.KV.put("last_sync", JSON.stringify(new Date().toISOString())); // the webhook uses the real clock
  await e.KV.put("snapshot", JSON.stringify({ doing: [] }));
  await tg(e, msg(7, "what are you doing?"));
  assert.match(f.sent()[0], /doing nothing right now[\s\S]*\/help/);
});

test("test_pause_holds_and_resume_restores", async () => {
  const e = env();
  await e.KV.put("snapshot", JSON.stringify({ scheduled: [
    { clip: "a", video_id: "v1", publish_at: "2026-11-23T10:00:00Z" },
    { clip: "b", video_id: "v2", publish_at: "2026-11-22T09:00:00Z" }] }));
  const seen = {};
  const youtube = {
    holdScheduled: async (_e, sch) => { seen.hold = sch; return { held: sch.map((s) => ({ video_id: s.video_id, clip: s.clip, publish_at: s.publish_at })), failed: 0 }; },
    restoreHeld: async (_e, held) => { seen.restore = held; return { restored: 1, reschedule: [{ video_id: "v1", clip: "a" }] }; },
  };
  const deps = { youtube, analysis: { COMMANDS: {} } };
  const r = await dispatch(e, "pause", "", NOW, deps);
  assert.equal(r, "⏸ Paused: Instagram stopped, 1 YouTube Shorts held");
  assert.deepEqual(seen.hold.map((s) => s.video_id), ["v1"]);
  assert.equal(await e.KV.get("paused"), "true");
  assert.equal(JSON.parse(await e.KV.get("held")).length, 1);
  const r2 = await dispatch(e, "resume", "", NOW, deps);
  assert.match(r2, /Resumed/);
  assert.match(r2, /1 YouTube/);
  assert.equal(await e.KV.get("paused"), "false");
  assert.deepEqual(JSON.parse(await e.KV.get("held")), []);
  assert.deepEqual(JSON.parse(await e.KV.get("reschedule")), [{ video_id: "v1", clip: "a", publish_at: "2026-11-23T10:00:00Z" }]);
});

test("test_queued_commands", async () => {
  const e = env();
  const deps = { youtube: {}, analysis: { COMMANDS: { top: async () => "TOP!" } } };
  await e.KV.put("snapshot", JSON.stringify({ jobs: [{ job: "job1", clips: [{ clip: "clip1", title: "One" }] }] }));
  assert.match(await dispatch(e, "add", "https://youtu.be/x Bobby VanRiper", NOW, deps), /queued, runs when the laptop is on/);
  await dispatch(e, "approve", "job1", NOW, deps);
  await dispatch(e, "skip", "clip1", NOW, deps);
  const q = JSON.parse(await e.KV.get("commands"));
  assert.deepEqual(q.map((c) => [c.cmd, c.args]), [["add", ["https://youtu.be/x", "Bobby VanRiper"]], ["approve", ["job1"]], ["skip", ["clip1"]]]);
  assert.ok(q.every((c) => c.id));
  assert.match(await dispatch(e, "add", "notaurl", NOW, deps), /Usage/);
  assert.equal(await dispatch(e, "top", "", NOW, deps), "TOP!");
  assert.match(await dispatch(e, "bogus", "", NOW, deps), /\/status/);
});

test("test_put_if_changed", async () => {
  const e = env();
  assert.equal(await putIfChanged(e, "k", { a: 1 }), true);
  assert.equal(await putIfChanged(e, "k", { a: 1 }), false);
  assert.equal(e.KV.writes, 1);
  assert.equal(await putIfChanged(e, "k", { a: 2 }), true);
  assert.equal(e.KV.writes, 2);
  assert.deepEqual(await getJSON(e, "k", null), { a: 2 });
});

test("test_long_message_split", async () => {
  const e = env(); const f = globalThis.fetch = fakeFetch(); await paired(e);
  const text = Array.from({ length: 900 }, (_, i) => `line ${i}`).join("\n");
  await telegram.send(e, text);
  const parts = f.sent();
  assert.ok(parts.length > 1);
  assert.ok(parts.every((p) => p.length <= 4000));
  assert.equal(parts.join("\n"), text);
  assert.ok(f.calls.every((c) => !("parse_mode" in c.body)));
});

test("test_back_online_after_alert", async () => {
  const e = env(); const f = globalThis.fetch = fakeFetch(); await paired(e);
  await e.KV.put("alerts", JSON.stringify({ "blocked:slot1": "x", "other:1": "y" }));
  await sync(e, { now: NOW.toISOString() });
  assert.equal(f.sent().filter((t) => t.includes("Laptop back online")).length, 1);
  assert.deepEqual(JSON.parse(await e.KV.get("alerts")), { "other:1": "y" });
  await sync(e, { now: NOW.toISOString() });
  assert.equal(f.sent().filter((t) => t.includes("Laptop back online")).length, 1);
});
