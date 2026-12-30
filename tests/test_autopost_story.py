"""User (11 Dec): a 50 s silent story video goes to Telegram; /schedule adds description + thumbnail and schedules."""
import json
import subprocess
import tempfile
import types
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

import autopost
import autopost_story as S

STORY = {"name": "Grandma's laddoos", "plot": "A bride makes her late grandma's laddoos.", "characters": "Riya, 24, red saree.", "ending": "Love is the best gift.",
         "description": "She chose love.\nWould you?", "thumb_scene": "Riya holds a laddoo before a photo.",
         "scenes": ["Riya at the wedding.", "Riya sees the empty chair.", "Riya in the kitchen.", "The groom finds her.",
                    "Riya at the photo."]}


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True, capture_output=True)


class Prompts(unittest.TestCase):
    def test_silent_clips_hook_first_and_a_picture_only_thumbnail(self):
        first, second = S.clip_prompt(STORY, 0), S.clip_prompt(STORY, 1)
        for p in (first, second):
            self.assertIn("No dialogue, no speech, no voices", p)
            self.assertIn("no music", p)
            self.assertIn("Riya, 24, red saree.", p)
            self.assertIn("ONLY the ones named in the scene", p)  # 27 Dec: the bride walked into a scene without her
        self.assertIn("first 3 seconds", first)
        self.assertNotIn("first 3 seconds", second)
        self.assertIn("No text, no words", S.thumb_prompt(STORY))
        self.assertIn("Theme: village weddings", S.story_prompt(["Old story"], "village weddings"))
        self.assertIn("VILLAGE WEDDING", S.story_prompt([]))  # user, 27 Dec: wedding videos again
        self.assertIn("RED SAREE", S.story_prompt([]))  # user, 30 Dec
        self.assertIn("No flashback", S.story_prompt([]))
        self.assertIn("worn-out plot", S.story_prompt([]))  # not the same sacrifice story every day
        self.assertIn("Old story", S.story_prompt(["Old story"]))
        self.assertEqual(S.SCENES, 5)  # user (11 Dec): 50 s from now on
        self.assertIn("50-second", S.story_prompt([]))  # user: the first story was hard to understand
        with self.assertRaises(ValueError):
            S.parse_story({**STORY, "plot": ""})
        with self.assertRaises(ValueError):
            S.parse_story({**STORY, "scenes": ["one"]})
        with self.assertRaises(ValueError):  # user: one short line, not long
            S.parse_story({**STORY, "ending": "She didn't want a royal feast. She wanted her mother's place filled."})

    def test_a_wedding_story_is_clear_captioned_and_has_a_red_saree(self):  # user, 30 Dec: "scenes mixed up"
        good = {**STORY, "characters": "Riya, 24, bride in a plain bright red bridal saree.",
                "captions": ["Everyone laughed at her father.", "She saw it", "She stopped", "She chose him", "They left"]}
        story = S.parse_wedding(good)
        self.assertEqual(story["captions"][0], "Everyone laughed at her father")
        for bad in ({"captions": []}, {"captions": ["one"]}, {"characters": "Riya in a red lehenga."},
                    {"scenes": STORY["scenes"][:4] + ["A flashback to ten years ago."]}):
            with self.assertRaises(ValueError):
                S.parse_wedding({**good, **bad})
        times = S.caption_times([10, 10, 10, 10, 10], story["captions"])
        self.assertEqual([round(a) for a, _, _ in times], [0, 10, 20, 30, 40])
        self.assertLessEqual(times[-1][1], 50 - S.ENDING_SECONDS)  # never over the ending line
        ass = S.ending_ass("End.", 720, 1280, 45.5, 50, times)
        self.assertEqual(ass.count("Dialogue:"), 6)

    def test_glamour_style_is_a_fashion_prompt_with_adults_only_and_no_sexual_words(self):  # user, 25 Dec
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); home = Path(tmp.name)
        self.assertEqual(S.story_style(home), "")  # no config: the emotional stories
        (home / "config.json").write_text(json.dumps({"story_style": "glamour"}))
        self.assertEqual(S.story_style(home), "glamour")
        text = S.glamour_prompt(["Old beach"]).lower()
        for want in ("adult", "360", "from behind", "bikini", "old beach", "never sexual", "20-second", "kiss"):
            self.assertIn(want, text)
        glam = {**STORY, "style": "glamour"}
        self.assertIn("golden-hour", S.clip_prompt(glam, 1))
        self.assertNotIn("Indian film", S.clip_prompt(glam, 1))
        self.assertIn("gym-model beach video", S.thumb_prompt(glam))
        two = {**STORY, "scenes": ["Elena turns and walks.", "Elena walks away and blows a kiss."]}
        self.assertEqual(len(S.parse_story(two, S.GLAMOUR_COUNT)["scenes"]), 2)  # user: 20 s = 2 clips
        with mock.patch.object(S.G, "_run", lambda *a, **k: (dict(STORY), "m")):
            self.assertEqual(S.write_story(home, ["m"], [])["style"], "glamour")

    def test_times_and_links(self):
        now = datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc)  # 11:30 IST
        self.assertEqual(S.slot(now).strftime("%d %H:%M"), "12 08:00")  # user: 8 AM
        self.assertEqual(S.slot(now, "9pm").strftime("%d %H:%M"), "11 21:00")
        self.assertEqual(S.slot(now, "9:30 am").strftime("%d %H:%M"), "12 09:30")  # passed today: tomorrow
        with self.assertRaises(S.StoryError):
            S.slot(now, "soon")
        for link in ("https://youtube.com/shorts/prCSUJUCosA?si=x", "https://youtu.be/prCSUJUCosA",
                     "https://www.youtube.com/watch?v=prCSUJUCosA"):
            self.assertEqual(S.video_id(link), "prCSUJUCosA")


