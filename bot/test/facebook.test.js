import test from "node:test";
import assert from "node:assert/strict";
import { fakeFetch, env as mkEnv } from "./helpers.js";
import { dispatch } from "../src/commands.js";
import { deleteScheduled } from "../src/facebook.js";
import { COMMANDS } from "../src/analysis.js";
import { tick } from "../src/cron.js";
import worker from "../src/index.js";
const noAt = (o) => JSON.parse(JSON.stringify(o, (k, v) => (k === "at" ? undefined : v)));  // views carry a refresh time

const NOW = new Date("2026-11-22T10:00:00Z");
const iso = (ms) => new Date(ms).toISOString();
const mk = (o = {}) => mkEnv({ IG_TOKEN: "t", IG_USER_ID: "u1", FB_PAGE_ID: "p1", IG_API_VERSION: "v26.0", ...o });
const put = (e, k, v) => e.KV.put(k, JSON.stringify(v));
const get = async (e, k) => JSON.parse(await e.KV.get(k));
const noYt = { holdScheduled: async () => ({ held: [], failed: 0 }), restoreHeld: async () => ({}) };
const deleteCalls = (f) => f.calls.filter((c) => c.url.includes("graph.facebook.com") && c.method === "DELETE");

function recordingFetch(routes) {
  const f = fakeFetch(routes);
  const inner = f;
  const wrap = async (url, init = {}) => { wrap.calls.push({ url: String(url), method: init.method || "GET" }); return inner(url, init); };
  wrap.calls = [];
  return wrap;
}

test("test_pause_deletes_only_future_fb_and_returns_reupload", async () => {
  const e = mk();
  await put(e, "snapshot", { fb_scheduled: [
    { clip: "a", title: "A", video_id: "fv1", publish_at: "2026-11-23T10:00:00Z" },
    { clip: "b", title: "B", video_id: "fv2", publish_at: "2026-11-22T09:00:00Z" }] });
  const f = globalThis.fetch = recordingFetch([["fv1", { success: true }]]);
  const r = await dispatch(e, "pause", "", NOW, { youtube: noYt, analysis: { COMMANDS: {} } });
  assert.deepEqual(deleteCalls(f).map((c) => c.url.match(/\/(fv\d)\?/)[1]), ["fv1"]);
  assert.ok(f.calls[0].url.includes("/v26.0/fv1"));
  assert.match(r, /1 Facebook Reels removed \(re-uploaded after resume\)/);
  assert.deepEqual(await get(e, "fb_reupload"), [{ clip: "a", video_id: "fv1", publish_at: "2026-11-23T10:00:00Z" }]);
  // pause again: idempotent, no duplicate entry
  const again = await dispatch(e, "pause", "", NOW, { youtube: noYt, analysis: { COMMANDS: {} } });
  assert.equal(deleteCalls(f).length, 1, "no second DELETE for an already removed Reel");
  assert.match(again, /1 Facebook Reels removed/);
  assert.deepEqual(await get(e, "fb_reupload"), [{ clip: "a", video_id: "fv1", publish_at: "2026-11-23T10:00:00Z" }]);
  // stale snapshot still lists the deleted Reel: must stay
  // handleSync returns it until the snapshot shows the clip re-uploaded
  const sync = (snapshot) => worker.fetch(new Request("https://w/sync", { method: "POST", headers: { "X-Autopost-Secret": "lap" },
    body: JSON.stringify({ now: NOW.toISOString(), snapshot }) }), e, {}).then((x) => x.json());
  assert.equal((await sync({ fb_scheduled: [] })).fb_reupload.length, 1);
  const stale = { clip: "a", video_id: "fv1", publish_at: "2026-11-23T10:00:00Z" };
  assert.equal((await sync({ fb_scheduled: [stale] })).fb_reupload.length, 1);
  assert.equal((await sync({ fb_scheduled: [stale] })).fb_reupload[0].clip, "a");
  assert.deepEqual((await sync({ fb_scheduled: [{ ...stale, video_id: "n" }] })).fb_reupload, []);
  assert.deepEqual(await get(e, "fb_reupload"), []);
});

test("test_fb_delete_error_not_success", async () => {
  const e = mk();
  const items = [
    { clip: "a", video_id: "fv1", publish_at: "2026-11-23T10:00:00Z" },
    { clip: "b", video_id: "fv2", publish_at: "2026-11-23T10:00:00Z" },
    { clip: "c", video_id: "fv3", publish_at: "2026-11-23T10:00:00Z" }];
  globalThis.fetch = fakeFetch([["fv1", { _raw: "{}", _status: 500 }], ["fv2", { error: { message: "bad", code: 100 } }], ["fv3", { success: false }]]);
  const r = await deleteScheduled(e, items, NOW);
  assert.deepEqual(r.deleted, []);
  assert.equal(r.failed.length, 3);
  // failed deletes are not recorded for re-upload (the Reel still exists)
  await put(e, "snapshot", { fb_scheduled: items });
  const out = await dispatch(e, "pause", "", NOW, { youtube: noYt, analysis: { COMMANDS: {} } });
  assert.match(out, /0 Facebook Reels removed/);
  assert.match(out, /3 failed/);
  assert.equal(await e.KV.get("fb_reupload"), null);
  // no token at all
  assert.equal((await deleteScheduled(mkEnv(), items, NOW)).failed.length, 3);
});

const run = async (e, f, now = NOW) => { globalThis.fetch = f; await tick(e, now, async () => {}); };

