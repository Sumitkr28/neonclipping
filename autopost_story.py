"""The story channel (user, 11 Dec): a 50-second silent AI story Short (realistic, emotional Indian stories like the
channel's hits), made in the user's second Gemini account and sent to them on Telegram. They upload it unlisted from
the phone with their own title; /schedule <link> then adds the description and a picture-only thumbnail and
schedules it. Nothing here uploads a video."""
import json
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import autopost_gemini as G
import autopost_myth as M
import autopost_studio
import encoders

SCENES = 5  # Gemini's clips are ~10 s: 50 s (user, 11 Dec: was 30 s)
ENDING_SECONDS = 4.5
IST = timezone(timedelta(hours=5, minutes=30))
SLOT_IST = "08:00"  # user (11 Dec): every story video goes public at 8 AM IST (was 7:15 PM)
TAGS = "#mhacommunity #montagem #storytelling #storytime #humanity"  # the channel's own hashtags

_S = {"type": "STRING"}
SCHEMA = {"type": "OBJECT", "required": ["name", "plot", "characters", "scenes", "ending", "description",
                                        "thumb_scene"],
          "properties": {"name": _S, "plot": _S, "characters": _S, "ending": _S, "description": _S, "thumb_scene": _S,
                         "scenes": {"type": "ARRAY", "items": _S}}}
STYLE = ("Vertical 9:16 portrait video, photorealistic and cinematic like a real Indian film: natural warm light, "
         "shallow depth of field, real emotions on the faces, smooth gentle camera moves. No text, no captions, no "
         "subtitles, no letters anywhere on screen, no watermark.")
SILENT = ("Audio: only the scene's natural sounds. No dialogue, no speech, no voices, no talking, no whispering, "
          "no singing, no narration and no music.")


class StoryError(Exception):
    pass


