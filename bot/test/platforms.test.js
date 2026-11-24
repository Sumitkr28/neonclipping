import test from "node:test";
import assert from "node:assert/strict";
import { fakeFetch, env as mkEnv } from "./helpers.js";
import { tick } from "../src/cron.js";
import * as yt from "../src/youtube.js";
import { getJSON } from "../src/store.js";
const noAt = (o) => JSON.parse(JSON.stringify(o, (k, v) => (k === "at" ? undefined : v)));  // views carry a refresh time

const NOW = new Date("2026-11-22T10:00:00Z");
const iso = (ms) => new Date(ms).toISOString();
const mk = (o = {}) => mkEnv({ IG_TOKEN: "t", IG_USER_ID: "u1", IG_API_VERSION: "v26.0",
  YT_CLIENT_ID: "c", YT_CLIENT_SECRET: "s", YT_REFRESH_TOKEN: "r", ...o });
const put = (e, k, v) => e.KV.put(k, JSON.stringify(v));
const entry = (o = {}) => ({ slot_utc: iso(NOW - 30 * 60000), container_id: "c1", clip: "clipA", title: "Title A", ...o });
const igRoutes = (status = "FINISHED") => [
  ["status_code", { status_code: status }],
  ["media_publish", { id: "m1" }],
  ["fields=permalink", { permalink: "https://ig/p/1" }],
];
async function run(e, f, now = NOW) {
  globalThis.fetch = f;
  const sent = [];
  await tick(e, now, async (t) => { sent.push(t); });
  return sent;
}
const publishCalls = (f) => f.calls.filter((c) => c.url.includes("media_publish"));

test("test_publish_due_finished", async () => {
  const e = mk(); await put(e, "ig_plan", [entry()]);
  const f = fakeFetch(igRoutes());
  const sent = await run(e, f);
  assert.equal(publishCalls(f).length, 1);
  const res = await getJSON(e, "ig_results", []);
  assert.equal(res[0].status, "published"); assert.equal(res[0].media_id, "m1"); assert.equal(res[0].permalink, "https://ig/p/1");
  assert.deepEqual((await getJSON(e, "ig_done", [])).map((d) => [d.container_id, d.clip]), [["c1", "clipA"]]);
  assert.ok(sent.some((t) => t.includes("📸 Reel posted: Title A https://ig/p/1")));
});

test("test_wait_in_progress", async () => {
  const e = mk(); await put(e, "ig_plan", [entry()]);
  const f = fakeFetch(igRoutes("IN_PROGRESS"));
  const sent = await run(e, f);
  assert.equal(publishCalls(f).length, 0);
  assert.deepEqual(await getJSON(e, "ig_results", []), []);
  assert.equal(sent.length, 0);
});

test("test_never_republish_published_container", async () => {
  const e = mk(); await put(e, "ig_plan", [entry()]);
  const f = fakeFetch(igRoutes("PUBLISHED"));
  await run(e, f);
  assert.equal(publishCalls(f).length, 0);
  const res = await getJSON(e, "ig_results", []);
  assert.equal(res[0].status, "published");
  assert.equal((await getJSON(e, "ig_done", [])).length, 1);
});

test("test_never_republish_clip", async () => {
  const e = mk();
  await put(e, "ig_plan", [entry({ container_id: "c2" })]);
  await put(e, "ig_done", [{ container_id: "c1", clip: "clipA" }]);
  const f = fakeFetch(igRoutes());
  await run(e, f);
  assert.equal(f.calls.filter((c) => c.url.includes("c2") || c.url.includes("media_publish")).length, 0);
  // and a container already done
  const e2 = mk(); await put(e2, "ig_plan", [entry()]); await put(e2, "ig_done", [{ container_id: "c1", clip: "other" }]);
  const f2 = fakeFetch(igRoutes()); await run(e2, f2);
  assert.equal(publishCalls(f2).length, 0);
});

