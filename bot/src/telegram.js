import { KEYS, getJSON, putIfChanged } from "./store.js";
import { dispatch } from "./commands.js";

const SECRETS = ["TELEGRAM_TOKEN", "WEBHOOK_SECRET", "LAPTOP_SECRET", "PAIR_CODE", "IG_TOKEN", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN", "GEMINI_KEY"];

export function redact(env, text) {
  let t = String(text);
  for (const k of SECRETS) if (env[k] && String(env[k]).length > 3) t = t.split(String(env[k])).join("***");
  return t;
}

export function safeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || !a || !b) return false;
  let d = a.length ^ b.length;
  for (let i = 0; i < Math.max(a.length, b.length); i++) d |= (a.charCodeAt(i) || 0) ^ (b.charCodeAt(i) || 0);
  return d === 0;
}

function split(text, max = 4000) {
  const parts = [];
  let rest = String(text);
  while (rest.length > max) {
    let cut = rest.lastIndexOf("\n", max);
    if (cut <= 0) { cut = max; parts.push(rest.slice(0, cut)); rest = rest.slice(cut); }
    else { parts.push(rest.slice(0, cut)); rest = rest.slice(cut + 1); } // drop the newline we split on
  }
  parts.push(rest);
  return parts;
}

// `chat` skips the KV read (pairing: KV may not show the new chat_id yet). Every text is redacted.
export async function send(env, text, chat = null) {
  if (chat == null) chat = await getJSON(env, KEYS.chat_id, null);
  if (chat == null || !env.TELEGRAM_TOKEN || !String(text).trim()) return;
  for (const part of split(redact(env, text))) {
    try {
      const r = await fetch(`https://api.telegram.org/bot${env.TELEGRAM_TOKEN}/sendMessage`, {
        method: "POST", headers: { "content-type": "application/json" },
        // no big preview card of the first link (user, 29 Nov: it looked like the wrong video was being made)
        body: JSON.stringify({ chat_id: chat, text: part, link_preview_options: { is_disabled: true } }),
      });
      if (!r.ok) console.log("telegram send failed", r.status);
    } catch { console.log("telegram send error"); }
  }
}

export async function handleUpdate(env, update, now) {
  const m = update && update.message;
  if (!m || typeof m.text !== "string" || !m.chat) return;
  const paired = await getJSON(env, KEYS.chat_id, null);
  const m2 = /^\/(\w+)(?:@\w+)?(?:\s+([\s\S]*))?$/.exec(m.text.trim());
  if (paired == null) {
    // one-time pairing: only /start <PAIR_CODE>; everything else ignored silently
    if (m2 && m2[1] === "start" && safeEqual((m2[2] || "").trim(), env.PAIR_CODE)) {
      await putIfChanged(env, KEYS.chat_id, m.chat.id);
      await send(env, "✅ Paired. Send /help to see what I can do.", m.chat.id);
    }
    return;
  }
  if (m.chat.id !== paired) return;
  const name = m2 ? m2[1].toLowerCase() : "now"; // user: any plain message ("what are you doing?") gets what I'm doing
  let reply;
  try { reply = await dispatch(env, name, m2 ? (m2[2] || "").trim() : "", now); }
  catch (e) { reply = `⚠️ /${name} failed: ${redact(env, e && e.message || e).slice(0, 200)}`; }
  await send(env, m2 ? reply : `${reply}\n\n/help for all commands`, paired);
}
