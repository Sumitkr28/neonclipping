"""One ~30 s Hindi mythology YouTube Short a day, hands-off.

Gemini (API key) writes a 4-scene episode, the user's Gemini app (AI Pro, in the Studio Chrome over DevTools,
in a tab of our own) makes one 10 s portrait clip per scene, Gemini TTS narrates each scene in Hindi, and ffmpeg
joins it all into data/myth/<run>/final.mp4 with Hindi captions and a yellow hook. Uploading is the caller's job.

A run that stops halfway (a video limit, a sign-in) keeps its story and finished clips, and the next call resumes
it, so scarce video quota is never spent twice on the same scene.
"""
import base64
import itertools
import json
import re
import subprocess
import time
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

import autopost_gemini as G
import autopost_studio
import encoders

SCENES = 4  # ~40 s (user, 23 Dec: "make 40 sec video"; was 3 / ~30 s from 11 Dec, 6 / ~60 s before)
TITLE_MAX = 48  # asked for ~40 (user, 14 Dec: 'title not so long')
RECENT = 80  # past episodes shown to Gemini
PAD = 1.5  # seconds of picture after each narration line (user, 4 Dec: 1-2 s of quiet is fine)
W, H = 1080, 1920
HOOK_SECONDS = 2.5
CLIP_VOLUME = 0.18  # the clip's own sound under the narration
DEVANAGARI = re.compile(r"[ऀ-ॿ]")

TTS_MODELS = ["gemini-3.8-flash-lite-tts", "gemini-3.8-flash-tts"]
TTS_VOICE = "Charon"
TTS_STYLE = "[deep, calm, reverent storyteller voice]"  # an audio tag: a plain instruction gets read out loud

VIDEOS_URL = "https://gemini.google.com/videos"
WAIT_VIDEO = 900  # seconds per clip: Gemini says it can take a few minutes
POLL = 10
PROGRESS = re.compile(r"generating your video|take a few minutes|check back|video is ready", re.I)  # as seen 2026-11
LIMIT_WORDS = re.compile(r"limit|quota|try again (later|tomorrow|in)|come back (later|tomorrow)|upgrade", re.I)
# 11 Dec: at its video limit the account greys out the whole input area, with no "limit" words anywhere
LOCKED = "!!document.querySelector('fieldset[disabled]')"
# user (11 Dec): use both Gemini accounts: the main one first for mythology, the second first for stories
ACCOUNTS = ((9222, r"D:\DevCache\chrome-studio"), (9223, r"D:\DevCache\chrome-gemini2"))

_S = {"type": "STRING"}
STORY_SCHEMA = {"type": "OBJECT", "required": ["episode", "title", "description", "hashtags", "characters", "scenes",
                                              "thumb_text", "thumb_scene"],
                "properties": {"episode": _S, "title": _S, "description": _S, "characters": _S,
                               "thumb_text": _S, "thumb_scene": _S,
                               "hashtags": {"type": "ARRAY", "items": _S},
                               "scenes": {"type": "ARRAY", "items": {
                                   "type": "OBJECT", "required": ["video", "narration"],
                                   "properties": {"video": _S, "narration": _S, "speaker": _S}}}}}
# user's choice (2026-11-24): Gemini makes the voice and the captions INSIDE the clip; nothing is edited later
CLIP_STYLE = ("Vertical 9:16 portrait video, fast-paced and energetic for YouTube Shorts: quick dynamic camera moves "
              "(fast push-ins, whip pans, orbiting shots), constant motion, no slow or static moments. Cinematic, epic, "
              "devotional Indian mythology art style, rich colours, divine glow. No blood or gore, no watermark. "
              "No subtitles, no captions, no text or letters anywhere on screen.")


class MythError(Exception):
    def __init__(self, message, resume=True):
        super().__init__(message)
        self.resume = resume  # False: this story can't be made (e.g. Gemini refused it); start a new one next time


# ---------- 1. story ----------

# user (30 Nov): "new stories, not the same always" (Arjuna was in 4 of 6): the main character rotates
HEROES = {"Shiva": ("shiva", "shiv", "mahadev", "शिव", "महादेव"), "Krishna": ("krishna", "कृष्ण"),
          "Hanuman": ("hanuman", "हनुमान"), "Ganesha": ("ganesh", "गणेश"), "Vishnu": ("vishnu", "विष्णु"),
          "Rama": ("lord rama", "shri ram", " rama ", "श्री राम", "प्रभु राम"), "Durga": ("durga", "दुर्गा"),
          "Parvati": ("parvati", "पार्वती"), "Kartikeya": ("kartikeya", "कार्तिकेय"), "Narada": ("narad", "नारद"),
          "Lakshmi": ("lakshmi", "लक्ष्मी"), "Brahma": ("brahma", "ब्रह्मा"), "Surya": ("surya", "सूर्य"),
          "Shani": ("shani", "शनि"), "Sita": ("sita", "सीता"), "Karna": ("karna", "कर्ण"), "Bhishma": ("bhishma", "भीष्म"),
          "Arjuna": ("arjun", "अर्जुन"), "Draupadi": ("draupadi", "द्रौपदी"), "Bhima": ("bhima", "भीम"),
          "Indra": ("indra", "इंद्र"), "Kali": ("kali", "काली")}
HEROES["Rama"] += ("श्रीराम",)
# Studio (3 Dec): Hanuman (~1,180 views a Short), Rama, Shiva and Krishna carry the channel; side characters flopped
FOCUS = ("Hanuman", "Rama", "Shiva", "Krishna")


def next_hero(past: list[str]) -> str:
    """The hero seen least recently in `past` (titles/episodes, newest first); never seen beats everyone."""
    def last_seen(hero):
        for n, text in enumerate(past):
            if any(a in f" {text.lower()} " for a in HEROES[hero]):
                return n
        return len(past) + 1
    return max(FOCUS, key=last_seen)


def _norm(title: str) -> str:
    return re.sub(r"#\S+|[^\w\s]|\s+", " ", title.lower()).strip()


def too_close(title: str, past: list[str]) -> bool:
    """True when the Hindi part of `title` is (nearly) a title already posted."""
    import difflib
    t = _norm(re.split(r"[?!]", title)[0])
    return any(difflib.SequenceMatcher(None, t, _norm(re.split(r"[?!]", p)[0])).ratio() > 0.8 for p in past if p)