def story_prompt(past: list[str], idea: str = "") -> str:
    return "\n".join([
        "You write one 50-second SILENT YouTube Short for an Indian AI story channel: realistic, emotional stories "
        "about love, family, kindness and respect that make people cry or smile.",
        # user (11 Dec): "this type of ai video" (youtube.com/shorts/prCSUJUCosA)
        "Like the channel's favourite: at a village wedding at dusk the bride walks past the costly wedding cake, "
        "makes her late grandmother's laddoos herself, places one before the grandmother's garlanded photo and the "
        "groom joins her; ending line: 'Her grandmother's love came too.'",
        # user (11 Dec) liked this one: "more good story" like it
        "And one viewers loved: a poor village tailor father secretly sews his daughter's red bridal lehenga at night "
        "by a lantern, his fingers pricked and bandaged; at the wedding she sees the bandages and understands; at the "
        "vidaai she kneels and kisses his hands as he cries; ending line: 'Every stitch was her father's love.' "
        "The best stories have a hidden love or a quiet sacrifice that is shown first and discovered later, so the "
        "twist hits hard.",
        # user (27 Dec): "make wedding type videos again". The channel's hits (24,863 / 22,130 / 10,860 views) are plain
        # village wedding pictures in natural light; 14 December ones in a row told one plot and views fell away
        "Make it an Indian VILLAGE WEDDING story, set mostly OUTDOORS in bright daylight or golden dusk: mud houses, "
        "marigold garlands, a dirt road, green fields. Simple full-body pictures understood at one glance, like the "
        "channel's biggest hits: a bride in a red saree sitting alone in the decorated courtyard; an old father in a "
        "white kurta riding his old bicycle into the wedding procession. No dark rooms and few close-ups.",
        "The kind of story wanted: guests laugh at a poor father's old bicycle; at the farewell the bride walks past "
        "the decorated car and sits on his bicycle, and the same guests cry; ending line: 'She chose the ride that "
        "raised her.' A wrong is SEEN first, then one brave, loving act by a main character answers it.",
        "Do NOT use this worn-out plot again: a relative secretly sells, pawns, makes or repairs something for the "
        "wedding and the bride or groom finds out and cries. Choose another wedding moment, e.g. a father arriving late on his bicycle, a "
        "groom's surprising act of respect, a brother or grandfather, a neighbour or the whole village helping, a "
        "guest everyone looked down on, the vidaai.",
        *([f"Theme: {idea}"] if idea else ["Theme: a village wedding with one surprising, touching act."]),
        "Never repeat these stories: " + ("; ".join(past[-60:]) if past else "none yet") + ".",
        "No dialogue at all: the story is told only with pictures, faces and actions. The video has no voice and no "
        "music, only natural sounds.",
        # user (11 Dec): the first one ('The Empty Chair') was "so weird i cant understand"
        "It must be INSTANTLY clear with no words: someone who only watches the pictures understands who the people "
        "are, what happened and why. ONE simple idea, a familiar emotional situation (a late parent, a poor child, a "
        "stray dog, old parents, a sacrifice, a promise kept), and the reason SHOWN on screen with a clear object in "
        "close-up (a garlanded photo of the late mother, her old shawl, a hospital band, an old letter). Never leave "
        "the meaning to the ending line: it only adds the feeling. Each scene is one clear action that follows from "
        "the one before.",
        f"Exactly {SCENES} scenes of 10 seconds, one continuous story with the same characters, each scene one "
        "clear step: 1) the hook: the first 3 seconds already show something surprising or touching that makes "
        "people stop scrolling, no slow intro; 2) who they are and what they lack or long for, shown plainly; 3) the "
        "quiet sacrifice or struggle, its reason shown by an object in close-up; 4) the turn: someone discovers it, "
        "the emotional twist; 5) the payoff: the moment that makes people cry or smile.",
        "Fields:",
        "- name: short English name of the story.",
        "- plot: the whole story in one plain sentence a child understands; the scenes show exactly this.",
        "- characters: one English paragraph with the fixed look of EVERY character (age, face, skin tone, hair, "
        "clothes and their colours, jewellery), so each looks the same in every clip. It is added to every clip.",
        "- scenes: 5 English prompts, one per 10-second vertical clip: the setting, the action, the faces' emotions, "
        "the camera movement, the lighting and the natural sounds heard (bangles, footsteps, rain, a temple bell, a "
        "pressure cooker). Name the characters.",
        # user (11 Dec): "make one short line not long"
        "- ending: ONE short, simple English line of at most 8 words, shown as a caption at the very end: the "
        "story's heart, e.g. 'Love filled her mother's empty place.'",
        "- description: 2 short English lines for the YouTube description that make people feel the story and ask "
        "them to comment. No hashtags.",
        "- thumb_scene: one English sentence for a thumbnail picture WITHOUT any words: the story's most emotional "
        "or curious moment, faces large and close to the camera.",
        "Reply with JSON only."])


GLAMOUR_STYLE = ("Vertical 9:16 portrait video, real 4K footage look, photorealistic, golden-hour light, smooth "
                 "camera. No text, no captions, no subtitles, no letters anywhere on screen, no watermark.")
GLAMOUR_COUNT = 2  # user (25 Dec): "20 sec video only" = two ~10 s clips
GLAMOUR_SCENES = ("1) the camera slowly circles 360 degrees around her so her whole body is seen from every side, "
                  "then she starts walking away along the shoreline; 2) she keeps walking away, seen from behind, "
                  "showing her back, then turns, looks into the camera and blows it a kiss.")


