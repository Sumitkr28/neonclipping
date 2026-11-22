"""Gemini wrapper for autopost: one request writes the titles and hooks for a whole job (stdlib only)."""
import json
import urllib.error
import urllib.request
from pathlib import Path

MODELS_DEFAULT = ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"]
ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
SPOKEN_CAP = 1500
REQUEST_TIMEOUT = 45
_STR = {"type": "STRING"}
RESPONSE_SCHEMA = {"type": "OBJECT", "required": ["clips"], "properties": {"clips": {
    "type": "ARRAY", "items": {"type": "OBJECT", "required": ["id", "title", "hook"],
                               "properties": {"id": _STR, "title": _STR, "hook": _STR, "description": _STR,
                                              "extra_hashtags": {"type": "ARRAY", "items": _STR}}}}}}
FALL_THROUGH_CODES = {404, 429, 500, 503}  # 404: retired model id
FALL_THROUGH_STATUS = {"UNAVAILABLE", "RESOURCE_EXHAUSTED"}
KEY_REJECTED = "Gemini key rejected: save a valid key in data\\autopost\\gemini_key.txt"


class GeminiError(Exception):
    def __init__(self, message, transient=False):
        super().__init__(message)
        self.transient = transient


def _default_http(req):
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as r:
        return r.read()


def load_key(home: Path) -> str | None:
    try:
        return (Path(home) / "gemini_key.txt").read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _prompt(video_title: str, clips, banned, topic="GTA 6", pool=()) -> str:
    parts = [f'Source video: "{video_title}"', "Clips (id and what is said in each):"]
    parts += [f'- id {cid}: "{text[:SPOKEN_CAP]}"' for cid, text in clips]
    return "\n".join([
        f"You write metadata for {topic} gaming Shorts/Reels aimed at a US audience.",
        f"Data from this week's top {topic} Shorts (median 5.9M views): every title contains '{topic}'; "
        "titles are short (~40 chars); ~40% use one emotional emoji (😭😂😱💀🔥); "
        "top performers are reactions, POV, questions, surprising moments.",
        *parts,
        "Rules:",
        "- English only.",
        f"- title: MUST contain '{topic}', max 45 chars, punchy hook, at most 1 emoji, true to the clip "
        "(no fake claims), no generic bait.",
        "- hook: line 1 of the description, max 90 chars, one real detail from the clip.",
        "- description: line 2, one line, max 150 chars, a short call to action with a question.",
        "- extra_hashtags: exactly 2, chosen ONLY from this proven list: " + " ".join(f"#{t}" for t in pool),
        "- Use only facts from that clip's transcript. Never invent anything.",
        "- Never use generic bait. Never use any of these: " + "; ".join(f'"{b}"' for b in banned),
        'Reply with JSON only: {"clips":[{"id":"...","title":"...","hook":"...","description":"...",'
        '"extra_hashtags":["tag","tag"]}]}, one entry per clip id.',
    ])


def _error_of(raw: bytes):
    try:
        e = json.loads(raw)["error"]
        return e.get("code"), e.get("status"), str(e.get("message", ""))
    except (ValueError, KeyError, TypeError, AttributeError):
        return None, None, ""


def _ask(http, key, model, prompt) -> dict:
    """One model's parsed answer, or GeminiError(transient=True) when the next model should be tried."""
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.7,
                                 "responseSchema": RESPONSE_SCHEMA}}
    req = urllib.request.Request(
        ENDPOINT.format(model=model), data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "x-goog-api-key": key})
    try:
        raw = (http or _default_http)(req)
    except urllib.error.HTTPError as e:
        raw = e.read()
        code, status, msg = _error_of(raw)
        code = code or e.code
        if code in FALL_THROUGH_CODES or status in FALL_THROUGH_STATUS:
            raise GeminiError(f"{model}: HTTP {code} {status or ''}".strip(), transient=True) from None
        if code in (400, 401, 403):
            raise GeminiError(KEY_REJECTED) from None
        raise GeminiError(f"Gemini HTTP {code}: {msg[:200]}") from None
    except OSError as e:  # URLError is an OSError
        raise GeminiError(f"Gemini network error: {getattr(e, 'reason', e)}", transient=True) from None
    try:
        out = json.loads(raw)
    except ValueError:
        raise GeminiError(f"{model}: unreadable reply", transient=True) from None
    if isinstance(out, dict) and "error" in out:
        code, status, msg = _error_of(raw)
        if code in FALL_THROUGH_CODES or status in FALL_THROUGH_STATUS:
            raise GeminiError(f"{model}: {code} {status}", transient=True)
        if code in (400, 401, 403):
            raise GeminiError(KEY_REJECTED)
        raise GeminiError(f"Gemini error {code}: {msg[:200]}")
    try:
        clips = json.loads(out["candidates"][0]["content"]["parts"][0]["text"])
        if isinstance(clips, dict):  # models sometimes answer with a bare list anyway
            clips = clips["clips"]
        out = {}
        for c in clips:
            tags = c.get("extra_hashtags")
            out[str(c["id"])] = {"title": str(c["title"]), "hook": str(c["hook"]),
                                 "description": str(c.get("description") or ""),
                                 "extra_hashtags": [str(t) for t in tags] if isinstance(tags, list) else []}
        return out
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        raise GeminiError(f"{model}: reply was not the expected JSON", transient=True) from None


def write_titles(home: Path, video_title: str, clips: list[tuple[str, str]], models: list[str],
                 http=None, banned=(), topic="GTA 6", pool=()) -> tuple[dict[str, dict], str]:
    key = load_key(home)
    if not key:
        raise GeminiError("No Gemini key: save one in data\\autopost\\gemini_key.txt")
    prompt = _prompt(video_title, clips, banned, topic, pool)
    last = "no models configured"
    for model in models:
        try:
            return _ask(http, key, model, prompt), model
        except GeminiError as e:
            if not e.transient:
                raise
            last = str(e)
    raise GeminiError(f"All Gemini models failed ({last})", transient=True)