def _story_prompt(recent: list[str], hero: str = "", past_titles=(), idea: str = "") -> str:
    return "\n".join([
        "You write one ~40-second YouTube Short for a Hindi devotional channel about Hindu mythology.",
        *([f"Tell THIS story (YouTube Studio suggested it for this channel's viewers): {idea}"] if idea else []),
        *([f"The MAIN character of this episode is {hero}: pick a story centred on {hero}."] if hero else []),
        *(["These stories are already on the channel; never retell any of them, pick a different story: "
           + " | ".join(t[:70] for t in past_titles[:300])] if past_titles else []),
        "Pick ONE authentic, dramatic episode from the Ramayana, the Mahabharata or the Puranas with a clear danger "
        "or clash and a miraculous turning point. Tell it faithfully to the scriptures: no invented events, no "
        "disputed or controversial claims.",
        # user (12 Dec, from Ask Studio): the channel's October hits (1,200-1,400 views each, ~75% stayed) were
        # lesser-known mysteries titled as a curiosity QUESTION; the 'जब ...!' statements since got 0-14 views
        "Make it a lesser-known MYSTERY or surprising fact of that episode that makes people ask 'why?' or 'how?', "
        "like the channel's hits 'भगवान कार्तिकेय की दो पत्नियाँ कौन थीं?', 'बलराम जी की पत्नी लाखों साल पुरानी कैसे "
        "थी?' and 'इस राक्षस ने भगवान विष्णु को क्यों खाया?'.",
        # 12 Dec: a question title once brought an invented story ('Hanuman drank the ocean' - it was Agastya)
        "The question must be about something that really happens in the Ramayana, Mahabharata or a Purana, and "
        "scene 3 must give the answer the scripture itself gives. Never invent a mystery, an event or a reason.",
        # Studio (3 Dec): the channel's best Short (6,600 views, 80% watched) is a scene, not a narrated summary
        "Tell it like this channel's best Short 'जब समुद्र के बीच हनुमान जी की मुलाकात सुरसा से हुई!': Hanuman is "
        "already flying over the sea when Surasa rises from the water and blocks him ('आज तुम मेरे भोजन बनोगे!'), "
        "she grows huge, he grows bigger, then shrinks, enters her mouth and comes out, and she blesses him.",
        "Tone: reverent and devotional. Never mock, joke about or belittle any deity, saint, scripture or tradition.",
        "Do NOT use any of these episodes (already posted): " + ("; ".join(recent) if recent else "none yet") + ".",
        # user (11 Dec): the channel gets no views: a hook in the first 3 seconds so people stop scrolling
        # user (23 Dec): the Shorts get almost no views: the best possible hook so people stay instead of swiping away
        f"Exactly {SCENES} scenes, one continuous ~40-second story built so that nobody swipes away: 1) the HOOK, the first 2 "
        "seconds: the narrator's very first words are the title's question or a bold, specific, shocking claim (at most 8 "
        "words, no greeting, no 'क्या आप जानते हैं', no slow intro, never the answer), spoken over the story's most "
        "striking shot; it opens a question the viewer can only close by watching to the end; 2) the danger or clash "
        "builds, and the scene ENDS on a cliffhanger line that promises a shock ('पर तभी जो हुआ, उसने सबको चौंका दिया' "
        "- vary the words); 3) the shocking turn: the dramatic moment that changes everything; 4) the answer revealed in "
        "one clear line from the scripture, then a devotional line asking viewers to comment, e.g. "
        "'कमेंट में जय बजरंगबली लिखें!', 'कमेंट में हर हर महादेव लिखें!' or 'कमेंट में जय श्री राम लिखें!'.",
        # user (23 Dec): "same scene and line similar 3-4 times, I want a story"
        "It must be a real STORY that moves forward, with a beginning, a middle and an end: every scene is a DIFFERENT "
        "moment, in a DIFFERENT place or situation, where something NEW happens that the scenes before did not show (a "
        "new event, a new arrival, a new reveal). Never show the same action, place or camera shot twice, and never say "
        "the same thing twice: every narration line adds NEW information and never repeats or rephrases an earlier line "
        "(the hook question is asked once, and only answered at the end).",
        "Exactly one scene (the 3rd) is a character speaking in their own voice: a threat, challenge, "
        "curse or warning; its speaker is that character. Every other scene is told by the narrator (so the 2nd "
        "scene's cliffhanger line is the narrator's). The character's line is in FIRST person, spoken TO someone, "
        "and is exactly what THAT speaker would say (never words that belong to another character, never addressing "
        "themselves by their own name).",
        "Every scene shows a DIFFERENT striking visual (a transformation, a giant form, a flight, a clash, divine light), never the same one twice.",
        "Fields:",
        "- episode: short English name of the episode, e.g. 'Kartikeya imprisons Brahma'.",
        "- title: the mystery as a Hindi (Devanagari) curiosity QUESTION (कौन / क्यों / कैसे / क्या) ending with '?', "
        "max 40 characters (about 6 words), that does NOT give the answer away, then exactly one fitting emoji and nothing else (no "
        "English, no hashtags), in this style: 'भगवान कार्तिकेय की दो पत्नियाँ कौन थीं? 🤯' or 'इस राक्षस ने भगवान "
        "विष्णु को क्यों खाया? 😱'. True to the story.",
        "- description: 2-3 short lines in Hindi (Devanagari) that sum up the story and ask viewers a devotional "
        "question; separate the lines with \\n. No hashtags here.",
        # user (11 Dec): a Ganga story got #mahadev #bholenath: tags of THIS story's characters, plus a trending one
        "- hashtags: 4-5 correctly spelled hashtags of THIS story only: its main character (#hanuman, #shriram, "
        "#mahadev, #krishna, #gangamaa, #bhishma, #arjun...) and their other popular name if any (#bajrangbali, "
        "#bholenath), the epic (#ramayan, #mahabharat - never #mahabharata - or #purana) and one trending devotional "
        "tag that fits (#jaishreeram, #harharmahadev, #jaishrikrishna, #sanatandharma). Never a deity who is not in "
        "the story. No #ai, #viral, #shorts or other filler.",
        # user (10 Dec): a click-worthy thumbnail like the 11 Dec one: Hanuman vs Lankini and 'एक मुक्का!'
        "- thumb_text: the thumbnail hook: 2-3 Hindi (Devanagari) words that make people curious to watch, not "
        "the title and not giving the ending away, e.g. 'एक मुक्का!' or 'सुरसा का मुंह!'.",
        # user (22 Dec): the best Short's thumbnail was its own frame, no caption: Surasa's huge open mouth over a glowing Hanuman
        "- thumb_scene: one English sentence for the thumbnail picture (it carries NO text): the story's most shocking, "
        "curiosity-making frame, caught mid-action, e.g. 'a giant sea-serpent demoness with her huge mouth wide open "
        "over the sea facing a glowing, fearless Hanuman'. Both faces large and close, filling the frame, their "
        "looks and the emotion. Never the story's ending.",
        "- characters: one English paragraph describing the fixed look of EVERY character who appears in any scene, true to traditional "
        "iconography (face, skin colour, hair, crown and jewellery, clothes and their colours, weapons, vahana), so "
        "each deity looks the same in every clip. It is added to every clip prompt.",
        "- scenes[].video: English prompt for a 10-second vertical clip: setting, the big visual change, fast "
        "action, dynamic camera movement, lighting, mood, sound effects (wind, waves, thunder, impacts). Name the "
        "characters (their look comes from 'characters'). No blood or gore.",
        "- scenes[].speaker: 'narrator', or the name of the character who speaks this scene's line.",
        # Studio (3 Dec): the hits spoke ~2 words a second throughout. 4 Dec: 12-15 words ended at ~6.5 s of
        # Gemini's 10 s clips, so the cut Short was 42 s; 17-20 words fill ~8.5 s, + PAD = ~60 s (user: prompt it right)
        "- scenes[].narration: the Hindi line for that scene in Devanagari, simple spoken Hindi, 17-20 words "
        "(count them), spoken at a natural, gripping pace (about 2 words a second) that fills at least 8.5 "
        "seconds of the 10-second clip with no silence.",
        "Reply with JSON only."])