test("test_missed_slot_once", async () => {
  const e = mk(); await put(e, "ig_plan", [entry({ slot_utc: iso(NOW - 5 * 3600000) })]);
  const f = fakeFetch(igRoutes());
  const s1 = await run(e, f); const s2 = await run(e, f);
  const res = await getJSON(e, "ig_results", []);
  assert.equal(res.length, 1); assert.equal(res[0].status, "missed");
  assert.equal(s1.filter((t) => /missed/i.test(t)).length, 1);
  assert.equal(s2.filter((t) => /missed/i.test(t)).length, 0);
  assert.equal(publishCalls(f).length, 0);
});

test("test_paused_blocks_publish", async () => {
  const e = mk(); await put(e, "ig_plan", [entry()]); await put(e, "paused", true);
  const f = fakeFetch(igRoutes());
  await run(e, f);
  assert.equal(f.calls.length, 0);
  assert.deepEqual(await getJSON(e, "ig_results", []), []);
});

test("test_hold_only_future", async () => {
  const e = mk();
  const f = globalThis.fetch = fakeFetch([["oauth2", { access_token: "a", expires_in: 3600 }]]);
  const r = await yt.holdScheduled(e, [
    { video_id: "past", clip: "p", publish_at: iso(NOW - 3600000) },
    { video_id: "fut", clip: "f", publish_at: iso(NOW.getTime() + 3600000) }], NOW);
  assert.deepEqual(r.held.map((h) => h.video_id), ["fut"]);
  const puts = f.calls.filter((c) => c.url.includes("/videos?part=status"));
  assert.equal(puts.length, 1);
  assert.equal(puts[0].body.id, "fut"); assert.equal(puts[0].body.status.privacyStatus, "private");
  assert.equal(puts[0].body.status.publishAt, undefined);
});

test("test_restore_past_slots_go_to_reschedule", async () => {
  const e = mk();
  const f = globalThis.fetch = fakeFetch([["oauth2", { access_token: "a" }], ["/videos?part=status", (u, b) => b.id === "bad" ? { error: { message: "x" } } : {}]]);
  const h = (id, mins) => ({ video_id: id, clip: id, publish_at: iso(NOW.getTime() + mins * 60000) });
  const r = await yt.restoreHeld(e, [h("old", -60), h("soon", 10), h("ok", 30), h("bad", 60)], NOW);
  assert.equal(r.restored, 1);
  assert.deepEqual(r.reschedule.map((x) => x.video_id), ["old", "soon"]);
  assert.deepEqual(r.remaining.map((x) => x.video_id), ["bad"]);
  const ok = f.calls.find((c) => c.body && c.body.id === "ok");
  assert.equal(ok.body.status.publishAt, h("ok", 30).publish_at);
});

test("test_statistics_batches_50", async () => {
  const e = mk();
  const f = globalThis.fetch = fakeFetch([["oauth2", { access_token: "a" }],
    ["part=statistics", (u) => ({ items: u.split("id=")[1].split(",").map((id) => ({ id, statistics: { viewCount: "7" } })) })]]);
  const ids = Array.from({ length: 120 }, (_, i) => `v${i}`);
  const r = await yt.statistics(e, ids);
  assert.equal(Object.keys(r).length, 120); assert.equal(r.v5, 7);
  assert.equal(f.calls.filter((c) => c.url.includes("part=statistics")).length, 3);
});

test("test_views_snapshot_spreads_subrequests", async () => {
  const e = mk();
  const posts = Array.from({ length: 60 }, (_, i) => ({ clip: `c${i}`, instagram_id: `m${i}`, instagram_at: iso(NOW - 86400000) }));
  await put(e, "snapshot", { posts });
  const per = [];
  for (let t = 0; t < 7; t++) {
    const f = fakeFetch([["insights", { data: [{ values: [{ value: 5 }] }] }]]);
    await run(e, f);
    assert.ok(f.calls.length <= 40);
    per.push(f.calls.filter((c) => c.url.includes("insights")).length);
  }
  assert.deepEqual(per, [10, 10, 10, 10, 10, 10, 0]);
  const v = await getJSON(e, "views:2026-11-22", {});
  assert.equal(Object.keys(v).length, 60);
  assert.deepEqual(noAt(v.c0), { youtube: null, instagram: 5, facebook: null });
});

