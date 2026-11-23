import test from "node:test";
import assert from "node:assert/strict";
import { env, fakeFetch } from "./helpers.js";
import { COMMANDS } from "../src/analysis.js";
import { answer } from "../src/gemini.js";

const now = new Date("2026-11-22T10:00:00Z");
const noYt = { youtube: { statistics: async () => ({}) } };

async function seed(e, { posts = [], campaigns = [], jobs = [], views = {} } = {}) {
  await e.KV.put("snapshot", JSON.stringify({ posts, campaigns, jobs }));
  await e.KV.put("views:2026-11-22", JSON.stringify(views));
}
const post = (clip, extra = {}) => ({ clip, title: clip, campaign: "C", youtube_id: `yt_${clip}`, youtube_at: "2026-11-21T13:00:00Z", ...extra });

test("test_earnings_rules", async () => {
  const e = env();
  const c = { name: "C", rate_per_1k: 2, min_views: 1000, max_payout: 10, platforms: ["youtube"] };
  await seed(e, {
    campaigns: [c],
    posts: [post("low"), post("mid"), post("big"), post("igonly", { instagram_id: "i" })],
    views: { low: { youtube: 999 }, mid: { youtube: 3000 }, big: { youtube: 100000 }, igonly: { youtube: 0, instagram: 50000 } },
  });
  const out = await COMMANDS.earnings(e, "", now);
  assert.match(out, /estimate/i);
  assert.match(out, /low \[C\]: \$0\.00/);
  assert.match(out, /mid \[C\]: \$6\.00/);
  assert.match(out, /big \[C\]: \$10\.00/);   // capped
  assert.match(out, /igonly \[C\]: \$0\.00/); // instagram not listed
  assert.match(out, /Total estimate: \$16\.00/);
});

test("earnings without campaigns explains setup", async () => {
  const out = await COMMANDS.earnings(env(), "", now);
  assert.match(out, /add <url> <campaign>/);
});

test("test_report_best_slot", async () => {
  const e = env();
  await seed(e, {
    posts: [post("a", { youtube_at: "2026-11-21T13:00:00Z" }), post("b", { youtube_at: "2026-11-21T13:00:00Z" }), post("c", { youtube_at: "2026-11-20T16:00:00Z" })],
    views: { a: { youtube: 100 }, b: { youtube: 300 }, c: { youtube: 50 } },
    jobs: [{ job: "j", clips: [{ clip: "s", state: "skipped", reason: "too short" }, { clip: "t", state: "skipped", reason: "too short" }] }],
  });
  const out = await COMMANDS.report(e, "", now);
  assert.match(out, /Best slot: 18:30 IST/);
  assert.match(out, /Best: b/);
  assert.match(out, /Worst: c/);
  assert.match(out, /Posted 3, skipped 2: too short \(2\)/);
});

test("test_top_ordering", async () => {
  const e = env();
  const posts = ["a", "b", "c", "d", "e", "f"].map((c) => post(c, { instagram_link: `https://ig/${c}` }));
  const views = { a: { youtube: 10, instagram: 5 }, b: { youtube: 500 }, c: { youtube: 100, instagram: 900 }, d: { youtube: 1 }, e: { youtube: 2 }, f: { youtube: 3 } };
  await seed(e, { posts, views });
  const out = await COMMANDS.top(e, "7d", now);
  const order = [...out.matchAll(/^\d\. (\w)/gm)].map((m) => m[1]);
  assert.deepEqual(order, ["c", "b", "a", "f", "e"]);
  assert.match(out, /youtube\.com\/shorts\/yt_c/);
  assert.match(out, /https:\/\/ig\/c/);
  assert.match(await COMMANDS.top(e, "24h", now), /^1. c/m);
});

test("test_trending_cached_6h", async () => {
  const e = env();
  let calls = 0;
  const deps = { youtube: { searchTrending: async () => { calls++; return [{ id: "x", title: "T1", channel: "Ch", views: 5 }, { id: "y", title: "T2", channel: "Ch", views: 50 }]; } } };
  const a = await COMMANDS.trending(e, "", now, deps);
  assert.ok(a.indexOf("T2") < a.indexOf("T1"));
  await COMMANDS.trending(e, "", new Date(now.getTime() + 5 * 3600000), deps);
  assert.equal(calls, 1);
  await COMMANDS.trending(e, "", new Date(now.getTime() + 7 * 3600000), deps);
  assert.equal(calls, 2);
});