FILLER = {"#ai", "#viral", "#shorts", "#trending", "#new", "#fyp", "#foryou", "#viralnow", "#aivideo", "#aishorts"}


def _tag(t: str) -> str:
    t = re.sub(r"\s+", "", str(t)).lstrip("#")
    return f"#{t}" if t else ""


def _similar(a: str, b: str) -> float:
    import difflib
    return difflib.SequenceMatcher(None, _norm(a), _norm(b)).ratio()


def parse_story(answer: dict, recent=()) -> dict:
    """The validated story, or ValueError (autopost_gemini then tries the next model)."""
    scenes = answer.get("scenes") or []
    if len(scenes) != SCENES:
        raise ValueError(f"{len(scenes)} scenes, not {SCENES}")
    scenes = [{"video": str(s.get("video") or "").strip(), "narration": str(s.get("narration") or "").strip(),
               "speaker": str(s.get("speaker") or "").strip() or "narrator"} for s in scenes]
    if not all(s["video"] and DEVANAGARI.search(s["narration"]) for s in scenes):
        raise ValueError("a scene lacks a video prompt or a Hindi narration line")
    for a, b in itertools.combinations(scenes, 2):  # user (23 Dec): the same scene and line 3-4 times
        if _similar(a["narration"], b["narration"]) > 0.55 or _similar(a["video"], b["video"]) > 0.75:
            raise ValueError("two scenes repeat each other")
    title, episode = str(answer.get("title") or "").strip(), str(answer.get("episode") or "").strip()
    if not DEVANAGARI.search(title) or len(title) > TITLE_MAX:
        raise ValueError("title is not Hindi or is too long")
    if "?" not in title:  # Ask Studio (12 Dec): the October hits were questions; 'जब ...!' statements flopped
        raise ValueError("the title is not a question")
    if not episode or episode.casefold() in {r.casefold() for r in recent}:
        raise ValueError("episode missing or already used")
    tags = [t.replace("#mahabharata", "#mahabharat") for t in filter(None, map(_tag, answer.get("hashtags") or []))]
    tags = [t for t in dict.fromkeys(tags) if t.lower() not in FILLER][:5]  # user (10 Dec): 4-5 like the hits, no filler
    for t in ("#sanatandharma", "#bhakti"):
        if len(tags) < 3 and t not in tags:
            tags.append(t)
    return {"episode": episode, "title": title, "description": str(answer.get("description") or "").strip(),
            "tags": tags, "characters": str(answer.get("characters") or "").strip(), "scenes": scenes,
            "thumb_text": str(answer.get("thumb_text") or "").strip(), "thumb_scene": str(answer.get("thumb_scene") or "").strip()}


def write_story(home: Path, models: list[str], recent: list[str], http=None, past_titles=(), idea: str = "") -> dict:
    """`past_titles`: every title already on the channel, newest first (user: never the same story twice).
    `idea`: a story YouTube Studio's Gemini suggested for this channel (data/myth/ideas.json, user 2 Dec)."""
    hero = "" if idea else next_hero(list(past_titles) + list(reversed(recent)))

    def parse(a):
        s = parse_story(a, recent)
        if too_close(s["title"], list(past_titles)):
            raise ValueError("this story's title is already on the channel")
        return s
    return G._run(home, _story_prompt(recent, hero, list(past_titles), idea), models, http, schema=STORY_SCHEMA,
                  timeout=120, parse=parse)[0]


def clip_prompt(story: dict, scene: dict) -> str:
    """The whole scene for Gemini, voice included (user: nothing is edited after Gemini; no captions, 30 Nov)."""
    line, who = scene["narration"], scene.get("speaker") or "narrator"
    # Studio (3 Dec): the voice sounded like a flat newsreader; a bell or conch at the start, a flute bed under it
    voice = ("a deep, emotional, dramatic male Hindi narrator (voice-over), full of awe and devotion, says every word "
             "of this line clearly and completely, filling the whole clip without pauses" if who.lower() == "narrator" else
             f"{who} speaks this line in their own powerful voice, on screen, every word clear and complete")
    # the video model subtitles spoken lines on its own: "no subtitles" first, right after the line, and in the style
    first = (story.get("scenes") or [None])[0] is scene
    hook = ("The first 3 seconds are the hook: open mid-action on the most dramatic shot (a sudden giant form, a "
            "clash, a divine flash), fast push-in, no slow intro.\n" if first else "")
    return (f"No subtitles.\n{hook}{scene['video']}\nCharacters: {story['characters']}\n"
            f"Audio: {'a temple bell and a conch (shankh) ring in the first second; ' if (story.get('scenes') or [None])[0] is scene else ''}"
            f"from the very first second, {voice}, over a soft bansuri flute and tanpura bed and the scene's sound "
            f"effects: \"{line}\" (no subtitles)\n"
            f"On-screen text: none. No captions, subtitles, titles or any other text or letters on screen.\n{CLIP_STYLE}")