test("test_blocked_alert_dedup", async () => {
  const e = mk();
  const now = new Date("2026-11-22T15:00:00Z"); // 12:00 ET slot = 17:00Z, within 2h
  await put(e, "last_sync", iso(now - 7 * 3600000));
  await put(e, "snapshot", { youtube: { connected: true, backlog_until: iso(now.getTime() + 72 * 3600000) }, instagram: { connected: true }, posts: [] });
  const f = fakeFetch();
  const s1 = await run(e, f, now); const s2 = await run(e, f, now);
  assert.equal(s1.filter((t) => /offline|blocked/i.test(t)).length, 1);
  assert.equal(s2.filter((t) => /offline|blocked/i.test(t)).length, 0);
  const alerts = await getJSON(e, "alerts", {});
  assert.ok(Object.keys(alerts).some((k) => k.startsWith("blocked:ig:")));
});

test("test_blocked_youtube_backlog_once_per_day", async () => {
  const e = mk();
  await put(e, "snapshot", { youtube: { connected: true, backlog_until: iso(NOW.getTime() + 3600000) }, posts: [] });
  await put(e, "last_sync", iso(NOW - 7 * 3600000));
  const f = fakeFetch();
  const s1 = await run(e, f); const s2 = await run(e, f);
  assert.equal(s1.filter((t) => /backlog|YouTube/i.test(t)).length, 1);
  assert.equal(s2.length, 0);
  assert.ok(Object.keys(await getJSON(e, "alerts", {})).includes("blocked:yt:2026-11-22"));
});

test("test_summary_once_at_2100_ist", async () => {
  const e = mk();
  await put(e, "snapshot", { youtube: { backlog_until: iso(NOW.getTime() + 99 * 3600000) }, posts: [] });
  const f = fakeFetch();
  const before = await run(e, f, new Date("2026-11-22T15:29:00Z"));
  assert.equal(before.length, 0);
  const at = await run(e, f, new Date("2026-11-22T15:30:00Z"));
  assert.equal(at.length, 1);
  const again = await run(e, f, new Date("2026-11-22T15:35:00Z"));
  assert.equal(again.length, 0);
  assert.equal(await getJSON(e, "summary_sent", null), "2026-11-22");
});

test("test_token_refresh_once_per_invocation", async () => {
  const e = mk();
  const f = globalThis.fetch = fakeFetch([["oauth2", { access_token: "a", expires_in: 3600 }], ["part=statistics", { items: [] }]]);
  await yt.statistics(e, ["a"]); await yt.statistics(e, ["b"]);
  assert.equal(f.calls.filter((c) => c.url.includes("oauth2")).length, 1);
});

test("test_missing_secrets_degrade", async () => {
  const e = mkEnv(); // no platform secrets
  await put(e, "ig_plan", [entry()]);
  const f = fakeFetch();
  await run(e, f); // must not throw
  const r = await yt.holdScheduled(e, [{ video_id: "x", clip: "x", publish_at: iso(NOW.getTime() + 3600000) }], NOW);
  assert.equal(r.held.length, 0); assert.equal(r.failed, 1);
});

test("test_views_shape_youtube_and_merge", async () => {
  const e = mk();
  await put(e, "snapshot", { posts: [{ clip: "a", youtube_id: "y1", youtube_at: iso(NOW - 86400000) }, { clip: "b", youtube_id: "y2", youtube_at: iso(NOW - 86400000) }] });
  await put(e, "views:2026-11-22", { old: { youtube: 1, instagram: null } });
  await run(e, fakeFetch([["oauth2", { access_token: "a" }], ["part=statistics", { items: [{ id: "y1", statistics: { viewCount: "9" } }] }]]));
  assert.deepEqual(noAt(await getJSON(e, "views:2026-11-22", {})), { old: { youtube: 1, instagram: null }, a: { youtube: 9, instagram: null, facebook: null }, b: { youtube: null, instagram: null, facebook: null } });
});

