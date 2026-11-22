const RETRY_STATUS = new Set([404, 429, 500, 503]);
const RETRY_CODES = new Set(["UNAVAILABLE", "RESOURCE_EXHAUSTED"]);
export const TOTAL_MS = 25000;

const PROMPT = "You are the analytics assistant of a clip-posting bot. Answer ONLY from the DATA below, plainly and briefly (plain text, no markdown). " +
  "If the data does not contain the answer, say so. Never claim that any action was taken or will be taken; you can only describe the data.";

export async function answer(env, question, context) {
  if (!env.GEMINI_KEY) return "Gemini not connected";
  const models = (env.GEMINI_MODELS || "").split(",").map((s) => s.trim()).filter(Boolean);
  const body = JSON.stringify({ contents: [{ parts: [{ text: `${PROMPT}\n\nDATA:\n${context}\n\nQUESTION: ${question}` }] }] });
  const deadline = Date.now() + TOTAL_MS; // all models together: the reply must fit the request's waitUntil time
  for (const model of models) {
    const left = deadline - Date.now();
    if (left <= 0) break;
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), left);
    try {
      const r = await fetch(`https://generativelanguage.googleapis.com/v1beta/models/${model}:generateContent`, {
        method: "POST", signal: ctl.signal, body,
        headers: { "x-goog-api-key": env.GEMINI_KEY, "content-type": "application/json" },
      });
      const j = await r.json().catch(() => ({}));
      if (RETRY_STATUS.has(r.status) || RETRY_CODES.has(j.error?.status)) continue;
      if (!r.ok) return "Gemini error, try again later";
      const text = (j.candidates?.[0]?.content?.parts || []).map((p) => p.text || "").join("").trim();
      if (text) return text;
    } catch { /* timeout or network error: next model */ } finally { clearTimeout(timer); }
  }
  return "Gemini is busy right now, try again in a few minutes";
}
