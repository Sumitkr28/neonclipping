import { KEYS, getJSON, putIfChanged } from "./store.js";
import * as youtubeMod from "./youtube.js";
import * as instagramMod from "./instagram.js";
import * as geminiMod from "./gemini.js";

const DAY = 86400000;
const defaults = { youtube: youtubeMod, instagram: instagramMod, gemini: geminiMod };

// built once: creating Intl formatters (toLocaleString makes one per call) is expensive (10 ms CPU limit)
const IST_DAY = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Kolkata" });
const IST_TIME = new Intl.DateTimeFormat("en-GB", { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hour12: false });
const NUM = new Intl.NumberFormat("en-US");
const istDay = (d) => IST_DAY.format(new Date(d));
const istTime = (iso) => IST_TIME.format(new Date(iso));
const n = (x) => NUM.format(x || 0);
const postedAt = (p) => [p.youtube_at, p.instagram_at, p.facebook_at].filter(Boolean).sort()[0];
const ytLink = (id) => `https://youtube.com/shorts/${id}`;
const money = (x) => `$${x.toFixed(2)}`;

// KV views:<IST day> = { "<clip>": {youtube: number|null, instagram: number|null, facebook: number|null} } (cumulative views that day).
// Newest known value per clip from the last 8 daily snapshots.
export async function latestViews(env, now) {
  const out = {};
  for (let i = 7; i >= 0; i--) Object.assign(out, await getJSON(env, KEYS.views(istDay(now - i * DAY)), {}));
  return out;
}

const total = (p) => (p.yt || 0) + (p.ig || 0) + (p.fb || 0);
const recent = (posts, now, ms) => posts.filter((p) => { const t = postedAt(p); return t && now - new Date(t) <= ms; });

async function load(env, now) {
  const snap = await getJSON(env, KEYS.snapshot, {});
  const views = await latestViews(env, now);
  const posts = (snap.posts || []).map((p) => ({ ...p, yt: views[p.clip]?.youtube ?? null, ig: views[p.clip]?.instagram ?? null,
    fb: views[p.clip]?.facebook ?? null, igDenied: !!views[p.clip]?.ig_denied }));
  return { snap, posts, campaigns: snap.campaigns || [] };
}

function payout(p, c) {
  let sum = 0;
  for (const plat of c.platforms || []) {
    const v = (plat === "youtube" ? p.yt : plat === "instagram" ? p.ig : plat === "facebook" ? p.fb : 0) || 0;
    if (v >= (c.min_views || 0)) sum += Math.min(v / 1000 * (c.rate_per_1k || 0), c.max_payout ?? Infinity);
  }
  return sum;
}

function earn(posts, campaigns) {
  const rows = [];
  for (const p of posts) {
    const c = campaigns.find((x) => x.name === p.campaign);
    if (c) rows.push({ p, c, amount: payout(p, c) });
  }
  return { rows, total: rows.reduce((s, r) => s + r.amount, 0) };
}

const NO_CAMPAIGNS = "No campaigns set up, so no earnings estimate.\nAttach a clip to a campaign with /add <url> <campaign>, and define campaigns (rate per 1K views, min views, max payout, platforms) in the autopost config on the laptop.";

const IG_LIVE_MAX = 10;  // live Instagram lookups per /views (one API call each; Workers allow 50 subrequests)

// Facebook posting can be switched off on the laptop (facebook_enabled): then it is hidden everywhere
export const fbOn = (snap) => !(snap && snap.facebook && snap.facebook.enabled === false);