test("test_ask_uses_fallback_and_never_includes_secrets", async () => {
  const e = env({ GEMINI_KEY: "SECRETGEMKEY", GEMINI_MODELS: "m1,m2,m3" });
  await seed(e, { posts: [post("a")], views: { a: { youtube: 7 } } });
  const f = async (url, init) => {
    f.calls.push({ url, init });
    if (url.includes("/m1:")) return new Response(JSON.stringify({ error: { status: "UNAVAILABLE" } }), { status: 503 });
    if (url.includes("/m2:")) return new Response(JSON.stringify({ error: { status: "RESOURCE_EXHAUSTED" } }), { status: 429 });
    return new Response(JSON.stringify({ candidates: [{ content: { parts: [{ text: "Hello " }, { text: "world" }] } }] }), { status: 200 });
  };
  f.calls = [];
  const real = globalThis.fetch;
  globalThis.fetch = f;
  try {
    const out = await COMMANDS.ask(e, "how many views?", now);
    assert.equal(out, "Hello world");
  } finally { globalThis.fetch = real; }
  assert.equal(f.calls.length, 3);
  assert.equal(f.calls[2].init.headers["x-goog-api-key"], "SECRETGEMKEY");
  for (const c of f.calls) for (const s of ["SECRETGEMKEY", "tok", "lap", "pair123", "wh"]) if (s.length > 3) assert.ok(!String(c.init.body).includes(s), s);
  const sent = JSON.parse(f.calls[0].init.body).contents[0].parts[0].text;
  assert.match(sent, /"youtube_views":7/);
  assert.match(sent, /never claim/i);
});

test("ask context capped at 30KB and gemini without key", async () => {
  const e = env();
  const posts = Array.from({ length: 800 }, (_, i) => post(`clip${i}`, { title: "x".repeat(60) }));
  await seed(e, { posts });
  let ctx;
  await COMMANDS.ask(e, "q", now, { gemini: { answer: async (_e, _q, c) => { ctx = c; return "ok"; } } });
  assert.ok(ctx.length <= 30000);
  assert.equal(await answer(env(), "q", "{}"), "Gemini not connected");
});

test("test_clips_lists_states", async () => {
  const e = env();
  await seed(e, { jobs: [{ job: "job123", title: "Vid", approved: true, clips: [
    { clip: "c1", title: "One", viral: 74, state: "posted" }, { clip: "c2", title: "Two", viral: 50, state: "skipped", reason: "dull" }] }] });
  const out = await COMMANDS.clips(e, "job1", now);
  assert.match(out, /posted - One \(viral 74\)/);
  assert.match(out, /skipped - Two \(viral 50\) - dull/);
  assert.match(await COMMANDS.clips(e, "nope", now), /No job matching/);
});

test("test_views_without_ig_permission_says_so", async () => {
  const e = env();
  await seed(e, { posts: [post("a", { instagram_id: "m1", instagram_at: "2026-11-21T13:00:00Z" })], views: { a: { youtube: 10, instagram: null, ig_denied: true } } });
  const out = await COMMANDS.views(e, "", now, { youtube: { statistics: async () => ({ yt_a: 42 }) } });
  assert.match(out, /Instagram views need reconnecting with insights permission/);
  assert.match(out, /YouTube: 0 views on today's clips · 42 over the last 7 days/);
  // go-live day: no views snapshot yet, or numbers simply not in: no false alarm
  await seed(e, { posts: [post("a", { instagram_id: "m1", instagram_at: "2026-11-21T13:00:00Z" })], views: {} });
  assert.doesNotMatch(await COMMANDS.views(e, "", now, noYt), /reconnecting/);
  await seed(e, { posts: [post("a", { instagram_id: "m1", instagram_at: "2026-11-21T13:00:00Z" })], views: { a: { youtube: 1, instagram: null } } });
  assert.doesNotMatch(await COMMANDS.views(e, "", now, noYt), /reconnecting/);
});
