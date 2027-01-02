"""Autopost: schedule NeonClipping clips to YouTube and Instagram.

Pure core: config, state, candidate selection, slot maths, captions, lock.
Importing this module has no side effects.
"""
import concurrent.futures
import contextlib
import copy
import dataclasses
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httplib2

import autopost_bot
import autopost_facebook
import autopost_gemini
import autopost_instagram
import autopost_youtube

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("NEONCLIPPING_DATA_DIR", str(ROOT / "data")))
HOME = DATA / "autopost"
MYTH_HOME = HOME / "mythology"  # second YouTube login: the mythology channel
STORY_HOME = HOME / "story"  # third YouTube login: the story channel (user, 11 Dec)
ET = ZoneInfo("America/New_York")
IST = ZoneInfo("Asia/Kolkata")
UTC = timezone.utc

LOCK_STALE_SECONDS = 45 * 60  # a normal run takes minutes; older = frozen (laptop sleep) or hung: taken over (1 Dec)
ACTIVITY_TITLE = re.compile(r"^Activity highlight \d+$")
# Example titles from NeonClipping's smart.py prompt that small local models copy verbatim.
COPIED_TITLES = ("The keys were in his pocket?!", "Wait, this jet has an ejection seat?!",
                 "Why removing sound made this cut stronger", "Why removing sound made the cut stronger",
                 "You wont believe this", "You won't believe this", "Watch till the end",
                 "Epic gaming moment")


def norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()


COPIED_NORMS = {norm_title(t) for t in COPIED_TITLES}

DEFAULT_CONFIG = {
    "youtube_slots_et": ["08:00", "12:00", "15:00", "18:00", "21:00"],
    "instagram_slots_et": ["08:00", "12:00", "21:00"],
    "per_day": 5,
    "instagram_per_day": 3,
    "instagram_grace_minutes": 120,
    "min_score": 0,
    "rate_clips": False,  # the boring check: Gemini watches each finished clip; under min_clip_score is never posted
    "min_clip_score": 7,
    "story_daily": "",  # IST time ("12:00") a story video is made and sent on Telegram each day (user, 11 Dec)
    "dub": False,  # user (10 Dec): a non-English streamer's clips get an English voice (autopost_dub) before posting
    "review": True,
    "youtube_enabled": True,
    "instagram_enabled": True,
    "topic": "GTA 6",
    "hashtags_core_youtube": ["gta6", "gta", "shorts", "gaming"],
    "hashtags_core_social": ["gta6", "gta", "reels", "gaming"],
    "hashtag_pool": ["gtavi", "gta6gameplay", "rockstargames", "grandtheftauto", "ps5", "viral",
                     "trending", "funny", "gamingshorts", "comedy", "pov"],
    "hashtag_refresh_days": 7,
    "make": {"count": 8, "min_len": 30, "max_len": 60, "mode": "deep",
             # user's choice: Hormozi subtitles (white, cyan pop on the spoken word, thick outline)
             "caption_style": "hormozi", "language": "en", "moment_profile": "balanced"},
    "neon_url": "http://127.0.0.1:8770",
    "gemini_models": autopost_gemini.MODELS_DEFAULT,
    "gemini_enabled": True,
    "youtube_window_hours": 48,
    "youtube_lang_slots_ist": {},
    "youtube_max_per_day": 0,  # e.g. 3: at most 3 Shorts per India day (0 = no cap)
    "youtube_drop_first_et": [],  # e.g. ["21:00"]: the US time left empty first when a day is full
    "facebook_enabled": True,  # False: Instagram only, no Facebook Page Reels
    # user's choice: 1 AI mythology Short a day on the mythology channel, public at 7 PM India time
    "mythology": {"enabled": False, "time_ist": "19:00", "prepare_from_ist": "09:00"},
    "covers": False,  # True: autopost makes covers; "studio" (user's choice): only data/<clip>-cover.jpg images
                      # saved from YouTube Studio's AI suggestions, pushed to YouTube, Instagram and Facebook
    "credit_on_screen": False,  # user's choice (on): "Clip: <creator>" on the video  # user's choice (on): hook text + streamer reaction cover on YouTube, Instagram, Facebook  # e.g. {"19:00": ["hi"]}: a 7 PM India slot only for Hindi videos
    "uploads_per_24h": 6,
    "instagram_prepare_hours": 20,
    "campaigns": [],
    "layout_facecam": "bottom",     # gameplay on top, webcam below (user's choice)
    "layout_no_facecam": "fill",    # full 9:16 centre crop: no blurred bars
    "auto_clean": True,
}


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(s: str) -> datetime:
    """'...Z' UTC times; also with milliseconds, as JavaScript's toISOString() writes them (the Worker does)."""
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC)


def _write_json_atomic(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    for attempt in range(10):  # Windows: antivirus or a reader can hold the file for a moment
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.2)


def load_config(home: Path = HOME) -> dict:
    path = home / "config.json"
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if not path.exists():
        _write_json_atomic(path, cfg)
        return cfg
    user = json.loads(path.read_text(encoding="utf-8"))
    make = {**cfg["make"], **user.get("make", {})}
    cfg.update(user)
    cfg["make"] = make
    return cfg


def _empty_state() -> dict:
    return {"jobs": {}, "posts": {}, "skipped": {}, "youtube_slots": {},
            "instagram_queue": [], "instagram_day_count": {},
            "instagram_last_slot": None, "youtube_paused": None,
            "titles": {}, "titles_retry_at": {},
            "ig_prepared": {}, "bot_paused": False}


def load_state(home: Path = HOME) -> dict:
    path = home / "state.json"
    state = _empty_state()
    if path.exists():
        state.update(json.loads(path.read_text(encoding="utf-8")))
    return state


def save_state(state: dict, home: Path = HOME) -> None:
    path = home / "state.json"
    if path.exists():  # last good copy: state.json holds the only record of what was posted
        try:
            shutil.copyfile(path, home / "state.json.bak")
        except OSError:
            pass  # the backup is optional; never let it block recording a post
    _write_json_atomic(path, state)


@dataclass(frozen=True)
class Clip:
    id: str
    job: str
    title: str
    hook: str
    viral: float
    start: float
    end: float
    ai: bool
    src: str = ""  # source video key; empty means "same as the job"
    description: str = ""  # line 2 of the post text (older stored titles have none)
    tags: tuple = ()  # the 2 extra hashtags picked from the pool
    lang: str = ""  # spoken language of the source video ("hi"), when known: picks language-only slots
    was: tuple = ()  # older renders this clip replaced via "Edit clip" (oldest first)

    @property
    def source(self) -> str:
        return self.src or self.job


def _norm_url(u: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", (u or "").strip().lower()).rstrip("/")


def source_key(job: dict) -> str:
    """Identity of the source video behind a job record (older records have only a url)."""
    return job.get("video_id") or _norm_url(job.get("url", ""))


def find_source(state: dict, url: str, video_id: str = "") -> str | None:
    for jid, j in state["jobs"].items():
        if (video_id and j.get("video_id") == video_id) or \
                (url and _norm_url(j.get("url", "")) == _norm_url(url)):
            return jid
    return None


_REEDITS: dict[str, tuple] = {}  # data folder -> (what its job files looked like, the answer)


def reedits(data: Path = DATA) -> dict[str, str]:
    """_read_reedits, read again only when a job file changed. 31 Dec: it is asked once per job, several times a run
    (~20,000 file reads); on a busy hard disk a run took 25 minutes and held the lock all that time."""
    try:
        seen = tuple(sorted((e.name, e.stat().st_mtime_ns, e.stat().st_size) for e in os.scandir(data)
                            if e.name.endswith(".state.json")))
    except OSError:
        return _read_reedits(data)
    old = _REEDITS.get(str(data))
    if old is None or old[0] != seen:
        old = _REEDITS[str(data)] = (seen, _read_reedits(data))
    return dict(old[1])


def _read_reedits(data: Path) -> dict[str, str]:
    """clip file -> the file that replaced it. NeonClipping's "Edit clip" saves the new render in a separate
    job (kind "reedit") whose clips name the file they replace in `previous`; the original job keeps listing
    the old file, so without this the old render would be posted (it happened on 2026-11-23)."""
    out = {}
    for f in data.glob("*.state.json"):
        try:
            s = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(s, dict) or s.get("kind") != "reedit" or s.get("status") != "done":
            continue
        for c in s.get("clips") or []:
            if isinstance(c, dict) and c.get("previous") and c.get("file") and (data / f"{c['file']}.mp4").exists():
                out[str(c["previous"])] = str(c["file"])
    return out


def job_clips(job_id: str, data: Path = DATA, src: str = "", newer: dict | None = None) -> list[Clip]:
    path = data / f"{job_id}.state.json"
    if not path.exists():
        return []
    job = json.loads(path.read_text(encoding="utf-8"))
    if job.get("status") != "done":
        return []
    newer = reedits(data) if newer is None else newer
    out = []
    for c in job.get("clips") or []:
        if c.get("error") is not None or not c.get("file"):
            continue
        fid, seen = c["file"], []
        while fid in newer and fid not in seen:  # follow edits of edits to the newest render
            seen.append(fid)
            fid = newer[fid]
        out.append(Clip(
            id=fid, job=job_id, title=c.get("title") or "", hook=c.get("hook") or "",
            viral=c.get("viral") or 0, start=c.get("start") or 0, end=c.get("end") or 0,
            ai=(c.get("axes") or {}).get("ai") is not None, src=src, was=tuple(seen)))
    return out


def has_ai_writing(c: Clip) -> bool:
    return bool(c.ai and c.hook.strip() and c.title.strip()
                and not ACTIVITY_TITLE.match(c.title.strip())
                and norm_title(c.title) not in COPIED_NORMS)


def overlaps(a: Clip, b: Clip) -> bool:
    return a.source == b.source and a.start < b.end and b.start < a.end


def _posted_clips(state: dict) -> list[Clip]:
    return [Clip(cid, p["job"], "", "", 0, p["start"], p["end"], True,
                 p.get("src") or source_key(state["jobs"].get(p["job"], {})))
            for cid, p in state["posts"].items() if "job" in p]


def titles_on(config: dict, home: Path | None, gemini=autopost_gemini) -> bool:
    """Gemini writes the titles: enabled and a key exists. `home` None means "not asked", so off."""
    return bool(home is not None and config.get("gemini_enabled", True) and gemini.load_key(home))


def _rating(ratings: dict, c: Clip) -> dict | None:
    """The boring check's verdict for this clip, or for the older render it replaced."""
    return next((ratings[x] for x in (c.id, *reversed(c.was)) if x in ratings), None)


SPARE_MOMENTS = 3  # next-best moments kept per video, not made: one is made each time a clip fails the boring check
RATE_AT_ONCE = 6  # clips judged in parallel per run (user, 26 Nov: "do work fast"); was 1 clip per run
RATE_TRIES = 30  # Gemini is often overloaded: after this many failures (~30 min of 1-min runs) a clip passes unrated


def _group(state: dict, job_id: str) -> str:
    """A video's first job: spare clips made later are separate NeonClipping jobs that point back to it."""
    return (state["jobs"].get(job_id) or {}).get("parent") or job_id


def _needs_dub(state: dict, config: dict, job: dict, cid: str) -> bool:
    """A non-English job's clip waits for its English voice (user, 10 Dec). The free voice allows 10 a day, so
    only a clip that passed the boring check is dubbed: Gemini rates the original first."""
    r = (state.get("ratings") or {}).get(cid) if config.get("rate_clips") else {"score": None}
    return (bool(config.get("dub")) and (job.get("lang") or "en").split("-")[0] not in ("en", "")
            and cid not in state.get("dubbed", {}) and r is not None
            and (r["score"] is None or r["score"] >= config.get("min_clip_score", 7)))


def dub_step(state: dict, config: dict, data: Path, home: Path, log, dub=None) -> None:
    """One clip per run (each takes a minute or two): the streamer's voice out, an English one in. A clip that
    fails 3 times is skipped: the gaming channel is English only."""
    if not config.get("dub"):
        return
    for job_id, job in list(state["jobs"].items()):
        for c in job_clips(job_id, data, source_key(job)):
            if (not _needs_dub(state, config, job, c.id) or c.id in state["posts"] or c.id in state["skipped"]
                    or not (data / f"{c.id}.mp4").exists()):
                continue
            try:
                (dub or __import__("autopost_dub")).dub_clip(home, data, c.id)
                state.setdefault("dubbed", {})[c.id] = _iso(datetime.now(UTC))
                log(f"Dubbed {c.id} into English")
            except Exception as e:
                if "429" in str(e):  # Gemini's voice quota, not the clip: try again on a later run, uncounted
                    log(f"Dub of {c.id} waits: Gemini voice limit ({e})")
                    return
                n = _attempt(state, c.id, "dub")
                log(f"Dub of {c.id} failed (attempt {n}): {e!r}")
                if n >= MAX_ATTEMPTS:
                    state["skipped"][c.id] = f"no English voice: {e}"[:200]
            save_state(state, home)
            return


def rate_clips(state: dict, config: dict, data: Path = DATA, home: Path = HOME, gemini=autopost_gemini,
               neon=None) -> list[str]:
    """The boring check (user, 24 Nov): Gemini watches every finished clip before it can be posted. A clip under
    min_clip_score is replaced by the video's next spare moment (user: delete it and find another best part)."""
    if not config.get("rate_clips"):
        return []
    ratings, lines = state.setdefault("ratings", {}), []
    titled = {cid: t["title"] for cid, t in (state.get("titles") or {}).items() if (t or {}).get("title")}
    todo = [(job_id, c) for job_id, job in list(state["jobs"].items()) for c in job_clips(job_id, data, source_key(job))
            if not any(x in ratings or x in state["posts"] or x in state["skipped"] for x in (c.id, *c.was))
            and (data / f"{c.id}.mp4").exists() and c.id in titled][:RATE_AT_ONCE]  # judged with its real title

    def judge(c):
        r = gemini.rate_clip(home, data / f"{c.id}.mp4", titled[c.id], config["gemini_models"])
        if r.get("title_shown") is False:  # user (27 Nov): "alligator" title, the alligator only at the very end
            r = {**r, "score": min(r["score"], 4), "why": f"the title promises something the Short barely shows ({r['why']})"}
        return r
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(todo))) as pool:  # all at once, not 1 per run
        judged = [(job_id, c, pool.submit(judge, c)) for job_id, c in todo]
    for job_id, c, f in judged:
        try:
            r = ratings[c.id] = f.result()
            lines.append(f"Boring check: {c.id} rated {r['score']}/10 ({r['why']})")
        except Exception as e:  # never let it stop posting
            if _attempt(state, c.id, "rate") >= RATE_TRIES:
                ratings[c.id] = {"score": None, "why": f"not rated: {e}"}
            lines.append(f"Boring check for {c.id} failed: {e}")
            continue
        g = state["jobs"][_group(state, job_id)]
        if r["score"] < config.get("min_clip_score", 7) and g.get("spares"):
            g["spares_owed"] = g.get("spares_owed", 0) + 1
    for gid, g in list(state["jobs"].items()):  # make the owed spares (a failed make is retried next run)
        while g.get("spares_owed") and g.get("spares"):
            try:
                neon = neon or Neon(config, data)
                neon.ensure_running()
                child = neon.make({**g["make_body"], "moments": [g["spares"][0]]})
            except Exception as e:
                lines.append(f"Making a spare clip for {gid} failed, retrying next run: {e}")
                break
            g["spares"].pop(0)
            g["spares_owed"] -= 1
            state["jobs"][child] = {**{k: g[k] for k in ("url", "title", "channel", "video_id", "handle", "lang", "layout")
                                       if k in g}, "parent": gid, "approved": g.get("approved", False),
                                    "added": _iso(datetime.now(UTC))}
            lines.append(f"Boring check: making the next best moment of {gid} instead ({child})")
        if g.get("spares_owed") and not g.get("spares"):
            g.pop("spares_owed")  # no spares left: this video simply posts fewer clips
    return lines


def candidates(state: dict, config: dict, data: Path = DATA,
               home: Path | None = None) -> tuple[list[Clip], dict[str, str]]:
    gem = titles_on(config, home)
    titles = state.get("titles", {})
    ratings = state.get("ratings", {}) if config.get("rate_clips") else None
    posted = _posted_clips(state)
    skipped: dict[str, str] = {}
    eligible: list[Clip] = []
    newer = reedits(data)  # once, not per job
    for job_id, job in state["jobs"].items():
        if not job.get("approved"):
            continue
        for c in job_clips(job_id, data, source_key(job), newer):
            # an edited clip inherits its older render's record: posted, skipped (reserve, /skip) or titled
            if any(x in state["posts"] or x in state["skipped"] for x in (c.id, *c.was)):
                continue
            c = dataclasses.replace(c, lang=job.get("lang", ""))
            if any(overlaps(c, p) for p in posted):
                continue
            if _needs_dub(state, config, job, c.id):
                continue  # not dubbed yet: wait, do not skip
            if ratings is not None:  # the boring check (user): Gemini has watched the finished clip
                r = _rating(ratings, c)
                if r is None:
                    continue  # not watched yet: wait, do not skip
                if r["score"] is not None and r["score"] < config.get("min_clip_score", 7):
                    skipped[c.id] = f"boring: Gemini rated it {r['score']}/10 ({r['why']})"
                    continue
            if gem and c.ai:
                t = next((titles[x] for x in (c.id, *reversed(c.was)) if x in titles), None)
                if t is None:
                    continue  # Gemini has not written it yet: wait, do not skip
                if "invalid" in t:
                    skipped[c.id] = f"no good title from Gemini: {t['invalid']}"
                    continue
                c = dataclasses.replace(c, title=t["title"], hook=t["hook"],
                                        description=t.get("description", ""), tags=tuple(t.get("tags", ())))
            if not has_ai_writing(c) or is_generic(c.title, config.get("topic", "")):
                skipped[c.id] = "no AI title/hook"
            elif not (data / f"{c.id}.mp4").exists():
                skipped[c.id] = "file missing"
            elif c.viral < config["min_score"]:
                skipped[c.id] = "below min score"
            else:
                eligible.append(c)
    eligible.sort(key=lambda c: c.viral, reverse=True)
    if ratings is not None:  # best-rated first; a video posts at most make.count clips, the rest stay reserves
        eligible.sort(key=lambda c: _rating(ratings, c)["score"] or 0, reverse=True)
        cap, room = config["make"]["count"], {}
        for p in state["posts"].values():
            g = _group(state, p.get("job") or "")
            room[g] = room.get(g, 0) + 1
        top = []
        for c in eligible:
            if room.get(_group(state, c.job), 0) < cap:
                room[_group(state, c.job)] = room.get(_group(state, c.job), 0) + 1
                top.append(c)
        eligible = top
    kept: list[Clip] = []
    seen = {norm_title(p.get("title") or "") for p in state["posts"].values()} - {""}
    for c in eligible:
        if any(overlaps(c, k) for k in kept):
            continue
        n = norm_title(c.title)
        if n and n in seen:
            skipped[c.id] = "copied or duplicate title"
            continue
        seen.add(n)
        kept.append(c)
    return kept, skipped


def _plain(s: str) -> str:
    return s.replace("<", "").replace(">", "")  # YouTube rejects angle brackets


YT_CUT = (25, 40)  # seconds a YouTube cut may last (Gemini aims for 30-40: user, 3 Dec)


def media_seconds(path: Path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True, timeout=60)
    return float(r.stdout.strip() or 0)


def youtube_cut(path: Path, rating: dict | None) -> Path:
    """YouTube's copy of a clip: Gemini's best 20-25 s part (user, 30 Nov: Studio said shorter Shorts that start on
    the action are shown more); Instagram keeps the full clip. The full clip when there is no usable window."""
    a, b = (rating or {}).get("best_start"), (rating or {}).get("best_end")
    if not (isinstance(a, (int, float)) and isinstance(b, (int, float)) and a >= 0 and YT_CUT[0] <= b - a <= YT_CUT[1]):
        return path
    out = path.with_name(f"{path.stem}-yt.mp4")
    if out.exists():
        return out
    try:
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(a), "-i", str(path), "-t", str(b - a), "-c:v", "libx264",
                        "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
                        "-movflags", "+faststart", str(out)], check=True, capture_output=True, timeout=600)
    except (subprocess.SubprocessError, OSError):
        out.unlink(missing_ok=True)
        return path
    return out


def youtube_title(c: Clip, topic: str = "") -> str:
    """'<title> #gta6 #gamingclips', within YouTube's 100 chars."""
    t = clean_tag(topic.replace(" ", ""))
    tag = (f" #{t}" if t else "") + " #gamingclips"  # user (30 Nov, Studio's advice): specific tags, not #viral #1
    return _plain(c.title).strip()[:100 - len(tag)].rstrip() + tag


def clean_tag(t) -> str:
    """A hashtag body: [a-z0-9]+ with at least one letter, else ''. A leading # is stripped."""
    t = str(t).strip().lstrip("#").lower()
    return t if re.fullmatch(r"[a-z0-9]+", t) and re.search(r"[a-z]", t) else ""


def creator_tag(channel: str) -> str:
    return clean_tag(re.sub(r"[^a-z0-9]", "", channel.lower()))


def campaign_tags(config: dict, campaign: str) -> list[str]:
    for camp in config.get("campaigns", []):
        if camp.get("name") == campaign:
            return [t for t in map(clean_tag, camp.get("hashtags", [])) if t]
    return []


MAX_TAGS = 10


def hashtags(c: Clip, channel: str, config: dict, social: bool, campaign: str = "") -> list[str]:
    """Core, the 2 picks, the creator tag, the campaign's tags; deduped, at most 10 -- except that
    every campaign tag is always kept (a campaign may require them) and so are #gta6 and the platform
    core tag (#shorts / #reels). The cap trims the other core tags, picks and creator tag, in that order."""
    core = [t for t in map(clean_tag, config["hashtags_core_social" if social else "hashtags_core_youtube"]) if t]
    camp = campaign_tags(config, campaign)
    out: list[str] = []
    for t in [*core, *map(clean_tag, c.tags[:2]), creator_tag(channel), *camp]:
        if t and t not in out:
            out.append(t)
    keep = {t for t in core if t in ("gta6", "shorts", "reels")} | set(camp)
    drop: set[str] = set()
    for t in reversed(out):  # trim from the low-priority end
        if len(out) - len(drop) <= MAX_TAGS:
            break
        if t not in keep:
            drop.add(t)
    return [t for t in out if t not in drop]


def _credit(job: dict) -> str:
    """Who the description credits: the creator's @handle when known (user's choice, e.g. @MrBeastGaming)."""
    return job.get("handle") or job.get("channel", "")


def source_handle(url: str) -> str:
    """The source channel's @handle from the info already fetched for this add (no extra YouTube lookup)."""
    h = str((_INFO.get(url) or {}).get("uploader_id") or "")
    return h if h.startswith("@") else ""


def _caption(lines: list[str], channel: str, tags: list[str], limit: int | None = None) -> str:
    body = "\n".join(_plain(x).strip() for x in lines if x.strip())
    credit = f"\n\nCredit: {_plain(channel)}" if channel.strip() else ""
    tail = f"{credit}\n\n" + " ".join("#" + t for t in tags)
    if limit is not None:
        body = body[:max(0, limit - len(tail))]
    return body + tail


def youtube_description(c: Clip, channel: str, config: dict, campaign: str = "") -> str:
    return _caption([c.hook, c.description], channel, hashtags(c, channel, config, False, campaign))


