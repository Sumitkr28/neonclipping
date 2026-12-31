import base64
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import autopost_gemini as G
import autopost_myth as M
import autopost_studio

ROOT = Path(__file__).resolve().parent.parent
SCRATCH = ROOT / "data" / "myth" / "tests"  # git-ignored, on D: like everything else
FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))

HINDI = "कैलाश पर्वत पर भगवान शिव गहरे ध्यान में लीन थे। तभी एक अद्भुत घटना हुई!"
LINES = ["कैलाश पर्वत पर भगवान शिव गहरे ध्यान में लीन थे।", "तभी देवताओं ने आकर शिव जी से सहायता की गुहार लगाई।",
         "गणेश जी ने माता पिता की परिक्रमा करके पूरा ब्रह्मांड जीत लिया।", "सच्ची भक्ति सबसे बड़ी शक्ति है, कमेंट में हर हर महादेव लिखें!"]
VIDEOS = ["Shiva meditating on snowy Kailash at dawn", "Gods arriving in a golden chariot at a stormy palace gate",
          "Ganesha circling his parents inside a glowing divine mandala", "Ganesha holding the winning mango as the sky blooms"]


def story_answer(**over):
    a = {"episode": "Ganesha circles his parents", "title": "गणेश जी ने कैसे जीत लिया ब्रह्मांड? 🌍",
         "description": "माता-पिता ही संसार हैं।\nक्या आप मानते हैं?", "hashtags": ["ganesha", "#bhakti", "# shorts", "#mahabharata"],
         "characters": "Ganesha: elephant head, golden skin, red dhoti.",
         "scenes": [{"video": VIDEOS[n], "narration": LINES[n]} for n in range(M.SCENES)]}
    a.update(over)
    return a


def reply(answer):
    return json.dumps({"candidates": [{"content": {"parts": [{"text": json.dumps(answer)}]}}]}).encode()


class Http:
    def __init__(self, *bodies):
        self.bodies, self.reqs = list(bodies), []

    def __call__(self, req):
        self.reqs.append(json.loads(req.data))
        return self.bodies.pop(0) if len(self.bodies) > 1 else self.bodies[0]