class Flow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def make(self):
        def video(prompt, out):
            ffmpeg("-f", "lavfi", "-i", "testsrc=size=180x320:rate=30:duration=2", "-f", "lavfi", "-i",
                   "anullsrc=r=48000:cl=stereo", "-t", "2", "-c:v", "libx264", "-c:a", "aac", str(out))

        def image(prompt, out):
            ffmpeg("-f", "lavfi", "-i", "color=c=red:size=90x160", "-frames:v", "1", str(out))
            return out
        return S.make(self.data, self.data, ["m"], story_fn=lambda *a: STORY, video_fn=video, image_fn=image)

    def test_made_scheduled_and_the_users_title_kept(self):
        out = self.make()
        self.assertTrue(out["video"].exists())
        self.assertAlmostEqual(S.M._probe(out["video"])["duration"], 10, delta=0.3)  # 5 clips, none trimmed
        self.assertTrue(out["thumb"].name == "thumb.jpg" and out["thumb"].exists())
        root = self.data / "story"
        self.assertEqual(S._past(root, S._sent(root)), [f"{STORY['name']} ({STORY['plot']})"])
        calls = {}

        class Req:
            def __init__(self, r=None):
                self.r = r

            def execute(self):
                return self.r

        class Videos:
            def list(self, part, id):
                return Req({"items": [{"snippet": {"title": "#mhacommunity #storytime", "categoryId": "22"},
                                       "status": {"privacyStatus": "unlisted"}}]})

            def update(self, part, body):
                calls["update"] = body
                return Req({})
        svc = types.SimpleNamespace(videos=Videos, thumbnails=lambda: types.SimpleNamespace(
            set=lambda videoId, media_body: calls.setdefault("thumb", videoId) and Req()))
        msg = S.schedule(self.data, self.data, "https://youtube.com/shorts/prCSUJUCosA",
                         datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc), svc=svc)
        body = calls["update"]
        self.assertEqual(body["snippet"]["title"], "#mhacommunity #storytime")  # the user's title stays
        self.assertTrue(body["snippet"]["description"].startswith("She chose love."))
        self.assertEqual(body["status"]["privacyStatus"], "private")
        self.assertEqual(body["status"]["publishAt"], "2026-12-12T02:30:00Z")  # 8 AM IST
        self.assertTrue(body["status"]["containsSyntheticMedia"])  # user (11 Dec): AI = Yes on this channel
        self.assertTrue(body["status"]["embeddable"] and body["status"]["publicStatsViewable"])  # 27 Dec: stayed on
        self.assertEqual((body["snippet"]["defaultLanguage"], body["snippet"]["defaultAudioLanguage"]), ("hi", "hi"))
        self.assertEqual(calls["thumb"], "prCSUJUCosA")
        self.assertIn("thumbnail", msg)
        self.assertFalse(out["video"].exists())  # on YouTube now: the local copy is freed
        with self.assertRaises(S.StoryError):  # nothing left waiting
            S.schedule(self.data, self.data, "https://youtu.be/prCSUJUCosA", datetime.now(timezone.utc), svc=svc)

    def test_sent_to_the_users_chat_only_when_known(self):
        (self.data / "telegram_token.txt").write_text("T")
        clip = self.data / "v.mp4"
        clip.write_bytes(b"x")
        with self.assertRaises(S.StoryError):
            S.send_video(self.data, None, clip, "hi", post=lambda *a, **k: None)
        sent = {}
        S.send_video(self.data, 42, clip, "hi", post=lambda url, **k: sent.update(k) or types.SimpleNamespace(
            status_code=200, text=""))
        self.assertEqual(sent["data"]["chat_id"], 42)

    def test_one_story_a_day_at_its_time(self):
        spawned, state = [], {}
        cfg = {"story_daily": "12:00"}
        autopost._story_step(state, cfg, datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc), spawned.append)  # 11:30
        autopost._story_step(state, cfg, datetime(2026, 12, 11, 7, 0, tzinfo=timezone.utc), spawned.append)  # 12:30
        autopost._story_step(state, cfg, datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc), spawned.append)
        self.assertEqual(spawned, [["story"]])
        autopost._story_step({}, {}, datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc), spawned.append)  # off
        self.assertEqual(len(spawned), 1)