const HTML502 = { _raw: "<html>bad gateway</html>", _status: 502 };

test("test_http_error_page_is_not_success", async () => {
  const e = mk(); await put(e, "ig_plan", [entry()]);
  const f = fakeFetch([["status_code", { status_code: "FINISHED" }], ["media_publish", HTML502]]);
  const sent = await run(e, f);
  assert.deepEqual(await getJSON(e, "ig_done", []), []);
  assert.deepEqual(await getJSON(e, "ig_results", []), []);
  assert.ok(!sent.some((t) => t.includes("Reel posted")));
  // 200 without an id is also a failure
  const e2 = mk(); await put(e2, "ig_plan", [entry()]);
  await run(e2, fakeFetch([["status_code", { status_code: "FINISHED" }], ["media_publish", {}]]));
  assert.deepEqual(await getJSON(e2, "ig_done", []), []);
});

test("test_restore_503_stays_remaining_and_hold_503_not_held", async () => {
  const e = mk();
  globalThis.fetch = fakeFetch([["oauth2", { access_token: "a" }], ["/videos?part=status", { _raw: "oops", _status: 503 }]]);
  const fut = { video_id: "v", clip: "c", publish_at: iso(NOW.getTime() + 3600000) };
  const r = await yt.restoreHeld(e, [fut], NOW);
  assert.equal(r.restored, 0); assert.deepEqual(r.remaining.map((x) => x.video_id), ["v"]);
  const h = await yt.holdScheduled(e, [fut], NOW);
  assert.equal(h.held.length, 0); assert.equal(h.failed, 1);
});

test("test_missed_checks_container_status_first", async () => {
  const e = mk(); await put(e, "ig_plan", [entry({ slot_utc: iso(NOW - 5 * 3600000) })]);
  const f = fakeFetch(igRoutes("PUBLISHED"));
  const sent = await run(e, f);
  assert.equal((await getJSON(e, "ig_results", []))[0].status, "published");
  assert.equal((await getJSON(e, "ig_done", [])).length, 1);
  assert.ok(!sent.some((t) => /missed/i.test(t)));
});

test("test_invalid_slot_skipped_and_invalid_held_goes_to_reschedule", async () => {
  const e = mk(); await put(e, "ig_plan", [entry({ slot_utc: "garbage" })]);
  const f = fakeFetch(igRoutes());
  const sent = await run(e, f);
  assert.equal(publishCalls(f).length, 0);
  assert.equal(sent.filter((t) => /invalid slot/i.test(t)).length, 1);
  assert.equal((await run(e, f)).filter((t) => /invalid slot/i.test(t)).length, 0);
  globalThis.fetch = fakeFetch([["oauth2", { access_token: "a" }]]);
  const r = await yt.restoreHeld(e, [{ video_id: "v", clip: "c" }], NOW);
  assert.deepEqual(r.reschedule, [{ video_id: "v", clip: "c" }]); assert.equal(r.restored, 0);
});

test("test_backlog_alert_not_repeated_while_laptop_syncs", async () => {
  const e = mk();
  await put(e, "snapshot", { youtube: { backlog_until: iso(NOW.getTime() + 3600000) }, posts: [] });
  await put(e, "last_sync", iso(NOW - 15 * 60000));
  const f = fakeFetch();
  assert.equal((await run(e, f)).length, 0);
});