def instagram_caption(c: Clip, channel: str, config: dict, campaign: str = "") -> str:
    """Instagram and Facebook: the title first, then the same lines."""
    return _caption([c.title, c.hook, c.description], channel, hashtags(c, channel, config, True, campaign), 2200)


def slots_utc(day_et: date, times: list[str]) -> list[datetime]:
    out = []
    for t in times:
        h, m = (int(x) for x in t.split(":"))
        out.append(datetime(day_et.year, day_et.month, day_et.day, h, m, tzinfo=ET).astimezone(UTC))
    return sorted(out)


def et_date(dt: datetime) -> str:
    return dt.astimezone(ET).date().isoformat()


def _slots_around(now: datetime, times: list[str]) -> list[datetime]:
    today = now.astimezone(ET).date()
    out = []
    for d in (-1, 0, 1, 2):
        out.extend(slots_utc(today + timedelta(days=d), times))
    return sorted(out)


def bot_configured(home: Path) -> bool:
    """True only for a finished setup: a half-set-up bot.json (just a kv_id) must not count."""
    try:
        cfg = json.loads((Path(home) / "bot.json").read_text(encoding="utf-8"))
        return bool(cfg.get("worker_url") and cfg.get("secret"))
    except (OSError, ValueError, AttributeError):
        return False


def _lang_slots(now: datetime, config: dict) -> dict[datetime, list[str]]:
    """Extra YouTube slots set in India time and kept for clips spoken in those languages
    (user's choice: {"19:00": ["hi"]} = one Hindi Short at 7 PM India). India has no DST, so it never drifts."""
    today, out = now.astimezone(IST).date(), {}
    for t, langs in (config.get("youtube_lang_slots_ist") or {}).items():
        h, m = (int(x) for x in t.split(":"))
        for d in (-1, 0, 1, 2):
            day = today + timedelta(days=d)
            out[datetime(day.year, day.month, day.day, h, m, tzinfo=IST).astimezone(UTC)] = list(langs)
    return out


def open_youtube_slots(state: dict, config: dict, now: datetime) -> list[datetime]:
    lo, hi = now + timedelta(minutes=20), now + timedelta(hours=config["youtube_window_hours"])
    every = set(_slots_around(now, config["youtube_slots_et"])) | set(_lang_slots(now, config))
    return [s for s in sorted(every) if lo < s <= hi and _iso(s) not in state["youtube_slots"]]


def uploads_last_24h(state: dict, now: datetime) -> int:
    n = 0
    for p in state["posts"].values():
        yt = p.get("youtube")
        if yt and yt.get("uploaded_at"):
            if now - timedelta(hours=24) < _parse(yt["uploaded_at"]) <= now:
                n += 1
    return n


def awaiting_reslot(state: dict, now: datetime) -> int:
    """Held Shorts whose slot passed during a pause: the Worker hands them back to be re-slotted."""
    return sum(1 for cid, p in state["posts"].items()
               if (p.get("youtube") or {}).get("held") and cid not in state["skipped"]
               and _parse(p["youtube"]["publish_at"]) <= now)


def plan_youtube(state: dict, config: dict, clips: list[Clip], now: datetime) -> list[tuple[datetime, Clip]]:
    room = max(0, config["uploads_per_24h"] - uploads_last_24h(state, now))
    # the earliest open slots stay free for held Shorts (re-slotted after the sync), or they starve forever
    slots = open_youtube_slots(state, config, now)[awaiting_reslot(state, now):]
    only = _lang_slots(now, config)
    left, plan = list(clips), []
    for s in sorted(slots, key=lambda s: s not in only):  # language slots choose first, from the best clips
        c = next((c for c in left if s not in only or c.lang in only[s]), None)
        if c:  # a language slot with no clip in that language stays empty
            left.remove(c)
            plan.append((s, c))
    cap = config.get("youtube_max_per_day")
    if cap:  # user's choice: at most `cap` Shorts per India day; a language slot keeps its place first
        per: dict = {}
        for k in state["youtube_slots"]:
            d = _parse(k).astimezone(IST).date()
            per[d] = per.get(d, 0) + 1
        drop = set(config.get("youtube_drop_first_et") or [])  # user: on a full day, leave these US times empty
        kept = []
        for slot, c in sorted(plan, key=lambda p: (p[0] not in only, p[0].astimezone(ET).strftime("%H:%M") in drop, p[0])):
            d = slot.astimezone(IST).date()
            if per.get(d, 0) < cap:
                per[d] = per.get(d, 0) + 1
                kept.append((slot, c))
        # best clips still go to the earliest kept slots
        lang = [(sl, c) for sl, c in kept if sl in only]
        general = sorted(sl for sl, _ in kept if sl not in only)
        best = [c for sl, c in sorted(plan, key=lambda p: p[0]) if sl not in only][:len(general)]
        plan = lang + list(zip(general, best))
    return sorted(plan, key=lambda p: p[0])[:room]


def due_instagram_slot(state: dict, config: dict, now: datetime) -> datetime | None:
    past = [s for s in _slots_around(now, config["instagram_slots_et"]) if s <= now]
    if not past:
        return None
    slot = past[-1]
    if now - slot > timedelta(minutes=config["instagram_grace_minutes"]):
        return None
    if _iso(slot) == state["instagram_last_slot"]:
        return None
    return slot


def _fb_holds(state: dict, cid: str, now: datetime) -> bool:
    """A Facebook Reel scheduled in the future, or one deleted by /pause and waiting to be re-uploaded:
    pause may need the file again. After that Facebook does not block deletion."""
    if cid in state["skipped"]:
        return False
    p = state["posts"].get(cid) or {}
    fb = p.get("facebook")
    if fb and fb.get("phase", "scheduled") == "scheduled":
        return _parse(fb["publish_at"]) > now
    pending = bool(fb) or bool(p.get("fb_dropped"))  # half-finished upload, or deleted by /pause
    return pending and state.get("attempts", {}).get(cid, {}).get("facebook", 0) < MAX_ATTEMPTS


def files_to_keep(state: dict, config: dict, data: Path = DATA, home: Path | None = None,
                  now: datetime | None = None) -> set[str]:
    keep: set[str] = set()
    today = et_date(now or datetime.now(UTC))
    for e in state.get("ig_prepared", {}).values():
        keep.add(f"{e['clip']}.mp4")
    for cid, p in state["posts"].items():  # scheduled on YouTube, may still go to Instagram
        yt = p.get("youtube") or {}
        if yt.get("held") or (yt.get("publish_at") and not p.get("instagram")
                              and et_date(_parse(yt["publish_at"])) >= today):
            keep.add(f"{cid}.mp4")
        if _fb_holds(state, cid, now or datetime.now(UTC)):
            keep.add(f"{cid}.mp4")
    eligible, _ = candidates(state, config, data, home)
    for c in eligible:
        keep.update({f"{c.id}.mp4", f"{c.id}.json", f"{c.job}.state.json"})
    if titles_on(config, home):  # clips still waiting for Gemini must survive clean.ps1 too
        for job_id, job in state["jobs"].items():
            if job.get("approved"):
                for c in job_clips(job_id, data):
                    if (c.ai and c.id not in state.get("titles", {}) and c.id not in state["posts"]
                            and c.id not in state["skipped"]):
                        keep.update({f"{c.id}.mp4", f"{c.id}.json", f"{job_id}.state.json"})
    for job_id, job in state["jobs"].items():  # a job awaiting review must survive clean.ps1
        if not job.get("approved"):
            keep.add(f"{job_id}.state.json")
            for c in job_clips(job_id, data):
                if c.id not in state["posts"] and c.id not in state["skipped"]:
                    keep.update({f"{c.id}.mp4", f"{c.id}.json"})
    for cid, p in state["posts"].items():
        # (a post without a youtube record is Instagram-only: YouTube never picks it up later)
        if cid in state["instagram_queue"]:
            keep.add(f"{cid}.mp4")
    keep |= {k[:-4] + "-cover.jpg" for k in keep if k.endswith(".mp4")}  # a kept clip keeps its cover
    return keep


CLIP_EXTS = (".mp4", ".json", ".srt", ".ass", ".vtt", "-cover.jpg")


def disk_usage() -> dict:
    out = {}
    for letter in ("C", "D"):
        try:
            u = shutil.disk_usage(f"{letter}:\\")
        except OSError:  # drive not present
            continue
        out[letter] = {"free_gb": round(u.free / 2**30, 1), "total_gb": round(u.total / 2**30, 1)}
    return out


def _disk_text() -> str:
    return " · ".join(f"{k}: {v['free_gb']:g}/{v['total_gb']:g} GB free" for k, v in disk_usage().items())


def _size_text(n: int) -> str:
    return f"{n / 2**30:.1f} GB" if n >= 2**30 else f"{n / 2**20:.0f} MB"


def _rm(path: Path) -> int:
    """Delete a file or folder; return the bytes actually freed (partial if removal fails part-way)."""
    try:
        files = [f for f in path.rglob("*") if f.is_file()] if path.is_dir() else [path]
        sizes = {f: f.stat().st_size for f in files}
    except OSError:
        return 0
    try:
        shutil.rmtree(path) if path.is_dir() else path.unlink()
    except OSError:
        pass
    return sum(n for f, n in sizes.items() if not f.exists())


def _clip_finished(state: dict, cid: str, today: str, now: datetime | None = None) -> bool:
    """On YouTube, and on Instagram or no longer able to go there (its YouTube ET day is past),
    and not waiting on a Facebook Reel."""
    p = state["posts"].get(cid) or {}
    if _fb_holds(state, cid, now or datetime.now(UTC)):
        return False
    yt = p.get("youtube") or {}
    if not yt.get("video_id") or yt.get("held"):
        return False
    if p.get("instagram"):
        return True
    when = yt.get("publish_at") or yt.get("uploaded_at")
    prepared = any(e["clip"] == cid for e in state.get("ig_prepared", {}).values())
    return bool(when) and et_date(_parse(when)) < today and not prepared


HEX_ID = re.compile(r"[0-9a-f]{32}")


def _job_clip_ids(rec: dict) -> list[str]:
    return [c["file"] for c in rec.get("clips") or [] if c.get("error") is None and c.get("file")]


def _all_finished(state: dict, clips: list[str], today: str, now: datetime | None = None) -> bool:
    return bool(clips) and all(c in state["skipped"] or _clip_finished(state, c, today, now)
                               or "failed" in (state["posts"].get(c) or {}) for c in clips)


def _source_in_use(state: dict, data: Path, jid: str, sid: str, today: str,
                   link_job: str = "", now: datetime | None = None) -> bool:
    """True if any other job (tracked or not) uses this source, unless it is tracked and fully finished."""
    for f in data.glob("*.state.json"):
        other = f.name[:-len(".state.json")]
        if other == jid or (link_job and other == link_job):  # this job's own /link import record
            continue
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return True
        if rec.get("status") == "error":
            continue  # terminal: a failed job no longer uses its source
        if rec.get("status") != "done":
            if now and f.stat().st_mtime < now.timestamp() - 24 * 3600:
                continue  # a crashed job leaves "running" on disk forever: stale means dead
            return True  # running/queued/unknown jobs may use a source that is not on disk yet
        if sid not in (rec.get("source_id"), rec.get("id"), other):
            continue
        if not (other in state["jobs"] and rec.get("status") == "done"
                and _all_finished(state, _job_clip_ids(rec), today, now)):
            return True
    return False


def auto_clean(state: dict, config: dict, data: Path = DATA, home: Path = HOME,
               now: datetime | None = None) -> tuple[int, list[str]]:
    """Free disk once clips are posted on both platforms. Never deletes what files_to_keep returns."""
    if not config.get("auto_clean", True) or state.get("bot_paused") or state.get("youtube_paused"):
        return 0, []
    now = now or datetime.now(UTC)
    today = et_date(now)
    keep = files_to_keep(state, config, data, home, now)
    root = data.resolve()
    freed, done = 0, []

    def remove(stem: str, ext: str = "") -> int:
        name = stem + ext
        if not HEX_ID.fullmatch(stem) or name in keep:
            return 0
        target = (data / name).resolve()
        if target.parent != root:  # never outside data/ (autopost, models, ... are not hex ids anyway)
            return 0
        return _rm(target)

    for jid, job in state["jobs"].items():
        path = data / f"{jid}.state.json"
        if not HEX_ID.fullmatch(jid) or not path.exists():
            continue
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if rec.get("status") != "done":
            continue
        clips = [c for c in _job_clip_ids(rec) if HEX_ID.fullmatch(c)]
        if len(clips) != len(_job_clip_ids(rec)):
            continue
        for cid in clips:
            if cid not in state["skipped"] and _clip_finished(state, cid, today, now):
                freed += sum(remove(cid, ext) for ext in CLIP_EXTS)
        sid = rec.get("source_id") or ""
        link = job.get("link_job") or ""
        link = link if HEX_ID.fullmatch(link) else ""
        # 31 Dec: _source_in_use reads every job file, so ask it only while there is still something to free
        left = [f"{sid}.mp4", jid, f"{jid}-preview", *((link, f"{link}-preview") if link else ())]
        if (_all_finished(state, clips, today, now) and HEX_ID.fullmatch(sid) and sid not in clips
                and any((data / name).exists() for name in left)
                and not _source_in_use(state, data, jid, sid, today, link, now)):
            n = remove(sid, ".mp4") + remove(jid) + remove(jid, "-preview")
            if link:  # the /link import's temp folders (its .state.json stays: it is tiny and harmless)
                n += remove(link) + remove(link, "-preview")
            freed += n
            if n:
                done.append(job.get("title") or jid)
    return freed, done


def _try_create(path: Path, now: float) -> bool:
    try:
        with open(path, "x") as f:
            f.write(f"{now} {os.getpid()}")  # the pid: a run frozen past LOCK_STALE_SECONDS is stopped (user, 1 Dec)
        return True
    except FileExistsError:
        return False


def _lock_started(path: Path) -> float | None:
    """Acquire time of a lock file; None if it vanished."""
    try:
        try:
            return float(path.read_text().split()[0])
        except (ValueError, IndexError):
            return path.stat().st_mtime  # corrupt or empty: fall back to mtime
    except FileNotFoundError:
        return None


