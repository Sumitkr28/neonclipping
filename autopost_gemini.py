"""Gemini wrapper for autopost: one request writes the titles and hooks for a whole job (stdlib only)."""
import json
import time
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
                               "properties": {"id": _STR, "title": _STR, "hook": _STR, "description": _STR, "thumb": _STR,
                                              "extra_hashtags": {"type": "ARRAY", "items": _STR}}}}}}
FALL_THROUGH_CODES = {404, 429, 500, 503}  # 404: retired model id
FALL_THROUGH_STATUS = {"UNAVAILABLE", "RESOURCE_EXHAUSTED"}
KEY_REJECTED = "Gemini key rejected: save a valid key in data\\autopost\\gemini_key.txt"


class GeminiError(Exception):
    def __init__(self, message, transient=False):
        super().__init__(message)
        self.transient = transient


def _default_http(req, timeout=REQUEST_TIMEOUT):
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def load_keys(home: Path) -> list[str]:
    """Every key in gemini_key.txt, one per line (user: use any of my keys; each has its own free daily limits)."""
    try:
        return [k.strip() for k in (Path(home) / "gemini_key.txt").read_text(encoding="utf-8").splitlines() if k.strip()]
    except OSError:
        return []


def load_key(home: Path) -> str | None:
    return next(iter(load_keys(home)), None)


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
        "- A title is a hook, never a label: name the specific surprising thing in the clip (a number, object, "
        f"action or reaction) so people must watch. Label (bad): '{topic} Car Sale'. Hook shapes (good): "
        f"'He sold a stolen car for $11K in {topic} 😂', '{topic} turbulence feels TOO real 😱', "
        f"'POV: you rob a pawn shop in {topic}'. Never copy these; write about this clip.",
        "- Vary the style across the clips (question, POV, reaction, bold claim, number): no two titles may "
        "start the same way.",
        # user (2 Dec, YouTube Studio): breakout clips name the streamer ("IShowSpeed Playing GTA 6 for the First Time 😭")
        "- If the source video or its channel names the streamer (IShowSpeed, Kai Cenat, CaseOh, Peanut, xQc...), "
        "START the title with that streamer's name, e.g. 'IShowSpeed panics over alligators in GTA 6 💀'. Never "
        "name anyone who is not in the source video's title or channel.",
        "- hook: line 1 of the description, max 90 chars, one real detail from the clip.",
        "- description: line 2, one line, max 150 chars, a short call to action with a question.",
        "- thumb: the cover label, 1-3 WORDS in caps: the single most clickable thing in the clip (an object, "
        "place, stunt or reaction), true to the clip; ?! allowed; no emoji, no 'GTA 6' (the cover already says it).",
        "- extra_hashtags: exactly 2, chosen ONLY from this proven list: " + " ".join(f"#{t}" for t in pool),
        "- Use only facts from that clip's transcript. Never invent anything.",
        "- Never use generic bait. Never use any of these: " + "; ".join(f'"{b}"' for b in banned),
        "- Keep every field brand-safe: no sexual words (stripper, strip club, nude, sexy) even when the clip is in "
        "such a place; name the action instead (user: avoid age limits and flags).",
        'Reply with JSON only: {"clips":[{"id":"...","title":"...","hook":"...","description":"...","thumb":"...",'
        '"extra_hashtags":["tag","tag"]}]}, one entry per clip id.',
    ])


def _error_of(raw: bytes):
    try:
        e = json.loads(raw)["error"]
        return e.get("code"), e.get("status"), str(e.get("message", ""))
    except (ValueError, KeyError, TypeError, AttributeError):
        return None, None, ""


def _ask(http, key, model, prompt, schema=RESPONSE_SCHEMA, parse=None, timeout=REQUEST_TIMEOUT, images=(),
         media=()):
    """One model's parsed answer, or GeminiError(transient=True) when the next model should be tried.
    `media`: video parts placed before the prompt (Gemini watches them at low resolution: ~100 tokens/second)."""
    parts = [*media, {"text": prompt}] + [{"inline_data": {"mime_type": "image/jpeg", "data": b}} for b in images]
    body = {"contents": [{"parts": parts}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.7,
                                 "responseSchema": schema,
                                 **({"mediaResolution": "MEDIA_RESOLUTION_LOW"} if media else {})}}
    req = urllib.request.Request(
        ENDPOINT.format(model=model), data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "x-goog-api-key": key})
    try:
        raw = http(req) if http else _default_http(req, timeout)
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
        return (parse or _titles)(json.loads(out["candidates"][0]["content"]["parts"][0]["text"]))
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as e:  # 22 Dec: say WHY it was rejected
        raise GeminiError(f"{model}: reply rejected ({type(e).__name__}: {str(e)[:80]})", transient=True) from None