test("test_views_snapshot_includes_facebook", async () => {
  const e = mk();
  await put(e, "snapshot", { posts: [{ clip: "c1", facebook_id: "fv1", facebook_at: iso(NOW - 86400000) }] });
  const f = fakeFetch([["blue_reels_play_count", { data: [{ values: [{ value: 77 }] }] }]]);
  await run(e, f);
  assert.ok(f.calls.some((c) => c.url.includes("/fv1/video_insights")));
  assert.deepEqual(noAt(await get(e, "views:2026-11-22")), { c1: { youtube: null, instagram: null, facebook: 77 } });
});

test("test_earnings_facebook_only_if_campaign_allows", async () => {
  const e = mk();
  const base = { rate_per_1k: 2, min_views: 0, max_payout: 100 };
  const post = (clip, campaign) => ({ clip, title: clip, campaign, facebook_id: "x", facebook_at: "2026-11-21T13:00:00Z" });
  await put(e, "snapshot", { posts: [post("p1", "No"), post("p2", "Yes")], campaigns: [
    { name: "No", platforms: ["youtube"], ...base }, { name: "Yes", platforms: ["facebook"], ...base }] });
  await put(e, "views:2026-11-22", { p1: { facebook: 5000 }, p2: { facebook: 5000 } });
  const out = await COMMANDS.earnings(e, "", NOW);
  assert.match(out, /p1 \[No\]: \$0\.00/);
  assert.match(out, /p2 \[Yes\]: \$10\.00/);
  const v = await COMMANDS.views(e, "", NOW, { youtube: { statistics: async () => ({}) } });
  assert.match(v, /Facebook: 0 views on today's clips · 10,000 over the last 7 days/);
  assert.match(await COMMANDS.top(e, "", NOW), /Facebook 5,000/);
});

test("test_fetch_budget_with_facebook", async () => {
  const e = mk();
  const at = iso(NOW - 86400000);
  const posts = Array.from({ length: 60 }, (_, i) => ({ clip: `c${i}`, youtube_id: `y${i}`, youtube_at: at,
    instagram_id: `m${i}`, instagram_at: at, facebook_id: `f${i}`, facebook_at: at }));
  await put(e, "snapshot", { posts });
  for (let t = 0; t < 7; t++) {
    const f = fakeFetch([["insights", { data: [{ values: [{ value: 5 }] }] }]]);
    await run(e, f);
    assert.ok(f.calls.length <= 40, `tick ${t}: ${f.calls.length}`);
    assert.ok(f.calls.filter((c) => c.url.includes("video_insights")).length <= 10);
  }
  assert.equal(Object.keys(await get(e, "views:2026-11-22")).length, 60);
});

test("test_reschedule_persists_until_new_later_time", async () => {
  const e = mk();
  const soon = iso(NOW.getTime() + 10 * 60000);
  await put(e, "paused", true);
  await put(e, "held", [{ video_id: "v1", clip: "a", publish_at: soon }]);
  const out = await dispatch(e, "resume", "", NOW, { youtube: { restoreHeld: async () => ({ restored: 0, reschedule: [{ video_id: "v1", clip: "a" }], remaining: [] }) }, analysis: { COMMANDS: {} } });
  assert.match(out, /1 to re-slot/);
  assert.deepEqual(await get(e, "reschedule"), [{ video_id: "v1", clip: "a", publish_at: soon }]);
  const sync = (scheduled) => worker.fetch(new Request("https://w/sync", { method: "POST", headers: { "X-Autopost-Secret": "lap" },
    body: JSON.stringify({ now: NOW.toISOString(), snapshot: { scheduled } }) }), e, {}).then((x) => x.json());
  // snapshot still shows the old (still future) time: item must stay
  assert.equal((await sync([{ clip: "a", video_id: "v1", publish_at: soon }])).reschedule.length, 1);
  // snapshot shows a new later time: dropped
  assert.equal((await sync([{ clip: "a", video_id: "v1", publish_at: iso(NOW.getTime() + 6 * 3600000) }])).reschedule.length, 0);
});

test("test_fb_empty_200_not_success_and_pause_reports_reason", async () => {
  const e = mk();
  const items = [{ clip: "a", video_id: "fv1", publish_at: "2026-11-23T10:00:00Z" }];
  globalThis.fetch = fakeFetch([["fv1", { _raw: "", _status: 200 }]]);
  assert.equal((await deleteScheduled(e, items, NOW)).deleted.length, 0);
  await put(e, "snapshot", { fb_scheduled: items });
  const out = await dispatch(e, "pause", "", NOW, { youtube: noYt, analysis: { COMMANDS: {} } });
  assert.match(out, /1 failed to remove \(delete not confirmed/);
  const e2 = mkEnv();
  await put(e2, "snapshot", { fb_scheduled: items });
  assert.match(await dispatch(e2, "pause", "", NOW, { youtube: noYt, analysis: { COMMANDS: {} } }), /Facebook not configured/);
});

test("test_summary_has_per_platform_views", async () => {
  const e = mk();
  const now = new Date("2026-11-22T16:00:00Z"); // 21:30 IST
  await put(e, "snapshot", { posts: [] });
  await put(e, "views:2026-11-22", { a: { youtube: 5, instagram: 3, facebook: 2 } });
  globalThis.fetch = fakeFetch();
  const sent = [];
  await tick(e, now, async (t) => { sent.push(t); });
  assert.match(sent.join("\n"), /Views tracked: 10 \(YouTube 5, Instagram 3, Facebook 2\)/);
});