def _stop_holder(path: Path) -> None:
    """Stop the process that left a stale lock (frozen by a laptop sleep, or hung): two runs never overlap."""
    try:
        pid = int(path.read_text().split()[1])
    except (OSError, ValueError, IndexError):
        return
    if pid == os.getpid():
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def acquire_lock(home: Path = HOME, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    home.mkdir(parents=True, exist_ok=True)
    path = home / "run.lock"
    if _try_create(path, now):
        return True
    started = _lock_started(path)
    if started is not None and now - started < LOCK_STALE_SECONDS:
        return False
    _stop_holder(path)
    # Stale (or vanished): move it aside so only one racer can recreate it.
    moved = home / f"run.lock.stale.{os.getpid()}.{time.time_ns()}"
    try:
        os.replace(path, moved)
    except FileNotFoundError:
        pass  # someone else took it over or released it; just race the create
    else:
        moved.unlink(missing_ok=True)
    return _try_create(path, now)


def release_lock(home: Path = HOME) -> None:
    try:
        (home / "run.lock").unlink()
    except FileNotFoundError:
        pass


# ---------------------------------------------------------------------------
# Run loop, intake and CLI. Everything below talks to the outside world.
# ---------------------------------------------------------------------------

BOT_SYNC_EVERY = timedelta(minutes=5)  # Cloudflare KV free tier: 1,000 writes a day

YOUTUBE_LOCKED_MSG = ("YouTube forced uploads private: apply for the API audit, "
                      "then run resume-youtube")
MAX_ATTEMPTS = 3


class DamagedFile(Exception):
    pass


class Neon:
    """Thin client for the NeonClipping app (never imported, only called over HTTP)."""

    def __init__(self, config: dict, data: Path = DATA, root: Path = ROOT):
        self.url = config["neon_url"].rstrip("/")
        self.data, self.root = data, root
        self.height = (config.get("make") or {}).get("source_height")  # download quality (user: 720p)

    def _req(self, method: str, path: str, body: dict | None = None, timeout: int = 60):
        req = urllib.request.Request(
            self.url + path, method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())

    def link(self, url: str) -> str:
        return self._req("POST", "/link", {"url": url, **({"source_height": self.height} if self.height else {})})["job"]

    def job(self, job: str) -> dict:
        path = self.data / f"{job}.state.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # missing or half-written: ask the app
            return self._req("GET", f"/make/{job}")

    def detect(self, source_id: str) -> dict:
        return self._req("POST", "/facecam/detect", {"id": source_id}, timeout=300)

    def make(self, body: dict) -> str:
        return self._req("POST", "/make", body)["job"]

    def live_start(self, body: dict) -> str:
        return self._req("POST", "/live/start", body)["live"]

    def live(self, lid: str) -> dict:
        return self._req("GET", f"/live/{lid}")

    def live_stop(self, lid: str) -> None:
        self._req("POST", f"/live/{lid}/stop", {})

    def live_clip_now(self, lid: str, seconds: int = 30) -> None:
        self._req("POST", f"/live/{lid}/clip-now", {"seconds": seconds})

    def import_words(self, source_id: str, words: list[dict]) -> None:
        """English captions for a downloaded source: /make reads them when given that source's id."""
        self._req("POST", "/transcripts/import", {"id": source_id, "language": "en", "words": words}, timeout=120)

    def is_up(self) -> bool:
        try:
            self._req("GET", "/healthz", timeout=3)
            return True
        except OSError:
            return False

    def ensure_running(self) -> None:
        if not self.is_up():  # user (2 Dec): never opened automatically; they start it with the `neon` command
            raise RuntimeError(NEON_OFF)


_INFO: dict[str, dict] = {}


def _video_info(url: str) -> dict:
    """One YouTube lookup per video per add (cached): every extra lookup raises the odds of YouTube's
    "confirm you're not a bot" block, which then stops all adds for hours."""
    if url not in _INFO:
        import ytdl  # NeonClipping's wrapper: cookies and client fallbacks for YouTube's bot check
        with ytdl.YDL({"quiet": True, "skip_download": True, "noplaylist": True}) as y:
            _INFO[url] = y.extract_info(url, download=False)
    return _INFO[url]


def source_info(url: str) -> tuple[str, str, str]:
    """(title, channel, video id)."""
    i = _video_info(url)
    return i.get("title") or "", i.get("channel") or i.get("uploader") or "", i.get("id") or ""


def youtube_words(url: str) -> tuple[list[dict], str, float]:
    """YouTube's word-timed captions in the spoken language: (words, language code, duration); [] when none."""
    import captions_yt
    i = _video_info(url)
    try:
        words = captions_yt.from_info(i) or []
    except Exception:  # captions are optional: the local finder works without them
        words = []
    lang = str(i.get("language") or "")
    if not lang:  # undeclared: the language of the track from_info picked (its fallback order)
        origs = [k[:-5] for k in (i.get("automatic_captions") or {}) if k.endswith("-orig")]
        lang = origs[0] if len(origs) == 1 else "en" if "en" in origs else origs[0] if origs else ""
    return words, lang, float(i.get("duration") or 0)


def phrases(words: list[dict], a: float, b: float, gap=0.6, most=7, span=3.0) -> list[tuple[float, float, str]]:
    """The words spoken in [a, b) as short caption phrases: [(start, end, text)]."""
    groups, cur = [], []
    for w in words:
        if not a <= w["start"] < b:
            continue
        if cur and (w["start"] - cur[-1]["end"] > gap or len(cur) >= most or w["start"] - cur[0]["start"] >= span):
            groups.append(cur)
            cur = []
        cur.append(w)
    if cur:
        groups.append(cur)
    return [(g[0]["start"], min(b, max(g[-1]["end"], g[0]["start"] + 0.3)), " ".join(w["text"] for w in g))
            for g in groups]


def spread(start: float, end: float, text: str) -> list[dict]:
    """One translated phrase as words timed evenly across the phrase."""
    ws = text.split()
    step = (end - start) / max(1, len(ws))
    return [{"start": round(start + k * step, 3), "end": round(start + (k + 1) * step, 3), "text": w}
            for k, w in enumerate(ws)]


WATCH_ALL_MAX = 3600  # longer videos: Gemini watches only the caption hot spots (free key: 8 h of YouTube a day)
HOT_SPOTS, HOT_CHUNK, SPOT_PAD = 12, 3 * 3600, 40  # spots, seconds of captions per request, context each side


GEMINI_TRIES, GEMINI_WAIT = 4, 90  # long videos: Gemini is often overloaded (503) for minutes, so wait for it


def _patient(ask, sleep=time.sleep):
    """`ask()`, retried while Gemini is only busy: an add of a long video can wait a few minutes for it."""
    for n in range(GEMINI_TRIES):
        try:
            return ask()
        except autopost_gemini.GeminiError as e:
            if not e.transient or n == GEMINI_TRIES - 1:
                raise
            sleep(GEMINI_WAIT)


def hot_spots(lines: list, title: str, duration: float, m: dict, models: list[str], lang: str, home: Path,
              gem=autopost_gemini, sleep=time.sleep) -> list[dict]:
    """Long videos (user: don't watch 12 hours): Gemini reads the captions, cheap text, 3 hours per request, and
    names the spots worth watching (its moments)."""
    import aiparts
    groups: dict[int, list[str]] = {}
    for t, s in lines:
        groups.setdefault(int(t // HOT_CHUNK), []).append(f"[{aiparts.hms(t)}] {s}")
    per = max(3, -(-HOT_SPOTS // max(1, len(groups))))
    picks = []
    for part in groups.values():
        try:
            picks += _patient(lambda: gem.pick_moments(home, title, "\n".join(part), per, m["min_len"], m["max_len"],
                                                       models, spoken=lang), sleep)
        except autopost_gemini.GeminiError:
            continue  # the other parts still count
    return picks


APP_LINE = re.compile(r"(\d{1,2}(?::\d{2}){1,2})\s*[-–]\s*(\d{1,2}(?::\d{2}){1,2})\s*\|\s*([^|\n]+?)\s*\|\s*([^|\n]+?)"
                      r"\s*\|\s*(?:score\s*)?(\d{1,2})")


def app_moments(url: str, count: int, m: dict, app=None) -> list[dict]:
    """The user's idea (25 Nov): ask Gemini, which has already watched the whole video, for its best parts, in
    seconds and without the API's limits: the user's Gemini app with the YouTube link. Best first; [] if unusable."""
    vid = re.search(r"(?:v=|youtu\.be/|shorts/|live/)([\w-]{11})", url)
    if not vid:
        return []
    app = app or __import__("autopost_myth")
    q = (f"https://www.youtube.com/watch?v={vid.group(1)}\nWatch this video and list the {count} best moments to clip as "
         f"{m['min_len']}-{m['max_len']} second YouTube Shorts (action, chaos, funny fails, big reactions), best first. "
         "One per line exactly like: 1:43:00-1:43:45 | short English title | on-screen hook, max 6 words | score 1-10")
    try:
        answer = app.ask_gemini_app(q)
    except Exception:
        return []
    picks = [{"start": a, "end": b, "title": ti.strip()[:45], "hook": ho.strip(), "score": int(sc)}
             for a, b, ti, ho, sc in APP_LINE.findall(answer)]
    return sorted(picks, key=lambda x: -x["score"])


def _windows(picks: list[dict], duration: float) -> list[tuple[int, int]]:
    """Each hot spot with SPOT_PAD s on both sides, so the watcher can find the best cut inside it."""
    import aiparts
    out = []
    for r in picks:
        a, b = aiparts.parse_time(r.get("start")), aiparts.parse_time(r.get("end"))
        if a is not None and b is not None and b > a:
            out.append((max(0, int(a) - SPOT_PAD), min(int(duration or b + SPOT_PAD), int(b) + SPOT_PAD)))
    return sorted(out)


CAM_ZOOM_OUT = 1.8  # the webcam crop may grow to this many times the detected (face-tight) box's width


def roomier_cam(cam: dict, src_aspect: float, panel_aspect: float, most: float = CAM_ZOOM_OUT) -> dict:
    """NeonClipping's webcam box hugs the face (tall and narrow); the panel under the gameplay is wide, so the face
    was blown up ~5x and blurred (user, 24 Nov). Grow the box toward the panel's shape around the same centre (at
    most `most` times wider, kept inside the frame) so the panel shows the webcam, not a close-up. Normalised."""
    if not all(k in cam for k in ("x", "y", "w", "h")):
        return cam
    w, h = cam["w"] * src_aspect, cam["h"]  # in units of the frame height
    cx, cy = (cam["x"] + cam["w"] / 2) * src_aspect, cam["y"] + cam["h"] / 2
    nw = min(w * most, max(w, h * panel_aspect), src_aspect)
    nh = min(nw / panel_aspect, 1.0)
    x, y = min(max(0.0, cx - nw / 2), src_aspect - nw), min(max(0.0, cy - nh / 2), 1.0 - nh)
    return {"x": round(x / src_aspect, 4), "y": round(y, 4), "w": round(nw / src_aspect, 4), "h": round(nh, 4)}


def _aspect(video: Path) -> float:
    """Width / height of a video file (16:9 when it cannot be read)."""
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                            "-of", "csv=p=0", str(video)], capture_output=True, text=True, timeout=60)
        w, h = (int(v) for v in r.stdout.strip().split(",")[:2])
        return w / h
    except (OSError, ValueError, subprocess.SubprocessError):
        return 16 / 9


PART_PAD = 2.0  # seconds kept around each moment in the parts-only download


def fetch_parts(url: str, moments: list[dict], words: list[dict], data: Path, height: int = 720
                ) -> tuple[str, list[dict], list[dict]]:
    """Download only these moments (user: a 12-hour video in minutes, not hours) and join them into one source
    file, data/<sid>.mp4, that NeonClipping makes clips from. Returns (sid, moments and caption words moved onto
    the joined file's timeline). Cuts are re-encoded on the exact second so the captions stay in sync."""
    import tempfile
    import uuid
    import standalone
    import ytdl
    from autopost_cover import _duration
    from yt_dlp.utils import download_range_func
    sid, out_moments, out_words, t, files = uuid.uuid4().hex, [], [], 0.0, []
    with tempfile.TemporaryDirectory(dir=data) as d:
        for n, mo in enumerate(moments):
            a, b = max(0.0, mo["start"] - PART_PAD), mo["end"] + PART_PAD
            with ytdl.YDL({"format": standalone.source_format(height), "merge_output_format": "mp4",
                           "outtmpl": str(Path(d) / f"{n}.%(ext)s"), "force_keyframes_at_cuts": True,
                           "download_ranges": download_range_func(None, [(a, b)])}) as y:
                y.download([url])
            f = Path(d) / f"{n}.mp4"
            length = _duration(f)
            shift = t - a
            out_moments.append({**mo, "start": mo["start"] + shift, "end": min(mo["end"] + shift, t + length)})
            out_words += [{**w, "start": w["start"] + shift, "end": w["end"] + shift}
                          for w in words if a <= w["start"] and w["end"] <= b]
            files.append(f)
            t += length
        (Path(d) / "parts.txt").write_text("".join(f"file '{f.as_posix()}'\n" for f in files), encoding="utf-8")
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(Path(d) / "parts.txt"),
                            "-c", "copy", "-movflags", "+faststart", str(data / f"{sid}.mp4")],
                           capture_output=True, text=True, timeout=900)
        if r.returncode:
            (data / f"{sid}.mp4").unlink(missing_ok=True)
            raise RuntimeError(f"could not join the downloaded parts: {r.stderr[-200:]}")
    return sid, out_moments, out_words


def pick_moments(url: str, title: str, config: dict, home: Path = HOME, words_of=youtube_words,
                 gem=autopost_gemini, sleep=time.sleep, app=None) -> tuple[list[dict], list[dict] | None] | None:
    """Gemini picks the moments from YouTube's captions: (moments best first, English caption words inside
    them, spoken language code).
    None: no captions, or Gemini is down on an English video -> NeonClipping's own finder.
    A non-English video gets English captions translated by Gemini (its voice is untouched); when that fails
    the add fails too, because captions in the original language are never wanted."""
    import aiparts
    words, lang, duration = words_of(url)
    if not words and not duration:  # no captions but a length: Gemini can still watch it (26 Nov)
        return None
    english = not words or lang.split("-")[0] in ("en", "")  # no captions: nothing to translate, local finder fallback
    # user (3 Dec): the new gaming channel is English only; (10 Dec) unless its clips are dubbed into English
    if not english and config.get("english_only") and not config.get("dub"):
        raise RuntimeError(f"Not added: this video is in '{lang}', and the gaming channel is English only. "
                           "Send English streamer videos (IShowSpeed, Kai Cenat, CaseOh...).")
    m, models = config["make"], config["gemini_models"]
    want = m["count"] + (SPARE_MOMENTS if config.get("rate_clips") else 0)  # spares replace boring clips
    long = duration > WATCH_ALL_MAX
    try:
        lines = aiparts.transcript_lines(words)
        transcript = "\n".join(f"[{aiparts.hms(t)}] {s}" for t, s in lines)
        raw, picks = [], []
        if long:
            picks = ((app_moments(url, want + 5, m, app) if config.get("app_moments") else [])
                     or hot_spots(lines, title, duration, m, models, lang, home, gem, sleep))
            if not picks:
                raise autopost_gemini.GeminiError("Gemini found no hot spots in the captions")
        if getattr(gem, "watch_moments", None) and (vid := re.search(r"(?:v=|youtu\.be/|shorts/|live/)([\w-]{11})", url)):
            def watch():
                return gem.watch_moments(home, f"https://www.youtube.com/watch?v={vid.group(1)}", title, duration,
                                         want, m["min_len"], m["max_len"], models, spoken=lang,
                                         windows=_windows(picks, duration) if long else None)
            try:  # Gemini WATCHES the video: the words alone missed what happens on screen (user: boring clips)
                raw = _patient(watch, sleep) if long else watch()
            except autopost_gemini.GeminiError:
                raw = []
        if not raw:  # it could not: the caption picks (long video), or pick from the words as before
            raw = picks or (gem.pick_moments(home, title, transcript, want, m["min_len"], m["max_len"], models, spoken=lang)
                            if transcript else [])
        rank = {aiparts.parse_time(r.get("start")): n for n, r in enumerate(raw)}
        moments, _ = aiparts.parse_answers(json.dumps(raw), duration or None, min_len=12, max_len=m["max_len"] + 5)
        if not moments:
            raise autopost_gemini.GeminiError("Gemini picked no usable moments")
        moments.sort(key=lambda mo: rank.get(mo["start"], len(raw)))
        moments = moments[:want]
        for mo in moments:  # user: every clip 40-45 s; Gemini sometimes ends a moment early: let it run on
            if mo["end"] - mo["start"] < m["min_len"]:
                mo["end"] = min(mo["start"] + m["min_len"], duration or float("inf"))
        limit = (duration or float("inf")) - 1  # YouTube's duration is rounded: stay clear of the file's real end
        if english:  # YouTube's own words, only inside the moments (enough for the captions)
            english_words = [w for w in words if w["start"] < w["end"] <= limit
                             and any(mo["start"] <= w["start"] < mo["end"] for mo in moments)]
        else:
            lines = {(n, k): p for n, mo in enumerate(moments) for k, p in enumerate(phrases(words, mo["start"], mo["end"]))}
            en = gem.translate(home, [(f"{n}.{k}", p[2]) for (n, k), p in lines.items()], models, spoken=lang)
            if not lines or sum(1 for n, k in lines if en.get(f"{n}.{k}")) < 0.7 * len(lines):
                raise autopost_gemini.GeminiError("Gemini translated too few caption lines")
            english_words = [(n, w) for (n, k), p in lines.items() if en.get(f"{n}.{k}")
                             for w in spread(p[0], p[1], en[f"{n}.{k}"]) if w["start"] < w["end"] <= limit]
            # a moment without English words would be captioned by the local speech model: drop it
            has = {n for n, _ in english_words}
            moments = [mo for n, mo in enumerate(moments) if n in has]
            english_words = [w for _, w in english_words]
            if not moments:
                raise autopost_gemini.GeminiError("no moment got English captions")
        for n, mo in enumerate(moments):
            mo["score"] = max(1, 90 - 3 * n)  # NeonClipping keeps it as the clip's score: best posts first
        return moments, english_words, lang.split("-")[0]
    except autopost_gemini.GeminiError as e:
        if long:  # never fall back to the local finder: it downloads the whole video (user: not 10 GB)
            raise RuntimeError(f"Gemini is busy right now ({e}). Send the link again in a while.") from None
        if english:
            return None
        raise RuntimeError(f"Could not make English captions for this '{lang}' video ({e}). Try again later.") from None


class AlreadyAdded(RuntimeError):
    pass


def _refuse_known(state: dict, url: str, video_id: str) -> None:
    known = find_source(state, url, video_id)
    if known:
        raise AlreadyAdded(f"This video was already added as job {known}.")


def _record_job(job: str, url: str, state: dict, config: dict, info: tuple, layout,
                link_job: str = "") -> None:
    title, channel, video_id = info
    state["jobs"][job] = {**({"link_job": link_job} if link_job else {}), "url": url, "title": title, "channel": channel, "video_id": video_id,
                          "added": _iso(datetime.now(UTC)),
                          "approved": not config["review"], "layout": layout}


NEON_OFF = "NeonClipping is not running: on the laptop, open a terminal and type  neon  (then send the link again)"


def start_pending_adds(state: dict, config: dict, data: Path, log, up=None) -> None:
    """Links sent while NeonClipping was off start as soon as the user has typed `neon` (user, 2 Dec)."""
    if state.get("pending_adds") and (up if up is not None else Neon(config, data).is_up()):
        for a in state.pop("pending_adds"):
            _spawn_add(a[0], a[1].strip() if len(a) > 1 else "")
            log(f"Started the waiting link {a[0]}")


def add_video(url: str, state: dict, config: dict, neon=None, info=source_info, say=None,
              known: dict | None = None, pick=None, fetch=fetch_parts) -> str:
    """`known` is the real state, so a repeat video is refused even though `state` is a scratch.
    `pick(url, title, config)`: pick_moments, or None for NeonClipping's own moment finder.
    With `parts_only` on, only the picked moments are downloaded (`fetch`); else, or if that fails, the whole video."""
    neon = neon or Neon(config)
    details = info(url)  # first: if this fails, no NeonClipping job is left untracked
    _refuse_known(known if known is not None else state, url, details[2])
    neon.ensure_running()  # before Gemini's work: NeonClipping off means the user is told at once (2 Dec)
    if pick and say:
        say("Gemini is choosing the best moments...")
    picked = pick(url, details[0], config) if pick else None  # before the download: a failure leaves nothing behind
    sid, link_job = "", ""
    moments, english = (picked[0], picked[1]) if picked else ([], [])
    if picked and config.get("parts_only"):
        if say:
            say(f"Downloading only the {len(moments)} best moments...")
        try:
            sid, moments, english = fetch(url, moments, english or [], neon.data,
                                          config["make"].get("source_height") or 720)
        except Exception as e:  # never lose the add: fall back to the whole video
            if say:
                say(f"Parts-only download failed ({str(e)[:80]}); downloading the whole video instead.")
    if not sid:
        if say:
            say("Downloading the video... this can take several minutes.")
        link_job = neon.link(url)
        deadline = time.monotonic() + 30 * 60
        while True:
            j = neon.job(link_job)
            if j.get("status") == "done":
                break
            if j.get("status") == "error":
                raise RuntimeError(j.get("error") or "download failed")
            if time.monotonic() > deadline:
                raise TimeoutError("download took longer than 30 minutes")
            time.sleep(3)
        sid = j["id"]
    # user's choice: gameplay on top / webcam below; no webcam -> fill the 9:16 frame (sides cropped, no empty bars)
    body = {**config["make"], "url": url, "layout": config.get("layout_no_facecam", "fill")}
    try:
        fc = neon.detect(sid)
    except Exception:  # no facecam info is fine: the no-facecam layout works for any video
        fc = {}
    if fc.get("found") and fc.get("confidence", 0) >= 0.5:
        body.update(layout=config.get("layout_facecam", "bottom"), cam=fc["cam"], game=fc["game"])
        if body["layout"] in ("bottom", "stack"):  # user: the face was blown up ~5x and looked blurry
            body["cam"] = roomier_cam(fc["cam"], _aspect(getattr(neon, "data", DATA) / f"{sid}.mp4"), (1080 / 1920) / float(body.get("top", .32)))
    spares = []
    if picked:
        # make from the downloaded source with its English captions imported: NeonClipping then never looks
        # the video up on YouTube again (fewer lookups, fewer bot checks)
        if english:
            neon.import_words(sid, english)
        del body["url"]
        n = config["make"]["count"] if config.get("rate_clips") else len(moments)
        spares = moments[n:]  # user: make only the clips needed; a spare is made when one fails the boring check
        body.update(moments=moments[:n], id=sid, language="en")  # the language the captions were imported under
    if config.get("credit_on_screen") and details[1]:  # credited, edited clip, not a bare re-upload
        body["credit"] = f"Clip: {details[1]}"[:46]
    job = neon.make(body)
    _record_job(job, url, state, config, details, body["layout"], link_job)
    if spares:
        state["jobs"][job]["spares"] = spares
        state["jobs"][job]["make_body"] = {k: v for k, v in body.items() if k != "moments"}
    if source_handle(url):
        state["jobs"][job]["handle"] = source_handle(url)
    if picked and picked[2]:
        state["jobs"][job]["lang"] = picked[2]  # language-only YouTube slots (7 PM India for Hindi)
    return job


def adopt(job: str, state: dict, config: dict, info=source_info, data: Path = DATA) -> None:
    src = json.loads((data / f"{job}.state.json").read_text(encoding="utf-8"))
    url = src["source"]["url"]
    details = info(url)
    _refuse_known(state, url, details[2])
    _record_job(job, url, state, config, details, "unknown")


def approve(job: str, state: dict, config: dict, home: Path = HOME) -> None:
    if job not in state["jobs"]:  # the bot shows 8-character ids: a unique prefix of 4+ characters is enough
        hits = [j for j in state["jobs"] if len(job) >= 4 and j.startswith(job)]
        if len(hits) != 1:
            raise KeyError(job)
        job = hits[0]
    first = not any(j.get("approved") for j in state["jobs"].values())
    state["jobs"][job]["approved"] = True
    for j in state["jobs"].values():  # its spare clips (made after a boring one) go with it
        if j.get("parent") == job:
            j["approved"] = True
    if first:
        config["review"] = False
        _write_json_atomic(home / "config.json", config)


TITLE_MAX, HOOK_MAX, TITLES_RETRY = 70, 90, timedelta(minutes=1)  # user (29 Nov): retry after 1 min
TOPIC_TITLE_MAX, DESC_MAX = 45, 150
TITLES_BUDGET = 150  # seconds: after this, no new Gemini request is started this run


def _spoken(clip_id: str, data: Path) -> str:
    try:
        words = json.loads((data / f"{clip_id}.json").read_text(encoding="utf-8"))["settings"]["words"]
        return " ".join(w["text"] for w in words)
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def _strip_topic(title: str, topic: str) -> str:
    """The title without the topic (spacing and case insensitive) and the punctuation right after it."""
    pat = r"\s*".join(re.escape(ch) for ch in topic.replace(" ", ""))
    return re.sub(pat + r"\s*[:\-|,.!?]*\s*", " ", title, count=1, flags=re.I).strip() if topic else title


def is_generic(title: str, topic: str = "") -> bool:
    """A copied example or 'Activity highlight N', also when it only has the topic added to it."""
    t = _strip_topic(title, topic)
    return norm_title(t) in COPIED_NORMS or bool(ACTIVITY_TITLE.match(t.strip()))


def _check_description(d) -> str:
    """One clean line (whitespace collapsed), or '' when it is unusable; callers reject '' and long ones."""
    return " ".join(_plain(str(d or "")).split())


def _check_title(title: str, hook: str, taken: set[str], topic: str = "") -> tuple[str, str] | str:
    """(clean title, clean hook), or the reason it was rejected.
    With a topic the title must contain it (prefixed "<topic>: " when that still fits) and be <= 45."""
    title, hook = _plain(title).strip(), _plain(hook).strip()
    if not title or not hook:
        return "blank title or hook"
    if is_generic(title, topic):  # judged before any topic prefix is added
        return "generic title"
    limit = TITLE_MAX
    if topic:
        limit = TOPIC_TITLE_MAX
        if not re.search(r"[A-Za-z0-9]", _strip_topic(title, topic)):
            return "generic title"  # nothing but the topic, emoji or punctuation
        if _strip_topic(title, topic) == title:  # topic absent
            title = f"{topic}: {title}"
        if sum(unicodedata.category(ch) == "So" for ch in title) > 1:
            return "more than one emoji"  # rejected, not trimmed: a cut emoji could change the meaning
    if len(title) > limit or len(hook) > HOOK_MAX:
        return "title or hook too long"
    n = norm_title(title)
    if n in taken:
        return "duplicate title"
    return title, hook


def hashtag_pool(state: dict, config: dict) -> list[str]:
    return (state.get("hashtag_pool") or {}).get("tags") or config["hashtag_pool"]


# user (30 Nov): YouTube Studio's Gemini said generic tags like these don't help anyone find the Shorts
GENERIC_TAGS = {"viral", "viralshort", "viralshorts", "viralvideo", "usashorts", "trending", "trend", "fyp", "foryou",
                "foryoupage", "explore", "explorepage", "1", "new", "viralnow"}


def _picks(raw, pool: list[str]) -> list[str]:
    """Up to 2 of Gemini's extra hashtags, only those in the pool (never a generic one)."""
    allowed = {clean_tag(t) for t in pool} - {""} - GENERIC_TAGS
    out: list[str] = []
    for t in raw if isinstance(raw, list) else []:
        t = clean_tag(t)
        if t in allowed and t not in out:
            out.append(t)
    return out[:2]


POOL_SIZE, POOL_MIN_VIDEOS, POOL_RETRY = 12, 2, timedelta(hours=24)


def refresh_hashtag_pool(state: dict, config: dict, home: Path, now: datetime,
                         yt=autopost_youtube) -> list[str]:
    """Weekly: rank the hashtags of the topic's most-viewed Shorts of the last 7 days by total views.
    About 101 quota units per refresh. On any failure the old pool stays and the next try is 24 h away."""
    cur = state.get("hashtag_pool") or {}
    if cur.get("refreshed_at") and _parse(cur["refreshed_at"]) + timedelta(days=config["hashtag_refresh_days"]) > now:
        return []
    if state.get("hashtag_pool_retry_at") and _parse(state["hashtag_pool_retry_at"]) > now:
        return []
    if state.get("youtube_paused"):
        return []
    try:
        yt.service(home)
    except yt.AuthError:
        return []  # YouTube not connected: nothing to refresh with
    except Exception as e:
        state["hashtag_pool_retry_at"] = _iso(now + POOL_RETRY)
        return [f"Hashtag pool refresh skipped: {e!r}"]
    try:
        videos = yt.top_shorts(home, config["topic"], _iso(now - timedelta(days=7)))
        core = {t.lower() for t in config["hashtags_core_youtube"] + config["hashtags_core_social"]}
        used: dict[str, int] = {}
        views: dict[str, int] = {}
        for v in videos:
            for t in {t.lower() for t in re.findall(r"#(\w+)", f"{v['title']} {v['description']}")}:
                if t.isascii() and t not in core and t not in GENERIC_TAGS:
                    used[t] = used.get(t, 0) + 1
                    views[t] = views.get(t, 0) + int(v["views"])
        tags = sorted((t for t in used if used[t] >= POOL_MIN_VIDEOS), key=lambda t: (-views[t], t))[:POOL_SIZE]
        if not tags:
            raise ValueError("no hashtag was used by 2 or more videos")
    except Exception as e:  # never let this stop posting; the old pool keeps working
        state["hashtag_pool_retry_at"] = _iso(now + POOL_RETRY)
        return [f"Hashtag pool refresh failed, keeping the old pool: {type(e).__name__}"]
    state["hashtag_pool"] = {"tags": tags, "refreshed_at": _iso(now)}
    state.pop("hashtag_pool_retry_at", None)
    return [f"Hashtag pool refreshed: {' '.join('#' + t for t in tags)}"]


def ensure_titles(state: dict, config: dict, data: Path = DATA, home: Path = HOME,
                  now: datetime | None = None, gemini=autopost_gemini, budget: float = TITLES_BUDGET,
                  clock=time.monotonic) -> list[str]:
    """One Gemini request per job whose clips lack titles. Returns log lines."""
    if not titles_on(config, home, gemini):
        return []
    now = now or datetime.now(UTC)
    titles = state.setdefault("titles", {})
    retry = state.setdefault("titles_retry_at", {})
    lines: list[str] = []
    started = clock()
    pool = hashtag_pool(state, config)
    for job_id, job in state["jobs"].items():
        todo = [c for c in job_clips(job_id, data) if c.ai and c.id not in titles
                and c.id not in state["posts"] and c.id not in state["skipped"]]
        if not todo or (job_id in retry and _parse(retry[job_id]) > now):
            continue
        if clock() - started >= budget:  # remaining jobs wait for the next run, no backoff
            lines.append("Gemini time budget spent: remaining jobs wait for the next run")
            break
        try:
            got, model = gemini.write_titles(  # the uploader's channel too: the streamer's name for the title (2 Dec)
                home, job.get("title", "") + (f" (channel: {job['channel']})" if job.get("channel") else ""),
                [(c.id, _spoken(c.id, data)) for c in todo],
                config["gemini_models"], banned=list(COPIED_TITLES), topic=config["topic"], pool=pool)
        except Exception as e:  # GeminiError, or anything odd: never let titling stop posting
            retry[job_id] = _iso(now + TITLES_RETRY)
            lines.append(f"Gemini titles for job {job_id} failed, retrying in {TITLES_RETRY.seconds // 60} min: {e}")
            continue
        retry.pop(job_id, None)
        taken = {norm_title(p.get("title") or "") for p in state["posts"].values()}
        taken |= {norm_title(t["title"]) for t in titles.values() if "title" in t}
        taken.discard("")
        for c in todo:
            r = got.get(c.id)
            if not r:  # Gemini left this clip out of its answer: ask again on the next run, never skip for it
                lines.append(f"Gemini returned nothing for {c.id}: retrying on the next run")
                continue
            r = _check_title(r["title"], r["hook"], taken, config["topic"])
            if isinstance(r, str):
                titles[c.id] = {"invalid": r}
                lines.append(f"Gemini title rejected for {c.id}: {r}")
            elif not (desc := _check_description(got[c.id].get("description"))) or len(desc) > DESC_MAX:
                titles[c.id] = {"invalid": "missing or too long description"}
                lines.append(f"Gemini title rejected for {c.id}: missing or too long description")
            else:
                g = got[c.id]
                titles[c.id] = {"title": r[0], "hook": r[1], "model": model, "description": desc,
                                "tags": _picks(g.get("extra_hashtags"), pool), "thumb": cover_label(g.get("thumb"))}
                taken.add(norm_title(r[0]))
                lines.append(f"Gemini ({model}) titled {c.id}: {r[0]}")
    return lines


def _when(slot: datetime) -> str:
    return (f"IST {slot.astimezone(IST):%Y-%m-%d %H:%M} "
            f"(ET {slot.astimezone(ET):%Y-%m-%d %H:%M})")


def preview(job: str, state: dict, config: dict, now: datetime | None = None,
            data: Path = DATA, home: Path | None = None) -> str:
    now = now or datetime.now(UTC)
    sim = copy.deepcopy(state)
    sim["jobs"][job]["approved"] = True
    clips, skipped = candidates(sim, config, data, home)
    plan = {c.id: s for s, c in plan_youtube(sim, config, clips, now)}
    counts = dict(sim["instagram_day_count"])
    channel, camp = _credit(sim["jobs"][job]), sim["jobs"][job].get("campaign", "")
    lines = []
    for c in (c for c in clips if c.job == job):
        slot = plan.get(c.id)
        lines += [f"[{c.viral:g}] {youtube_title(c, config["topic"])}",
                  "    " + youtube_description(c, channel, config, camp).replace(chr(10), chr(10) + "    ")]
        if slot is None:
            lines.append("    YouTube: waiting for a free slot")
        else:
            day = et_date(slot)
            ig = counts.get(day, 0) < config["instagram_per_day"]
            counts[day] = counts.get(day, 0) + ig
            lines.append(f"    YouTube: {_when(slot)}")
            lines.append("    Instagram: yes" if ig else "    Instagram: no")
            if ig:
                lines.append("    " + instagram_caption(c, channel, config, camp).replace("\n", "\n    "))
        lines.append(f"    {data / (c.id + '.mp4')}")
    ids = {c.id for c in job_clips(job, data)}
    for cid, why in {**sim["skipped"], **skipped}.items():
        if cid in ids:
            lines.append(f"SKIPPED {cid}: {why}")
    if titles_on(config, home):
        lines += [f"WAITING for Gemini title: {cid}" for cid in ids
                  if cid not in sim.get("titles", {}) and cid not in sim["posts"] and cid not in sim["skipped"]]
    return "\n".join(lines) or "No clips yet (is the job still running?)"


def _post_record(c: Clip) -> dict:
    return {"job": c.job, "src": c.src, "start": c.start, "end": c.end, "title": c.title,
            "hook": c.hook, "viral": c.viral, "description": c.description, "tags": list(c.tags)}


def is_network_error(e: BaseException) -> bool:
    """A failure that says nothing about the clip: retry on a later run, count no attempt."""
    if isinstance(e, (FileNotFoundError, PermissionError)):  # a local problem: count the attempt
        return False
    if isinstance(e, (OSError, httplib2.HttpLib2Error, urllib.error.URLError)):
        return True
    if getattr(e, "transient", False):  # InstagramError: network error or HTTP 5xx
        return True
    return getattr(getattr(e, "resp", None), "status", 0) >= 500  # google HttpError


def _attempt(state: dict, cid: str, platform: str) -> int:
    row = state.setdefault("attempts", {}).setdefault(cid, {})
    row[platform] = row.get(platform, 0) + 1
    return row[platform]


def _youtube_locked(yt, home, video_id, svc, log) -> bool:
    try:
        return yt.is_locked(yt.read_status(home, video_id, svc=svc))
    except Exception as e:  # upload itself worked; do not treat a status hiccup as a lock
        log(f"YouTube status check failed for {video_id}: {e!r}")
        return False


def _emit(events, kind: str, text: str) -> None:
    if events is not None:
        events.append({"kind": kind, "text": text})


def _run_youtube(state, config, clips, now, yt, home, data, log, events=None) -> bool:
    """Returns True when YouTube could not be used this run because of its connection."""
    if state.get("bot_paused"):
        log("Paused from Telegram")
        return False
    if state["youtube_paused"]:
        log(f"YouTube paused: {state['youtube_paused']}")
        return False
    try:
        svc = yt.service(home)
    except yt.AuthError:
        _notice(state, "yt", "auth", "YouTube not connected: run connect-youtube", log, events)
        return True
    except Exception as e:
        log(f"YouTube unavailable: {e!r}")
        return False
    _notice_clear(state, "yt")
    for slot, c in plan_youtube(state, config, clips, now):
        path = data / f"{c.id}.mp4"
        if not path.exists():
            state["skipped"][c.id] = "file missing"
            continue
        channel, camp = _credit(state["jobs"][c.job]), state["jobs"][c.job].get("campaign", "")
        cut = youtube_cut(path, state.get("ratings", {}).get(c.id))  # YouTube: the best 20-25 s; Instagram: all of it
        try:
            vid = yt.upload(home, cut, youtube_title(c, config["topic"]), youtube_description(c, channel, config, camp),
                            slot, hashtags(c, channel, config, False, camp), svc=svc)
            if cut != path:
                cut.unlink(missing_ok=True)  # YouTube has it now
        except yt.QuotaExceeded:
            log("YouTube quota exceeded: will retry on a later run")
            return False
        except yt.AuthError as e:
            _notice(state, "yt", "auth", f"YouTube auth failed: {e}", log, events)
            return True
        except Exception as e:
            if is_network_error(e):
                log(f"YouTube network problem, will retry on a later run: {e!r}")
                return False
            n = _attempt(state, c.id, "youtube")
            log(f"YouTube upload failed for {c.id} (attempt {n}): {e!r}")
            if n >= MAX_ATTEMPTS:
                state["skipped"][c.id] = f"failed: YouTube upload: {e!r}"[:200]
                _emit(events, "failed", f"YouTube upload failed 3 times, skipped: {c.title or c.id}")
            return False
        post = state["posts"][c.id] = _post_record(c)
        post["youtube"] = {"video_id": vid, "publish_at": _iso(slot), "uploaded_at": _iso(now),
                           "channel": "main"}  # which login: the name is looked up daily (channels get renamed)
        state["youtube_slots"][_iso(slot)] = c.id
        log(f"YouTube: {c.id} -> https://youtu.be/{vid} at {_when(slot)}")
        _emit(events, "scheduled", f"Scheduled on YouTube: {c.title or c.id}, {_when(slot)}")
        save_state(state, home)
        if _youtube_locked(yt, home, vid, svc, log):
            state["youtube_paused"] = YOUTUBE_LOCKED_MSG
            log(YOUTUBE_LOCKED_MSG)
            _emit(events, "youtube_locked", YOUTUBE_LOCKED_MSG)
            return False
        day = et_date(slot)
        if (not bot_configured(home) and state["instagram_day_count"].get(day, 0) < config["instagram_per_day"]
                and len(state["instagram_queue"]) < 2 * config["instagram_per_day"]):
            state["instagram_queue"].append(c.id)
            state["instagram_day_count"][day] = state["instagram_day_count"].get(day, 0) + 1
    return False


IG_TOKEN_MSG = "Instagram token rejected: reconnect Instagram: run connect-instagram <token>"


def _run_instagram(state, config, clips, now, ig, home, data, log, feed: bool) -> None:
    slot = due_instagram_slot(state, config, now)
    if slot is None:
        return
    queue = state["instagram_queue"]
    if not queue and feed and clips:
        best = clips[0]  # candidates() sorts by viral, best first
        state["posts"][best.id] = _post_record(best)
        queue.append(best.id)
    while queue:
        cid = queue[0]
        post = state["posts"][cid]
        path = data / f"{cid}.mp4"
        if not path.exists():
            queue.pop(0)
            post["failed"] = "file missing"
            log(f"Instagram: {cid} skipped, file missing")
            continue
        c = _post_clip(cid, post)
        try:
            job = state["jobs"].get(c.job, {})
            media_id, link = ig.post_reel(home, path, instagram_caption(c, _credit(job), config,
                                                                        job.get("campaign", "")))
        except Exception as e:  # InstagramError, or anything odd (KeyError, timeout, ...)
            if getattr(e, "code", None) == 190:
                _notice(state, "ig", "auth", IG_TOKEN_MSG, log, None)
                return
            if is_network_error(e):
                log(f"Instagram network problem, will retry on a later run: {e!r}")
                return
            n = _attempt(state, cid, "instagram")
            log(f"Instagram post failed for {cid} (attempt {n}): {e!r}")
            if n >= MAX_ATTEMPTS:
                queue.pop(0)
                post["failed"] = f"instagram: {e!r}"[:200]
            return
        post["instagram"] = {"media_id": media_id, "permalink": link, "posted_at": _iso(now)}
        _notice_clear(state, "ig")
        queue.pop(0)
        state["instagram_last_slot"] = _iso(slot)
        log(f"Instagram: {cid} -> {link}")
        save_state(state, home)  # the reel is public: record it before anything else can fail
        return


def _fail(state: dict, cid: str, post: dict, why: str) -> None:
    if cid in state["posts"]:
        post["failed"] = why
    else:  # fallback clip never recorded in posts: skip it instead
        state["skipped"][cid] = f"failed: {why}"


def _post_clip(cid: str, post: dict) -> Clip:
    return Clip(cid, post["job"], post["title"], post["hook"], post["viral"], post["start"], post["end"], True,
                description=post.get("description", ""), tags=tuple(post.get("tags", ())))


FB_PERMS = ("pages_show_list, pages_read_engagement, pages_manage_posts, instagram_basic, "
            "instagram_content_publish, instagram_manage_insights, business_management")
FB_AUTH_CODES = {190, 200, 10}


def _notice(state: dict, plat: str, key: str, text: str, log, events) -> None:
    """Log every time, tell Telegram once per distinct problem (cleared by the next success).
    `plat` is yt / ig / fb; <plat>_status goes into the snapshot so /status and the summary show it."""
    log(text)
    state[f"{plat}_status"] = text
    if state.get(f"{plat}_notice") != key:
        state[f"{plat}_notice"] = key
        _emit(events, "failed", text)


def _notice_clear(state: dict, plat: str) -> None:
    state.pop(f"{plat}_notice", None)
    state.pop(f"{plat}_status", None)


def _fb_notice(state: dict, key: str, text: str, log, events) -> None:
    _notice(state, "fb", key, text, log, events)


def _fb_done(p: dict) -> bool:
    f = p.get("facebook")
    return bool(f) and f.get("phase", "scheduled") == "scheduled"  # records without a phase are finished


def _facebook_pass(state, config, now, fb, home, data, log, events=None) -> None:
    """One retry pass per run: every clip the Instagram plan selected (and every clip /pause took off
    Facebook) that has no finished Facebook Reel gets one. The clip's own Instagram slot is used unless it
    is too close, then the next free slot. Never raises; a half-finished upload is resumed, never restarted."""
    if state.get("bot_paused"):
        return
    todo = [(e["clip"], slot) for slot, e in sorted(state.get("ig_prepared", {}).items())]
    todo += [(cid, None) for cid, p in state["posts"].items() if p.get("fb_dropped")]
    # a half-finished upload whose Instagram entry is gone (published / handed back): finish it too
    todo += [(cid, None) for cid, p in state["posts"].items() if p.get("facebook") and not _fb_done(p)]
    used = {p["facebook"]["publish_at"] for p in state["posts"].values() if _fb_done(p)}
    seen = set()
    for cid, target in todo:
        p = state["posts"].get(cid)
        if p is None or cid in seen or cid in state["skipped"] or _fb_done(p):
            continue
        seen.add(cid)
        if state.get("attempts", {}).get(cid, {}).get("facebook", 0) >= MAX_ATTEMPTS:
            continue
        path = data / f"{cid}.mp4"
        if not path.exists():
            _attempt(state, cid, "facebook")
            log(f"Facebook: {cid} skipped, file missing")
            continue
        free = [s for s in _slots_around(now, config["instagram_slots_et"])
                if s - now > timedelta(minutes=12) and _iso(s) not in used]
        own = [s for s in free if target and _iso(s) == target]
        slots = (own + [s for s in free if s not in own])[:3]
        job = state["jobs"].get(p.get("job"), {})
        caption = instagram_caption(_post_clip(cid, p), _credit(job), config, job.get("campaign", ""))
        for slot in slots:
            rec = p.get("facebook")

            def progress(vid, phase, slot=slot, p=p):
                p["facebook"] = {"video_id": vid, "phase": phase, "publish_at": _iso(slot),
                                 "uploaded_at": _iso(now)}
                save_state(state, home)
            try:
                vid = fb.schedule_reel(home, path, caption, slot, resume=rec, on_progress=progress)
            except Exception as e:
                code = getattr(e, "code", None)
                if code == "too_close":
                    continue
                if code == "no_page":
                    _fb_notice(state, "no_page", "Facebook is not set up: the saved Instagram login has no "
                               "Page id (page_id). Run connect-instagram <token> again with these permissions: "
                               + FB_PERMS, log, events)
                    return
                if code in FB_AUTH_CODES:
                    _fb_notice(state, "auth", "Facebook rejected the token or its permissions: run "
                               "connect-instagram <token> again with pages_manage_posts granted", log, events)
                    return
                if is_network_error(e):
                    log(f"Facebook network problem, will retry on a later run: {e!r}")
                    return
                n = _attempt(state, cid, "facebook")
                log(f"Facebook upload failed for {cid} (attempt {n}): {e!r}")
                state["fb_status"] = f"upload failed for {cid}: {e}"[:200]
                if n >= MAX_ATTEMPTS:
                    _fb_notice(state, f"fail:{cid}", f"Facebook upload failed {MAX_ATTEMPTS} times, skipped: "
                               f"{p.get('title') or cid}", log, events)
                break
            p["facebook"] = {"video_id": vid, "phase": "scheduled", "publish_at": _iso(slot),
                             "uploaded_at": _iso(now)}
            used.add(_iso(slot))
            state.pop("fb_notice", None)
            state.pop("fb_status", None)
            save_state(state, home)
            log(f"Facebook: {cid} scheduled for {_when(slot)}")
            break
        else:
            log(f"Facebook: {cid} waits, no free slot far enough ahead")


def cover_label(text) -> str:
    """Gemini's 1-3 word cover label, cleaned; "" when unusable (the cover then derives one from the title)."""
    words = re.sub(r"[^A-Za-z0-9?!'$ -]", " ", str(text or "")).upper().split()
    return " ".join(words) if 1 <= len(words) <= 3 and len(" ".join(words)) <= 24 else ""


def _cover_text(state: dict, cid: str, post: dict) -> str:
    return (state.get("titles", {}).get(cid) or {}).get("thumb") or post.get("title") or ""


def _cover_file(cid: str, post: dict, data: Path, log, make=None, text: str | None = None) -> Path | None:
    """data/<clip>-cover.jpg, made once from the clip and its title; None when it cannot be made
    (then the post keeps the platform's default frame; a clip that failed once is not retried)."""
    out = data / f"{cid}-cover.jpg"
    if out.exists():
        return out
    if post.get("cover_error") or make is False:  # False: only a provided image (user's choice: YouTube Studio's AI)
        return None
    try:
        if make is None:
            import autopost_cover
            make = autopost_cover.make_cover
        return make(data / f"{cid}.mp4", text if text is not None else (post.get("title") or ""), out)
    except Exception as e:
        post["cover_error"] = f"{e!r}"[:200]
        log(f"Cover for {cid} could not be made: {e!r}")
        return None


def _instagram_cover(cid: str, post: dict, config: dict, fb, home: Path, data: Path, log, make=None,
                     text: str | None = None) -> str:
    """Instagram takes a cover only as a public link at prepare time: the cover is hosted as an
    unpublished Facebook Page photo. "" (default frame) on any problem: never blocks the Reel."""
    if not config.get("covers"):
        return ""
    img = _cover_file(cid, post, data, log, False if _drawn_covers(config) else make, text)
    if not img:
        return ""
    try:
        return fb.public_image_url(home, img)
    except Exception as e:
        log(f"Instagram cover link for {cid} failed, the Reel keeps its default frame: {e!r}")
        return ""


def _drawn_covers(config: dict) -> bool:
    """"studio" and "gemini_app": the thumbnail is drawn by Gemini (Studio or the user's app), never composed here."""
    return config.get("covers") in ("studio", "gemini_app")


def _run_covers(state: dict, config: dict, now: datetime, yt, fb, home: Path, data: Path, log, make=None) -> None:
    """User's choice: an attractive cover (big hook text + the streamer's reaction) on every YouTube Short
    and Facebook Reel that is not public yet. Never blocks a post: MAX_ATTEMPTS tries per platform,
    then the post keeps its default frame."""
    if not config.get("covers") or state.get("bot_paused"):
        return
    studio = _drawn_covers(config)
    if studio:
        _studio_step(state, config, now, yt, home, data, log)
        _sync_youtube_thumbnails(state, now, yt, home, data, log)
    for cid, p in state["posts"].items():
        if cid in state["skipped"] or p.get("failed"):
            continue
        y, f = p.get("youtube") or {}, p.get("facebook") or {}
        todo = []
        if (not studio and y.get("video_id") and not y.get("cover") and not y.get("unscheduled")
                and _parse(y["publish_at"]) > now):  # studio mode: YouTube is the source, never overwritten
            todo.append(("youtube", y, lambda img, v=y["video_id"]: yt.set_thumbnail(home, v, img)))
        if (config.get("facebook_enabled", True) and f.get("video_id") and f.get("phase", "scheduled") == "scheduled"
                and not f.get("cover")
                and _parse(f["publish_at"]) > now):
            todo.append(("facebook", f, lambda img, v=f["video_id"]: fb.set_thumbnail(home, v, img)))
        todo = [t for t in todo if state.get("attempts", {}).get(cid, {}).get(f"{t[0]}_cover", 0) < MAX_ATTEMPTS]
        if not todo or not (data / f"{cid}.mp4").exists():
            continue
        img = _cover_file(cid, p, data, log, False if studio else make, _cover_text(state, cid, p))
        if not img:
            continue
        for name, rec, put in todo:
            try:
                put(img)
            except Exception as e:
                if is_network_error(e):
                    log(f"Cover for {cid} on {name}: network problem, will retry on a later run")
                    return
                n = _attempt(state, cid, f"{name}_cover")
                log(f"Cover for {cid} on {name} failed (attempt {n}): {e!r}")
                continue
            rec["cover"] = True
            log(f"Cover set on {name} for {cid}")
        save_state(state, home)


THUMB_SCENES = ("a sunny Vice City beach", "a luxury yacht deck on turquoise water", "a rooftop pool party at sunset",
                "Ocean Drive at golden hour beside a sports car", "a beach volleyball court", "a jet ski dock in Vice City")
THUMB_LOOKS = ("a red bikini", "a white bikini", "a neon pink bikini", "a black bikini with a sarong",
               "a blue striped bikini", "a leopard-print bikini", "a yellow bikini with sunglasses")
THUMB_POSES = ("walking away, seen from behind", "looking back over her shoulder", "standing in profile",
               "leaning on a railing")


def app_thumb_prompt(title: str, key: str) -> str:
    """The user's thumbnail style (25 Nov): a bikini girl in a realistic GTA 6 scene, a different bikini, scene and
    pose per clip, glowing outline, arrow and the clip's title as big text, for every Short. Always an adult
    video-game character, never explicit."""
    text = re.sub(r"\s*#\S+", "", title)
    text = re.sub(r"\s+in GTA ?(6|VI)\b", "", text, flags=re.I)
    text = re.sub(r"[^\w\s?!'.,-]", "", text).strip().upper()[:34].strip() or "WATCH THIS"
    n = sum(map(ord, key))  # the same clip always gets the same scene; clips differ
    return ("Create an image, vertical 9:16 portrait: a photorealistic GTA 6 in-game screenshot (realistic 3D game "
            "graphics, cinematic lighting, sharp detail; not a drawing, not a cartoon), as a YouTube Shorts thumbnail. "
            f"An attractive adult woman video-game character in {THUMB_LOOKS[n // 6 % len(THUMB_LOOKS)]} on "
            f"{THUMB_SCENES[n % len(THUMB_SCENES)]}, {THUMB_POSES[n // 42 % len(THUMB_POSES)]}, with a glowing white "
            "outline around her; a man in a floral shirt watching her in the foreground. Big bold white text with a thick black outline "
            f"at the top: '{text}', and a white hand-drawn arrow pointing at her. Bright saturated colours. Tasteful, "
            "not explicit.")


def _studio_step(state: dict, config: dict, now: datetime, yt, home: Path, data: Path, log, studio=None,
                 gem=autopost_gemini, per_run: int = 1, app=None) -> None:
    """User's choice, for every scheduled Short: YouTube Studio's Gemini thumbnail (best of its designs, picked
    by Gemini, with a GTA VI badge and a small caption) and the game title "Grand Theft Auto VI". Drives the
    Studio Chrome (autopost_studio); slow (minutes per Short), so `per_run` Shorts per run, MAX_ATTEMPTS each.
    Any failure leaves the Short as it is: never blocks a post."""
    import autopost_cover
    studio = studio or __import__("autopost_studio")
    done = 0
    for cid, p in state["posts"].items():
        y = p.get("youtube") or {}
        if (done >= per_run or not y.get("video_id") or y.get("studio") or y.get("unscheduled")
                or cid in state["skipped"] or _parse(y["publish_at"]) <= now + timedelta(minutes=30)
                or state.get("attempts", {}).get(cid, {}).get("studio", 0) >= MAX_ATTEMPTS):
            continue
        if cid in state.get("reuse_cover", []) and (data / f"{cid}-cover.jpg").exists():
            try:  # moved to another channel: keep the thumbnail it already had, no new Gemini round
                yt.set_thumbnail(home, y["video_id"], data / f"{cid}-cover.jpg")
                state["reuse_cover"].remove(cid)
                y["studio"] = True
                log(f"Thumbnail re-used for {cid}: {studio.set_game_title(y['video_id'])} game title")
            except Exception as e:
                log(f"Re-using the thumbnail for {cid} failed: {e!r}")
            save_state(state, home)
            continue
        done += 1
        try:
            out = data / f"{cid}-cover.jpg"
            if config.get("covers") == "gemini_app":  # user (25 Nov): the Gemini app draws it, 9:16, its own big text
                designs, best = [_app_cover(state, cid, p.get("title", ""), data, app)], 0
            else:
                designs = studio.gemini_designs(y["video_id"], data / "studio_thumbs")
                best = 0
                if len(designs) > 1:
                    try:
                        best = gem.choose_image(home, p.get("title", ""), designs, config["gemini_models"])
                    except Exception as e:
                        log(f"Gemini could not compare the designs for {cid}, using the first: {e!r}")
                autopost_cover.caption_image(designs[best], _cover_text(state, cid, p), out,
                                             logo=data / "assets" / "gta6_logo.png")
            yt.set_thumbnail(home, y["video_id"], out)
        except Exception as e:
            n = _attempt(state, cid, "studio")
            log(f"Studio thumbnail for {cid} failed (attempt {n}): {e!r}")
            if "signed out" in str(e):
                return  # every Short would fail the same way until the user signs in again
            continue
        y["studio"] = True
        y.pop("thumb_url", None)  # the sync below copies the new thumbnail to Facebook/Instagram
        log(f"Studio thumbnail set for {cid} (design {best + 1} of {len(designs)})")
        if any(e["clip"] == cid and _parse(slot) - now > timedelta(hours=1)
               for slot, e in state.get("ig_prepared", {}).items()):
            _drop_prepared(state, clip=cid)  # its Reel kept the old cover: prepared again this run with this one (user)
            log(f"Instagram Reel of {cid} will be prepared again with the new thumbnail")
        try:
            log(f"Game title for {cid}: {studio.set_game_title(y['video_id'])}")
        except Exception as e:
            log(f"Game title for {cid} not set: {e!r}")
        save_state(state, home)
    if done:
        try:
            studio.close_chrome()  # user's choice: no browser left open after the task
        except Exception as e:
            log(f"Could not close the Studio Chrome: {e!r}")


def _sync_youtube_thumbnails(state: dict, now: datetime, yt, home: Path, data: Path, log) -> None:
    """User's choice: the thumbnail picked in YouTube Studio (its Gemini "Get suggestions") is THE cover.
    Copy the Short's current vertical thumbnail to data/<clip>-cover.jpg whenever it changes, so the Facebook
    Reel (and an Instagram Reel not prepared yet) gets the same image. One videos.list call (1 quota unit)."""
    live = {cid: p for cid, p in state["posts"].items()
            if (p.get("youtube") or {}).get("video_id") and cid not in state["skipped"]
            # user (9 Dec): auto_clean deleted a finished clip's cover, this copied it back: "Freed 0 MB" every run
            and not _clip_finished(state, cid, et_date(now), now)
            and (_parse(p["youtube"]["publish_at"]) > now - timedelta(hours=6)
                 or (p.get("facebook") or {}).get("phase") == "scheduled")}
    if not live:
        return
    try:
        urls = yt.thumbnail_urls(home, [p["youtube"]["video_id"] for p in live.values()])
    except Exception as e:
        log(f"Thumbnail check failed, will retry on a later run: {e!r}")
        return
    for cid, p in live.items():
        y = p["youtube"]
        url = urls.get(y["video_id"])
        if not url or url == y.get("thumb_url"):
            continue
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "autopost/1.0"}),
                                        timeout=30) as r:
                (data / f"{cid}-cover.jpg").write_bytes(r.read())
        except OSError as e:
            log(f"Could not download the YouTube thumbnail of {cid}: {e!r}")
            continue
        y["thumb_url"] = url
        (p.get("facebook") or {}).pop("cover", None)  # re-push the new image to the Facebook Reel
        state.get("attempts", {}).get(cid, {}).pop("facebook_cover", None)
        log(f"Cover for {cid} taken from its YouTube thumbnail")