def speech_end(clip: Path) -> float | None:
    """Seconds where the last spoken word ends (Silero VAD, shipped with faster-whisper); None: no speech found."""
    try:
        from faster_whisper.audio import decode_audio
        from faster_whisper.vad import VadOptions, get_speech_timestamps
        speech = get_speech_timestamps(decode_audio(str(clip), sampling_rate=16000),
                                       VadOptions(min_silence_duration_ms=400))
    except Exception:
        return None
    return speech[-1]["end"] / 16000 if speech else None


def _cut(clip: Path, duration: float) -> float:
    """Studio (3 Dec): 4-9 s of music after each line made viewers swipe: a clip ends PAD after its last word."""
    end = speech_end(clip)
    return min(duration, end + PAD) if end and end + PAD >= 3 else duration


def join(run: Path, clips: list[Path], trim: bool = True) -> Path:
    """final.mp4: the Gemini clips one after another, nothing added (user's choice). Re-encoded only so clips of
    slightly different formats join cleanly; the size stays the clips' own (vertical)."""
    inputs = []
    for c in clips:
        inputs += ["-i", str(c.resolve())]
    info = _probe(clips[0])
    w, h = info.get("width") or 720, info.get("height") or 1280
    probes = [_probe(c) for c in clips]
    cuts = [_cut(c, p["duration"]) if p["audio"] and trim else p["duration"] for c, p in zip(clips, probes)]
    chains = [f"[{n}:v]trim=end={cuts[n]:.3f},setpts=PTS-STARTPTS,scale={w}:{h}:force_original_aspect_ratio=decrease,"
              f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30[v{n}]" for n in range(len(clips))]
    for n, p in enumerate(probes):  # a silent clip gets silence of its own length, the others keep their sound
        chains.append(f"[{n}:a]atrim=end={cuts[n]:.3f},asetpts=PTS-STARTPTS,aresample=48000,"
                      f"aformat=channel_layouts=stereo[a{n}]" if p["audio"]
                      else f"aevalsrc=0:c=stereo:s=48000:d={p['duration']:.3f}[a{n}]")
    pairs = "".join(f"[v{n}][a{n}]" for n in range(len(clips)))
    maps = ["-map", "[vo]", "-map", "[ao]", "-c:a", "aac", "-b:a", "192k"]
    graph = ";".join(chains) + f";{pairs}concat=n={len(clips)}:v=1:a=1[vo][ao]"
    r = None
    for enc in encoders.h264(cq=18, x264_preset="medium"):
        r = subprocess.run(["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", graph, *maps, *enc,
                            "-pix_fmt", "yuv420p", "-movflags", "+faststart", "final.mp4"],
                           cwd=str(run), capture_output=True, text=True)
        if r.returncode == 0:
            return run / "final.mp4"
    raise MythError(f"ffmpeg could not join the clips: {r.stderr.strip()[-400:]}")


# ---------- 2. clips from the Gemini app ----------

class Tab(autopost_studio.Page):
    """A tab of our own in the Studio Chrome (another process may drive the Studio tab at the same time)."""

    def __init__(self, port: int = autopost_studio.PORT):
        import websocket
        base = f"http://127.0.0.1:{port}/json"
        try:
            t = json.load(urllib.request.urlopen(urllib.request.Request(f"{base}/new?about:blank", method="PUT"),
                                                 timeout=10))
        except urllib.error.HTTPError:  # older Chrome: GET
            t = json.load(urllib.request.urlopen(f"{base}/new?about:blank", timeout=10))
        self.close_url = f"{base}/close/{t['id']}"
        self.ws = websocket.create_connection(t["webSocketDebuggerUrl"], timeout=90, suppress_origin=True)
        self.n = 0

    def close(self):
        try:
            self.ws.close()
        finally:
            try:
                urllib.request.urlopen(self.close_url, timeout=10).read()
            except OSError:
                pass


STATE = """(() => {
  const btn = re => [...document.querySelectorAll('button')].find(b => re.test(b.getAttribute('aria-label') || ''));
  const signIn = [...document.querySelectorAll('a, button')].some(e => /^sign in$/i.test((e.innerText || '').trim()));
  const dialog = document.querySelector('mat-dialog-container');
  const aspect = btn(/^Aspect ratio/), format = btn(/^Format/) ||
    [...document.querySelectorAll('button')].find(b => (b.innerText || '').trim() === 'Format');
  const lim = [...document.querySelectorAll('*')].find(e => e.children.length === 0 && /^Limit reached/i.test((e.innerText || '').trim()));
  return {href: location.href, signIn, dialog: dialog ? dialog.innerText.trim().slice(0, 300) : null,
          limit: lim ? (lim.parentElement || lim).innerText.trim().replace(/\\s+/g, ' ').slice(0, 120) : null,
          // the second account's newer page (11 Dec) has no Videos chip: its box says 'Describe your video'
          box: !!document.querySelector('div[role=textbox]'),
          videos: !!btn(/^Deselect Videos/) || /video/i.test((document.querySelector('div[role=textbox]') || {}).dataset?.placeholder || ''),
          aspect: aspect ? aspect.getAttribute('aria-label') : null,
          format: format ? (format.getAttribute('aria-label') || 'Format') : null}; })()"""
CLICK_DIALOG = """(() => { const b = [...document.querySelectorAll('mat-dialog-container button')]
  .find(e => /^(try it|got it|ok|close|continue|no thanks|not now|dismiss)$/i.test((e.innerText || e.getAttribute('aria-label') || '').trim()));
  if (b) b.click(); return !!b; })()"""
CLICK_LABEL = """((re) => { const b = [...document.querySelectorAll('button')]
  .find(e => new RegExp(re).test(e.getAttribute('aria-label') || '') || new RegExp(re).test((e.innerText || '').trim()));
  if (!b) return false; b.click(); return true; })"""
SELECT_VIDEOS = """(() => { const b = [...document.querySelectorAll('button')].find(e => (e.innerText || '').trim() === 'Videos'
  && !/^Deselect/.test(e.getAttribute('aria-label') || '')); if (b) b.click(); return !!b; })()"""
CLICK_OPTION = """((label) => { const o = [...document.querySelectorAll('[role=menuitemradio]')]
  .find(e => (e.getAttribute('aria-label') || '').startsWith(label)); if (!o) return false; o.click(); return true; })"""
TYPE_BOX = """(() => { const t = document.querySelector('div[role=textbox]'); if (!t) return false; t.focus();
  document.execCommand('selectAll'); document.execCommand('delete'); return document.activeElement === t; })()"""
BOX_TEXT = "(document.querySelector('div[role=textbox]') || {}).innerText || ''"
RESULT = """(() => { const r = [...document.querySelectorAll('model-response')].pop();
  const v = r && r.querySelector('generated-video video, video');
  return {href: location.href, responses: document.querySelectorAll('model-response').length,
          src: v ? (v.currentSrc || v.src || '') : '', text: r ? r.innerText.trim().slice(0, 400) : ''}; })()"""


def _probe(path: Path) -> dict:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,height:format=duration",
                        "-of", "json", str(path)], capture_output=True, text=True)
    if r.returncode:
        raise MythError(f"unreadable media {path.name}: {r.stderr.strip()[-200:]}")
    j = json.loads(r.stdout)
    v = next((s for s in j.get("streams", []) if s.get("codec_type") == "video"), {})
    return {"duration": float(j.get("format", {}).get("duration") or 0), "width": v.get("width") or 0,
            "height": v.get("height") or 0, "audio": any(s.get("codec_type") == "audio" for s in j.get("streams", []))}