test("test_retry_held_when_not_paused", async () => {
  const e = mk();
  await put(e, "held", [{ video_id: "v", clip: "c", publish_at: iso(NOW.getTime() + 3600000) }, { video_id: "old", clip: "o", publish_at: iso(NOW - 3600000) }]);
  let fail = true;
  const f = fakeFetch([["oauth2", { access_token: "a" }], ["/videos?part=status", () => fail ? { _raw: "x", _status: 500 } : {}]]);
  assert.equal((await run(e, f)).length, 0);
  assert.equal((await getJSON(e, "held", [])).length, 1);
  assert.deepEqual((await getJSON(e, "reschedule", [])).map((x) => x.video_id), ["old"]);
  fail = false;
  assert.equal((await run(e, f)).length, 0); // same hour: not retried
  const sent = await run(e, f, new Date(NOW.getTime() + 61 * 60000));
  assert.deepEqual(await getJSON(e, "held", []), []);
  assert.equal(sent.filter((t) => /Held Shorts/.test(t)).length, 1);
  assert.equal((await run(e, f, new Date(NOW.getTime() + 62 * 60000))).length, 0);
  // paused: never retried
  const e2 = mk(); await put(e2, "paused", true); await put(e2, "held", [{ video_id: "v", clip: "c", publish_at: iso(NOW.getTime() + 3600000) }]);
  const f2 = fakeFetch(); await run(e2, f2);
  assert.equal(f2.calls.length, 0);
});

test("test_views_gc_summary_last_seen_and_one_reel_per_slot", async () => {
  const e = mk();
  await put(e, "snapshot", { posts: [{ clip: "a", youtube_id: "y", youtube_at: iso(NOW - 3600000) }] });
  await e.KV.put("views:2026-10-22", "{}"); await e.KV.put("views:2026-11-10", "{}");
  await run(e, fakeFetch([["oauth2", { access_token: "a" }], ["part=statistics", { items: [] }]]));
  assert.equal(await e.KV.get("views:2026-10-22"), null);
  assert.notEqual(await e.KV.get("views:2026-11-10"), null);
  // summary mentions last seen
  const e2 = mk(); await put(e2, "last_sync", iso(new Date("2026-11-22T12:00:00Z")));
  const s = await run(e2, fakeFetch(), new Date("2026-11-22T15:30:00Z"));
  assert.match(s[0], /Laptop last seen: 17:30 IST \(4h ago\)/);
  // two entries, one slot
  const e3 = mk(); await put(e3, "ig_plan", [entry(), entry({ container_id: "c9", clip: "clipB", title: "B" })]);
  const f3 = fakeFetch(igRoutes());
  await run(e3, f3);
  assert.equal(publishCalls(f3).length, 1);
  const res = await getJSON(e3, "ig_results", []);
  assert.deepEqual(res.map((r) => [r.container_id, r.status]).sort(), [["c1", "published"], ["c9", "missed"]]);
});

test("test_resume_reply_mentions_remaining", async () => {
  const { dispatch } = await import("../src/commands.js");
  const e = mk(); await put(e, "held", [{ video_id: "v", clip: "c", publish_at: iso(NOW.getTime() + 3600000) }]);
  const out = await dispatch(e, "resume", "", NOW, { youtube: { restoreHeld: async (_e, h) => ({ restored: 0, reschedule: [], remaining: h }) } });
  assert.match(out, /1 could not be restored/);
});

test("test_fix2_A_failing_past_grace_status_does_not_block", async () => {
  const e = mk();
  await put(e, "ig_plan", [
    entry({ container_id: "b1", clip: "x1", slot_utc: iso(NOW - 5 * 3600000) }),
    entry({ container_id: "b2", clip: "x2", slot_utc: iso(NOW - 4 * 3600000) }),
    entry({ container_id: "ok", clip: "x3", slot_utc: iso(NOW - 3600000) })]);
  const routes = [[/b[12]\?fields=status_code/, { error: { code: 100, message: "nope" } }], ...igRoutes()];
  const f = fakeFetch(routes);
  await run(e, f);
  assert.equal(publishCalls(f).length, 1);
  assert.deepEqual((await getJSON(e, "ig_results", [])).map((r) => r.container_id), ["ok"]);
  // past 24h with a failing lookup it becomes missed with the error
  const e2 = mk(); await put(e2, "ig_plan", [entry({ container_id: "b1", slot_utc: iso(NOW - 30 * 3600000) })]);
  await run(e2, fakeFetch(routes));
  const r = (await getJSON(e2, "ig_results", []))[0];
  assert.equal(r.status, "missed"); assert.match(r.error, /nope/);
});