class SentRunsStayDone(unittest.TestCase):
    def test_a_sent_story_whose_video_was_freed_is_not_made_again(self):  # 12 Dec: 'The Empty Chair' came back
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); data = Path(tmp.name)
        old = data / "story" / "20261211-134537"
        old.mkdir(parents=True)
        (old / "story.json").write_text(json.dumps({**STORY, "name": "Old"}))
        (data / "story" / "sent.json").write_text(json.dumps([{"name": "Old", "run": old.name, "video_id": "skipped"}]))
        made = []

        def video(prompt, out):
            made.append(out.parent.name)
            ffmpeg("-f", "lavfi", "-i", "color=c=red:s=72x128:d=2:r=24", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                   "-t", "2", "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(out))
            return out
        out = S.make(data, data, ["m"], story_fn=lambda *a: STORY, video_fn=video, image_fn=lambda p, o: None)
        self.assertNotIn(old.name, made)
        self.assertEqual(out["name"], STORY["name"])
        self.assertEqual(list(old.iterdir()), [old / "story.json"])  # untouched


class BrowserCloses(unittest.TestCase):
    def test_a_gemini_tab_closing_a_moment_ago_does_not_keep_the_browser_open(self):  # 12 Dec: left open
        import autopost_studio as AS
        lists = [[{"url": "https://gemini.google.com/app"}], [{"url": "about:blank"}]]
        sent = []

        class WS:
            def send(self, m):
                sent.append(json.loads(m)["method"])

            def close(self):
                pass

        def urlopen(url, timeout=0):
            body = json.dumps(lists.pop(0) if "/json/list" in url else {"webSocketDebuggerUrl": "ws://x"})
            return types.SimpleNamespace(read=lambda: body.encode())
        with mock.patch.object(AS, "_port_open", lambda p: True), \
                mock.patch.object(AS.urllib.request, "urlopen", urlopen), \
                mock.patch.dict("sys.modules", {"websocket": types.SimpleNamespace(create_connection=lambda *a, **k: WS())}):
            self.assertTrue(AS.close_chrome(9223, sleep=lambda s: None))
            self.assertEqual(sent, ["Browser.close"])
            cookie = {"type": "iframe", "url": "https://accounts.google.com/RotateCookiesPage?origin=https%3A%2F%2Fgemini.google.com"}
            lists[:] = [[cookie, {"type": "page", "url": "about:blank"}]]  # 22 Dec: Google's hidden iframe is not a Gemini tab
            self.assertTrue(AS.close_chrome(9223, sleep=lambda s: None))
            lists[:] = [[{"url": "https://gemini.google.com/app"}]] * 7  # a Short really being made: left open
            self.assertFalse(AS.close_chrome(9223, sleep=lambda s: None))


class BothAccounts(unittest.TestCase):  # user (11 Dec): use both Gemini accounts; both at the limit: wait for the reset
    def clips(self, limited, first, err="Gemini video limit: the input area is locked"):
        M, tried = S.M, []

        class Page(int):
            def close(self):
                pass

        def clip(prompt, out, page=None):
            tried.append(int(page))
            if page in limited:
                raise M.MythError(err)
            return out
        with mock.patch.object(M.autopost_studio, "ensure_chrome"), \
                mock.patch.object(M.autopost_studio, "close_chrome", lambda port: self.fail("closed between clips")), \
                mock.patch.object(M, "Tab", Page), mock.patch.object(M, "gemini_clip", clip):
            try:
                return tried, M.clip_any("p", Path("x.mp4"), first=first)
            except M.MythError as e:
                return tried, e

    def test_the_other_account_at_the_limit_and_no_switch_for_other_errors(self):
        self.assertEqual(self.clips({9223}, first=1), ([9223, 9222], Path("x.mp4")))  # story: second, then main
        self.assertEqual(self.clips(set(), first=0), ([9222], Path("x.mp4")))  # mythology: main first
        tried, e = self.clips({9222, 9223}, first=0)
        self.assertEqual(tried, [9222, 9223])
        self.assertIn("limit", str(e))
        tried, e = self.clips({9222}, first=0, err="Gemini sent no video within 15 minutes")
        self.assertEqual(tried, [9222])  # not a limit: no switch

    def test_a_declined_prompt_is_rewritten_and_tried_again_then_given_up(self):
        M, seen = S.M, []

        def clip(prompt, out, page=None):
            seen.append(prompt)
            if len(seen) <= declines:
                raise M.MythError(f"{M.DECLINED}: I can't make videos that seem to show minors", resume=False)
            return out

        class Page(int):
            def close(self):
                pass
        for declines, ok in ((1, True), (9, False)):
            seen.clear()
            with mock.patch.object(M.autopost_studio, "ensure_chrome"), mock.patch.object(M, "Tab", Page), \
                    mock.patch.object(M, "gemini_clip", clip), mock.patch.object(M, "soften", lambda p, r: p + "+safe"):
                if ok:
                    self.assertEqual(M.clip_any("p", Path("x.mp4")), Path("x.mp4"))
                    self.assertEqual(seen, ["p", "p+safe"])
                else:
                    with self.assertRaises(M.MythError):
                        M.clip_any("p", Path("x.mp4"))
                    self.assertEqual(seen, ["p", "p+safe", "p+safe+safe"])  # 1 try + SOFTEN_TRIES rewrites

    def test_soften_adds_the_adults_only_rule_when_the_model_is_down(self):
        M = S.M
        with mock.patch.object(M.G, "_run", side_effect=M.G.GeminiError("down")):
            self.assertTrue(M.soften("scene", "minors").endswith(M.SAFE_SUFFIX))

    def test_both_at_the_limit_the_story_waits_and_goes_on_told_once(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); home = Path(tmp.name)
        (home / "config.json").write_text(json.dumps({"gemini_models": ["m"]}))
        (home / "state.json").write_text(json.dumps({"jobs": {}, "posts": {}, "skipped": {}}))

        def limited(*a):
            raise S.M.MythError("Gemini video limit: the input area is locked")
        fake = types.SimpleNamespace(make=limited)
        self.assertIn("⏳", autopost._cmd_story("", home, home, story=fake))
        autopost._cmd_story("", home, home, story=fake)
        state = autopost.load_state(home)
        self.assertEqual(len(state["bot_events"]), 1)  # told once
        retry = autopost._parse(state["story_retry"])
        spawned, st = [], {"story_retry": state["story_retry"]}
        autopost._story_step(st, {}, retry - autopost.timedelta(minutes=1), spawned.append)
        autopost._story_step(st, {}, retry + autopost.timedelta(minutes=1), spawned.append)
        autopost._story_step(st, {}, retry + autopost.timedelta(minutes=2), spawned.append)
        self.assertEqual(spawned, [["story"]])  # after the reset, once (the next look 2 hours later)
        fake = types.SimpleNamespace(make=lambda *a: {"name": "n", "video": "v"}, send_video=lambda *a: None)
        self.assertEqual(autopost._cmd_story("", home, home, story=fake), "Story video sent on Telegram.")
        self.assertNotIn("story_retry", autopost.load_state(home))

    def test_a_busy_laptop_is_tried_again_in_15_minutes_told_once(self):  # user, 31 Dec: five ❌ in a row
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); home = Path(tmp.name)
        (home / "config.json").write_text(json.dumps({"gemini_models": ["m"]}))
        (home / "state.json").write_text(json.dumps({"jobs": {}, "posts": {}, "skipped": {}}))

        def fail(text):
            def make(*a):
                raise S.M.MythError(text)
            return types.SimpleNamespace(make=make)
        for text in ("the Gemini Chrome is not reachable: timed out",
                     "Gemini page: Runtime.evaluate: Chrome gave no reply in 120 s"):
            autopost._cmd_story("", home, home, story=fail(text))
        state = autopost.load_state(home)
        self.assertEqual(len(state["bot_events"]), 1)
        self.assertIn("too busy", state["bot_events"][0]["text"])
        wait = autopost._parse(state["story_retry"]) - datetime.now(timezone.utc)
        self.assertLess(wait, timedelta(minutes=16))
        autopost._cmd_story("", home, home, story=fail("the Studio Chrome is signed out"))  # a real problem: told
        self.assertIn("❌", autopost.load_state(home)["bot_events"][-1]["text"])