def _titles(clips) -> dict:
    if isinstance(clips, dict):  # models sometimes answer with a bare list anyway
        clips = clips["clips"]
    out = {}
    for c in clips:
        tags = c.get("extra_hashtags")
        out[str(c["id"])] = {"title": str(c["title"]), "hook": str(c["hook"]),
                             "description": str(c.get("description") or ""), "thumb": str(c.get("thumb") or ""),
                             "extra_hashtags": [str(t) for t in tags] if isinstance(tags, list) else []}
    return out


BUSY_FOR = 600  # seconds a model that failed with every key is skipped (29 Nov: 503s and timeouts for hours)


def _busy(home: Path) -> dict:
    try:
        return json.loads((home / "gemini_busy.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _run(home: Path, prompt: str, models: list[str], http=None, **ask) -> tuple:
    """(parsed answer, model): each model in turn, with each key, until one answers. A model that just failed
    with every key is skipped for BUSY_FOR by every autopost process (gemini_busy.json), unless all of them did."""
    keys = load_keys(home)
    if not keys:
        raise GeminiError("No Gemini key: save one in data\\autopost\\gemini_key.txt")
    busy = _busy(home)
    last = "no models configured"
    for model in [m for m in models if busy.get(m, 0) <= time.time()] or models:
        for key in keys:  # a key out of its daily limit (429): the next key's limit is separate
            try:
                return _ask(http, key, model, prompt, **ask), model
            except GeminiError as e:
                if not e.transient:
                    raise
                last = str(e)
        busy[model] = time.time() + BUSY_FOR
        try:
            (home / "gemini_busy.json").write_text(json.dumps(busy), encoding="utf-8")
        except OSError:
            pass
    raise GeminiError(f"All Gemini models failed ({last})", transient=True)


def write_titles(home: Path, video_title: str, clips: list[tuple[str, str]], models: list[str],
                 http=None, banned=(), topic="GTA 6", pool=()) -> tuple[dict[str, dict], str]:
    return _run(home, _prompt(video_title, clips, banned, topic, pool), models, http)


def _list_schema(name: str, fields: tuple[str, ...]) -> dict:
    item = {"type": "OBJECT", "required": list(fields), "properties": {f: _STR for f in fields}}
    return {"type": "OBJECT", "required": [name], "properties": {name: {"type": "ARRAY", "items": item}}}


MOMENTS_SCHEMA = _list_schema("moments", ("start", "end", "title", "hook"))
LINES_SCHEMA = _list_schema("lines", ("id", "en"))


def pick_moments(home: Path, video_title: str, transcript: str, count: int, min_len: int, max_len: int,
                 models: list[str], http=None, spoken: str = "") -> list[dict]:
    """The `count` most attractive moments, best first: [{'start','end','title','hook'}], times 'HH:MM:SS'.
    `transcript` is lines of '[HH:MM:SS] text'."""
    prompt = "\n".join([
        "You are a top short-form video editor (YouTube Shorts, Instagram Reels).",
        f'Video: "{video_title}"' + (f" (spoken language code: {spoken})" if spoken else "") + ".",
        "Every transcript line starts with its time [HH:MM:SS].",
        f"Pick the {count} most attractive moments to post as Shorts for a worldwide English-speaking audience, best first.",
        "A great moment hooks in the first 2 seconds (a shout, crash, surprise or funny line), makes sense on its own "
        "and has a clear payoff: a fail, reveal, joke, chase ending or big reaction.",
        f"Each moment is {min_len} to {max_len} seconds long. Start right on the strong line, no slow setup; "
        "end just after the payoff.",
        "Moments must not overlap; spread them across the whole video.",
        "Skip intros, outros, subscribe or sponsor requests, menus, loading screens and long quiet driving.",
        "The very first second must already show action or a reaction: 77% of viewers swipe away a slow start.",
        "title: short English title, max 45 chars. hook: the on-screen opening line, English, max 6 words: a curiosity "
        "hook about THIS moment that makes people stay to see the payoff (tease it, don't spoil it), true to the clip, "
        "never generic and never a lie.",
        "Use only times that appear in the transcript. Never invent times.",
        'Reply with JSON only: {"moments":[{"start":"HH:MM:SS","end":"HH:MM:SS","title":"...","hook":"..."}]}',
        "TRANSCRIPT:", transcript])
    return _run(home, prompt, models, http, schema=MOMENTS_SCHEMA, timeout=240,
                parse=lambda a: [dict(m) for m in a["moments"]])[0]


WATCH_CHUNK = 1200  # seconds of video per request: ~110k tokens at low resolution, under the free per-minute limit
_INT = {"type": "INTEGER"}
WATCH_SCHEMA = {"type": "OBJECT", "required": ["moments"], "properties": {"moments": {"type": "ARRAY", "items": {
    "type": "OBJECT", "required": ["start", "end", "title", "hook", "score"],
    "properties": {"start": _STR, "end": _STR, "title": _STR, "hook": _STR, "score": _INT}}}}}
RATE_SCHEMA = {"type": "OBJECT", "required": ["score", "why", "title_shown", "best_start", "best_end"],
               "properties": {"score": _INT, "why": _STR, "title_shown": {"type": "BOOLEAN"},
                              "best_start": _INT, "best_end": _INT}}
JUDGE = ("Judge only what is in the video: action on screen (crash, chase, fail, explosion, stunt, glitch, surprise), "
         "a real payoff, the energy of the streamer's reaction, and whether the first 2 seconds hook. "
         "Walking, driving around, menus, loading or talking while nothing happens on screen is boring.")


def _hms(s: int) -> str:
    return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}"


def watch_moments(home: Path, url: str, video_title: str, duration: float, count: int, min_len: int, max_len: int,
                  models: list[str], http=None, spoken: str = "", chunk: int = WATCH_CHUNK,
                  windows: list[tuple[int, int]] | None = None) -> list[dict]:
    """Gemini WATCHES the YouTube video (picture and sound) part by part and scores every strong moment; all of
    them, best first: [{'start','end','title','hook','score'}] (times 'HH:MM:SS' of the whole video).
    The words alone missed what happens on screen, so the old text-only picks were often boring (user).
    `windows`: watch only these (start, end) spots, the best moment of each; default: the whole video in parts.
    When Gemini stops answering part-way (the free key watches 8 h of YouTube a day), what it already found is kept."""
    found = []
    parts = windows or [(a, min(int(duration), a + chunk) if duration else a + chunk)
                        for a in range(0, max(1, int(duration)), chunk)]
    for a, b in parts:
        a, b = int(a), int(b)
        want = 1 if windows else count + 1
        prompt = "\n".join([
            "You are a top YouTube Shorts editor for gaming channels.",
            f'Watch this part of the video "{video_title}"' + (f" (spoken language code: {spoken})" if spoken else "")
            + f", from {_hms(a)} to {_hms(b)}.",
            f"Find up to {want} moment{'s' if want > 1 else ''} that would make a gamer scrolling Shorts STOP and "
            "watch to the end. " + JUDGE,
            # user (2 Dec): what YouTube Studio's Gemini says gets gaming Shorts views right now
            "Prefer what is getting views right now: unscripted NPC reactions, police chases and escapes, wildlife "
            "attacks, 'can it happen?' tests and experiments, crazy physics, crashes and fails.",
            f"Each moment is {min_len} to {max_len} seconds long, starts right on the action (the first second must "
            "already be exciting) and ends just after the payoff. Fewer moments, or none, if this part is dull.",
            "score: 1-10, honest and strict (9-10 = could go viral, 7 = good, 5 = ordinary gameplay, 3 = boring).",
            "title: short English title, max 45 chars. hook: the on-screen opening line, English, max 6 words, "
            "teasing the payoff without spoiling it, true to the clip.",
            "start/end: HH:MM:SS on the video's own timeline.",
            'Reply with JSON only: {"moments":[{"start":"HH:MM:SS","end":"HH:MM:SS","title":"...","hook":"...","score":7}]}'])
        video = {"file_data": {"file_uri": url}, "video_metadata": {"start_offset": f"{a}s", "end_offset": f"{b}s"}}
        try:
            found += _run(home, prompt, models, http, schema=WATCH_SCHEMA, timeout=300, media=[video],
                          parse=lambda r: [dict(m) for m in r["moments"]])[0]
        except GeminiError:
            if not found:
                raise
            break  # daily limit or overload part-way: keep what was already watched
    return sorted(found, key=lambda m: -int(m.get("score") or 0))


def rate_clip(home: Path, clip: Path, title: str, models: list[str], http=None) -> dict:
    """{'score': 1-10, 'why': '...'}: Gemini watches the finished Short and judges it like a viewer would."""
    import base64
    import subprocess
    import tempfile
    with tempfile.TemporaryDirectory(dir=clip.parent) as d:  # small copy: inline video must stay under 20 MB
        small = Path(d) / "rate.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(clip), "-t", "65", "-vf", "scale=-2:480", "-r", "15",
                        "-c:v", "libx264", "-b:v", "500k", "-c:a", "aac", "-b:a", "64k", str(small)], check=True,
                       capture_output=True, timeout=180)
        data = base64.b64encode(small.read_bytes()).decode()
    prompt = (f'You are a harsh judge of gaming YouTube Shorts. Watch this whole Short, titled "{title}". Would a gamer '
              f"scrolling Shorts stop and watch it to the end? {JUDGE} score: 1-10 (7+ = worth posting, 5 = ordinary "
              "gameplay, 3 = boring). why: one short English sentence. title_shown: true only if what the title "
              "promises (its main subject or event) is clearly on screen for a good part of the Short, not only in "
              "the last few seconds or not at all. best_start, best_end: whole seconds in this Short marking its best "
              "30-40 second part for YouTube Shorts (the whole Short if all of it is good): it starts right on the "
              "action (no slow setup or talking first), includes the payoff and what the title promises, and ends "
              "right after the payoff. "
              'Reply with JSON only: {"score": 7, "why": "...", "title_shown": true, "best_start": 4, "best_end": 27}')
    r = _run(home, prompt, models, http, schema=RATE_SCHEMA, timeout=180,
             media=[{"inline_data": {"mime_type": "video/mp4", "data": data}}], parse=dict)[0]
    out = {"score": int(r["score"]), "why": str(r.get("why") or "")[:160], "title_shown": r.get("title_shown") is not False}
    try:  # the YouTube cut (user, 30 Nov); a bad window just means YouTube gets the full clip
        out.update(best_start=int(r["best_start"]), best_end=int(r["best_end"]))
    except (KeyError, TypeError, ValueError):
        pass
    return out