test("test_fix2_B_one_reel_per_slot_across_ticks_and_formats", async () => {
  // same tick, different string formats of one instant
  const e = mk();
  await put(e, "ig_plan", [entry({ slot_utc: "2026-11-22T09:50:00Z" }), entry({ container_id: "c9", clip: "clipB", title: "B", slot_utc: "2026-11-22T09:50:00.000Z" })]);
  const f = fakeFetch(igRoutes()); const sent = await run(e, f);
  assert.equal(publishCalls(f).length, 1);
  assert.ok(sent.some((t) => t.includes("Reel skipped: slot already used")));
  assert.ok(!sent.some((t) => t.includes("laptop was off")));
  // later tick: published entry dropped by sync, duplicate re-prepared -> still never published
  const e2 = mk();
  await put(e2, "ig_done", [{ container_id: "cA", clip: "A", slot_utc: "2026-11-22T09:50:00Z", at: iso(NOW) }]);
  await put(e2, "ig_plan", [entry({ container_id: "cB", clip: "B", slot_utc: "2026-11-22T09:50:00.000Z" })]);
  const f2 = fakeFetch(igRoutes()); await run(e2, f2);
  assert.equal(publishCalls(f2).length, 0);
  assert.equal((await getJSON(e2, "ig_results", []))[0].status, "missed");
  // duplicates beyond MAX_DUE are still marked immediately
  const e3 = mk();
  await put(e3, "ig_plan", [entry({ container_id: "p1", clip: "p1" }), entry({ container_id: "p2", clip: "p2" }), entry({ container_id: "p3", clip: "p3" })]);
  await run(e3, fakeFetch(igRoutes()));
  assert.equal((await getJSON(e3, "ig_results", [])).filter((r) => r.status === "missed").length, 2);
});

test("test_fix2_C_held_retry_hourly_and_failures_to_back", async () => {
  const e = mk();
  const mkh = (id) => ({ video_id: id, clip: id, publish_at: iso(NOW.getTime() + 5 * 3600000) });
  await put(e, "held", ["b1", "b2", "b3", "b4", "g1"].map(mkh));
  const f = fakeFetch([["oauth2", { access_token: "a" }], ["/videos?part=status", (u, b) => b.id.startsWith("b") ? { _raw: "x", _status: 500 } : {}]]);
  await run(e, f);
  let held = await getJSON(e, "held", []);
  assert.deepEqual(held.map((h) => h.video_id), ["g1", "b1", "b2", "b3", "b4"]); // untried g1 first
  const attempts = () => f.calls.filter((c) => c.url.includes("/videos?part=status")).length;
  const n = attempts();
  await run(e, f, new Date(NOW.getTime() + 30 * 60000));
  assert.equal(attempts(), n + 1); // only g1 was untried; failed ones wait an hour
  await run(e, f, new Date(NOW.getTime() + 31 * 60000));
  assert.equal(attempts(), n + 1);
  await run(e, f, new Date(NOW.getTime() + 61 * 60000));
  assert.equal(attempts(), n + 1 + 4);
});

test("test_fix2_D_queue_survives_bad_slot_and_summary_ready_excludes_it", async () => {
  const { dispatch } = await import("../src/commands.js");
  const e = mk();
  await put(e, "ig_plan", [entry({ slot_utc: "bad", title: "Broken" }), entry({ container_id: "g", slot_utc: "2026-11-23T10:00:00Z", title: "Good" })]);
  const out = await dispatch(e, "queue", "", NOW, {});
  assert.match(out, /Good/); assert.match(out, /invalid time - Broken/);
  const s = await run(e, fakeFetch(), new Date("2026-11-22T15:30:00Z"));
  assert.ok(s.some((t) => /Reels ready: 1/.test(t)));
});