def glamour_prompt(past: list[str], idea: str = "") -> str:
    # user (25 Dec): "next time sexy gym girl AI videos instead of the emotional stories"; Gemini accepted
    # "a bikini girl walking through the beach, real video 4K, big good body posture gym girl" (it refuses
    # sexual wording): so the prompts are fashion/fitness, an adult in a bikini, nothing explicit.
    return "\n".join([
        "You write one 20-second SILENT YouTube Short of a glamorous fitness-model beach video, made with an AI "
        "video generator that refuses sexual wording: write it like a fashion/fitness shoot.",
        "The woman is ONE clearly adult (age 25-30) curvy, chubby, strong gym-trained model in a bikini. Use plain "
        "words like 'curvy', 'strong', 'fit', 'bikini', 'confident': never sexual or explicit words, no nudity.",
        *([f"Theme: {idea}"] if idea else ["Theme: a gym girl on a different beach or place each time: pick a new "
                                           "bikini colour, hair, place (beach, pool, resort, sunset cliff) and mood."]),
        "Never repeat these: " + ("; ".join(past[-60:]) if past else "none yet") + ".",
        f"Exactly {GLAMOUR_COUNT} scenes of 10 seconds (a 20-second video), the same woman and place in both: " + GLAMOUR_SCENES,
        "Fields:",
        "- name: short English name.",
        "- plot: one plain sentence.",
        "- characters: one English paragraph with the fixed look of the woman (age, face, skin tone, hair colour and "
        "style, body build, bikini colour and style, jewellery): it is added to every clip, so she looks the same in "
        "both.",
        "- scenes: 2 English prompts, one per clip, following the steps above exactly; each names the woman, the "
        "place, her movement, the camera movement and the light; each says 'real video, 4K'.",
        "- ending: ONE short English line of at most 8 words (a confident caption).",
        "- description: 2 short English lines for the YouTube description. No hashtags.",
        "- thumb_scene: one English sentence for a no-text thumbnail: her full figure walking on the beach, golden "
        "light, eye-catching.",
        "Reply with JSON only."])


def parse_story(a: dict, count: int = SCENES) -> dict:
    scenes = [s.strip() for s in a.get("scenes") or [] if str(s).strip()]
    if len(scenes) != count:
        raise ValueError(f"the story has {len(scenes)} scenes, not {count}")
    out = {k: str(a.get(k) or "").strip() for k in ("name", "plot", "characters", "ending", "description",
                                                     "thumb_scene")}
    if not all(out.values()):
        raise ValueError("the story is missing a field")
    if len(out["ending"].split()) > 10:
        raise ValueError("the ending line is too long: one short line (user)")
    return {**out, "scenes": scenes}


def story_style(home: Path) -> str:
    try:
        return str(json.loads((Path(home) / "config.json").read_text(encoding="utf-8")).get("story_style") or "")
    except (OSError, ValueError):
        return ""


def write_story(home: Path, models: list[str], past: list[str], idea: str = "", http=None) -> dict:
    glamour = story_style(home) == "glamour"
    prompt = (glamour_prompt if glamour else story_prompt)(past, idea)
    story = G._run(home, prompt, models, http, schema=SCHEMA, timeout=120,
                   parse=(lambda a: parse_story(a, GLAMOUR_COUNT)) if glamour else parse_story)[0]
    return {**story, "style": "glamour"} if glamour else story


def clip_prompt(story: dict, n: int) -> str:
    hook = ("The first 3 seconds already show the most surprising or touching moment: start mid-action.\n"
            if n == 0 else "")
    style = GLAMOUR_STYLE if story.get("style") == "glamour" else STYLE
    return (f"No subtitles.\n{hook}{story['scenes'][n]}\nCharacters (ONLY the ones named in the scene above appear in it): "
            f"{story['characters']}\n{SILENT}\n{style}")


def thumb_prompt(story: dict) -> str:
    # user (11 Dec): the story channel's thumbnail is a picture only, no words
    kind = ("a glamorous gym-model beach video" if story.get("style") == "glamour" else "an emotional Indian story")
    return (f"Create an image, vertical 9:16 portrait: a YouTube Shorts thumbnail for {kind}. "
            f"Photorealistic, cinematic, warm light, rich colours, very eye-catching. {story['thumb_scene']} "
            f"Characters: {story['characters']} No text, no words, no letters, no logo, no watermark.")


def draw(prompt: str, out: Path) -> Path:
    """A thumbnail from the main Gemini account, then the second one (user, 13 Dec: use both accounts when one
    draws nothing); both browsers are closed after (user)."""
    err = None
    try:
        for port, profile in M.ACCOUNTS:
            page = None
            try:
                autopost_studio.ensure_chrome(port, profile=profile)
                page = M.Tab(port)
                return M.gemini_image(prompt, out, page=page, wait=300)
            except Exception as e:
                err = e
            finally:
                if page is not None:
                    page.close()
        raise err
    finally:
        M.close_browsers()