def _app_cover(state: dict, cid: str, title: str, data: Path, app=None) -> Path:
    """data/<clip>-cover.jpg drawn by the user's Gemini app: 9:16, the clip's cover label as big text (25 Nov)."""
    import autopost_cover
    app = app or __import__("autopost_myth")
    label = (state.get("titles", {}).get(cid) or {}).get("thumb") or title  # user: not always a question
    img = app.gemini_image(app_thumb_prompt(label, cid), data / "studio_thumbs" / f"{cid}_app.png")
    autopost_cover.caption_image(img, "", data / f"{cid}-cover.jpg", badge=False)  # 1080x1920 JPEG, nothing added
    return data / f"{cid}-cover.jpg"


def _run_instagram_prepare(state, config, clips, now, ig, home, data, log, yt_down=False,
                           events=None, fb=autopost_facebook, app=None) -> None:
    """Pre-upload Reels for slots in the next instagram_prepare_hours; the cloud bot publishes them."""
    if state.get("bot_paused"):
        return
    prepared = state.setdefault("ig_prepared", {})
    taken = {e["clip"] for e in prepared.values()}
    count: dict[str, int] = {}
    for slot_iso in prepared:
        d = et_date(_parse(slot_iso))
        count[d] = count.get(d, 0) + 1
    for p in state["posts"].values():
        i = p.get("instagram")
        if i:
            d = et_date(_parse(i.get("slot") or i["posted_at"]))
            count[d] = count.get(d, 0) + 1
    lo, hi = now + timedelta(minutes=10), now + timedelta(hours=config["instagram_prepare_hours"])
    for slot in _slots_around(now, config["instagram_slots_et"]):
        if not lo < slot <= hi or _iso(slot) in prepared:
            continue
        day = et_date(slot)
        if count.get(day, 0) >= config["instagram_per_day"]:
            continue
        pool = [(cid, p) for cid, p in state["posts"].items()
                if not p.get("instagram") and not p.get("failed") and cid not in taken
                and cid not in state["skipped"]
                and (p.get("youtube") or {}).get("publish_at")
                and et_date(_parse(p["youtube"]["publish_at"])) == day]
        if not pool:  # YouTube down, or (user, 30 Nov) it posts 1 a day while Instagram posts 2: a waiting clip
            fresh = [c for c in clips if c.id not in state["posts"] and c.id not in state["skipped"]
                     and c.id not in taken]
            if fresh:  # candidates() sorts best first; YouTube up: it keeps the best, Instagram gets the last
                # recorded in posts only after prepare succeeds, so a failed try leaves the clip eligible
                pick = fresh[0] if yt_down else fresh[-1]
                pool = [(pick.id, _post_record(pick))]
        while pool:
            cid, post = max(pool, key=lambda x: x[1]["viral"])
            path = data / f"{cid}.mp4"
            if path.exists():
                break
            _fail(state, cid, post, "file missing")
            log(f"Instagram: {cid} skipped, file missing")
            pool.remove((cid, post))
        else:
            continue
        c = _post_clip(cid, post)
        if (config.get("covers") == "gemini_app" and not (post.get("youtube") or {}).get("video_id")
                and not (data / f"{cid}-cover.jpg").exists()):
            tried, far = state.setdefault("ig_cover_tried", {}), slot - now > timedelta(hours=3)
            if far and cid in tried and now - _parse(tried[cid]) < timedelta(minutes=30):
                return  # user (2 Dec): the Reel waits for its cover; drawn again every 30 min until 3 h before
            try:  # an Instagram-only clip has no YouTube thumbnail to copy: the Gemini app draws its cover too
                _app_cover(state, cid, post.get("title", ""), data, app)
                __import__("autopost_studio").close_chrome()
            except Exception as e:
                tried[cid] = _iso(now)
                if far:
                    log(f"Instagram cover for {cid} not drawn, trying again in 30 min: {e!r}")
                    save_state(state, home)
                    return
                log(f"Instagram cover for {cid} not drawn, default frame: {e!r}")
        cover = _instagram_cover(cid, post, config, fb, home, data, log, text=_cover_text(state, cid, post))
        try:
            job = state["jobs"].get(c.job, {})
            caption = instagram_caption(c, _credit(job), config, job.get("campaign", ""))
            container = (ig.prepare_reel(home, path, caption, cover_url=cover) if cover
                         else ig.prepare_reel(home, path, caption))
        except Exception as e:
            if getattr(e, "code", None) == 190:
                _notice(state, "ig", "auth", IG_TOKEN_MSG, log, events)
                return
            if is_network_error(e):
                log(f"Instagram network problem, will retry on a later run: {e!r}")
                return
            n = _attempt(state, cid, "instagram")
            log(f"Instagram prepare failed for {cid} (attempt {n}): {e!r}")
            if n >= MAX_ATTEMPTS:
                _fail(state, cid, post, f"instagram: {e!r}"[:200])
                _emit(events, "failed", f"Instagram prepare failed 3 times, skipped: {post['title'] or cid}")
            return
        _notice_clear(state, "ig")
        state["posts"].setdefault(cid, post)
        prepared[_iso(slot)] = {"clip": cid, "container_id": container, "title": post["title"],
                                "prepared_at": _iso(now)}
        taken.add(cid)
        count[day] = count.get(day, 0) + 1
        log(f"Instagram: {cid} prepared for {_when(slot)}")
        save_state(state, home)