class ChannelUpdate(unittest.TestCase):  # user (11 Dec): the bot tells AI Maker's news, not SnipX's
    def test_numbers_names_and_snapshot(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); data = Path(tmp.name)
        (data / "story").mkdir()
        (data / "story" / "sent.json").write_text(json.dumps([{"name": "Tailor", "video_id": "v1"}, {"name": "Next"}]))
        call = lambda r: types.SimpleNamespace(execute=lambda: r)  # noqa: E731
        svc = types.SimpleNamespace(
            channels=lambda: types.SimpleNamespace(list=lambda **k: call({"items": [{
                "statistics": {"subscriberCount": "12", "viewCount": "340"},
                "contentDetails": {"relatedPlaylists": {"uploads": "UU1"}}}]})),
            playlistItems=lambda: types.SimpleNamespace(list=lambda **k: call(
                {"items": [{"contentDetails": {"videoId": "v1"}}, {"contentDetails": {"videoId": "v2"}}]})),
            videos=lambda: types.SimpleNamespace(list=lambda **k: call({"items": [
                {"id": "v1", "snippet": {"publishedAt": "2026-12-11T12:00:00Z"}, "statistics": {"viewCount": "5"},
                 "status": {"publishAt": "2026-12-12T02:30:00Z"}},
                {"id": "v2", "snippet": {"publishedAt": "2026-12-09T12:00:00Z"}, "statistics": {}, "status": {}}]})))
        u = S.channel_update(data, data, svc=svc)
        self.assertEqual((u["subs"], u["views"]), (12, 340))
        self.assertEqual([(v["name"], v["views"]) for v in u["videos"]], [("Tailor", 5), ("Short of 2026-12-09", 0)])
        self.assertEqual(u["videos"][1]["published"], "2026-12-09T12:00:00Z")
        state = {"jobs": {}, "posts": {}, "skipped": {}, "story_update": u}
        snap = autopost.build_sync_payload(state, {**autopost.DEFAULT_CONFIG, "youtube_enabled": False,
                                                   "instagram_enabled": False}, data, data,
                                           datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc), [])["snapshot"]
        self.assertFalse(snap["snipx_on"])
        self.assertEqual(snap["story"]["waiting"], ["Next"])