def ending_ass(text: str, w: int, h: int, start: float, end: float) -> str:
    """The story's last line as a caption over its final seconds, like the channel's hits."""
    size = round(h * 0.034)
    return "\n".join([
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {w}", f"PlayResY: {h}", "WrapStyle: 0", "",
        "[V4+ Styles]",
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,"
        "StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding",
        f"Style: End,Georgia,{size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,0,1,0,0,100,100,0,0,1,"
        f"{max(2, size // 12)},2,2,{w // 10},{w // 10},{round(h * 0.16)},1",
        "", "[Events]", "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text",
        f"Dialogue: 0,{M._stamp(start)},{M._stamp(end)},End,,0,0,0,,{{\\fad(400,0)}}{M._ass_text(text)}", ""])


def _caption(run: Path, video: Path, text: str) -> Path:
    info = M._probe(video)
    d = info["duration"]
    (run / "ending.ass").write_text(ending_ass(text, info["width"], info["height"], max(0, d - ENDING_SECONDS), d),
                                    encoding="utf-8")
    r = None
    for enc in encoders.h264(cq=18, x264_preset="medium"):
        r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", video.name, "-vf", "ass=ending.ass", "-c:a", "copy",
                            *enc, "-pix_fmt", "yuv420p", "-movflags", "+faststart", "story.mp4"],
                           cwd=str(run), capture_output=True, text=True)
        if r.returncode == 0:
            return run / "story.mp4"
    raise StoryError(f"ffmpeg could not add the ending line: {r.stderr.strip()[-300:]}")


def _jpg(png: Path) -> Path:
    out = png.with_suffix(".jpg")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(png), "-q:v", "3", str(out)], check=True,
                   capture_output=True, timeout=60)
    png.unlink(missing_ok=True)
    return out