def translate(home: Path, lines: list[tuple[str, str]], models: list[str], http=None,
              spoken: str = "") -> dict[str, str]:
    """{id: natural English subtitle} for [(id, spoken text)]."""
    prompt = "\n".join([
        f"Translate these lines of gaming commentary (language code: {spoken or 'auto'}) into natural, casual "
        "English subtitles. Keep the energy, jokes, names and game words. Keep each line about as short as the original.",
        "Translate every line, even a lone exclamation.",
        'Reply with JSON only: {"lines":[{"id":"...","en":"..."}]}, one entry per id.',
        *[f"{i}: {t}" for i, t in lines]])
    return _run(home, prompt, models, http, schema=LINES_SCHEMA, timeout=180,
                parse=lambda a: {str(x["id"]): str(x["en"]).strip() for x in a["lines"]})[0]


BEST_SCHEMA = {"type": "OBJECT", "required": ["best"], "properties": {"best": {"type": "INTEGER"}}}


def choose_image(home: Path, title: str, images: list[Path], models: list[str], http=None) -> int:
    """Index of the most clickable thumbnail for a YouTube Short titled `title` (0 when unsure)."""
    import base64
    import io
    from PIL import Image
    small = []
    for p in images:
        buf = io.BytesIO()
        Image.open(p).convert("RGB").resize((360, 640)).save(buf, "JPEG", quality=80)
        small.append(base64.b64encode(buf.getvalue()).decode())
    prompt = (f'These are {len(images)} candidate thumbnails (in order, numbered from 1) for a GTA 6 YouTube Short '
              f'titled "{title}". Pick the ONE most likely to make a gamer click: clear subject, strong action or '
              'emotion, readable at a small size, true to the title. Reply with JSON only: {"best": <number>}.')
    n = _run(home, prompt, models, http, schema=BEST_SCHEMA, images=small,
             parse=lambda a: int(a["best"]))[0]
    return n - 1 if 1 <= n <= len(images) else 0