def _wait(page, check, what: str, tries: int = 30, sleep=time.sleep):
    for _ in range(tries):
        out = check()
        if out:
            return out
        sleep(1)
    raise MythError(f"Gemini page: {what}")


def _ready(page, sleep) -> dict:
    """The /videos page, signed in, intro dialogs closed, with the Videos tool, Portrait and Video format set."""
    page.send("Page.navigate", url=VIDEOS_URL)
    sleep(3)
    for _ in range(40):
        s = page.eval(STATE) or {}
        if "accounts.google.com" in s.get("href", "") or s.get("signIn"):
            raise MythError("the Studio Chrome is signed out of Gemini: open it and sign in again")
        if s.get("limit"):  # "Limit reached · Resets 3:42 AM": every control is greyed out until then
            raise MythError(f"Gemini video limit: {s['limit']}")
        if s.get("dialog"):
            if LIMIT_WORDS.search(s["dialog"]):
                raise MythError(f"Gemini video limit: {s['dialog'][:200]}")
            page.eval(CLICK_DIALOG)
        elif s.get("box") and s.get("aspect"):
            break
        sleep(1.5)
    else:
        raise MythError("the Gemini videos page did not load (no prompt box / aspect button)")
    for _ in range(2):  # the Videos tool is usually on by itself a moment after load
        if (page.eval(STATE) or {}).get("videos"):
            break
        sleep(2)
    else:
        page.eval(SELECT_VIDEOS)
        _wait(page, lambda: (page.eval(STATE) or {}).get("videos"), "no 'Videos' tool", 10, sleep)
    # The aspect ratio resets to Landscape on every load: pick Portrait each time and check it took.
    for _ in range(3):
        if "Portrait" in ((page.eval(STATE) or {}).get("aspect") or ""):
            break
        page.eval(CLICK_LABEL, "^Aspect ratio")
        sleep(1)
        page.eval(CLICK_OPTION, "Portrait")
        sleep(1)
    s = page.eval(STATE) or {}
    if "Portrait" not in (s.get("aspect") or ""):
        if page.eval(LOCKED):
            raise MythError("Gemini video limit: the input area is locked")
        raise MythError(f"could not switch Gemini to Portrait (button says {s.get('aspect')!r})")
    if s.get("format") and "Video" not in s["format"]:
        page.eval(CLICK_LABEL, "^Format")
        sleep(1)
        page.eval(CLICK_OPTION, "Video")
        sleep(1)
        page.send("Input.dispatchKeyEvent", type="keyDown", key="Escape", code="Escape", windowsVirtualKeyCode=27)
    return page.eval(STATE) or {}


GRAB_IMAGE = """(() => { const r = [...document.querySelectorAll('model-response')].pop();
  const i = r && [...r.querySelectorAll('img')].find(i => i.naturalWidth > 400 && i.complete); if (!i) return null;
  const c = document.createElement('canvas'); c.width = i.naturalWidth; c.height = i.naturalHeight;
  c.getContext('2d').drawImage(i, 0, 0); return c.toDataURL('image/png').split(',')[1]; })()"""  # blob: images cannot be fetched


FOCUS_BOX = "(() => { const t = document.querySelector('div[role=textbox]'); if (t) t.focus(); return !!t; })()"
SEND_RECT = """(() => { const b = [...document.querySelectorAll('button')].find(e => /^Send message$/.test(e.getAttribute('aria-label') || ''));
  if (!b) return null; const r = b.getBoundingClientRect(); return {x: r.x + r.width / 2, y: r.y + r.height / 2}; })()"""


def _send(page, sleep=time.sleep) -> None:
    """Send the typed prompt and make sure it left the box. 22 Dec: Gemini now ignores a script's button.click() (the
    prompt sat in the box and the run waited 5 minutes for an image), so a real mouse click is used on the button,
    then Enter; each is checked by the box emptying."""
    page.send("Emulation.setFocusEmulationEnabled", enabled=True)  # the window may be minimised: act as if focused
    page.send("Page.bringToFront")
    for attempt in range(3):
        if attempt < 2:
            where = page.eval(SEND_RECT)
            if not where:
                raise MythError("no 'Send message' button on the Gemini page")
            for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
                page.send("Input.dispatchMouseEvent", type=kind, x=where["x"], y=where["y"], button="left", clickCount=1)
        else:
            page.eval(FOCUS_BOX)
            for kind in ("keyDown", "keyUp"):
                page.send("Input.dispatchKeyEvent", type=kind, key="Enter", code="Enter", windowsVirtualKeyCode=13,
                          **({"text": "\r"} if kind == "keyDown" else {}))
        sleep(3)
        if len((page.eval(BOX_TEXT) or "").strip()) < 20:  # the box is empty again: it was sent
            return
    raise MythError("Gemini did not take the prompt: a mouse click and Enter both did nothing")


def _open_gemini(page, sleep=time.sleep, tries: int = 6) -> None:
    """Open the Gemini app and focus its prompt box, waiting up to tries*5 s: a slow load once failed a thumbnail."""
    page.send("Page.navigate", url="https://gemini.google.com/app")
    for _ in range(tries):
        sleep(5)
        try:
            page.send("Page.setWebLifecycleState", state="active")  # the window is minimised: keep the tab running
        except autopost_studio.StudioError:
            pass  # still loading: it renders anyway
        if page.eval(TYPE_BOX):
            return
    raise MythError("could not focus Gemini's prompt box (signed out?)")