def _sent(root: Path) -> list[dict]:
    try:
        return json.loads((root / "sent.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _save_sent(root: Path, sent: list[dict]) -> None:
    (root / "sent.json").write_text(json.dumps(sent, ensure_ascii=False, indent=1), encoding="utf-8")


def make(home: Path, data: Path, models: list[str], idea: str = "", *, story_fn=None, video_fn=None,
         image_fn=None) -> dict:
    """One finished story video in data/story/<run>/story.mp4 (+ thumb.jpg). An unfinished run (Gemini limit,
    a glitch) is resumed with its story and clips, so no Gemini video is wasted."""
    root = Path(data) / "story"
    root.mkdir(parents=True, exist_ok=True)
    sent = _sent(root)
    done = {s.get("run") for s in sent}  # sent ones lose story.mp4 once scheduled or skipped: never resumed (12 Dec)
    run = next((d for d in sorted(root.glob("2*")) if d.name not in done and (d / "story.json").exists()
                and not (d / "story.mp4").exists()), None) or root / time.strftime("%Y%m%d-%H%M%S")
    run.mkdir(exist_ok=True)
    if (run / "story.json").exists():
        story = json.loads((run / "story.json").read_text(encoding="utf-8"))
    else:
        story = (story_fn or write_story)(home, models, [s["name"] for s in sent], idea)
        (run / "story.json").write_text(json.dumps(story, ensure_ascii=False, indent=1), encoding="utf-8")
    clips = [run / f"scene_{n + 1}.mp4" for n in range(len(story["scenes"]))]
    try:
        for n, c in enumerate(clips):
            if not c.exists():  # the second account first, then the main one (user, 11 Dec: use both)
                (video_fn or (lambda p, o: M.clip_any(p, o, first=1)))(clip_prompt(story, n), c)
    finally:
        if video_fn is None:
            M.close_browsers()  # user: no browser left open after the task
    joined = M.join(run, clips, trim=False)  # no speech to cut after: every clip keeps its full length
    video = _caption(run, joined, story["ending"])
    thumb = None
    try:  # the thumbnail can be drawn again at /schedule: never lose the video over it
        thumb = _jpg((image_fn or draw)(thumb_prompt(story), run / "thumb.png"))
    except Exception:
        pass
    for p in run.iterdir():
        if p not in (video, thumb) and p.name != "story.json":
            p.unlink(missing_ok=True)
    sent.append({"name": story["name"], "run": run.name, "made": datetime.now(IST).isoformat(timespec="minutes"),
                 "description": description(story)})
    _save_sent(root, sent)
    return {"video": video, "thumb": thumb, "name": story["name"], "ending": story["ending"],
            "description": description(story)}


def _z(at: datetime) -> str:
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _desc(root: Path, rec: dict) -> str:
    fixed = root / "description.txt"  # user (11 Dec): the same description on every video, no change
    return fixed.read_text(encoding="utf-8").strip() if fixed.exists() else rec["description"]


def _done(story_home: Path, root: Path, sent: list, rec: dict, vid: str, at: datetime, svc, image_fn=None) -> str:
    """Thumbnail, record and free the D: space once the story is scheduled on YouTube; '' or a thumbnail note."""
    import autopost_youtube as Y
    thumb, note = root / rec["run"] / "thumb.jpg", ""
    try:
        if not thumb.exists():
            story = json.loads((root / rec["run"] / "story.json").read_text(encoding="utf-8"))
            _jpg((image_fn or draw)(thumb_prompt(story), thumb.with_suffix(".png")))
        Y.set_thumbnail(story_home, vid, thumb, svc)
    except Exception as e:
        rec["thumb_todo"] = True  # user (13 Dec): drawn again later, every 2 hours (retry_thumbs)
        note = f" The thumbnail could not be set ({str(e)[:120]}). I'll try again every 2 hours."
    else:
        rec.pop("thumb_todo", None)
    rec.update(video_id=vid, publish_at=_z(at))
    (root / rec["run"] / "story.mp4").unlink(missing_ok=True)  # on YouTube now: free the D: space
    _save_sent(root, sent)
    return note


def retry_thumbs(story_home: Path, data: Path, now: datetime, svc=None, image_fn=None) -> str:
    """User (13 Dec): a story thumbnail that could not be drawn is tried again (main account, then the second)
    until a day after its video goes public; '' while it still fails."""
    import autopost_youtube as Y
    root = Path(data) / "story"
    sent, out = _sent(root), []
    for rec in [r for r in sent if r.get("thumb_todo")]:
        at = datetime.fromisoformat(rec["publish_at"].replace("Z", "+00:00"))
        if now > at + timedelta(days=1):
            rec.pop("thumb_todo")
            _save_sent(root, sent)
            out.append(f"❌ '{rec['name']}' still has no thumbnail: Gemini drew none for a day.")
            continue
        svc = svc or Y.service(story_home)
        if not _done(story_home, root, sent, rec, rec["video_id"], at, svc, image_fn):
            out.append(f"🖼️ Thumbnail set on '{rec['name']}' (public {at.astimezone(IST):%a %d %b %H:%M} IST).")
    return "\n".join(out)


def description(story: dict) -> str:
    return f"{story['description'].strip()}\n\n{TAGS} #shorts"


def send_video(home: Path, chat, video: Path, caption: str, post=None) -> None:
    """The finished video to the user's Telegram chat (Bot API, up to 50 MB) for them to download on the phone."""
    token = (Path(home) / "telegram_token.txt").read_text(encoding="utf-8").strip()
    if not chat:
        raise StoryError("the Telegram chat is not known yet: the laptop learns it on its next bot sync")
    import requests
    with open(video, "rb") as f:
        r = (post or requests.post)(f"https://api.telegram.org/bot{token}/sendVideo", timeout=300,
                                    data={"chat_id": chat, "caption": caption[:1000], "supports_streaming": "true"},
                                    files={"video": (video.name, f, "video/mp4")})
    if r.status_code != 200:  # never echo the URL: it holds the bot token
        raise StoryError(f"Telegram refused the video: HTTP {r.status_code} {r.text[:200]}")


def channel_update(story_home: Path, data: Path, svc=None) -> dict:
    """The AI Maker channel for the bot's daily summary (user, 11 Dec): subscribers, views, its newest 5 Shorts."""
    import autopost_youtube as Y
    svc = svc or Y.service(story_home)
    ch = svc.channels().list(part="statistics,contentDetails", mine=True).execute()["items"][0]
    items = svc.playlistItems().list(part="contentDetails", maxResults=5,
                                     playlistId=ch["contentDetails"]["relatedPlaylists"]["uploads"]).execute()
    ids = [i["contentDetails"]["videoId"] for i in items.get("items") or []]
    vids = (svc.videos().list(part="snippet,statistics,status", id=",".join(ids)).execute().get("items") or []) if ids else []
    names = {s["video_id"]: s["name"] for s in _sent(Path(data) / "story") if s.get("video_id")}
    n = lambda d, k: int(d.get(k) or 0)  # noqa: E731
    return {"subs": n(ch["statistics"], "subscriberCount"), "views": n(ch["statistics"], "viewCount"),
            "videos": [{"name": names.get(v["id"]) or f"Short of {v['snippet']['publishedAt'][:10]}",
                        "views": n(v["statistics"], "viewCount"), "publish_at": v["status"].get("publishAt", ""),
                        "published": v["snippet"].get("publishedAt", "")}  # 22 Dec: YouTube drops publishAt once public
                       for v in vids]}


def video_id(link: str) -> str:
    m = re.search(r"(?:youtu\.be/|shorts/|[?&]v=|/live/)([A-Za-z0-9_-]{11})", link)
    if not m:
        raise StoryError("that is not a YouTube video link")
    return m.group(1)


def slot(now: datetime, when: str = "") -> datetime:
    """The next IST `when` ('19:00', '9pm', '9:30 pm'; default SLOT_IST) at least 20 minutes away."""
    m = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?\s*([ap]m)?\s*", (when or SLOT_IST).lower())
    if not m:
        raise StoryError(f"cannot read the time '{when}': use e.g. 19:00 or 7pm")
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    if m.group(3):
        h = h % 12 + (12 if m.group(3) == "pm" else 0)
    if h > 23 or mi > 59:
        raise StoryError(f"cannot read the time '{when}'")
    local = now.astimezone(IST)
    at = local.replace(hour=h, minute=mi, second=0, microsecond=0)
    if at < local + timedelta(minutes=20):
        at += timedelta(days=1)
    return at


def schedule(story_home: Path, data: Path, link: str, now: datetime, when: str = "", svc=None,
             image_fn=None) -> str:
    """Add the newest unscheduled story's description and thumbnail to the user's unlisted upload and schedule
    it. The user's title, tags and settings are kept; the video is never deleted or re-uploaded."""
    import autopost_youtube as Y
    vid, at = video_id(link), slot(now, when)
    root = Path(data) / "story"
    sent = _sent(root)
    rec = next((s for s in reversed(sent) if not s.get("video_id")), None)
    if rec is None:
        raise StoryError("no story video is waiting to be scheduled")
    days = {datetime.fromisoformat(s["publish_at"].replace("Z", "+00:00")).astimezone(IST).date()
            for s in sent if s.get("publish_at")}
    while at.astimezone(IST).date() in days:  # user (14 Dec): one story a day, never two on the same day
        at += timedelta(days=1)
    svc = svc or Y.service(story_home)
    items = svc.videos().list(part="snippet,status", id=vid).execute().get("items") or []
    if not items:
        raise StoryError("that video is not on the story channel (upload it with the story channel's account)")
    sn, st = items[0]["snippet"], items[0]["status"]
    # user (11 Dec): the video's and the title/description's language are Hindi (not English), and the AI
    # ("altered or synthetic content") option is Yes on this channel
    snippet = {"title": sn["title"], "categoryId": sn["categoryId"], "description": _desc(root, rec),
               "tags": sn.get("tags") or [], "defaultLanguage": "hi", "defaultAudioLanguage": "hi"}
    status = {"privacyStatus": "private", "selfDeclaredMadeForKids": bool(st.get("selfDeclaredMadeForKids")),
              "publishAt": _z(at), "containsSyntheticMedia": True,
              # 27 Dec: an update that leaves these out turns embedding and the public like count OFF
              "embeddable": st.get("embeddable", True), "publicStatsViewable": st.get("publicStatsViewable", True)}
    svc.videos().update(part="snippet,status", body={"id": vid, "snippet": snippet, "status": status}).execute()
    note = _done(story_home, root, sent, rec, vid, at, svc, image_fn)
    return (f"📅 '{rec['name']}' goes public {at.strftime('%a %d %b %H:%M')} IST with its description"
            f"{'' if note else ' and thumbnail'}.{note}")