if __name__ == "__main__":
    unittest.main()


class StoryThumbs(unittest.TestCase):  # user (13 Dec): phone upload stays; thumbnail from both accounts, retried later
    def test_main_account_then_the_second_and_both_browsers_closed(self):
        tried = []

        def img(prompt, out, page=None, wait=0):
            tried.append(page.port)
            if page.port == 9222:
                raise S.M.MythError("Gemini drew no image in time")
            return out
        with mock.patch.object(S.M, "gemini_image", img), \
                mock.patch.object(S.M, "Tab", lambda port: types.SimpleNamespace(port=port, close=lambda: None)), \
                mock.patch.object(S.autopost_studio, "ensure_chrome", lambda *a, **k: None), \
                mock.patch.object(S.M, "close_browsers", lambda: tried.append("closed")):
            self.assertEqual(S.draw("p", Path("t.png")), Path("t.png"))
        self.assertEqual(tried, [9222, 9223, "closed"])

    def test_schedule_skips_a_day_that_has_a_story(self):  # user (14 Dec): never two on the same day
        import autopost_youtube as Y
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); data = Path(tmp.name)
        root = data / "story"; (root / "r1").mkdir(parents=True); (root / "r1" / "thumb.jpg").write_bytes(b"t")
        (root / "sent.json").write_text(json.dumps([{"name": "Old", "run": "r0", "video_id": "o",
                                                     "publish_at": "2026-12-12T02:30:00Z"},
                                                    {"name": "New", "run": "r1", "description": "d"}]))
        call = lambda r: types.SimpleNamespace(execute=lambda: r)  # noqa: E731
        svc = types.SimpleNamespace(videos=lambda: types.SimpleNamespace(
            list=lambda **k: call({"items": [{"snippet": {"title": "#t", "categoryId": "24"}, "status": {}}]}),
            update=lambda part, body: call({})))
        with mock.patch.object(Y, "set_thumbnail", lambda *a: None):
            msg = S.schedule(data, data, "https://youtu.be/NEWVIDEO123", datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc),
                             svc=svc)
        self.assertIn("Sun 13 Dec 08:00", msg)  # 12 Dec has a story: the next day
        self.assertEqual(S._sent(root)[1]["publish_at"], "2026-12-13T02:30:00Z")

    def test_failed_thumbnail_tried_again_every_2_hours_then_given_up(self):
        import autopost_youtube as Y
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); data = Path(tmp.name)
        root = data / "story"; (root / "r1").mkdir(parents=True)
        (root / "r1" / "story.json").write_text(json.dumps(STORY))
        (root / "sent.json").write_text(json.dumps([{"name": "Feet", "run": "r1", "video_id": "V",
                                                     "publish_at": "2026-12-14T02:30:00Z", "thumb_todo": True}]))
        now = datetime(2026, 12, 13, 7, 0, tzinfo=timezone.utc)

        def none(p, out):
            raise S.M.MythError("Gemini drew no image in time")

        def red(p, out):
            ffmpeg("-f", "lavfi", "-i", "color=c=red:size=90x160", "-frames:v", "1", str(out))
            return out
        thumbs = []
        with mock.patch.object(Y, "set_thumbnail", lambda *a: thumbs.append(a[1])):
            self.assertEqual(S.retry_thumbs(data, data, now, svc=object(), image_fn=none), "")
            self.assertTrue(S._sent(root)[0]["thumb_todo"])
            self.assertIn("Thumbnail set on 'Feet'", S.retry_thumbs(data, data, now, svc=object(), image_fn=red))
            self.assertEqual((thumbs, S._sent(root)[0].get("thumb_todo")), (["V"], None))
            sent = S._sent(root); sent[0]["thumb_todo"] = True; S._save_sent(root, sent)
            self.assertIn("no thumbnail", S.retry_thumbs(data, data, now + timedelta(days=3), svc=object()))
        self.assertNotIn("thumb_todo", S._sent(root)[0])
        spawned, st = [], {"story_thumb_at": autopost._iso(now)}
        autopost._story_step(st, {}, now, spawned.append)
        autopost._story_step(st, {}, now + timedelta(minutes=1), spawned.append)  # one Gemini job at a time
        self.assertEqual(spawned, [["story-thumb"]])
        self.assertEqual(st["story_thumb_at"], autopost._iso(now + timedelta(hours=2)))

    def test_story_waits_for_the_mythology_short(self):
        now = datetime(2026, 12, 13, 5, 0, tzinfo=timezone.utc)
        spawned, st = [], {"myth": {"2026-12-15": {"status": "making", "started": autopost._iso(now)}}}
        autopost._story_step(st, {"story_daily": "00:00"}, now, spawned.append)
        self.assertEqual(spawned, [])
        st["myth"]["2026-12-15"]["status"] = "uploaded"
        autopost._story_step(st, {"story_daily": "00:00"}, now, spawned.append)
        self.assertEqual(spawned, [["story"]])