# ---------------------------------------------------------------------------
# Telegram cloud bot: what the laptop sends and how it applies the answer.
# ---------------------------------------------------------------------------

def _acks(state: dict) -> dict:
    a = state.setdefault("bot_acks", {})
    a.setdefault("commands", [])
    a.setdefault("ig_results", [])
    return a


def _clip_state(state: dict, cid: str, now: datetime) -> tuple[str, str]:
    if cid in state["skipped"]:
        return "skipped", state["skipped"][cid]
    p = state["posts"].get(cid) or {}
    yt = p.get("youtube") or {}
    if p.get("instagram") or (yt.get("publish_at") and _parse(yt["publish_at"]) <= now):
        return "posted", ""
    if yt.get("publish_at") or any(e["clip"] == cid for e in state.get("ig_prepared", {}).values()):
        return "scheduled", ""
    return "waiting", ""


def _snapshot_jobs(state: dict, config: dict, data: Path, now: datetime) -> list[dict]:
    titles = state.get("titles", {})
    out = []
    for jid, j in state["jobs"].items():
        rows = {c.id: (c.title, c.viral) for c in job_clips(jid, data, source_key(j))}
        for cid, c in state["posts"].items():  # clips whose files are cleaned up still count
            if c.get("job") == jid:
                rows[cid] = (c.get("title", ""), c.get("viral", 0))
        clips = []
        for cid, (title, viral) in rows.items():
            st, why = _clip_state(state, cid, now)
            clips.append({"clip": cid, "title": titles.get(cid, {}).get("title") or title,
                          "viral": viral, "state": st, "reason": why})
        # only active or recent jobs: every Worker invocation parses the snapshot (10 ms CPU limit)
        try:
            recent = _parse(j["added"]) > now - timedelta(days=30)
        except (KeyError, TypeError, ValueError):  # no usable date: keep the job listed
            recent = True
        if not (recent or not j.get("approved") or any(c["state"] in ("waiting", "scheduled") for c in clips)):
            continue
        out.append({"job": jid, "title": j.get("title", ""), "channel": j.get("channel", ""),
                    "approved": bool(j.get("approved")), "campaign": j.get("campaign", ""),
                    "clips": clips})
    return out


def channel_names(state: dict, home: Path, now: datetime, yt=autopost_youtube) -> dict:
    """{"main": GTA channel name, "myth": mythology channel name}, refreshed once a day (2 quota units)."""
    names = state.setdefault("channel_names", {})
    if names.get("at") and now - _parse(names["at"]) < timedelta(days=1):
        return names
    for key, h in (("main", home), ("myth", home / "mythology")):
        try:
            if (h / "youtube_token.json").exists():
                names[key] = yt.service(h).channels().list(part="snippet", mine=True).execute()["items"][0]["snippet"]["title"]
        except Exception:
            pass  # keep the last known name
    names["at"] = _iso(now)
    return names


@contextlib.contextmanager
def doing(text: str, home: Path | None = None):
    """Marks what this process is busy with, for the bot's "what are you doing?" (user, 26 Nov)."""
    f = (home or HOME) / "doing" / f"{os.getpid()}-{secrets.token_hex(3)}.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"text": text, "since": _iso(datetime.now(UTC))}), encoding="utf-8")
    try:
        yield
    finally:
        f.unlink(missing_ok=True)