const brief = (t) => { const s = String(t || "").replace(/\s*#\S+/g, "").trim(); return s.length > 40 ? `${s.slice(0, 39)}…` : s; };

// One line per published video, grouped per YouTube channel, then Instagram (user: "YouTube <channel>: video 1 - x views,
// video 2 - y views; then SnipX ...; Instagram: reel 1 - x views ..."). Posts carry yt / ig / fb view counts.
// user: only today's and yesterday's videos (India days), not the whole week
export const twoDays = (now) => { const d = new Set([istDay(now), istDay(now - DAY)]); return (at) => !!at && d.has(istDay(at)); };

export function perVideo(posts, now, fb = false, max = 8, keep = () => true, ig = true) {
  const out = (at) => (!at || new Date(at) <= now) && keep(at);  // scheduled (not public yet) or older: left out
  const newest = (k) => (a, b) => String(b[k] || "").localeCompare(String(a[k] || ""));
  const block = (head, list, k) => [`${head}: ${n(list.reduce((s, p) => s + (p[k] || 0), 0))} views`,
    ...list.slice(0, max).map((p, i) => `${i + 1}. ${brief(p.title || p.clip)} - ${n(p[k])} views`)];
  const yt = posts.filter((p) => p.youtube_id && out(p.youtube_at)).sort(newest("youtube_at"));
  const chans = [...new Set(yt.map((p) => p.channel || ""))];
  const lines = (chans.length ? chans : [""]).flatMap((c) =>
    block(`📺 YouTube${c ? ` · ${c}` : ""}`, yt.filter((p) => (p.channel || "") === c), "yt"));
  if (ig) lines.push(...block("📸 Instagram", posts.filter((p) => p.instagram_id && out(p.instagram_at)).sort(newest("instagram_at")), "ig"));
  if (fb) lines.push(...block("📘 Facebook", posts.filter((p) => p.facebook_id && out(p.facebook_at)).sort(newest("facebook_at")), "fb"));
  return lines;
}

// SnipX gaming + Instagram posting is off (user, 11 Dec): the bot talks only about Mythology and AI Maker.
// The SnipX parts stay in the code for when it is switched on again (config youtube_enabled / instagram_enabled).
export const snipxOff = (snap) => snap.snipx_on === false;

// the AI Maker story channel as the laptop last read it (every 2 h)
export function storyLines(s, now) {
  const out = [`🎬 AI Maker: ${n(s.subs)} subscribers · ${n(s.views)} views`];
  for (const v of s.videos || []) {
    const at = v.publish_at && new Date(v.publish_at);
    out.push(at && at > now ? `• ${v.name}: goes public ${istDay(at).slice(5)} ${istTime(at)} IST` : `• ${v.name}: ${n(v.views)} views`);
  }
  if (s.waiting && s.waiting.length) out.push(`⏳ Waiting for your /schedule: ${s.waiting.join(", ")}`);
  if (s.limit_until) out.push(`⏳ The next story video waits for the Gemini limit (looks again ${istTime(s.limit_until)} IST)`);
  return out;
}

// AI Maker videos that went public today (India day), with their views: the daily summary (user, 21 Dec)
export function todayStoryLines(s, now) {
  const day = istDay(now);
  // YouTube drops publishAt once a video is public (22 Dec): then its real publish time is `published`
  const vids = ((s && s.videos) || []).filter((v) => { const t = v.publish_at || v.published; return t && new Date(t) <= now && istDay(new Date(t)) === day; });
  if (!vids.length) return [];
  return [`🎬 AI Maker: ${n(vids.reduce((t, v) => t + (v.views || 0), 0))} views`, ...vids.map((v, i) => `${i + 1}. ${brief(v.name)} - ${n(v.views)} views`)];
}

export const COMMANDS = {
  async views(env, args, now, deps = defaults) {
    const { snap, posts } = await load(env, now);
    const keep = twoDays(now);
    const off = snipxOff(snap);
    const week = posts.filter((p) => (!off || p.job === "mythology") && [p.youtube_at, p.instagram_at, p.facebook_at].some(keep));
    // live numbers on every /views (user: not the day's saved snapshot)
    const yts = week.filter((p) => p.youtube_id);
    if (yts.length) {
      try {
        const stats = await deps.youtube.statistics(env, yts.map((p) => p.youtube_id));
        for (const p of yts) if (stats[p.youtube_id] != null) p.yt = stats[p.youtube_id];
      } catch { /* keep the saved numbers */ }
    }
    for (const p of week.filter((x) => x.instagram_id).slice(0, IG_LIVE_MAX)) {
      try { const v = await deps.instagram.insightsViews(env, p.instagram_id); if (v != null) p.ig = v; } catch { /* keep the saved number */ }
    }
    const out = ["👀 Views (live), today and yesterday", ...(off && !week.length ? [] : perVideo(week, now, !off && fbOn(snap), 8, keep, !off))];
    if (off && snap.story) out.push("", ...storyLines(snap.story, now));
    // only when Meta actually refused the insights call (not on day one, before any views snapshot)
    const ig = week.filter((p) => p.instagram_id);
    if (ig.length && ig.every((p) => p.ig == null) && ig.some((p) => p.igDenied)) out.push("Instagram views need reconnecting with insights permission");
    if (!posts.length && !off) out.push("No posts yet.");
    return out.join("\n");
  },

  async top(env, args, now) {
    const span = /24h/i.test(args) ? 1 : 7;
    const { snap, posts } = await load(env, now);
    const best = recent(posts, now, span * DAY).sort((a, b) => total(b) - total(a)).slice(0, 5);
    const label = span === 1 ? "24h" : "7 days";
    if (!best.length) return `No posts in the last ${label}.`;
    return [`Top clips, last ${label}`, ...best.map((p, i) =>
      [`${i + 1}. ${p.title || p.clip} - ${n(total(p))} views`,
        `   YouTube ${n(p.yt)}${p.youtube_id ? ` ${ytLink(p.youtube_id)}` : ""}`,
        `   Instagram ${n(p.ig)}${p.instagram_link ? ` ${p.instagram_link}` : ""}`,
        ...(fbOn(snap) ? [`   Facebook ${n(p.fb)}`] : [])].join("\n"))].join("\n");
  },

  async report(env, args, now) {
    const { snap, posts, campaigns } = await load(env, now);
    const wk = recent(posts, now, 7 * DAY);
    const out = ["Report, last 7 days", "", "Views per day (gain):"];
    const sums = [];
    for (let i = 7; i >= 0; i--) {
      const day = istDay(now - i * DAY);
      const d = await getJSON(env, KEYS.views(day), null);
      if (d) sums.push([day, Object.values(d).reduce((s, v) => s + (v.youtube || 0) + (v.instagram || 0) + (v.facebook || 0), 0)]);
    }
    if (sums.length < 2) out.push("not enough snapshots yet");
    else for (let i = 1; i < sums.length; i++) out.push(`${sums[i][0].slice(5)}: +${n(Math.max(0, sums[i][1] - sums[i - 1][1]))}`);

    const slots = {};
    for (const p of wk) for (const [at, v] of [[p.youtube_at, p.yt], [p.instagram_at, p.ig], [p.facebook_at, p.fb]]) {
      if (at && v != null) (slots[istTime(at)] ||= []).push(v);
    }
    const avg = Object.entries(slots).map(([t, a]) => [t, a.reduce((s, x) => s + x, 0) / a.length, a.length]).sort((a, b) => b[1] - a[1]);
    out.push("", "Average views by slot (IST):");
    if (!avg.length) out.push("no data yet");
    else { avg.forEach(([t, v, c]) => out.push(`${t}: ${n(Math.round(v))} (${c} posts)`)); out.push(`Best slot: ${avg[0][0]} IST`); }

    const ranked = [...wk].sort((a, b) => total(b) - total(a));
    if (ranked.length) {
      const w = ranked[ranked.length - 1];
      out.push("", `Best: ${ranked[0].title || ranked[0].clip} (${n(total(ranked[0]))})`, `Worst: ${w.title || w.clip} (${n(total(w))})`);
    }

    const skipped = (snap.jobs || []).flatMap((j) => j.clips || []).filter((c) => c.state === "skipped");
    const reasons = {};
    for (const c of skipped) { const r = c.reason || "no reason"; reasons[r] = (reasons[r] || 0) + 1; }
    const top = Object.entries(reasons).sort((a, b) => b[1] - a[1]).slice(0, 3).map(([r, k]) => `${r} (${k})`);
    out.push("", `Posted ${wk.length}, skipped ${skipped.length}${top.length ? `: ${top.join(", ")}` : ""}`);
    out.push(campaigns.length ? `Earnings estimate: ${money(earn(wk, campaigns).total)}` : "Earnings estimate: no campaigns set");
    return out.join("\n");
  },

  async earnings(env, args, now) {
    const { posts, campaigns } = await load(env, now);
    if (!campaigns.length) return NO_CAMPAIGNS;
    const e = earn(posts, campaigns);
    return ["Earnings (estimate only)",
      ...(e.rows.length ? e.rows.map((r) => `${r.p.title || r.p.clip} [${r.c.name}]: ${money(r.amount)}`) : ["No posts are attached to a campaign yet."]),
      `Total estimate: ${money(e.total)}`].join("\n");
  },

  async ask(env, args, now, deps = defaults) {
    const q = (args || "").trim();
    if (!q) return "Usage: /ask <question>";
    const { posts, campaigns } = await load(env, now);
    // explicit allow-list of fields: nothing from env can reach the prompt
    const rows = posts.map((p) => ({ title: p.title, campaign: p.campaign, youtube_at: p.youtube_at, instagram_at: p.instagram_at, youtube_views: p.yt, instagram_views: p.ig, facebook_at: p.facebook_at, facebook_views: p.fb }));
    let ctx;
    while ((ctx = JSON.stringify({ now: now.toISOString(), posts: rows, campaigns })).length > 30000 && rows.length) rows.pop();
    return deps.gemini.answer(env, q, ctx);
  },

  async trending(env, args, now, deps = defaults) {
    let c = await getJSON(env, KEYS.trending, null);
    if (!c || now - new Date(c.at) >= 6 * 3600000) {
      // action videos of 4-20 min: long let's-plays are mostly walking, so their clips were boring (user, 24 Nov)
      const items = await deps.youtube.searchTrending(env, "GTA 6 funny moments|fails|chase|crazy", new Date(now - 2 * DAY).toISOString());
      c = { at: now.toISOString(), items: [...items].sort((a, b) => b.views - a.views).slice(0, 8) };
      await putIfChanged(env, KEYS.trending, c);
    }
    if (!c.items.length) return "Nothing trending found.";
    return ["🔥 Action GTA 6 videos, last 2 days (good to clip)", ...c.items.map((v, i) => `${i + 1}. ${v.title} - ${v.channel} - ${n(v.views)} views\n   ${ytLink(v.id)}`),
      "Send one with /add <link>. Short action videos make better clips than 1-hour let's-plays."].join("\n");
  },

  async clips(env, args) {
    const snap = await getJSON(env, KEYS.snapshot, {});
    const jobs = snap.jobs || [];
    const key = (args || "").trim();
    if (!key) return jobs.length ? ["Jobs (use /clips <job>)", ...jobs.map((j) => `${j.job} - ${j.title || ""} (${(j.clips || []).length} clips)`)].join("\n") : "No jobs.";
    const j = jobs.find((x) => x.job === key) || jobs.find((x) => x.job.startsWith(key));
    if (!j) return `No job matching ${key}`;
    return [`${j.title || j.job}${j.approved ? "" : " (not approved)"}`, ...(j.clips || []).map((c) =>
      `${c.state} - ${c.title || c.clip}${c.viral != null ? ` (viral ${c.viral})` : ""}${c.reason ? ` - ${c.reason}` : ""} [${String(c.clip || "").slice(0, 8)}]`),
    "Skip one with /skip <id in brackets>"].join("\n");
  },
};