IMAGE_TRIES = 3
GEMINI_OOPS = re.compile(r"encountered an error|something went wrong|try again", re.I)


def gemini_image(prompt: str, out: Path, page=None, sleep=time.sleep, wait: int = 300) -> Path:
    """Have the user's Gemini app (AI Pro) draw one image for `prompt` and save it as PNG at `out` (user, 25 Nov:
    thumbnails from the Gemini app, 9:16, like the mythology videos). About 15-20 s per image."""
    own = page is None
    if own:
        try:
            autopost_studio.ensure_chrome()
            page = Tab()
        except (autopost_studio.StudioError, OSError) as e:
            raise MythError(f"the Studio Chrome is not reachable: {e}") from None
    try:
        for _ in range(IMAGE_TRIES):  # 22 Dec: Gemini sometimes answers "I encountered an error ... try again": ask again, fresh chat
            _open_gemini(page, sleep)
            page.send("Input.insertText", text=prompt)
            sleep(1)
            _send(page, sleep)
            oops = False
            for _ in range(max(1, wait // 5)):
                sleep(5)
                data = page.eval(GRAB_IMAGE)
                if data:
                    sleep(4)  # let the full-size image replace the preview
                    data = page.eval(GRAB_IMAGE) or data
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_bytes(base64.b64decode(data))
                    return out
                oops = bool(GEMINI_OOPS.search(page.eval(LAST_ANSWER) or ""))
                if oops:
                    break
            if not oops:
                raise MythError("Gemini drew no image in time (daily image limit, or it declined the prompt)")
        raise MythError("Gemini answered with an error three times: 'I encountered an error doing what you asked'")
    finally:
        if own:
            page.close()


LAST_ANSWER = "(() => { const r = [...document.querySelectorAll('model-response')].pop(); return r ? r.innerText : ''; })()"


def ask_gemini_app(question: str, page=None, sleep=time.sleep, wait: int = 180) -> str:
    """The user's Gemini app's text answer to `question` (it can watch YouTube links: user, 25 Nov)."""
    own = page is None
    if own:
        try:
            autopost_studio.ensure_chrome()
            page = Tab()
        except (autopost_studio.StudioError, OSError) as e:
            raise MythError(f"the Studio Chrome is not reachable: {e}") from None
    try:
        _open_gemini(page, sleep)
        page.send("Input.insertText", text=question)
        sleep(1)
        _send(page, sleep)
        last = ""
        for _ in range(max(1, wait // 5)):
            sleep(5)
            text = page.eval(LAST_ANSWER) or ""
            if len(text) > 40 and text == last:  # stopped growing: the answer is complete
                return text
            last = text
        if last:
            return last
        raise MythError("the Gemini app gave no answer in time")
    finally:
        if own:
            page.close()


def gemini_clip(prompt: str, out: Path, page=None, sleep=time.sleep, wait: int = WAIT_VIDEO) -> Path:
    """Have the user's Gemini app make one portrait clip for `prompt` and save the MP4 at `out`."""
    own = page is None
    if own:
        try:
            autopost_studio.ensure_chrome()
            page = Tab()
        except (autopost_studio.StudioError, OSError) as e:
            raise MythError(f"the Studio Chrome is not reachable: {e}") from None
    try:
        page.send("Page.setWebLifecycleState", state="active")  # the window is minimised: keep the tab running
        s = _ready(page, sleep)
        if "Portrait" not in (s.get("aspect") or ""):
            raise MythError("Gemini lost the Portrait setting before submitting")
        if not page.eval(TYPE_BOX):
            if page.eval(LOCKED):
                raise MythError("Gemini video limit: the input area is locked")
            raise MythError("could not focus Gemini's prompt box")
        page.send("Input.insertText", text=prompt)
        sleep(1)
        if len((page.eval(BOX_TEXT) or "").strip()) < 20:
            raise MythError("the prompt did not reach Gemini's prompt box")
        before = (page.eval(RESULT) or {}).get("responses", 0)
        _send(page, sleep)
        r, odd, started = {}, 0, time.monotonic()
        while time.monotonic() - started < wait:
            sleep(POLL)
            r = page.eval(RESULT) or {}
            if "accounts.google.com" in r.get("href", ""):
                raise MythError("the Studio Chrome is signed out of Gemini: open it and sign in again")
            if r.get("src"):
                break
            text = r.get("text", "") if r.get("responses", 0) > before else ""
            text = re.sub(r"^\s*Gemini said\s*", "", text)  # 22 Dec: a bare "Gemini said" label while it starts is not a refusal
            if LIMIT_WORDS.search(text):
                raise MythError(f"Gemini video limit: {text[:200]}")
            odd = odd + 1 if text and not PROGRESS.search(text) else 0
            if odd >= 6:  # a minute of a reply that is neither progress nor a video: Gemini declined
                raise MythError(f"{DECLINED}: {text[:200]}", resume=False)
        else:
            raise MythError(f"Gemini sent no video within {wait // 60} minutes")
        data = base64.b64decode(page.eval(autopost_studio.FETCH, r["src"]) or "")
        if len(data) < 50_000:
            raise MythError(f"the downloaded clip is too small ({len(data)} bytes)")
        part = out.with_suffix(".part.mp4")
        part.write_bytes(data)
        info = _probe(part)
        if not info["width"] or info["width"] >= info["height"]:
            part.unlink()
            raise MythError(f"Gemini made a landscape clip ({info['width']}x{info['height']}), not portrait")
        part.replace(out)
        return out
    except autopost_studio.StudioError as e:
        raise MythError(f"Gemini page: {e}") from None
    finally:
        if own:
            page.close()


DECLINED = "Gemini did not make the clip"
SOFTEN_TRIES = 2  # a declined prompt is rewritten this many times before the story is given up (user, 24 Dec)
SAFE_SUFFIX = ("\nEvery person shown is a clearly adult (30+). No child or minor appears in any frame. Nothing "
               "dangerous, violent, scary or injuring happens: keep it a safe, warm, emotional moment.")


def soften(prompt: str, reason: str) -> str:
    """The same scene written so Gemini's video maker accepts it: only adults, nothing dangerous. The text model
    rewrites it; if that fails, the safe rules are just added to the end."""
    try:
        import autopost as A
        text, _ = G._run(
            A.HOME, ("An AI video generator declined this video prompt"
                     f" ({reason[:200]!r}). Rewrite the prompt so it will be accepted: keep the same story beat, place, "
                     "mood, camera and the same spoken words, but every person must be a clearly adult (30+), no child or "
                     "minor in any frame (a child becomes a grown-up, or is only a small shadow or hand far from the "
                     "camera), and nothing dangerous, violent or scary is shown (turn it into a safe, emotional moment). "
                     'Reply as JSON {"prompt": "<the full new prompt>"}.\n\nPROMPT:\n' + prompt),
            A.load_config(A.HOME)["gemini_models"],
            schema={"type": "OBJECT", "properties": {"prompt": {"type": "STRING"}}, "required": ["prompt"]},
            parse=lambda d: str(d["prompt"]).strip() or 1 / 0)
        return text + SAFE_SUFFIX
    except Exception:
        return prompt + SAFE_SUFFIX


def clip_any(prompt: str, out: Path, first: int = 0) -> Path:
    """_clip_accounts, and when Gemini declines the prompt (e.g. minors in danger), the same scene rewritten safer
    and tried again, up to SOFTEN_TRIES times (user, 24 Dec: "when the prompt is rejected, try a different prompt")."""
    for attempt in range(SOFTEN_TRIES + 1):
        try:
            return _clip_accounts(prompt, out, first)
        except MythError as e:
            if DECLINED not in str(e) or attempt == SOFTEN_TRIES:
                raise
            prompt = soften(prompt, str(e))


def _clip_accounts(prompt: str, out: Path, first: int = 0) -> Path:
    """gemini_clip on ACCOUNTS[first]; at its video limit, on the other account (user, 11 Dec). Both at the
    limit: the last limit error (the caller waits for the reset; clips already made are kept)."""
    err = None
    for port, profile in ACCOUNTS[first:] + ACCOUNTS[:first]:
        page = None
        try:
            autopost_studio.ensure_chrome(port, profile=profile)
            page = Tab(port)
            return gemini_clip(prompt, out, page=page)
        except MythError as e:
            if not LIMIT_WORDS.search(str(e)):
                raise
            err = e
        except (autopost_studio.StudioError, OSError) as e:
            raise MythError(f"the Gemini Chrome is not reachable: {e}") from None
        finally:  # only the tab: closing Chrome here raced the next clip's start (12 Dec); close_browsers() at the end
            if page is not None:
                page.close()
    raise err


def close_browsers() -> None:
    """Both Gemini accounts' Chrome, once the whole Short is made (user: no browser left open after the task)."""
    for port, _ in ACCOUNTS:
        try:
            autopost_studio.close_chrome(port)
        except Exception:
            pass


# ---------- 3. narration ----------

def gemini_tts(home: Path, text: str, out: Path, http=None, voice: str = "", style: str = "") -> Path:
    """Narration of `text` as a WAV at `out` (Gemini TTS, the same free key); the mythology voice unless given."""
    keys = G.load_keys(home)
    if not keys:
        raise MythError("No Gemini key: save one in data\\autopost\\gemini_key.txt")
    body = json.dumps({"contents": [{"parts": [{"text": f"{style or TTS_STYLE} {text}"}]}],
                       "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {
                           "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice or TTS_VOICE}}}}}).encode()
    last = ""
    # user (10 Dec): the free voice quota is 10 a day per key and per model: every saved key gets its turn
    for key, model in ((k, m) for k in keys for m in TTS_MODELS):
        req = urllib.request.Request(G.ENDPOINT.format(model=model), data=body, method="POST",
                                     headers={"Content-Type": "application/json", "x-goog-api-key": key})
        try:
            raw = http(req) if http else G._default_http(req, 120)
            part = json.loads(raw)["candidates"][0]["content"]["parts"][0]["inlineData"]
            audio, mime = base64.b64decode(part["data"]), part.get("mimeType", "")
        except urllib.error.HTTPError as e:
            last = f"{model}: HTTP {e.code}"
            continue
        except (OSError, ValueError, KeyError, IndexError, TypeError) as e:
            last = f"{model}: {e}"
            continue
        if audio[:4] == b"RIFF":
            out.write_bytes(audio)
        else:  # headerless 16-bit mono PCM, e.g. audio/L16;rate=24000
            pcm = out.with_suffix(".pcm")
            pcm.write_bytes(audio)
            rate = (re.search(r"rate=(\d+)", mime) or [0, "24000"])[1]
            r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "s16le", "-ar", rate, "-ac", "1", "-i", str(pcm),
                                str(out)], capture_output=True, text=True)
            pcm.unlink(missing_ok=True)
            if r.returncode:
                raise MythError(f"could not convert the narration: {r.stderr[-200:]}")
        return out
    raise MythError(f"Gemini TTS failed ({last})")


# ---------- 4. assembly ----------

def _ass_text(t: str) -> str:
    return re.sub(r"\s+", " ", t.replace("\\", "").replace("{", "(").replace("}", ")")).strip()


def _stamp(t: float) -> str:
    cs = int(round(t * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def hook_of(title: str) -> str:
    """The first words of the title (up to its first !/?/|), at most 10 words."""
    head = re.split(r"[!?|।]", title)[0]
    words = [w for w in head.split() if DEVANAGARI.search(w) or w.isalnum()]
    ask = "?" if title[len(head):len(head) + 1] == "?" and len(words) <= 10 else ""  # the hook asks it (12 Dec)
    return " ".join(words[:10]) + ask


def subtitles(lines: list[tuple[float, float, str]], hook: str) -> str:
    """ASS: big yellow hook up top for the first seconds, white Hindi lines in the lower middle."""
    out = ["[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {H}", "WrapStyle: 0", "",
           "[V4+ Styles]",
           "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,"
           "Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,"
           "MarginV,Encoding",
           "Style: Cap,Nirmala UI,74,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,6,2,2,90,90,"
           "560,1",
           "Style: Hook,Nirmala UI,96,&H0000FFFF,&H0000FFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,8,3,8,80,80,"
           "330,1", "", "[Events]", "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text"]
    if hook:
        out.append(f"Dialogue: 1,{_stamp(0)},{_stamp(HOOK_SECONDS)},Hook,,0,0,0,,{{\\fad(0,250)}}{_ass_text(hook)}")
    out += [f"Dialogue: 0,{_stamp(a)},{_stamp(b)},Cap,,0,0,0,,{_ass_text(t)}" for a, b, t in lines]
    return "\n".join(out) + "\n"


def _sentences(text: str) -> list[str]:
    return [s for s in (p.strip() for p in re.split(r"(?<=[।!?.|])\s+", text)) if s] or [text]


def assemble(run: Path, clips: list[Path], voices: list[Path], narrations: list[str], hook: str) -> Path:
    """final.mp4: each clip cut to its narration (+PAD), clip sound low under the voice, captions and hook burnt in."""
    inputs, chains, lines, at = [], [], [], 0.0
    infos = [_probe(c) for c in clips]
    for c, v in zip(clips, voices):
        inputs += ["-i", str(c.resolve()), "-i", str(v.resolve())]
    for n, (info, voice, text) in enumerate(zip(infos, voices, narrations)):
        said = _probe(voice)["duration"]
        length = said + PAD
        cv, va = 2 * n, 2 * n + 1
        chains.append(f"[{cv}:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,fps=30,"
                      f"tpad=stop_mode=clone:stop_duration={length:.2f},trim=duration={length:.3f},"
                      f"setpts=PTS-STARTPTS[v{n}]")
        voice_chain = f"[{va}:a]aresample=48000,aformat=channel_layouts=stereo,apad"
        if info["audio"]:
            chains.append(f"[{cv}:a]aresample=48000,aformat=channel_layouts=stereo,volume={CLIP_VOLUME},apad[c{n}]")
            chains.append(f"{voice_chain}[n{n}]")
            chains.append(f"[n{n}][c{n}]amix=inputs=2:duration=first:normalize=0,"
                          f"atrim=duration={length:.3f},asetpts=PTS-STARTPTS[a{n}]")
        else:
            chains.append(f"{voice_chain},atrim=duration={length:.3f},asetpts=PTS-STARTPTS[a{n}]")
        parts = _sentences(text)
        total = sum(len(p) for p in parts)
        t = at
        for p in parts:
            d = said * len(p) / total
            lines.append((t, t + d, p))
            t += d
        at += length
    (run / "subs.ass").write_text(subtitles(lines, hook), encoding="utf-8")
    graph = ";".join(chains) + ";" + "".join(f"[v{n}][a{n}]" for n in range(len(clips))) + \
        f"concat=n={len(clips)}:v=1:a=1[vc][ac];[vc]ass=subs.ass[vo]"
    out = run / "final.mp4"
    base = ["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", graph, "-map", "[vo]", "-map", "[ac]",
            "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-movflags", "+faststart", "-r", "30"]
    r = None
    for enc in encoders.h264(cq=20, x264_preset="medium"):
        r = subprocess.run(base + enc + ["-pix_fmt", "yuv420p", "final.mp4"], cwd=str(run), capture_output=True,
                           text=True)
        if r.returncode == 0:
            return out
    raise MythError(f"ffmpeg could not assemble the Short: {r.stderr.strip()[-400:]}")


# ---------- the daily call ----------

def _history(root: Path) -> list[dict]:
    try:
        return json.loads((root / "history.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _pending(root: Path) -> Path | None:
    """The newest run that stopped halfway (it still has its story.json)."""
    runs = sorted(p.parent for p in root.glob("????????-??????/story.json"))  # run folders only
    return runs[-1] if runs else None


def _ideas(root: Path) -> list[str]:
    try:
        return [str(i) for i in json.loads((root / "ideas.json").read_text(encoding="utf-8")) if str(i).strip()]
    except (OSError, ValueError, TypeError):
        return []


def make_daily_short(home: Path, data: Path, models: list[str], *, story_fn=None, video_fn=None,
                     tts_fn=None, past_titles=()) -> dict:
    """Make one finished Short (nothing is uploaded). story_fn(home, models, recent) -> story dict;
    video_fn(prompt, out_path); tts_fn(text, out_path) writes a WAV."""
    root = Path(data) / "myth"
    root.mkdir(parents=True, exist_ok=True)
    history = _history(root)
    run = _pending(root) or root / time.strftime("%Y%m%d-%H%M%S")
    run.mkdir(exist_ok=True)
    story_file = run / "story.json"
    video_fn = video_fn or clip_any  # main account first, then the second (user, 11 Dec)
    tts_fn = tts_fn or (lambda text, out: gemini_tts(home, text, out))
    try:
        if story_file.exists():
            story = json.loads(story_file.read_text(encoding="utf-8"))
        else:
            recent = [h["episode"] for h in history][-RECENT:]
            ideas = _ideas(root)  # Studio's suggestions first, in order (user, 2 Dec)
            story = (story_fn(home, models, recent) if story_fn else
                     write_story(home, models, recent, past_titles=list(past_titles) + [h["title"] for h in reversed(history)],
                                 idea=ideas[0] if ideas else ""))
            if ideas and not story_fn:
                (root / "ideas.json").write_text(json.dumps(ideas[1:], ensure_ascii=False, indent=1), encoding="utf-8")
            story_file.write_text(json.dumps(story, ensure_ascii=False, indent=1), encoding="utf-8")
        scenes = story["scenes"]
        clips = [run / f"scene_{n}.mp4" for n in range(1, len(scenes) + 1)]
        for s, c in zip(scenes, clips):  # Gemini speaks and captions each scene itself (user's choice)
            if not c.exists():
                try:
                    video_fn(clip_prompt(story, s), c)
                except MythError as e:  # 4 Dec: the Gemini page sometimes loads without its Videos tool: one retry
                    if "Videos" not in str(e):
                        raise
                    video_fn(clip_prompt(story, s), c)
        final = join(run, clips)
    except MythError as e:
        if not e.resume and story_file.exists():
            story_file.replace(run / "story.rejected.json")
        raise
    except (G.GeminiError, autopost_studio.StudioError, OSError) as e:
        raise MythError(str(e)) from e
    history.append({"episode": story["episode"], "title": story["title"], "date": date.today().isoformat()})
    (root / "history.json").write_text(json.dumps(history, ensure_ascii=False, indent=1), encoding="utf-8")
    for p in run.iterdir():
        if p != final:
            p.unlink(missing_ok=True)
    return {"video": final, "title": story["title"], "description": story["description"], "tags": story["tags"],
            "episode": story["episode"], "thumb_text": story.get("thumb_text", ""), "thumb_scene": story.get("thumb_scene", "")}