def now_doing(state: dict, home: Path, data: Path, now: datetime) -> list[dict]:
    """Everything the laptop works on right now, as {"text", "since"}: live stream, tasks, NeonClipping edits."""
    out = []
    if state.get("pending_adds"):
        n = len(state["pending_adds"])
        out.append({"text": f"📥 {n} link{'s' if n > 1 else ''} waiting: type  neon  on the laptop to start clipping",
                    "since": ""})
    live = state.get("live") or {}
    if live.get("id"):
        who = f"{live['channel']}'s" if live.get("channel") else "a"
        out.append({"text": f"🔴 Watching {who} live stream and clipping its big moments: "
                            f"{live.get('clips_so_far', 0)} clips so far", "since": live.get("started", "")})
    for f in sorted((home / "doing").glob("*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            if now - _parse(d["since"]) < timedelta(hours=3):  # ponytail: a task killed with the laptop shows up to 3 h
                out.append(d)
            else:
                f.unlink(missing_ok=True)
        except (OSError, ValueError, KeyError):
            pass
    for f in data.glob("*.state.json"):
        try:
            if f.stat().st_mtime < now.timestamp() - 3600:
                continue  # no progress for an hour: crashed, not editing
            rec = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if rec.get("status") == "running":
            title = state["jobs"].get(f.name[:-len(".state.json")], {}).get("title", "")
            pct = f" ({round(rec['progress'] * 100)}%)" if isinstance(rec.get("progress"), (int, float)) else ""
            out.append({"text": f"🎞 Editing{' ' + title if title else ''}: {rec.get('stage') or 'working'}{pct}",
                        "since": ""})
    return out


def build_sync_payload(state: dict, config: dict, home: Path, data: Path, now: datetime,
                       events: list[dict]) -> dict:
    scheduled, posts, fb_scheduled, backlog = [], [], [], []
    names = state.get("channel_names") or {}
    cutoff = now - timedelta(days=30)
    for cid, p in state["posts"].items():
        yt, ig, fbk = p.get("youtube") or {}, p.get("instagram") or {}, p.get("facebook") or {}
        if _fb_done(p) and _parse(fbk["publish_at"]) > now and cid not in state["skipped"]:
            fb_scheduled.append({"clip": cid, "title": p.get("title", ""), "video_id": fbk["video_id"],
                                 "publish_at": fbk["publish_at"]})
        if yt.get("publish_at") and _parse(yt["publish_at"]) > now and not yt.get("unscheduled") \
                and not yt.get("deleted") and cid not in state["skipped"]:
            scheduled.append({"clip": cid, "title": p.get("title", ""), "video_id": yt["video_id"],
                              "publish_at": yt["publish_at"]})
            if not yt.get("held"):  # a held Short is private: it is no backlog
                backlog.append(yt["publish_at"])
        stamps = [t for t in (yt.get("uploaded_at"), ig.get("posted_at"),
                                  fbk.get("uploaded_at") if _fb_done(p) else None) if t]
        if stamps and max(_parse(t) for t in stamps) > cutoff:
            posts.append({"clip": cid, "job": p.get("job", ""), "title": p.get("title", ""),
                          "viral": p.get("viral", 0),
                          "campaign": state["jobs"].get(p.get("job"), {}).get("campaign", ""),
                          # taken down (skipped) or deleted by the user: not a YouTube video to count any more
                          "youtube_id": "" if yt.get("unscheduled") or yt.get("deleted_by_user") else yt.get("video_id", ""),
                          "youtube_at": yt.get("publish_at", ""),
                          "channel": names.get(yt.get("channel", ""), yt.get("channel", "")),
                          "instagram_id": ig.get("media_id", ""), "instagram_link": ig.get("permalink", ""),
                          "instagram_at": ig.get("posted_at", ""),
                          "facebook_id": fbk.get("video_id", "") if _fb_done(p) else "",
                          "facebook_at": fbk.get("publish_at", "") if _fb_done(p) else ""})
    for day, r in (state.get("myth") or {}).items():  # mythology Shorts: their own channel, views per channel
        if r.get("video_id") and r.get("publish_at") and _parse(r["publish_at"]) > cutoff:
            posts.append({"clip": f"myth-{day}", "job": "mythology", "title": r.get("title", ""), "viral": 0,
                          "campaign": "", "youtube_id": r["video_id"], "youtube_at": r["publish_at"],
                          "channel": names.get("myth", "mythology"), "instagram_id": "", "instagram_link": "",
                          "instagram_at": "", "facebook_id": "", "facebook_at": ""})
    try:
        cfg = autopost_instagram.load(home)
        ig_ok, fb_ok = bool(cfg.get("access_token")), bool(cfg.get("access_token") and cfg.get("page_id"))
    except Exception:
        ig_ok = fb_ok = False
    waiting = 0
    for jid in state["jobs"]:
        waiting += sum(1 for c in job_clips(jid, data) if c.ai and c.id not in state.get("titles", {})
                       and c.id not in state["posts"] and c.id not in state["skipped"])
    # user (5 Dec): /queue also lists hand-made uploads (e.g. the AI GTA Short) and the mythology Shorts. Mythology has
    # its own list: /pause holds only `scheduled`, with the gaming channel's login
    scheduled += [{"clip": f"gen-{vid}", "title": g.get("title", ""), "video_id": vid, "publish_at": g["publish_at"]}
                  for vid, g in (state.get("generated") or {}).items()
                  if g.get("publish_at") and _parse(g["publish_at"]) > now]
    myth_scheduled = [{"day": d, "title": r.get("title", ""), "video_id": r["video_id"], "publish_at": r["publish_at"]}
                      for d, r in sorted((state.get("myth") or {}).items())
                      if r.get("status") == "uploaded" and r.get("publish_at") and _parse(r["publish_at"]) > now]
    snapshot = {
        "last_run": state.get("last_run"), "paused": bool(state.get("bot_paused")),
        "youtube": {"connected": (home / "youtube_token.json").exists() and not state.get("yt_status"),
                    "paused_reason": state.get("youtube_paused"),
                    "backlog_until": max(backlog, default=None), "error": state.get("yt_status")},
        "instagram": {"connected": ig_ok and not state.get("ig_status"), "error": state.get("ig_status")},
        "facebook": {"connected": fb_ok, "error": state.get("fb_status"),
                     "enabled": bool(config.get("facebook_enabled", True))},
        "gemini": {"connected": bool(autopost_gemini.load_key(home)), "waiting": waiting},
        "disks": disk_usage(),
        "jobs": _snapshot_jobs(state, config, data, now), "doing": now_doing(state, home, data, now),
        "scheduled": scheduled, "fb_scheduled": fb_scheduled, "posts": posts, "campaigns": config.get("campaigns", []),
        "myth_scheduled": myth_scheduled, "snipx_on": snipx_on(config)}
    if state.get("story_update"):  # user (11 Dec): the bot tells AI Maker's news (not SnipX's while it is off)
        waiting = json.loads((data / "story" / "sent.json").read_text(encoding="utf-8")) \
            if (data / "story" / "sent.json").exists() else []
        snapshot["story"] = {**state["story_update"], "waiting": [s["name"] for s in waiting if not s.get("video_id")],
                             "limit_until": state.get("story_retry") or ""}
    plan = [{"slot_utc": slot, "container_id": e["container_id"], "clip": e["clip"], "title": e.get("title", "")}
            for slot, e in state.get("ig_prepared", {}).items()]
    acks = _acks(state)
    return {"now": _iso(now), "snapshot": snapshot, "events": list(events), "ig_plan": plan,
            "acks": {"commands": list(acks["commands"]), "ig_results": list(acks["ig_results"])}}


def _clips_ready_events(state: dict, config: dict, data: Path, home: Path, events: list) -> None:
    """One `clips_ready` event per job, when its titles are first all ready and it awaits approval."""
    sent = state.setdefault("clips_ready_sent", [])
    gem = titles_on(config, home)
    for jid, j in state["jobs"].items():
        if j.get("approved") or jid in sent or j.get("parent"):  # a spare clip is approved with its video
            continue
        clips = job_clips(jid, data, source_key(j))
        if not clips or (gem and any(c.ai and c.id not in state.get("titles", {}) for c in clips)):
            continue
        sent.append(jid)
        _emit(events, "clips_ready",
              f"{len(clips)} clips ready for {j.get('title') or jid}. Send /approve {jid} to post them.")


MYTH_TRIES = 6  # 22 Dec: Gemini was overloaded for hours and 3 tries (90 min) all failed


def _myth_step(state: dict, config: dict, now: datetime, home: Path, log, spawn=None) -> None:
    """Once a day, from prepare_from_ist, start making the mythology Short in a detached process (the Gemini
    app clips take minutes); `myth` uploads it to the mythology channel for time_ist."""
    m = config.get("mythology") or {}
    sample = m.get("sample") and not m.get("enabled")  # make one private sample for the user to approve
    if not (m.get("enabled") or sample) or state.get("bot_paused")             or not (home / "mythology" / "youtube_token.json").exists():
        return
    if sample and any(r.get("status") == "uploaded" for r in (state.get("myth") or {}).values()):
        return  # the sample is made: waiting for the user's approval
    ist = now.astimezone(IST)
    made = state.setdefault("myth", {})
    if ist.strftime("%H:%M") < m.get("prepare_from_ist", "09:00"):
        return
    target = myth_target(state, config, now)
    if target is None:
        return
    day = target.isoformat()
    rec = made.get(day)
    if rec and rec.get("retry_after"):  # Gemini's daily video limit: wait for its reset, then try again
        if now < _parse(rec["retry_after"]):
            return
        rec = {**rec, "tries": max(0, rec.get("tries", 1) - 1), "at": rec["retry_after"]}
        rec.pop("retry_after")
    if rec:  # retry a failed (or crashed) day: up to MYTH_TRIES tries, 30 minutes apart (Gemini is often overloaded)
        # making takes 20-40 min; longer means its process died (a laptop sleep): try again (was 3 h, user 1 Dec)
        stuck = rec.get("status") == "making" and now - _parse(rec["started"]) > timedelta(minutes=75)
        if not (rec.get("status") == "failed" or stuck) or rec.get("tries", 1) >= MYTH_TRIES or now - _parse(rec.get("at") or rec["started"]) < timedelta(minutes=30):
            return
    made[day] = {"status": "making", "started": _iso(now), "tries": (rec or {}).get("tries", 0) + 1,
                 **({"limit_told": True} if (rec or {}).get("limit_told") else {})}  # one limit message a day
    (spawn or _spawn)(["myth"])
    log(f"Mythology Short for {day}: being made")


def myth_day(m: dict, d) -> bool:
    """User (3 Dec): daily up to 5 Dec, then every other day: {"every_days": 2, "every_from": "2026-12-05"}."""
    if m.get("not_before") and d < date.fromisoformat(m["not_before"]):  # user (2 Jan): no uploads for 7 days
        return False
    every, start = m.get("every_days") or 1, m.get("every_from")
    return every <= 1 or not start or d < date.fromisoformat(start) or (d - date.fromisoformat(start)).days % every == 0


def myth_target(state: dict, config: dict, now: datetime):
    """The first day (today, tomorrow, the day after) whose mythology Short is not uploaded yet and can still go out on
    time. Once today's and tomorrow's exist this is the day after, so Shorts are ready up to two days ahead."""
    m = config.get("mythology") or {}
    h, mi = (int(x) for x in m.get("time_ist", "19:00").split(":"))
    today = now.astimezone(IST).date()
    for d in (today, today + timedelta(days=1), today + timedelta(days=2)):  # 23 Dec: two days ahead = a buffer for Gemini failures
        if not myth_day(m, d):
            continue
        pub = datetime(d.year, d.month, d.day, h, mi, tzinfo=IST)
        if pub - now >= timedelta(minutes=30) and ((state.get("myth") or {}).get(d.isoformat()) or {}).get("status") != "uploaded":
            return d
    return None


# user (11 Dec): a good font, not plain simple yellow words
FONT = ("Huge bold Hindi title lettering in a stylish decorative display font, 3D, glowing molten gold and fiery "
        "orange gradient with a dark outline, outer glow and sparks, like a blockbuster movie title (not plain flat "
        "yellow)")


def myth_thumb_prompt(title: str, scene: str = "", text: str = "") -> str:
    """The user's Gemini app draws a hook thumbnail: the story's question as big Hindi text (user, 2 Dec). With the
    story's thumb_scene (user, 22 Dec: no text, a shocking frame like the best Short's): the hero face to face with
    the opponent in the video's own 3D-animated look."""
    if scene:  # user (31 Dec): "always make mythology thumbnails like this design" = their Surasa Short's frame
        return ("Create an image, vertical 9:16 portrait: a photorealistic 3D CGI render, a still frame from a big-budget "
                "3D-animated Hindu-mythology film (Unreal Engine quality): real skin, scales, fur and cloth textures, real "
                "sunlight and soft shadows, depth of field. NOT an illustration, NOT a drawing or comic, no outlines. "
                f"The picture: {scene.strip()} "
                "BRIGHT clear daylight: vivid blue sky with soft white clouds, clean simple background, crisp and "
                "colourful, never dark, stormy, smoky or crowded. ONLY these two sides, large in the frame, seen from the "
                "knees or feet up: on one side the strange, giant, unbelievable thing (a huge wide-open mouth, a shocked "
                "face, an impossible size or body), on the other the calm, fearless one with a thin golden glow swirling "
                "around the body. It must look so strange that people stop scrolling and ask 'what is happening here?'. "
                "Do not show how the story ends. Respectful to the deities, true to traditional iconography, fully and "
                "decently clothed, no gore. Absolutely no text, no letters, no captions, no logo, no watermark.")
    question = (title.split("?")[0] + "?") if "?" in title else title.split("!")[0]
    story = re.sub(r"#\S+", "", title.split("?")[-1] if "?" in title else title).strip(" 😱🏹🚩🤯🔥")
    return ("Vertical 9:16 YouTube Shorts thumbnail for a Hindi Hindu-mythology story. Cinematic, photorealistic "
            f"devotional art with a divine glow: a dramatic close-up of the deity of this story ({story}), true to "
            f"traditional iconography, reverent. {FONT} across the top, "
            f"spelled exactly: '{question.strip()}'. High contrast and eye-catching. No other text.")


def _myth_public_step(state: dict, config: dict, home: Path, log, now: datetime, yt=autopost_youtube) -> None:
    """User (2 Jan): a mythology Short stays unlisted for `unlisted_hours` (24 h and a few more) after its upload, then
    it is scheduled for its day at time_ist."""
    hours = timedelta(hours=(config.get("mythology") or {}).get("unlisted_hours") or 0)
    for day, rec in (state.get("myth") or {}).items():
        if rec.get("status") != "uploaded" or not rec.get("unlisted_at") or rec.get("scheduled"):
            continue
        if now - _parse(rec["unlisted_at"]) < hours or now < _parse(rec.get("schedule_retry") or rec["unlisted_at"]):
            continue
        rec["schedule_retry"] = _iso(now + timedelta(minutes=30))  # an update costs quota: never every minute
        try:
            if yt.read_status(home / "mythology", rec["video_id"]).get("privacyStatus") != "unlisted":
                rec["scheduled"] = "by hand"  # the user made it public or private: theirs to decide
                log(f"Mythology Short for {day}: no longer unlisted, left as it is")
                continue
            pub = _parse(rec["publish_at"])
            while pub - now < timedelta(minutes=30):  # the laptop was off: the next morning
                pub += timedelta(days=1)  # ponytail: the gap to the next Short gets a day shorter
            yt.set_schedule(home / "mythology", rec["video_id"], pub, synthetic=True)
        except IndexError:  # not on YouTube any more: the user deleted it
            rec["status"] = "deleted"
            log(f"Mythology Short for {day}: deleted on YouTube, not scheduled")
            continue
        except Exception as e:
            log(f"Mythology Short for {day} could not be scheduled, tried again in 30 min: {e!r}")
            continue
        rec.update(scheduled=_iso(now), publish_at=_iso(pub))
        log(f"Mythology Short for {day}: scheduled")
        state.setdefault("bot_events", []).append({"kind": "myth", "text": (
            f"🕉 Mythology Short scheduled: {rec.get('title', '')}, public {pub.astimezone(IST):%d %b %H:%M} IST "
            f"https://youtu.be/{rec['video_id']}")})


def _myth_thumb_step(state: dict, config: dict, home: Path, data: Path, log, studio=None, gem=autopost_gemini,
                     yt=autopost_youtube, app=None) -> None:
    """The uploaded mythology Short gets a thumbnail: with mythology.thumb "gemini_app" (user, 2 Dec) the user's
    Gemini app draws a hook thumbnail with the question; else YouTube Studio's Gemini design (best one, picked by
    Gemini). 3 tries, then it keeps YouTube's own frame."""
    from PIL import Image
    for day, rec in sorted((state.get("myth") or {}).items(), reverse=True):  # the newest, not yet public, first
        if rec.get("status") != "uploaded" or rec.get("thumb") or rec.get("thumb_tries", 0) >= 3:
            continue
        rec["thumb_tries"] = rec.get("thumb_tries", 0) + 1
        studio = studio or __import__("autopost_studio")
        try:
            if (config.get("mythology") or {}).get("thumb") == "gemini_app":
                app = app or __import__("autopost_myth")
                out = data / "studio_thumbs" / f"myth_{rec['video_id']}.jpg"
                img = app.gemini_image(myth_thumb_prompt(rec.get("title", ""), rec.get("thumb_scene", ""), rec.get("thumb_text", "")),
                                       data / "studio_thumbs" / f"myth_{rec['video_id']}.png")
                Image.open(img).convert("RGB").save(out, "JPEG", quality=92)
                for n in range(3):  # 22 Dec: the laptop's link to Google drops now and then; do not redraw the image for that
                    try:
                        yt.set_thumbnail(home / "mythology", rec["video_id"], out)
                        break
                    except Exception:
                        if n == 2:
                            raise
                        time.sleep(20)
                rec["thumb"] = True
                img.unlink(missing_ok=True)
                out.unlink(missing_ok=True)
                log(f"Mythology hook thumbnail set for {day} (Gemini app)")
                save_state(state, home)
                return
            designs = studio.gemini_designs(rec["video_id"], data / "studio_thumbs")
            best = 0
            if len(designs) > 1:
                try:
                    best = gem.choose_image(home, rec.get("title", ""), designs, config["gemini_models"])
                except Exception as e:
                    log(f"Gemini could not compare the mythology designs, using the first: {e!r}")
            out = data / "studio_thumbs" / f"myth_{rec['video_id']}.jpg"
            Image.open(designs[best]).convert("RGB").save(out, "JPEG", quality=92)
            yt.set_thumbnail(home / "mythology", rec["video_id"], out)
            rec["thumb"] = True
            for f in designs + [out]:
                f.unlink(missing_ok=True)
            log(f"Mythology thumbnail set for {day} (design {best + 1} of {len(designs)})")
        except Exception as e:
            log(f"Mythology thumbnail for {day} failed (try {rec['thumb_tries']}): {e!r}")
            if "not reachable" in str(e) and rec.get("thumb_unreach", 0) < 4:  # 23 Dec: Chrome was still closing, not Gemini's fault
                rec["thumb_unreach"] = rec.get("thumb_unreach", 0) + 1
                rec["thumb_tries"] -= 1
                time.sleep(20)
        finally:
            try:
                studio.close_chrome()
            except Exception:
                pass
        save_state(state, home)
        return  # one per run: Studio's Gemini is slow


GENERIC_MYTH_TAGS = {"shorts", "hindumythology", "sanatandharma", "bhakti", "mythology", "hindu", "viral", "trending"}


def myth_title(title: str, tags: list[str], n: int = 5) -> str:  # user (10 Dec): 4-5 like the hits
    """The title plus its first `n` story-specific hashtags (user: e.g. '#ganesha #mahadev'), max 100 chars."""
    picks = [t.lstrip("#") for t in tags if t.lstrip("#").lower() not in GENERIC_MYTH_TAGS][:n]
    out = title.strip()
    for t in picks:
        if f"#{t.lower()}" not in out.lower() and len(out) + len(t) + 2 <= 100:
            out += f" #{t}"
    return out[:100]


def _limit_reset(error: str, now: datetime) -> datetime | None:
    """'Gemini video limit: Limit reached · Resets 3:42 AM' -> that time (IST, next occurrence) + 5 min."""
    m = re.search(r"Resets\s+(\d{1,2}):(\d{2})\s*([AP]M)", error, re.I)
    if not m:  # 11 Dec: a locked account shows no reset time: look again in 2 hours
        return now + timedelta(hours=2) if "Gemini video limit" in error else None
    h = int(m.group(1)) % 12 + (12 if m.group(3).upper() == "PM" else 0)
    t = now.astimezone(IST).replace(hour=h, minute=int(m.group(2)), second=0, microsecond=0)
    if t <= now:
        t += timedelta(days=1)
    return t + timedelta(minutes=5)


# user (10 Dec): no "AI" line, and the trending block the Aug-Sep hits had (no #ai). YouTube ignores every
# hashtag only past 60 (support.google.com/youtube/answer/6390658): 18 here + at most 5 story tags
MYTH_FOOTER = ("🔱 Hindu Mythology\n🕉️ Sanatan Dharma\n📖 Ramayana & Mahabharata\n✨ Divine Stories & Facts\n\n"
               "Subscribe for daily mythology Shorts and stay connected to the wisdom of Sanatan Dharma. 🙏\n\n"
               "#hindu #sanatandharma #sanatan #bhakti #jaishreeram #ramayan #mahabharat #krishna #shiv #mythology "
               "#hindumythology #shortvideo #ytshorts #youtubeshorts #shorts #viral #viralnow #trending")


# user (23 Dec): copy the October hits' upload settings (30 tags, English as the default language, Hindi audio); the
# AI tags of those uploads are left out (user, 10 Dec: never mark the videos as AI)
MYTH_CHANNEL_TAGS = ["mythology", "what if", "Mahabharat", "Ramayan", "Lord Krishna", "Lord Shiva", "Hanuman", "YouTube Shorts",
                     "mythology shorts", "Krishna stories", "Shiva stories", "Ramayan stories", "Mahabharat stories",
                     "viral shorts", "Indian mythology", "youtubeshorts", "shorts", "viralnow", "trendingnow", "watchnow",
                     "new", "krishna", "jaishreeram", "sanatandharma", "hindu", "foryou", "bhakti", "devotional"]


def myth_yt_tags(story_tags: list[str], limit: int = 480) -> list[str]:
    """The story's own tags first, then the channel's, within YouTube's 500-character tag limit."""
    out, size = [], 0
    for t in [*story_tags, *MYTH_CHANNEL_TAGS]:
        t = t.strip().lstrip("#")
        if not t or t.lower() in (x.lower() for x in out):
            continue
        cost = len(t) + (3 if " " in t else 1)  # a tag with a space is quoted; tags are comma separated
        if size + cost > limit:
            continue
        out.append(t)
        size += cost
    return out


def myth_description(title: str, story: str, tags: list[str]) -> str:
    """The user's description layout for every mythology Short (29 Nov)."""
    head = "\n".join(x for x in (f"{title} Hindu Mythology", story.strip(), " ".join("#" + t for t in tags)) if x)
    return f"🔱 Welcome to your destination for Hindu Mythology Shorts.\n\n{head}\n\n{MYTH_FOOTER}"


def snipx_on(config: dict) -> bool:
    return bool(config.get("youtube_enabled") or config.get("instagram_enabled"))


def _story_update(state: dict, now: datetime, data: Path = DATA) -> None:
    """The AI Maker channel's numbers for the bot's daily summary, read every 2 hours (user, 11 Dec)."""
    old = state.get("story_update") or {}
    if (STORY_HOME / "youtube_token.json").exists() and (not old.get("at") or now - _parse(old["at"]) >= timedelta(hours=2)):
        state["story_update"] = {**__import__("autopost_story").channel_update(STORY_HOME, data), "at": _iso(now)}


def _story_step(state: dict, config: dict, now: datetime, spawn=None) -> None:
    """Once a day at config story_daily (IST), a story video is made and sent on Telegram (user, 11 Dec)."""
    at, ist = config.get("story_daily"), now.astimezone(IST)
    if any(r.get("status") == "making" and now - _parse(r["started"]) < timedelta(minutes=75)
           for r in (state.get("myth") or {}).values()):
        return  # one Gemini job at a time: the mythology Short first, then the story (user, 13 Dec: both at laptop open)
    busy = state.get("gemini_busy")  # a story video or thumbnail is being made: one Gemini job at a time
    if busy and now - _parse(busy) < timedelta(minutes=90):
        return
    retry = state.get("story_retry")
    if retry and now >= _parse(retry):  # both Gemini accounts were at their limit: go on with the waiting video
        state.update(story_retry=_iso(now + timedelta(hours=2)), gemini_busy=_iso(now))
        (spawn or _spawn)(["story"])
        return
    thumb = state.get("story_thumb_at")
    if thumb and now >= _parse(thumb):  # user (13 Dec): a story thumbnail that failed is drawn again every 2 hours
        state.update(story_thumb_at=_iso(now + timedelta(hours=2)), gemini_busy=_iso(now))
        (spawn or _spawn)(["story-thumb"])
        return
    if not at or state.get("story_last") == ist.date().isoformat() or ist.strftime("%H:%M") < at:
        return
    state.update(story_last=ist.date().isoformat(), gemini_busy=_iso(now))
    (spawn or _spawn)(["story"])


# the laptop was too busy for Chrome (31 Dec: a film render took the whole processor), not Gemini saying no
CHROME_BUSY = re.compile(r"not reachable|did not start|gave no reply|did not take the prompt|prompt box|did not load|no 'Send message'", re.I)
CHROME_BUSY_RETRY = timedelta(minutes=15)


def _cmd_story(idea: str = "", home: Path = HOME, data: Path = DATA, story=None) -> str:
    """Make a story video and send it to the user's Telegram (they upload it from the phone)."""
    S = story or __import__("autopost_story")
    try:
        out = S.make(home, data, load_config(home)["gemini_models"], idea)
    except Exception as e:
        msg = f"❌ Story video failed: {e}"[:300]
        reset = _limit_reset(str(e), datetime.now(UTC))
        busy = not reset and bool(CHROME_BUSY.search(str(e)))
        reset = reset or (datetime.now(UTC) + CHROME_BUSY_RETRY if busy else None)
        _append_log(home, [f"Story video try failed: {e!r}"], datetime.now(UTC))  # the message does not say which step
        told = bool(load_state(home).get("story_retry"))
        # both Gemini accounts at their video limit (user, 11 Dec): the clips made are kept, _story_step goes on
        # after the reset and the user is told once; any other failure waits for the next day
        _mutate_state(home, lambda s, c: s.update(story_retry=_iso(reset)) if reset else s.pop("story_retry", None))
        if reset:
            msg = "" if told else ("⏳ The laptop is too busy for Chrome right now: I keep trying the story video every "
                                   "15 minutes and send it here when it is done.") if busy else (
                                   f"⏳ Both Gemini accounts reached their video limit: the story video continues "
                                   f"after it resets (~{reset.astimezone(IST):%H:%M} IST) and comes here then.")
            if not msg:
                return "The story video waits for the laptop." if busy else "The story video waits for the Gemini limit."
    else:
        _mutate_state(home, lambda s, c: s.pop("story_retry", None))
        try:  # user (13 Dec, again): they upload it UNLISTED from the phone; /schedule adds description + thumbnail
            S.send_video(home, load_state(home).get("tg_chat"), out["video"],
                         f"🎬 {out['name']}\n\nDownload it, upload it UNLISTED from your phone with your title, "
                         "then send me:\n/schedule <its link> [time, default 8 AM IST]")
            msg = ""
        except Exception as e:
            msg = f"🎬 Story video '{out['name']}' is made but could not be sent: {e}. It is in {out['video']}"[:400]
    if msg:
        _mutate_state(home, lambda s, c: s.setdefault("bot_events", []).append({"kind": "story", "text": msg}))
    return msg or "Story video sent on Telegram."


def _cmd_schedule(link: str, when: str = "", home: Path = HOME, data: Path = DATA, story=None) -> str:
    S = story or __import__("autopost_story")
    try:
        msg = S.schedule(STORY_HOME, data, link, datetime.now(UTC), when)
        if any(r.get("thumb_todo") for r in S._sent(Path(data) / "story")):
            _mutate_state(home, lambda s, c: s.setdefault("story_thumb_at", _iso(datetime.now(UTC) + timedelta(hours=2))))
    except autopost_youtube.AuthError:
        msg = "❌ The story channel is not signed in yet: run  autopost.py connect-story  on the laptop."
    except Exception as e:
        msg = f"❌ Could not schedule it: {e}"[:300]
    _mutate_state(home, lambda s, c: s.setdefault("bot_events", []).append({"kind": "story", "text": msg}))
    return msg


def _cmd_story_thumb(home: Path = HOME, data: Path = DATA, story=None) -> str:
    """Draw the story thumbnails that failed again (user, 13 Dec); _story_step runs it every 2 hours."""
    S = story or __import__("autopost_story")
    try:
        msg = S.retry_thumbs(STORY_HOME, data, datetime.now(UTC))
    except Exception as e:
        msg = ""
        _append_log(home, [f"Story thumbnail retry failed: {e!r}"], datetime.now(UTC))
    left = any(r.get("thumb_todo") for r in S._sent(Path(data) / "story"))
    _mutate_state(home, lambda s, c: (s.pop("gemini_busy", None), left or s.pop("story_thumb_at", None),
                                      msg and s.setdefault("bot_events", []).append({"kind": "story", "text": msg})))
    return msg or "No thumbnail set yet."


def _cmd_myth(home: Path = HOME, data: Path = DATA, myth=None, yt=autopost_youtube, now: datetime | None = None) -> str:
    """Make the next missing mythology Short (one day ahead) and schedule it on the mythology channel."""
    config, now, began = load_config(home), now or datetime.now(UTC), time.monotonic()
    # made early (user, 11 Dec: "do in evening"): the next posting day, not simply tomorrow (every other day)
    done = {d for d, r in (load_state(home).get("myth") or {}).items() if (r or {}).get("status") == "uploaded"}
    target = myth_target(load_state(home), config, now) or next(
        d for d in ((now.astimezone(IST) + timedelta(days=k)).date() for k in range(1, 15))
        if myth_day(config.get("mythology") or {}, d) and d.isoformat() not in done)  # never one day twice
    day = target.isoformat()
    try:
        myth = myth or __import__("autopost_myth")
        try:
            try:  # every title already on the channel: never the same story twice (user, 30 Nov)
                past = yt.channel_titles(home / "mythology") if hasattr(yt, "channel_titles") else []
            except Exception:
                past = []
            out = myth.make_daily_short(home, data, config["gemini_models"], past_titles=past)
        finally:
            try:  # user's choice: no browser left open after the task
                __import__("autopost_myth").close_browsers()  # both Gemini accounts
            except Exception:
                pass
        m = config.get("mythology") or {}
        h, mi = (int(x) for x in m.get("time_ist", "19:00").split(":"))
        pub = datetime(target.year, target.month, target.day, h, mi, tzinfo=IST)
        hidden = timedelta(hours=m.get("unlisted_hours") or 0)  # user (2 Jan): unlisted first, scheduled later
        while pub - (now + timedelta(seconds=time.monotonic() - began)) < hidden + timedelta(minutes=30):  # too late for its day: the next day
            pub += timedelta(days=1)
        if not m.get("enabled"):  # sample: stays private until the user approves it
            pub = None
        hidden = hidden if pub else None
        tags = [t.lstrip("#") for t in out.get("tags", []) if t.strip("#")]
        desc = myth_description(out["title"], out.get("description", ""), tags)
        vid = yt.upload(home / "mythology", out["video"], myth_title(out["title"], tags), desc, None if hidden else pub,
                        myth_yt_tags(tags), category="24", language="en", audio_language="hi", synthetic=True,
                        **({"privacy": "unlisted"} if hidden else {}))
        Path(out["video"]).unlink(missing_ok=True)  # YouTube has it now: free D:
        status = {"status": "uploaded", "video_id": vid, "title": out["title"], "publish_at": _iso(pub) if pub else "",
                  "thumb_text": out.get("thumb_text", ""), "thumb_scene": out.get("thumb_scene", "")}
        if hidden:
            status["unlisted_at"] = _iso(datetime.now(UTC))
        msg = (f"🕉 Mythology Short uploaded as UNLISTED: {out['title']} https://youtu.be/{vid} Watch it now. It is scheduled by "
               f"itself after {m['unlisted_hours']} hours, for {pub.astimezone(IST):%d %b %H:%M} IST. Don't like it? Delete it on YouTube."
               if hidden else
               f"🕉 Mythology Short scheduled: {out['title']}, public {pub.astimezone(IST):%d %b %H:%M} IST https://youtu.be/{vid}"
               if pub else f"🕉 Mythology SAMPLE (private, only you can see it): {out['title']} https://youtu.be/{vid}"
                           " Watch it, then tell Claude 'approve mythology' to start daily posts.")
    except Exception as e:
        status = {"status": "failed", "error": f"{e}"[:200], "at": _iso(datetime.now(UTC))}
        msg = f"Mythology Short failed (will retry, up to {MYTH_TRIES} tries a day): {e}"
        reset = _limit_reset(str(e), datetime.now(UTC))
        if reset:  # both accounts at their limit (user, 11 Dec): wait for the reset, tell the user once
            status.update(retry_after=_iso(reset), limit_told=True)
            told = ((load_state(home).get("myth") or {}).get(day) or {}).get("limit_told")
            msg = "" if told else (f"⏳ Both Gemini accounts reached their video limit: the mythology Short continues "
                                   f"after it resets (~{reset.astimezone(IST):%H:%M} IST).")
    finally:
        try:  # user's choice: no browser left open after the task
            __import__("autopost_myth").close_browsers()  # both Gemini accounts
        except Exception:
            pass
        for d in (data / "myth").glob("2*"):  # work folders of tries that failed before making anything
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()

    def record(s, c):
        s.setdefault("myth", {})[day] = {**(s.get("myth", {}).get(day) or {}), **status}
        if msg:
            s.setdefault("bot_events", []).append({"kind": "myth", "text": msg})
    _mutate_state(home, record)
    return msg or "The mythology Short waits for the Gemini limit."


def _spawn_add(url: str, campaign: str) -> None:
    _spawn(["add", url] + (["--campaign", campaign] if campaign else []))


def _spawn(args: list[str]) -> None:
    """Run `autopost.py <args>` detached: slow work (downloads, live start) never blocks a posting run."""
    argv = [sys.executable, str(ROOT / "autopost.py"), *args]
    # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW: outlives this run
    flags = {"creationflags": 0x00000008 | 0x00000200 | 0x08000000} if os.name == "nt" else {}
    subprocess.Popen(argv, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, **flags)


def _drop_prepared(state: dict, clip: str = "", container: str = "") -> None:
    for slot in [s for s, e in state.get("ig_prepared", {}).items()
                 if (clip and e["clip"] == clip) or (container and e["container_id"] == container)]:
        del state["ig_prepared"][slot]


def _apply_ig_result(state: dict, config: dict, r: dict, data: Path, log) -> None:
    cid, container = r.get("clip", ""), r.get("container_id", "")
    entry = next((e for e in state.get("ig_prepared", {}).values() if e["container_id"] == container), None)
    if r.get("status") == "published":
        p = state["posts"].get(cid)
        if p is None:  # fallback clip: never recorded in posts until now
            found = next((c for jid, j in state["jobs"].items()
                          for c in job_clips(jid, data, source_key(j)) if c.id == cid), None)
            p = state["posts"][cid] = _post_record(found) if found else {
                "title": (entry or {}).get("title", ""), "hook": "", "viral": 0}
        p["instagram"] = {"media_id": r.get("media_id", ""), "permalink": r.get("permalink", ""),
                          "posted_at": r.get("at") or _iso(datetime.now(UTC)), "slot": r.get("slot_utc", "")}
        _drop_prepared(state, container=container)
        log(f"Instagram: {cid} published by the bot -> {r.get('permalink', '')}")
    else:  # expired / missed / failed: the clip is prepared again later, no attempt counted
        _drop_prepared(state, container=container)
        log(f"Instagram: {cid} was {r.get('status')} ({r.get('error', '')}); it will be prepared again")


def _known_clip(state: dict, clip: str, data: Path) -> bool:
    return clip in state["posts"] or any(c.id == clip for jid, j in state["jobs"].items()
                                         for c in job_clips(jid, data, source_key(j)))


def delete_own_upload(state: dict, clip: str, home: Path, yt=autopost_youtube) -> str:
    """Delete a YouTube video that autopost uploaded and then withdrew (wrong render, never public).
    User's rule: only videos uploaded by this tool; the channel's earlier videos are never touched,
    so the video id comes from autopost's own withdrawn record, never from the caller."""
    p = state.get("withdrawn", {}).get(clip)
    y = (p or {}).get("youtube") or {}
    if not y.get("video_id"):
        raise PermissionError(f"{clip} is not a withdrawn autopost upload: refusing to delete anything")
    if y.get("deleted"):
        return f"{y['video_id']} was already deleted"
    try:
        yt.delete_video(home, y["video_id"])
        msg = f"Deleted our own withdrawn upload {y['video_id']}"
    except Exception as e:
        if getattr(getattr(e, "resp", None), "status", None) != 404:
            raise
        msg = f"{y['video_id']} was already gone from YouTube"
    y["deleted"] = _iso(datetime.now(UTC))
    return msg


def _cmd_skip(state: dict, clip: str, now: datetime, yt, home: Path, log, fb=None,
              data: Path = DATA) -> tuple[bool, str]:
    """(done, text). done False means a network problem: keep the command for the next sync."""
    if not _known_clip(state, clip, data):  # a typo must not end up in `skipped`
        return True, f"Unknown clip: {clip}"
    p = state["posts"].get(clip) or {}
    y = p.get("youtube") or {}
    yt_failed = False
    if y.get("video_id") and y.get("publish_at") and _parse(y["publish_at"]) > now and not y.get("unscheduled"):
        try:
            yt.set_schedule(home, y["video_id"], None)
        except Exception as e:
            if is_network_error(e):
                return False, ""
            log(f"Skip {clip}: could not unschedule on YouTube: {e!r}")
            yt_failed = True
        else:
            y["unscheduled"] = True
            state["youtube_slots"].pop(y["publish_at"], None)
    note = ""
    f = p.get("facebook")
    if f and (f.get("phase", "scheduled") != "scheduled" or _parse(f["publish_at"]) > now):
        try:
            (fb or autopost_facebook).delete_video(home, f["video_id"])
            p.pop("facebook")
        except Exception as e:
            if is_network_error(e):
                return False, ""  # retried on the next sync: the YouTube part above is idempotent
            log(f"Skip {clip}: could not delete the Facebook Reel: {e!r}")
            note = " Facebook would not delete its Reel: it may still publish."
    state["skipped"][clip] = "skipped from Telegram"
    _drop_prepared(state, clip=clip)
    if yt_failed:
        return True, f"Skipped {clip}, but YouTube would not unschedule it: it may still publish." + note
    return True, f"Skipped {p.get('title') or clip}." + note


def _apply_command(state: dict, config: dict, c: dict, now: datetime, yt, home: Path,
                   log, fb=None, data: Path = DATA) -> tuple[bool, str]:
    cmd, args = c.get("cmd"), [str(a) for a in c.get("args") or []]
    try:
        if cmd == "add":
            if not args or not re.match(r"^https?://", args[0]):
                return True, "That does not look like a video link."
            if not Neon(config, data).is_up():  # user (2 Dec): no auto-start; the link waits until `neon` is typed
                waiting = state.setdefault("pending_adds", [])
                if args[:2] not in waiting:
                    waiting.append(args[:2])
                return True, "📥 Link saved. NeonClipping is off: type  neon  on the laptop and it starts by itself."
            _spawn_add(args[0], args[1].strip() if len(args) > 1 else "")
            return True, "Started: downloading and making clips. I will message you when they are ready."
        if cmd == "live":
            if not args or not re.match(r"^https?://", args[0]):
                return True, "That does not look like a live stream link."
            if (state.get("live") or {}).get("id"):
                return True, "Already watching a live stream: /livestop it first."
            _spawn(["live", args[0]])
            return True, "🔴 Starting: finding the webcam, then watching and clipping every big moment."
        if cmd == "livenow":
            if not (state.get("live") or {}).get("id"):
                return True, "No live stream is being watched."
            Neon(config).live_clip_now(state["live"]["id"], 45)  # user: all clips 45 s
            return True, "✂️ Clipping the last 45 seconds."
        if cmd == "livestop":
            if not (state.get("live") or {}).get("id"):
                return True, "No live stream is being watched."
            _spawn(["livestop"])
            return True, "⏹ Stopping: the moment clips are kept and the whole recording becomes clips too."
        if cmd == "approve":
            approve(args[0], state, config, home)
            return True, f"Approved {args[0]}. Its clips will post automatically."
        if cmd == "skip":
            return _cmd_skip(state, args[0], now, yt, home, log, fb, data)
        if cmd == "story":  # user (11 Dec): a 50 s silent story video (was 30 s), sent on Telegram
            state.update(story_last=now.astimezone(IST).date().isoformat(), gemini_busy=_iso(now))
            _spawn(["story", " ".join(args)] if args else ["story"])
            return True, "🎬 Making a 50-second story video in your second Gemini account. It comes here in ~20 min."
        if cmd == "schedule":
            if not args or "youtu" not in args[0]:
                return True, "Usage: /schedule <YouTube link> [time, e.g. 19:00]"
            _spawn(["schedule", *args[:2]])
            return True, "⏳ Adding the description and thumbnail, then scheduling it."
    except (KeyError, IndexError):
        return True, f"Unknown job or clip: {args[0] if args else ''}"
    except Exception as e:
        log(f"Bot command {cmd} failed: {e!r}")
        return True, f"{cmd} failed: {e}"[:200]
    return True, f"Unknown command: {cmd}"


def _apply_reschedule(state: dict, config: dict, items: list, now: datetime, yt, home: Path, log,
                      events: list) -> None:
    svc, moved = None, 0
    ids = {it.get("video_id") for it in items} - {None}
    for p in state["posts"].values():  # mark all first: a network break must not leave some unmarked
        if (p.get("youtube") or {}).get("video_id") in ids:
            p["youtube"]["held"] = True
    if state.get("bot_paused"):
        return  # paused again before this run: keep them held; they are re-slotted after /resume
    for it in items:
        vid = it.get("video_id")
        cid, p = next(((k, v) for k, v in state["posts"].items()
                       if (v.get("youtube") or {}).get("video_id") == vid), (None, None))
        if p is None or cid in state["skipped"]:
            continue
        y = p["youtube"]
        if y.get("publish_at") and _parse(y["publish_at"]) > now and not y.get("unscheduled"):
            y.pop("held", None)  # a repeated video_id was already handled
            continue  # already re-slotted: the Worker entry just has not been cleared yet
        slots = open_youtube_slots(state, config, now)
        if not slots:
            log(f"Reschedule {cid}: no open YouTube slot yet, it stays private")
            continue
        try:
            svc = svc or yt.service(home)
            yt.set_schedule(home, vid, slots[0], svc=svc)
        except Exception as e:
            log(f"Reschedule {cid} failed: {e!r}")
            if is_network_error(e):
                break
            if getattr(getattr(e, "resp", None), "status", 0) == 404:  # deleted on YouTube: stop reserving a slot
                state["skipped"][cid] = "deleted on YouTube while held"
                _emit(events, "failed", f"{p.get('title') or cid} is gone from YouTube, so it was not re-slotted.")
            continue
        for k in [k for k, v in state["youtube_slots"].items() if v == cid]:
            del state["youtube_slots"][k]
        y["publish_at"] = _iso(slots[0])
        y.pop("unscheduled", None)
        y.pop("held", None)
        state["youtube_slots"][_iso(slots[0])] = cid
        state["youtube_held"] = [h for h in state.get("youtube_held", []) if h.get("video_id") != vid]
        moved += 1
        log(f"YouTube: {cid} re-scheduled for {_when(slots[0])}")
    if moved:
        _emit(events, "info", f"Re-scheduled {moved} paused video{'s' * (moved != 1)} on YouTube.")


def apply_sync_response(state: dict, config: dict, resp: dict, now: datetime, yt, home: Path,
                        data: Path, log, events: list, fb=None) -> bool:
    """Each step (and each item) is applied on its own: one bad entry must not block the others.
    Returns False when anything failed, so the caller skips cleanup on possibly stale state."""
    ok = True

    def step(name, fn, *a, critical=True):
        nonlocal ok
        try:
            fn(*a)
        except Exception as e:
            ok = ok and not critical
            log(f"Bot response: {name} not applied: {e!r}")

    if isinstance(resp, dict) and resp.get("chat_id"):  # the story video goes to this chat (user, 11 Dec)
        state["tg_chat"] = resp["chat_id"]
    acks = _acks(state)

    def ig_result(r):
        container = r.get("container_id")
        if container and container not in acks["ig_results"]:  # applied once; acked on the next sync
            _apply_ig_result(state, config, r, data, log)
            acks["ig_results"].append(container)

    def command(c):
        cid = c.get("id")
        if not cid or cid in acks["commands"]:
            return
        done, text = _apply_command(state, config, c, now, yt, home, log, fb, data)
        if done:
            acks["commands"].append(cid)
            _emit(events, "command_result", text)

    def paused_and_held():
        if "paused" in resp:
            state["bot_paused"] = bool(resp["paused"])
        if "held" in resp:
            state["youtube_held"] = list(resp["held"] or [])
            held = {h.get("video_id") for h in state["youtube_held"] if isinstance(h, dict)}
            held |= {i.get("video_id") for i in resp.get("reschedule") or [] if isinstance(i, dict)}
            held.discard(None)
            for p in state["posts"].values():  # held (or about to be re-slotted) keeps its files; others are free
                y = p.get("youtube")
                if y:
                    if y.get("video_id") in held:
                        y["held"] = True
                    else:
                        y.pop("held", None)

    def fb_reupload(it):
        # the Worker already deleted that video: record it even while paused (it protects the file from
        # clean.ps1); _facebook_pass waits for the unpause before uploading again
        p = state["posts"].get(it.get("clip")) or {}
        if it.get("video_id") and (p.get("facebook") or {}).get("video_id") == it["video_id"]:
            p.setdefault("fb_dropped", []).append(it["video_id"])
            p.pop("facebook")

    for r in resp.get("ig_results") or []:
        step("an Instagram result", ig_result, r, critical=False)  # retried next sync; files unaffected
    for c in resp.get("commands") or []:
        step("a command", command, c)
    step("pause/held", paused_and_held)
    step("reschedule", _apply_reschedule, state, config, resp.get("reschedule") or [], now, yt, home, log, events)
    for it in resp.get("fb_reupload") or []:
        step("a Facebook re-upload", fb_reupload, it)
    return ok


def _bot_sync(state, config, home, data, now, events, yt, log, bot, fb=None) -> bool:
    """Never raises: a bot problem must not stop posting. Events and acks stay until a sync works."""
    try:
        state["bot_events"] = (state.get("bot_events", []) + events)[-200:]
        try:
            channel_names(state, home, now, yt)  # once a day: the bot shows each channel by its current name
        except Exception:
            pass
        payload = build_sync_payload(state, config, home, data, now, state["bot_events"])
        resp = bot.sync(home, payload)
        acks = _acks(state)  # delivered: forget exactly what was sent
        acks["commands"] = [a for a in acks["commands"] if a not in payload["acks"]["commands"]]
        acks["ig_results"] = [a for a in acks["ig_results"] if a not in payload["acks"]["ig_results"]]
        state["bot_events"] = state["bot_events"][len(payload["events"]):]
    except Exception as e:  # BotError never carries the secret
        log(f"Bot sync failed: {e}")
        return False
    new_events: list[dict] = []
    try:
        ok = apply_sync_response(state, config, resp, now, yt, home, data, log, new_events, fb)
    except Exception as e:  # e.g. a response that is not a dict at all
        log(f"Bot response not fully applied: {e!r}")
        ok = False
    # replies made so far go out on the next sync even when a later step failed
    state["bot_events"] = (state["bot_events"] + new_events)[-200:]
    return ok  # False: state may be stale (paused/held not applied), so no cleanup this run


def _learn_pause(state: dict, home: Path, bot, log) -> None:
    """Ask the Worker whether /pause was sent before posting anything: the sync at the end of the run
    is too late (uploads would already be scheduled publicly). On failure the last known value is kept."""
    try:
        r = bot.state(home)
        if not isinstance(r, dict) or not isinstance(r.get("paused"), bool):
            raise ValueError("unexpected /state answer")
        state["bot_paused"] = r["paused"]
    except Exception as e:  # BotError never carries the secret
        log(f"Bot pause check failed, keeping paused={bool(state.get('bot_paused'))}: {e}")


def _clean_step(state, config, data, home, now, events, log) -> None:
    try:
        freed, finished = auto_clean(state, config, data, home, now)
        if freed:
            what = f" ({'; '.join(finished)}: done on YouTube + Instagram)" if finished else ""
            text = f"🧹 Freed {_size_text(freed)}{what}. 💾 {_disk_text()}"
            log(text)
            _emit(events, "info", text)
    except Exception as e:
        log(f"Auto-clean failed: {e!r}")


def _load_all(home: Path) -> tuple[dict, dict]:
    loaded = []
    for name, fn in (("config.json", load_config), ("state.json", load_state)):
        try:
            loaded.append(fn(home))
        except json.JSONDecodeError as e:
            hint = ("restore it from state.json.bak or ask for help" if name == "state.json"
                    else "fix or delete it")
            raise DamagedFile(f"{name} is damaged; {hint} - nothing was posted") from e
    return loaded[0], loaded[1]


def _append_log(home: Path, lines: list[str], now: datetime) -> None:
    home.mkdir(parents=True, exist_ok=True)
    stamp = now.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%SZ")
    with open(home / "autopost.log", "a", encoding="utf-8") as f:
        f.writelines(f"{stamp} {line}\n" for line in lines)


def run(now: datetime | None = None, youtube=autopost_youtube, instagram=autopost_instagram,
        home: Path = HOME, data: Path = DATA, gemini=autopost_gemini, bot=autopost_bot,
        facebook=autopost_facebook) -> list[str]:
    now = now or datetime.now(UTC)
    if not acquire_lock(home):
        _append_log(home, ["another run is active"], now)
        return ["another run is active"]
    lines: list[str] = []
    log = lines.append
    events: list[dict] = []
    try:
        try:
            config, state = _load_all(home)
        except DamagedFile as e:
            log(str(e))
            raise
        try:
            ig_connected = bool(instagram.load(home))
            ig_note = "Instagram not connected: run connect-instagram <token>"
        except Exception as e:  # e.g. a damaged instagram.json must not stop YouTube
            ig_connected, ig_note = False, f"Instagram unavailable: {e!r}"
        if config["instagram_enabled"] and not ig_connected:
            log(ig_note)
        if config["instagram_enabled"] and ig_connected:
            try:
                instagram.refresh_if_needed(home, now)
            except Exception as e:
                log(f"Instagram token refresh failed: {e!r}")
        state["last_run"] = _iso(now)
        try:
            start_pending_adds(state, config, data, log)
        except Exception as e:
            log(f"Waiting links not started: {e!r}")
        try:
            lines.extend(refresh_hashtag_pool(state, config, home, now, youtube))
        except Exception as e:
            log(f"Hashtag pool step failed: {e!r}")
        try:
            dub_step(state, config, data, home, log)
        except Exception as e:
            log(f"Dub step failed: {e!r}")
        try:
            lines.extend(ensure_titles(state, config, data, home, now, gemini))
        except Exception as e:
            log(f"Gemini titles step failed: {e!r}")
        try:
            lines.extend(rate_clips(state, config, data, home, gemini))
        except Exception as e:
            log(f"Boring check step failed: {e!r}")
        if bot_configured(home) and snipx_on(config):  # user (11 Dec): no SnipX news while its posting is off
            try:
                _clips_ready_events(state, config, data, home, events)
            except Exception as e:
                log(f"Bot clips-ready check failed: {e!r}")
        try:
            _myth_step(state, config, now, home, log)
            _myth_public_step(state, config, home, log, now, youtube)
            _myth_thumb_step(state, config, home, data, log)
        except Exception as e:
            log(f"Mythology step failed: {e!r}")
        _story_step(state, config, now)
        try:
            _story_update(state, now, data)
        except Exception as e:
            log(f"AI Maker channel numbers not read: {e!r}")
        if state.get("live"):  # watching a live stream: keep its clips, finish it when it ends
            try:
                import autopost_live
                log(autopost_live.step(state, config, Neon(config, data), data, log))
            except Exception as e:
                log(f"Live step failed: {e!r}")
        clips, skipped = candidates(state, config, data, home)
        # "below min score" is recomputed every run, so lowering min_score brings clips back
        skipped = {k: v for k, v in skipped.items() if v != "below min score"}
        state["skipped"].update(skipped)
        for cid, why in skipped.items():
            log(f"Skipped {cid}: {why}")
        if bot_configured(home):  # right before posting: the titles step above can take minutes
            _learn_pause(state, home, bot, log)
        yt_down = False
        if config["youtube_enabled"]:
            try:
                yt_down = _run_youtube(state, config, clips, now, youtube, home, data, log, events)
            except Exception as e:
                log(f"YouTube step failed: {e!r}")
        try:  # before Instagram: a Reel being prepared now must already have its YouTube Studio cover
            _run_covers(state, config, now, youtube, facebook, home, data, log)
        except Exception as e:  # covers are decoration: never let them stop the run
            log(f"Covers step failed: {e!r}")
        if config["instagram_enabled"] and ig_connected:
            feed = not config["youtube_enabled"] or bool(state["youtube_paused"]) or yt_down
            fresh = [c for c in clips if c.id not in state["posts"] and c.id not in state["skipped"]]
            try:
                if bot_configured(home):
                    _run_instagram_prepare(state, config, clips, now, instagram, home, data, log, feed, events,
                                           fb=facebook)
                    if config.get("facebook_enabled", True):  # user's choice 2026-11-24: Instagram only for now
                        _facebook_pass(state, config, now, facebook, home, data, log, events)
                else:
                    _run_instagram(state, config, fresh, now, instagram, home, data, log, feed)
            except Exception as e:
                log(f"Instagram step failed: {e!r}")
        if bot_configured(home):  # last, in its own isolation: posting is already done and saved
            save_state(state, home)
            # runs are every minute, but every sync costs the bot ~2 of its 1,000 free daily KV writes (limit hit on
            # 1 Dec): sync every BOT_SYNC_EVERY, or at once when there is news (events) for the user
            last = state.get("bot_synced_at")
            due = events or state.get("bot_events") or not last or now - _parse(last) >= BOT_SYNC_EVERY
            synced = due and _bot_sync(state, config, home, data, now, events, youtube, log, bot, facebook)
            if synced:  # cleanup only on state the Worker has just corrected (pause/hold/reschedule)
                state["bot_synced_at"] = _iso(now)
                _clean_step(state, config, data, home, now, state["bot_events"], log)
        else:
            _clean_step(state, config, data, home, now, events, log)
        save_state(state, home)
        return lines
    except DamagedFile:
        raise
    except Exception as e:  # nothing prints under pythonw, so leave a trace in autopost.log
        log(f"Run failed: {e!r}")
        raise
    finally:
        release_lock(home)
        if lines:
            _append_log(home, lines, now)


def status_text(state: dict, home: Path = HOME, now: datetime | None = None,
                data: Path | None = None, config: dict | None = None) -> str:
    now = now or datetime.now(UTC)
    out = []
    last = state.get("last_run")
    if not last:
        out.append("Last run: never  WARNING: posting has not run yet (is the scheduled task installed?)")
    else:
        stale = now - _parse(last) > timedelta(hours=1)
        out.append(f"Last run: {last}" + ("  WARNING: over 1 hour ago, posting may have stopped" if stale else ""))
    try:
        ig = autopost_instagram.load(home)
    except Exception:
        ig = None
    yt_ok = (home / "youtube_token.json").exists()
    out.append(f"YouTube: {'connected' if yt_ok else 'NOT connected'}; paused: {state['youtube_paused'] or 'no'}")
    out.append("Instagram: " + ("config damaged" if ig is None else
                                "connected" if ig.get("access_token") else "NOT connected"))
    if ig is not None and ig.get("access_token"):
        out.append("Facebook: " + ("connected" if ig.get("page_id") else
                                   "NOT connected (no Page id: run connect-instagram <token> again with "
                                   "pages_manage_posts)")
                   + (f"; last problem: {state['fb_status']}" if state.get("fb_status") else ""))
    if bot_configured(home):
        held = state.get("youtube_held") or []
        out.append("Telegram bot: connected" + ("; PAUSED from Telegram" if state.get("bot_paused") else "")
                   + (f"; {len(held)} YouTube video{'s' * (len(held) != 1)} held (private until resumed)"
                      if held else ""))
    else:
        out.append("Telegram bot: NOT connected (optional: run connect-telegram)")
    if autopost_gemini.load_key(home):
        waiting = 0
        for jid in state["jobs"] if data is not None else ():
            waiting += sum(1 for c in job_clips(jid, data) if c.ai and c.id not in state.get("titles", {})
                           and c.id not in state["posts"] and c.id not in state["skipped"])
        off = config is not None and not config.get("gemini_enabled", True)
        out.append("Gemini: " + ("connected but disabled" if off else
                                 f"connected; {waiting} clip{'s' * (waiting != 1)} waiting for titles"))
    else:
        out.append("Gemini: NOT connected (optional: save a key in gemini_key.txt)")
    out.append("Jobs:")
    out += [f"  {j} {'approved' if v.get('approved') else 'WAITING FOR APPROVAL'}  {v.get('title', '')}"
            for j, v in state["jobs"].items()] or ["  none"]
    out.append("Scheduled on YouTube:")
    sched = sorted((p["youtube"]["publish_at"], p["youtube"]["video_id"])
                   for p in state["posts"].values() if p.get("youtube") and not p["youtube"].get("unscheduled"))
    future = [(at, vid) for at, vid in sched if _parse(at) > now]
    held_ids = {h.get("video_id") for h in state.get("youtube_held") or []}
    out += [f"  https://youtu.be/{vid}  {_when(_parse(at))}" + ("  HELD: private on YouTube" if vid in held_ids else "")
            for at, vid in future] or ["  none"]
    out.append(f"  ({len(sched) - len(future)} already published)")
    out.append("Instagram:")
    out += [f"  {cid} (queued)" for cid in state["instagram_queue"]]
    out += [f"  {cid}: {p['instagram']['permalink'] or '(published)'}"
            for cid, p in state["posts"].items() if p.get("instagram")]
    out += [f"  {cid} FAILED: {p['failed']}" for cid, p in state["posts"].items() if p.get("failed")]
    if out[-1] == "Instagram:":
        out.append("  none")
    out.append("Skipped:")
    out += [f"  {cid}: {why}" for cid, why in state["skipped"].items()] or ["  none"]
    obtained = (ig or {}).get("obtained_at")
    if obtained:
        out.append(f"Instagram token age: "
                   f"{(now - datetime.fromisoformat(obtained.replace('Z', '+00:00'))).days} days")
    try:
        tail = (home / "autopost.log").read_text(encoding="utf-8").splitlines()[-5:]
    except OSError:
        tail = []
    out.append("Recent log:")
    out += [f"  {line}" for line in tail] or ["  (empty)"]
    return "\n".join(out)


def _mutate_state(home: Path, fn, tries: int = 300, sleep=time.sleep) -> None:
    """Load, change and save state under the run lock so a running upload is not overwritten.
    A run can hold the lock for minutes (Instagram processing), so wait up to ~15 min."""
    for i in range(tries):
        if acquire_lock(home):
            break
        if i == 0:
            print("Waiting for the current posting run to finish...")
        sleep(3)
    else:
        raise RuntimeError("A posting run is still in progress; try again in a few minutes.")
    try:
        config, state = _load_all(home)
        fn(state, config)
        save_state(state, home)
    finally:
        release_lock(home)


def _cmd_preview(job: str, home: Path = HOME, data: Path = DATA, gemini=autopost_gemini) -> str:
    """Titles are written once and stored, so run posts exactly what was previewed."""
    notes: list[str] = []
    _mutate_state(home, lambda s, c: notes.extend(ensure_titles(s, c, data, home, gemini=gemini)))
    config, state = _load_all(home)
    return "\n".join(notes + [preview(job, state, config, data=data, home=home)])


def _add_failed(home: Path, url: str, e: BaseException) -> None:
    """/add from Telegram runs detached with no console: queue a `failed` event with the reason."""
    if not bot_configured(home):
        return
    first = (str(e).strip().splitlines() or [type(e).__name__])[0]  # e.g. yt-dlp's bot check, "already added"
    text = f"Could not add {url}: {first}"[:300]
    try:
        _mutate_state(home, lambda s, c: s.setdefault("bot_events", []).append({"kind": "failed", "text": text}))
    except Exception:
        pass  # state is busy or damaged: the console (when there is one) still shows the error


def _cmd_add(url: str, campaign: str = "", home: Path | None = None) -> None:
    home = home or HOME
    try:
        scratch = {"jobs": {}}
        config, known = load_config(home), load_state(home)
        job = add_video(url, scratch, config, say=print, known=known,
                        pick=lambda u, t, c: pick_moments(u, t, c, home))
        if campaign:
            scratch["jobs"][job]["campaign"] = campaign

        def record(s, c):
            s["jobs"][job] = scratch["jobs"][job]
            if bot_configured(home):
                s.setdefault("bot_events", []).append({"kind": "added", "text": (
                    f"Added: {scratch['jobs'][job].get('title') or job}"
                    + (f" (campaign {campaign})" if campaign else "") + ". Clips are being made.")})
        try:
            _mutate_state(home, record)
        except Exception as e:
            raise RuntimeError(f"Job {job} was made but not recorded ({e}); "
                               f"run: autopost.py adopt {job}") from e
    except Exception as e:
        _add_failed(home, url, e)
        raise
    if scratch["jobs"][job]["approved"]:
        print(f"Added job {job}. It will post automatically once its clips are ready.")
    else:
        print(f"Added job {job}. When clips are ready: autopost.py preview {job}, "
              f"then autopost.py approve {job}")


NPX = "npx.cmd" if os.name == "nt" else "npx"
NPM = "npm.cmd" if os.name == "nt" else "npm"
GENERATED_TOML = "wrangler.generated.toml"


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _read_json(path: Path) -> dict:
    try:
        v = json.loads(path.read_text(encoding="utf-8"))
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def _platform_secrets(home: Path) -> dict[str, str]:
    """Every Worker secret the laptop files can supply; absent platforms are simply left out."""
    out: dict[str, str] = {}
    ig = _read_json(home / "instagram.json")
    if ig.get("access_token") and ig.get("user_id"):
        out["IG_TOKEN"], out["IG_USER_ID"] = ig["access_token"], str(ig["user_id"])
        if ig.get("page_id"):
            out["FB_PAGE_ID"] = str(ig["page_id"])
    client = _read_json(home / "client_secret.json")
    client = client.get("installed") or client.get("web") or {}
    refresh = _read_json(home / "youtube_token.json").get("refresh_token")
    if client.get("client_id") and client.get("client_secret") and refresh:
        out["YT_CLIENT_ID"], out["YT_CLIENT_SECRET"], out["YT_REFRESH_TOKEN"] = (
            client["client_id"], client["client_secret"], refresh)
    gem = autopost_gemini.load_key(home)
    if gem:
        out["GEMINI_KEY"] = gem
    return out


def _tool_env(home: Path, root: Path) -> dict:
    """Keep npm's cache, wrangler's login/config and its logs on this drive, and send no metrics.
    Secrets are never put in here: they travel over stdin only."""
    wr = Path(home)
    env = {**os.environ, "NPM_CONFIG_CACHE": str(root / "bot" / ".npm-cache"),
           "XDG_CONFIG_HOME": str(wr / "wrangler-home"), "WRANGLER_LOG_PATH": str(wr / "wrangler-logs"),
           "WRANGLER_SEND_METRICS": "false"}
    for k in ("XDG_CONFIG_HOME", "WRANGLER_LOG_PATH"):
        Path(env[k]).mkdir(parents=True, exist_ok=True)
    return env


def _save_bot(home: Path, **fields) -> None:
    """Merge into bot.json (kept even when setup stops half way, so a re-run resumes)."""
    _write_json_atomic(home / "bot.json", {**_read_json(home / "bot.json"), **fields})


def _known_secrets(home: Path, stdin: str | None = None) -> list[str]:
    """Every secret value this laptop holds (and any sent on stdin), longest first, for scrubbing."""
    bot = _read_json(home / "bot.json")
    vals = [_read_text(home / "telegram_token.txt"), bot.get("secret"), bot.get("webhook_secret"),
            *_platform_secrets(home).values()]
    try:
        vals += [str(v) for v in json.loads(stdin).values()] if stdin else []
    except (ValueError, AttributeError):
        pass
    return sorted({v for v in vals if v and len(v) > 3}, key=len, reverse=True)


def _tool_failure(step: str, r, home: Path, stdin: str | None = None) -> RuntimeError:
    """The last lines of wrangler's own output say what went wrong; secrets are scrubbed anyway."""
    out = ((getattr(r, "stdout", "") or "") + "\n" + (getattr(r, "stderr", "") or "")).strip()
    for secret in _known_secrets(home, stdin):
        out = out.replace(secret, "***")
    tail = "\n".join(out.splitlines()[-15:])
    msg = f"{step} failed (exit {r.returncode})"
    if tail:
        msg += "\n--- last lines of the output ---\n" + tail + "\n---"
    if re.search(r"workers\.dev subdomain|register a workers\.dev|onboard", out, re.I):
        msg += ("\nYour Cloudflare account has no workers.dev subdomain yet. Create one (free): Cloudflare "
                "dashboard -> Workers & Pages -> choose a subdomain, then run connect-telegram again.")
    return RuntimeError(msg + f"\nFull wrangler logs: {Path(home) / 'wrangler-logs'}")


def _kv_namespace(run_cmd, home: Path, root: Path) -> str:
    kw = {"cwd": str(root / "bot"), "env": _tool_env(home, root), "capture_output": True, "text": True,
          "encoding": "utf-8", "errors": "replace"}  # wrangler prints emoji; Windows' default cp1252 crashes
    r = run_cmd([NPX, "wrangler", "kv", "namespace", "create", "AUTOPOST"], **kw)
    out = (getattr(r, "stdout", "") or "") + (getattr(r, "stderr", "") or "")
    if r.returncode == 0:
        m = re.search(r'"?id"?\s*[=:]\s*"([0-9a-fA-F]{32})"', out)
        if not m:
            raise RuntimeError("could not find the KV namespace id in wrangler's output")
        return m.group(1)
    if "already exists" not in out.lower():
        raise _tool_failure("creating the KV namespace", r, home)
    # a lost kv_id: the namespace exists from an earlier run, so find it by title
    r = run_cmd([NPX, "wrangler", "kv", "namespace", "list"], **kw)
    try:
        found = [n for n in json.loads(r.stdout or "[]") if str(n.get("title", "")).endswith("AUTOPOST")]
    except (ValueError, AttributeError):
        found = []
    if r.returncode != 0 or not found or not found[0].get("id"):
        raise RuntimeError("the KV namespace already exists but could not be found with `kv namespace list`")
    return found[0]["id"]


def _wrangler(run_cmd, root: Path, step: str, *argv: str, stdin: str | None = None,
              capture: bool = True, home: Path | None = None) -> str:
    """Runs a command in bot/. A failure shows the scrubbed end of the output (see _tool_failure)."""
    kw = {"cwd": str(root / "bot"), "env": _tool_env(home, root)}
    if capture:
        kw.update(capture_output=True, text=True, encoding="utf-8", errors="replace")
    if stdin is not None:
        kw["input"] = stdin
    r = run_cmd(list(argv), **kw)
    if r.returncode != 0:
        raise _tool_failure(step, r, home, stdin)
    return (getattr(r, "stdout", "") or "") + (getattr(r, "stderr", "") or "") if capture else ""


def _bulk(run_cmd, home: Path, root: Path, secrets_: dict) -> None:
    # secrets go over stdin: never in argv (visible to other processes) or in a temp file
    _wrangler(run_cmd, root, "pushing secrets", NPX, "wrangler", "secret", "bulk",
              "--config", GENERATED_TOML, stdin=json.dumps(secrets_), home=home)


def push_bot_secrets(home: Path, root: Path, run_cmd=subprocess.run) -> None:
    cfg = autopost_bot.load(home)
    token = _read_text(home / "telegram_token.txt")
    if not cfg or not token or not cfg.get("webhook_secret"):
        raise RuntimeError("bot is not set up: run connect-telegram")
    _bulk(run_cmd, home, root, {"TELEGRAM_TOKEN": token, "WEBHOOK_SECRET": cfg["webhook_secret"],
                          "LAPTOP_SECRET": cfg["secret"], **_platform_secrets(home)})


def _telegram(http, token: str, method: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}", method="POST",
        data=json.dumps(body or {}).encode("utf-8"), headers={"Content-Type": "application/json"})
    try:
        if http is None:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
        else:
            raw = http(req)
        out = json.loads(raw)
    except urllib.error.HTTPError as e:  # the URL holds the token: report the status only
        raise RuntimeError(f"Telegram {method} failed (HTTP {e.code})") from None
    except Exception as e:
        raise RuntimeError(f"Telegram {method} failed ({type(e).__name__})") from None
    if not out.get("ok"):
        raise RuntimeError(f"Telegram {method} was refused")
    return out


def connect_telegram(home: Path, root: Path, run_cmd=subprocess.run, http=None, say=print) -> int:
    try:
        token = _read_text(home / "telegram_token.txt")
        if not token:
            raise RuntimeError(f"Save the BotFather token in {home / 'telegram_token.txt'} first")
        _telegram(http, token, "getMe")
        say("Telegram token is valid.")
        old = _read_json(home / "bot.json")  # a re-run resumes: same secrets, same KV namespace
        laptop_secret = old.get("secret") or secrets.token_urlsafe(32)
        webhook_secret = old.get("webhook_secret") or secrets.token_urlsafe(32)
        pair_code = f"{secrets.randbelow(10 ** 6):06d}"
        _save_bot(home, secret=laptop_secret, webhook_secret=webhook_secret)
        say("Installing the bot's packages...")
        _wrangler(run_cmd, root, "npm install", NPM, "install", "--cache", ".npm-cache", home=home)
        if not _whoami_ok(run_cmd, home, root):
            say("Signing in to Cloudflare: a browser window will open.")
            _wrangler(run_cmd, root, "wrangler login", NPX, "wrangler", "login", capture=False, home=home)
        kv_id = old.get("kv_id")
        if not kv_id:
            kv_id = _kv_namespace(run_cmd, home, root)
            _save_bot(home, kv_id=kv_id)  # right away: a failure below must not lose it
        template = (root / "bot" / "wrangler.template.toml").read_text(encoding="utf-8")
        (root / "bot" / GENERATED_TOML).write_text(template.replace("__KV_ID__", kv_id), encoding="utf-8")
        say("Deploying the bot to Cloudflare...")
        out = _wrangler(run_cmd, root, "wrangler deploy", NPX, "wrangler", "deploy", "--config",
                        GENERATED_TOML, home=home)
        m = re.search(r"https://[A-Za-z0-9.-]+\.workers\.dev", out)
        if not m:
            raise RuntimeError("could not find the workers.dev address in wrangler's output. If your Cloudflare "
                               "account has no workers.dev subdomain yet, create one (free): Cloudflare dashboard "
                               "-> Workers & Pages -> choose a subdomain, then run connect-telegram again. "
                               f"Full wrangler logs: {Path(home) / 'wrangler-logs'}")
        worker_url = m.group(0)
        _bulk(run_cmd, home, root, {"TELEGRAM_TOKEN": token, "WEBHOOK_SECRET": webhook_secret,
                                    "LAPTOP_SECRET": laptop_secret, "PAIR_CODE": pair_code,
                                    **_platform_secrets(home)})
        # the Worker now holds these secrets: bot.json must match even if setWebhook fails
        _save_bot(home, worker_url=worker_url, secret=laptop_secret, webhook_secret=webhook_secret,
                  kv_id=kv_id)
        _telegram(http, token, "setWebhook", {"url": f"{worker_url}/telegram", "secret_token": webhook_secret,
                                              "allowed_updates": ["message"]})
    except Exception as e:
        say(f"connect-telegram failed: {e}")
        return 1
    say(f"Bot deployed at {worker_url}")
    say(f"Last step: open Telegram and send  /start {pair_code}  to @SnipXClipsBot")
    return 0


def _whoami_ok(run_cmd, home: Path, root: Path) -> bool:
    r = run_cmd([NPX, "wrangler", "whoami"], cwd=str(root / "bot"), env=_tool_env(home, root),
                capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = ((getattr(r, "stdout", "") or "") + (getattr(r, "stderr", "") or "")).lower()
    return r.returncode == 0 and "not authenticated" not in out


TASK_NAME = "NeonClipping Autopost"
TASK_SETTINGS_PS = (
    # Priority 5 = normal. Windows gives tasks 7 (below normal), Chrome inherits it, and a film render starved both (31 Dec)
    "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
    f"-StartWhenAvailable -MultipleInstances IgnoreNew -Priority 5; Set-ScheduledTask -TaskName '{TASK_NAME}' -Settings $s")


def install_task_commands(root: Path = ROOT) -> list[list[str]]:
    py, script = root / ".venv" / "Scripts" / "pythonw.exe", root / "autopost.py"
    # every minute (user, 29 Nov: retries after 1 min, not 5); an overlapping run just exits ("another run is active")
    return [["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", "1",
             "/TN", TASK_NAME, "/TR", f'"{py}" "{script}" run'],
            # a laptop must keep posting on battery and catch up after sleep
            ["powershell", "-NoProfile", "-Command", TASK_SETTINGS_PS]]


def _cmd_install_task() -> int:
    for cmd in install_task_commands():
        if subprocess.call(cmd):
            return 1
    return 0


HELP = """usage: autopost.py <command>
  add <url> [--campaign NAME]
  live <url>              watch a live stream and clip its big moments
  livestop                stop watching; the whole recording becomes clips too
                          download a video, make clips, schedule them
  adopt <job>             take over a clip job you already made by hand
  preview <job>           show what would post, and when
  approve <job>           allow a job to post (the first approve turns review off)
  run                     post what is due (the scheduled task runs this)
  status                  jobs, schedule, Instagram queue, problems
  keep-list               clip files that must not be deleted
  connect-youtube         sign in to YouTube (needs data/autopost/client_secret.json)
  connect-mythology       sign in the mythology channel (a second YouTube login)
  connect-story           sign in the story channel (a third YouTube login)
  story [idea]            make a 50 s silent story video and send it on Telegram
  schedule <link> [time]  add description + thumbnail to the uploaded story video and schedule it
  connect-instagram <token>
                          token = long-lived Facebook user access token from Graph API
                          Explorer, extended in the Access Token Debugger. Grant: pages_show_list,
                          pages_read_engagement, pages_manage_posts, instagram_basic,
                          instagram_content_publish, instagram_manage_insights, business_management
                          (pages_manage_posts is needed for Facebook Page Reels)
  connect-telegram        deploy the Telegram bot to Cloudflare and pair it
  resume-youtube          resume after a YouTube lock is cleared
  install-task            run every 15 minutes with Task Scheduler"""

ARGS = {"add": 1, "adopt": 1, "preview": 1, "approve": 1, "connect-instagram": 1, "live": 1, "livestop": 0, "myth": 0,
        "run": 0, "status": 0, "keep-list": 0, "connect-youtube": 0, "resume-youtube": 0, "connect-mythology": 0,
        "install-task": 0, "connect-telegram": 0,
        "connect-story": 0, "story": (0, 1), "schedule": (1, 2), "story-thumb": 0}  # a tuple: optional last argument


def _repush_secrets() -> None:
    if bot_configured(HOME):
        try:
            push_bot_secrets(HOME, ROOT)
            print("Updated the Telegram bot's credentials.")
        except Exception as e:
            print(f"Could not update the Telegram bot's credentials ({e}); run connect-telegram.")


def _dispatch(cmd: str, args: list[str], campaign: str = "") -> int:
    if cmd == "story":
        try:
            with doing("🎬 Making a story video in your second Gemini account"):
                print(_cmd_story(" ".join(args)))
        finally:
            _mutate_state(HOME, lambda s, c: s.pop("gemini_busy", None))
        return 0
    if cmd == "story-thumb":
        with doing("🖼️ Drawing the story thumbnail again in your Gemini app"):
            print(_cmd_story_thumb())
        return 0
    if cmd == "schedule":
        print(_cmd_schedule(args[0], args[1] if len(args) > 1 else ""))
        return 0
    if cmd == "myth":
        with doing("🎬 Making the next mythology Short in your Gemini app"):
            print(_cmd_myth())
        return 0
    if cmd in ("live", "livestop"):
        import autopost_live
        config = load_config(HOME)
        busy = doing("🔴 Starting the live stream: finding the webcam" if cmd == "live"
                     else "⏹ Finishing the live stream: turning the whole recording into clips")
        try:
            busy.__enter__()
            if cmd == "live":
                lid = [None]
                _mutate_state(HOME, lambda s, c: lid.__setitem__(0, autopost_live.start(args[0], s, c, Neon(c), DATA,
                                                                                      info=source_info)))
                msg = f"🔴 Watching {args[0]}: every big moment becomes a clip. /livenow to clip now, /livestop to finish."
            else:
                out = [""]
                _mutate_state(HOME, lambda s, c: out.__setitem__(0, autopost_live.step(s, c, Neon(c), DATA, print, stop=True)))
                msg = out[0]
        except Exception as e:
            msg = f"Live failed: {e}"
        finally:
            busy.__exit__(None, None, None)
        print(msg)
        try:
            _mutate_state(HOME, lambda s, c: s.setdefault("bot_events", []).append({"kind": "live", "text": msg}))
        except Exception:
            pass
        return 0
    if cmd == "add":
        with doing(f"✂️ Finding the best moments and making clips from {args[0]}"):
            _cmd_add(args[0], campaign)
    elif cmd == "adopt":
        _mutate_state(HOME, lambda s, c: adopt(args[0], s, c))
        print(f"Adopted job {args[0]}.")
    elif cmd == "approve":
        _mutate_state(HOME, lambda s, c: approve(args[0], s, c, HOME))
        print(f"Approved job {args[0]}.")
    elif cmd == "resume-youtube":
        _mutate_state(HOME, lambda s, c: s.update(youtube_paused=None))
        print("YouTube resumed.")
    elif cmd == "preview":
        print(_cmd_preview(args[0]))
    elif cmd == "run":
        print("\n".join(run()))
    elif cmd == "status":
        config, state = _load_all(HOME)
        print(status_text(state, HOME, data=DATA, config=config))
    elif cmd == "keep-list":
        config, state = _load_all(HOME)
        print("\n".join(sorted(files_to_keep(state, config, home=HOME))))
    elif cmd == "connect-youtube":
        print(f"Connected to YouTube channel: {autopost_youtube.connect(HOME)}")
        _repush_secrets()
    elif cmd == "connect-story":  # the story channel (user, 11 Dec): its own login folder
        STORY_HOME.mkdir(parents=True, exist_ok=True)
        shutil.copy(HOME / "client_secret.json", STORY_HOME / "client_secret.json")
        print(f"Connected the story channel: {autopost_youtube.connect(STORY_HOME)}")
    elif cmd == "connect-mythology":  # the second channel (mythology) has its own login folder
        MYTH_HOME.mkdir(parents=True, exist_ok=True)
        shutil.copy(HOME / "client_secret.json", MYTH_HOME / "client_secret.json")
        print(f"Connected the mythology channel: {autopost_youtube.connect(MYTH_HOME)}")
    elif cmd == "connect-instagram":
        print(f"Connected to Instagram account: {autopost_instagram.connect(HOME, args[0])}")
        _repush_secrets()
    elif cmd == "connect-telegram":
        return connect_telegram(HOME, ROOT)
    else:
        return _cmd_install_task()
    return 0


VIDEO_COMMANDS = ("myth", "story", "story-thumb")


def _keep_awake(cmd: str, kernel32=None) -> bool:
    """28 Dec: Windows slept after 10 idle minutes and cut a 20-40 min video job. Windows drops this request by itself
    when the process ends. Not for "run": that starts every minute, so the laptop would never sleep."""
    if cmd not in VIDEO_COMMANDS or (kernel32 is None and sys.platform != "win32"):
        return False
    import ctypes
    # ES_CONTINUOUS | ES_SYSTEM_REQUIRED: the screen may still turn off; closing the lid still sleeps
    return bool((kernel32 or ctypes.windll.kernel32).SetThreadExecutionState(ctypes.c_uint(0x80000001)))


def main(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:  # pythonw has no console streams
            stream.reconfigure(encoding="utf-8", errors="replace")
    cmd, args, campaign = (argv[0] if argv else ""), list(argv[1:]), ""
    if cmd == "add" and "--campaign" in args:
        i = args.index("--campaign")
        campaign = " ".join(args[i + 1:]).strip()  # an unquoted multi-word name still works
        args = args[:i]
        if not campaign:
            print(HELP)
            return 2
    want = ARGS.get(cmd)
    if not (len(args) in want if isinstance(want, tuple) else want == len(args)):
        print(HELP)
        return 2
    _keep_awake(cmd)
    try:
        return _dispatch(cmd, args, campaign)
    except DamagedFile as e:
        print(e)
    except KeyError as e:
        print(f"Unknown job or missing field: {e}")
    except Exception as e:  # includes yt-dlp download errors and Instagram/network errors
        print(f"Failed: {e}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
