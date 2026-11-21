export function fakeKV() {
  const m = new Map();
  return {
    m, writes: 0,
    async get(k) { return m.has(k) ? m.get(k) : null; },
    async put(k, v) { this.writes++; m.set(k, String(v)); },
    async delete(k) { m.delete(k); },
  };
}

// routes: [[string|RegExp, (url, init) => body]]; records every call in .calls
export function fakeFetch(routes = []) {
  const f = async (url, init = {}) => {
    const body = init.body ? JSON.parse(init.body) : undefined;
    f.calls.push({ url: String(url), body });
    for (const [m, h] of routes) {
      if (typeof m === "string" ? String(url).includes(m) : m.test(String(url))) {
        const out = typeof h === "function" ? h(String(url), body) : h;
        if (out && out._raw !== undefined) return new Response(out._raw, { status: out._status || 200 });
        return new Response(JSON.stringify(out ?? { ok: true }), { status: 200 });
      }
    }
    return new Response(JSON.stringify({ ok: true }), { status: 200 });
  };
  f.calls = [];
  f.sent = () => f.calls.filter((c) => c.url.includes("/sendMessage")).map((c) => c.body.text);
  return f;
}

export function env(overrides = {}) {
  return { KV: fakeKV(), TELEGRAM_TOKEN: "tok", WEBHOOK_SECRET: "wh", LAPTOP_SECRET: "lap", PAIR_CODE: "pair123", ...overrides };
}