class Temp(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.home = self.dir / "autopost"
        self.home.mkdir()
        (self.home / "gemini_key.txt").write_text("k", encoding="utf-8")


class StoryTest(Temp):
    def test_scenes_that_repeat_each_other_are_rejected(self):  # user, 23 Dec: "same scene and line similar 3-4 times"
        same_line = story_answer(scenes=[{"video": VIDEOS[n], "narration": LINES[0]} for n in range(M.SCENES)])
        same_shot = story_answer(scenes=[{"video": VIDEOS[0] + " " * n, "narration": LINES[n]} for n in range(M.SCENES)])
        for bad in (same_line, same_shot):
            with self.assertRaisesRegex(ValueError, "repeat each other"):
                M.parse_story(bad)
        M.parse_story(story_answer())  # distinct beats pass

    def test_valid_story_is_parsed(self):
        s = M.write_story(self.home, ["m1"], [], http=Http(reply(story_answer())))
        self.assertEqual(len(s["scenes"]), M.SCENES)
        self.assertTrue(all(M.DEVANAGARI.search(x["narration"]) for x in s["scenes"]))
        self.assertEqual(s["tags"], ["#ganesha", "#bhakti", "#mahabharat"])  # no filler, spelled right (Studio, 3 Dec)
        self.assertIn("Ganesha: elephant head", M.clip_prompt(s, s["scenes"][0]))  # same look in every clip
        self.assertEqual(M.hook_of(s["title"]), "गणेश जी ने कैसे जीत लिया ब्रह्मांड?")  # the hook asks it

    def test_bad_stories_fall_through_to_the_next_model(self):
        bad = [story_answer(scenes=story_answer()["scenes"][:2]),
               story_answer(scenes=[{"video": "x", "narration": "English only"}] * 3),
               story_answer(title="क्यों " + "बहुत " * 30 + "?"),
               story_answer(title="An English title")]
        for answer in bad:
            with self.subTest(answer=answer["title"][:20]):
                with self.assertRaises(G.GeminiError):
                    M.write_story(self.home, ["m1"], [], http=Http(reply(answer)))
        (self.home / "gemini_busy.json").unlink(missing_ok=True)  # m1 failed on purpose above: not overloaded
        http = Http(reply(bad[0]), reply(story_answer()))
        self.assertEqual(len(M.write_story(self.home, ["m1", "m2"], [], http=http)["scenes"]), M.SCENES)

    def test_history_avoids_repeats(self):
        recent = ["Ganesha circles his parents", "Hanuman lifts the mountain"]
        http = Http(reply(story_answer()), reply(story_answer(episode="Shiva drinks the poison")))
        s = M.write_story(self.home, ["m1", "m2"], recent, http=http)
        self.assertEqual(s["episode"], "Shiva drinks the poison")
        self.assertIn("Hanuman lifts the mountain", http.reqs[0]["contents"][0]["parts"][0]["text"])

    def test_daily_run_passes_and_records_history(self):
        seen = []

        def story_fn(home, models, recent):
            seen.append(list(recent))
            raise M.MythError("stop here")

        root = self.dir / "myth"
        root.mkdir()
        (root / "history.json").write_text(json.dumps([{"episode": "Old one"}]), encoding="utf-8")
        with self.assertRaises(M.MythError):
            M.make_daily_short(self.home, self.dir, ["m"], story_fn=story_fn)
        self.assertEqual(seen, [["Old one"]])


class FakePage:
    """The Gemini videos page: opens in Landscape; after Send, the reply carries `text` and maybe a video."""

    def __init__(self, text="", clip=b"", href=M.VIDEOS_URL):
        self.state = {"href": href, "signIn": False, "dialog": None, "box": True, "videos": True,
                      "aspect": "Aspect ratio, Landscape (16:9)", "format": "Format"}
        self.text, self.clip, self.log = text, clip, []

    def send(self, method, **params):
        self.log.append(method)
        if method == "Input.dispatchMouseEvent" and params["type"] == "mousePressed":  # the real click on Send
            self.log.append(("send", self.state["aspect"]))
        return {}

    def eval(self, js, arg=None):
        if js == M.STATE:
            return dict(self.state)
        if js == M.SEND_RECT:
            return {"x": 10, "y": 10}
        if js == M.CLICK_OPTION and arg == "Portrait":
            self.state["aspect"] = "Aspect ratio, Portrait (9:16)"
        if js == M.BOX_TEXT:
            return "" if any(isinstance(x, tuple) for x in self.log) else "x" * 40  # the prompt leaves the box once sent
        if js == M.RESULT:
            sent = any(isinstance(x, tuple) for x in self.log)
            return {"href": "https://gemini.google.com/app/1", "responses": int(sent), "text": self.text if sent else "",
                    "src": "https://contribution.usercontent.google.com/download?x" if sent and self.clip else ""}
        if js == autopost_studio.FETCH:
            return base64.b64encode(self.clip).decode()
        return True


class ImageRetryTest(unittest.TestCase):
    def test_an_error_answer_is_asked_again_in_a_fresh_chat(self):  # user, 22 Dec: "I encountered an error doing what you asked"
        import base64 as b64

        class Page:
            def __init__(self): self.opened, self.sent = 0, 0
            def send(self, method, **kw):
                if method == "Page.navigate": self.opened += 1
                return {}
            def eval(self, js, arg=None):
                if js == M.TYPE_BOX: return True
                if js == M.SEND_RECT: return {"x": 1, "y": 1}
                if js == M.BOX_TEXT: return ""
                if js == M.GRAB_IMAGE: return b64.b64encode(b"png").decode() if self.opened >= 2 else None
                if js == M.LAST_ANSWER: return "I encountered an error doing what you asked. Could you try again?"
                return True
        page, out = Page(), Path(tempfile.mkdtemp()) / "t.png"
        M.gemini_image("p", out, page=page, sleep=lambda s: None)
        self.assertEqual((page.opened, out.read_bytes()), (2, b"png"))


class SendTest(unittest.TestCase):
    def test_real_click_then_enter_when_gemini_ignores_it(self):  # user, 22 Dec: the prompt sat in the box for 5 minutes
        class Deaf(FakePage):
            def eval(self, js, arg=None):
                if js == M.BOX_TEXT:
                    return "" if "Enter" in self.log else "x" * 40
                return {"x": 1, "y": 1} if js == M.SEND_RECT else True

            def send(self, method, **params):
                if method == "Input.dispatchKeyEvent" and params["type"] == "keyDown":
                    self.log.append("Enter")
                self.log.append(method)
                return {}
        page = Deaf()
        M._send(page, lambda s: None)
        self.assertIn("Enter", page.log)
        self.assertEqual(page.log.count("Input.dispatchMouseEvent"), 6)  # two real clicks first
        page2 = FakePage()  # a click that works: no Enter needed
        M._send(page2, lambda s: None)
        self.assertNotIn("Input.dispatchKeyEvent", page2.log)
        self.assertEqual([x for x in page2.log if isinstance(x, tuple)], [("send", "Aspect ratio, Landscape (16:9)")])

    def test_a_click_that_works_late_is_not_a_failure(self):  # 31 Dec: a film render kept the laptop at 100%
        class Slow(FakePage):
            looks = 0

            def eval(self, js, arg=None):
                if js == M.BOX_TEXT:
                    Slow.looks += 1
                    return "x" * 40 if Slow.looks <= M.SEND_WAIT else ""
                if js == M.SEND_RECT:
                    return None if Slow.looks else {"x": 1, "y": 1}  # sent: the button turned into "Stop"
                return True

            def send(self, method, **params):
                self.log.append(method)
                return {}
        page = Slow()
        M._send(page, lambda s: None)
        self.assertEqual(page.log.count("Input.dispatchMouseEvent"), 3)  # one click only: never sent twice


def synth(path: Path, size: str, seconds: float, audio=True):
    lavfi = ["-f", "lavfi", "-i", f"testsrc=size={size}:rate=30:duration={seconds}"]
    if audio:
        lavfi += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    subprocess.run(["ffmpeg", "-y", "-v", "error", *lavfi, "-c:v", "libx264", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p", *(["-c:a", "aac"] if audio else []), "-shortest", str(path)], check=True)


def tone(path: Path, seconds: float):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency=220:duration={seconds}",
                    "-ar", "24000", "-ac", "1", str(path)], check=True)


class ClipTest(Temp):
    def run_clip(self, page, wait=60):
        return M.gemini_clip("A long enough scene prompt", self.dir / "scene_1.mp4", page=page,
                             sleep=lambda s: None, wait=wait)

    def test_limit_message_raises_and_keeps_the_story(self):
        page = FakePage(text="You've reached your video generation limit for today. Try again tomorrow.")
        with self.assertRaises(M.MythError) as e:
            self.run_clip(page)
        self.assertIn("limit", str(e.exception))
        self.assertTrue(e.exception.resume)
        self.assertIn(("send", "Aspect ratio, Portrait (9:16)"), page.log)  # Portrait picked before sending

    def test_signed_out_raises(self):
        with self.assertRaises(M.MythError) as e:
            self.run_clip(FakePage(href="https://accounts.google.com/signin"))
        self.assertIn("signed out", str(e.exception))

    def test_refusal_is_not_resumed(self):
        with self.assertRaises(M.MythError) as e:
            self.run_clip(FakePage(text="I can't generate that video."))
        self.assertFalse(e.exception.resume)

    def test_a_bare_gemini_said_label_is_not_a_refusal(self):  # 22 Dec: "Gemini did not make the clip: Gemini said"
        with self.assertRaises(M.MythError) as e:
            self.run_clip(FakePage(text="Gemini said"), wait=1)
        self.assertNotIn("did not make the clip", str(e.exception))

    @unittest.skipUnless(FFMPEG, "ffmpeg missing")
    def test_portrait_clip_is_saved_and_landscape_rejected(self):
        portrait, landscape = self.dir / "p.mp4", self.dir / "l.mp4"
        synth(portrait, "720x1280", 1)
        synth(landscape, "1280x720", 1)
        out = self.run_clip(FakePage(text="Your video is ready!", clip=portrait.read_bytes()))
        self.assertEqual(M._probe(out)["height"], 1280)
        with self.assertRaises(M.MythError) as e:
            self.run_clip(FakePage(text="Your video is ready!", clip=landscape.read_bytes()))
        self.assertIn("landscape", str(e.exception))

    @unittest.skipUnless(FFMPEG, "ffmpeg missing")
    def test_a_finished_clip_survives_slow_chrome_answers(self):  # 31 Dec: the clip was ready, one late answer lost it
        portrait = self.dir / "p.mp4"
        synth(portrait, "720x1280", 1)
        page = FakePage(text="Your video is ready!", clip=portrait.read_bytes())
        real, late = page.eval, {M.RESULT: 1, M.autopost_studio.FETCH: 2}
        armed = []

        def slow(js, arg=None):
            if js == M.autopost_studio.FETCH or (js == M.RESULT and armed):
                if late[js]:
                    late[js] -= 1
                    raise M.autopost_studio.StudioError("Runtime.evaluate: Chrome gave no reply in 120 s")
            if js == M.RESULT:
                armed.append(1)  # the first look is the one before sending
            return real(js, arg)

        page.eval = slow
        self.assertTrue(self.run_clip(page).exists())
        self.assertEqual(late, {M.RESULT: 0, M.autopost_studio.FETCH: 0})

    def test_video_limit_stops_the_daily_run_before_assembly(self):
        story = M.parse_story(story_answer())
        tts_calls = []

        def limited(prompt, out):
            raise M.MythError("Gemini video limit: try again tomorrow")

        def tts(text, out):
            tts_calls.append(text)
            out.write_bytes(b"RIFF")

        with self.assertRaises(M.MythError):
            M.make_daily_short(self.home, self.dir, ["m"], story_fn=lambda *a: story, video_fn=limited, tts_fn=tts)
        run = M._pending(self.dir / "myth")
        self.assertTrue((run / "story.json").exists())  # resumed next time, no new story
        self.assertEqual(tts_calls, [])  # the voice comes after the clips


@unittest.skipUnless(FFMPEG, "ffmpeg missing")
class AssemblyTest(Temp):
    def test_daily_short_is_assembled_and_cleaned(self):
        story = M.parse_story(story_answer())
        said = [2.0, 2.5, 3.0, 2.0]
        made = []

        def video(prompt, out):
            made.append(prompt)
            synth(out, "1080x1920", 3, audio=len(made) != 2)  # scene 2 has no sound of its own

        def tts(text, out):
            tone(out, said[len(list(out.parent.glob("voice_*.wav")))])

        r = M.make_daily_short(self.home, self.dir, ["m"], story_fn=lambda *a: story, video_fn=video, tts_fn=tts)
        info = M._probe(r["video"])
        self.assertEqual((info["width"], info["height"]), (1080, 1920))  # the clips' own size, nothing added
        self.assertTrue(info["audio"])  # the silent scene 2 is filled with silence, the others keep their sound
        self.assertAlmostEqual(info["duration"], sum(said) + 4 * M.PAD, delta=0.4)  # one narrator, a short pause each
        self.assertEqual(len(made), M.SCENES)
        self.assertTrue(all("On-screen text" in p and "Nobody speaks" in p for p in made))
        self.assertEqual([p.name for p in r["video"].parent.iterdir()], ["final.mp4"])
        self.assertEqual(r["title"], story["title"])
        self.assertEqual(r["episode"], "Ganesha circles his parents")
        hist = json.loads((self.dir / "myth" / "history.json").read_text(encoding="utf-8"))
        self.assertEqual(hist[-1]["episode"], "Ganesha circles his parents")
        self.assertIsNone(M._pending(self.dir / "myth"))


if __name__ == "__main__":
    unittest.main()


class GeminiPromptBoxWaits(unittest.TestCase):
    """25 Nov: a slow Gemini page cost a thumbnail one of its 3 tries; the prompt box is now waited for."""

    class Page:
        def __init__(self, ready_after):
            self.left, self.sent = ready_after, []

        def send(self, method, **kw):
            self.sent.append(method)
            if method == "Page.setWebLifecycleState":
                raise autopost_studio.StudioError("Inspected target navigated")  # happens while the page loads

        def eval(self, js, *args):
            self.left -= 1
            return self.left < 0

    def test_a_slow_page_is_waited_for(self):
        page = self.Page(ready_after=3)
        M._open_gemini(page, sleep=lambda s: None)
        self.assertEqual(page.sent[0], "Page.navigate")

    def test_a_page_without_the_box_still_fails(self):
        with self.assertRaises(M.MythError):
            M._open_gemini(self.Page(ready_after=99), sleep=lambda s: None)


class NoCaptions(unittest.TestCase):
    """User (30 Nov): no captions on the mythology videos."""

    def test_clip_prompt_asks_for_no_text_on_screen(self):
        p = M.clip_prompt({"characters": "Ganesha"}, {"video": "A temple", "narration": "गणेश जी की कथा"})
        self.assertIn("No captions, subtitles", p)
        self.assertNotIn("गणेश जी की कथा", p)  # user, 30 Dec: one narrator is added after, never Gemini's own voice
        self.assertNotIn("bold white captions", p)


class LikeTheHits(unittest.TestCase):
    """Ask Studio (12 Dec): the October hits were mysteries titled as a question; 'जब ...!' statements flopped."""

    def test_statement_titles_and_lines_too_long_for_a_clip_are_refused(self):
        self.assertEqual(M.SCENES, 4)  # ~40 s (user, 23 Dec: "make 40 sec video")
        with self.assertRaises(ValueError):
            M.parse_story(story_answer(title="जब गणेश जी ने जीत लिया ब्रह्मांड! 🌍"))
        self.assertIn("curiosity QUESTION", M._story_prompt([]))
        a = story_answer(); a["scenes"][1]["narration"] = "शब्द " * (M.MAX_WORDS + 1)
        with self.assertRaisesRegex(ValueError, "too long"):
            M.parse_story(a)

    def test_five_story_hashtags_and_the_thumbnail_hook_come_through(self):
        # user (10 Dec): 4-5 hashtags like the hits; a 2-3 word hook and a face-off scene for the thumbnail
        a = story_answer(hashtags=["#hanuman", "#bajrangbali", "#lankini", "#ramayan", "#jaishreeram", "#ai", "#hindu"],
                         thumb_text="एक मुक्का!", thumb_scene="Hanuman face to face with Lankini at the gate of Lanka.")
        s = M.parse_story(a)
        self.assertEqual(s["tags"], ["#hanuman", "#bajrangbali", "#lankini", "#ramayan", "#jaishreeram"])
        self.assertEqual((s["thumb_text"], s["thumb_scene"][:7]), ("एक मुक्का!", "Hanuman"))
        self.assertEqual(M.parse_story(story_answer())["thumb_text"], "")  # an old story.json still parses

    def test_the_hero_is_one_of_the_channels_big_four(self):
        self.assertEqual(M.next_hero(["जब हनुमान जी ने...", "जब श्रीराम ने...", "जब महादेव ने..."]), "Krishna")


class NewStories(unittest.TestCase):
    """User (30 Nov): new stories, not the same always (Arjuna was in 4 of 6; a title came back)."""

    def test_the_hero_rotates_away_from_recent_ones(self):
        past = ["जब अर्जुन ने गंगा को चुनौती दी! Arjuna", "Arjuna and Ashwatthama", "अर्जुन और वरुण देव",
                "गणेश जी की तीन पत्नियां? Lord Ganesha"]
        hero = M.next_hero(past)
        self.assertNotIn(hero, ("Arjuna", "Ganesha"))

    def test_a_title_already_on_the_channel_is_caught(self):
        past = ["जब कार्तिकेय ने ब्रह्मा जी को बना दिया था बंदी! 😱 Lord Kartikeya #kartikeya"]
        self.assertTrue(M.too_close("जब कार्तिकेय ने ब्रह्मा जी को बना दिया बंदी! 😱 Kartikeya", past))
        self.assertFalse(M.too_close("हनुमान जी ने सूर्य को क्यों निगला? 😱 Hanuman", past))


class NewStoriesWrite(Temp):
    def test_a_story_repeating_an_old_title_is_refused(self):
        with self.assertRaises(G.GeminiError):
            M.write_story(self.home, ["m1"], [], http=Http(reply(story_answer())),
                          past_titles=["जब गणेश जी ने जीत लिया ब्रह्मांड! 🌍"])


class StudioIdeas(Temp):
    """User (2 Dec): the stories YouTube Studio's Gemini suggested are told first, in order."""

    def test_the_idea_is_in_the_prompt_and_the_hero_rotation_waits(self):
        http = Http(reply(story_answer()))
        M.write_story(self.home, ["m1"], [], http=http, idea="When baby Hanuman mistook the Sun for a fruit")
        prompt = http.reqs[0]["contents"][0]["parts"][0]["text"]
        self.assertIn("Tell THIS story", prompt)
        self.assertIn("baby Hanuman mistook the Sun", prompt)
        self.assertNotIn("The MAIN character of this episode is", prompt)


class SilentTailsAreCut(unittest.TestCase):
    """Studio (3 Dec): music after the last word made viewers swipe; a clip ends PAD after its last word."""

    def test_cut(self):
        from unittest import mock
        with mock.patch.object(M, "speech_end", return_value=6.0):
            self.assertEqual(M._cut(Path("c.mp4"), 10.0), 6.0 + M.PAD)
        with mock.patch.object(M, "speech_end", return_value=None):  # no speech found: the whole clip
            self.assertEqual(M._cut(Path("c.mp4"), 10.0), 10.0)
        with mock.patch.object(M, "speech_end", return_value=1.0):  # a stray sound, not a line: keep it all
            self.assertEqual(M._cut(Path("c.mp4"), 10.0), 10.0)
