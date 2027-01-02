import json
import tempfile
import types
import unittest
from unittest import mock
from datetime import datetime, timezone
from pathlib import Path

import autopost

ON = {"mythology": {"enabled": True, "time_ist": "19:00", "prepare_from_ist": "09:00"}}


class MythStep(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        (self.home / "mythology").mkdir()
        (self.home / "mythology" / "youtube_token.json").write_text("{}")
        self.spawned = []

    def step(self, when, config=ON, state=None):
        state = state if state is not None else {}
        autopost._myth_step(state, config, when, self.home, lambda m: None, spawn=self.spawned.append)
        return state

    def test_starts_once_a_day_from_9_am_india(self):
        early = datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc)  # 08:30 IST
        st = self.step(early)
        self.assertEqual(self.spawned, [])
        late = datetime(2026, 11, 24, 4, 0, tzinfo=timezone.utc)  # 09:30 IST
        self.step(late, state=st)
        self.step(late, state=st)
        self.assertEqual(self.spawned, [["myth"]])
        self.assertEqual(st["myth"]["2026-11-24"]["status"], "making")

    def test_off_or_not_connected_does_nothing(self):
        when = datetime(2026, 11, 24, 6, 0, tzinfo=timezone.utc)
        self.step(when, config={"mythology": {"enabled": False}})
        (self.home / "mythology" / "youtube_token.json").unlink()
        self.step(when)
        self.assertEqual(self.spawned, [])

    def test_myth_uploads_hindi_ai_labelled_at_7pm_india(self):
        (self.home / "config.json").write_text(json.dumps({**ON, "gemini_models": ["m"]}))
        (self.home / "state.json").write_text(json.dumps({"jobs": {}, "posts": {}, "skipped": {}}))
        video = self.home / "final.mp4"
        video.write_bytes(b"x")
        up = {}
        myth = types.SimpleNamespace(make_daily_short=lambda home, data, models, **kw: {
            "video": video, "title": "जब शिव ने... Lord Shiva", "description": "कथा", "tags": ["#shiva", "mahadev"]})
        yt = types.SimpleNamespace(upload=lambda home, path, title, desc, pub, tags, **kw: up.update(
            home=home, pub=pub, tags=tags, desc=desc, **kw) or "VID1")
        msg = autopost._cmd_myth(self.home, self.home, myth=myth, yt=yt,
                                 now=datetime(2026, 11, 24, 6, 0, tzinfo=timezone.utc))  # 11:30 IST
        self.assertEqual(up["home"], self.home / "mythology")
        self.assertEqual((up["language"], up["audio_language"], up["synthetic"], up["category"]), ("en", "hi", True, "24"))  # 23 Dec: like the October hits
        self.assertEqual(autopost._iso(up["pub"]), "2026-11-24T13:30:00Z")  # 19:00 IST
        self.assertEqual(up["tags"][:3], ["shiva", "mahadev", "mythology"])  # the story's tags first, then the channel's
        self.assertIn("कथा\n#shiva #mahadev\n", up["desc"])  # story hashtags, then the user's fixed block (29 Nov)
        self.assertTrue(up["desc"].endswith("#viral #viralnow #trending"))
        self.assertFalse(video.exists())  # uploaded: the file is removed from D:
        self.assertIn("Mythology Short scheduled", msg)
        st = json.loads((self.home / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(st["myth"]["2026-11-24"]["video_id"], "VID1")

    def test_made_early_it_goes_to_the_next_posting_day(self):
        # user (11 Dec): "do in evening": on 11 Dec (posted) the next Short is for 13 Dec, not the off day 12 Dec
        m = {**ON["mythology"], "time_ist": "07:30", "every_days": 2, "every_from": "2026-12-05"}
        (self.home / "config.json").write_text(json.dumps({**ON, "mythology": m, "gemini_models": ["m"]}))
        (self.home / "state.json").write_text(json.dumps({"jobs": {}, "posts": {}, "skipped": {},
                                                          "myth": {"2026-12-11": {"status": "uploaded"}}}))
        video = self.home / "final.mp4"
        video.write_bytes(b"x")
        up = {}
        myth = types.SimpleNamespace(make_daily_short=lambda home, data, models, **kw: {
            "video": video, "title": "जब हनुमान जी...! 🔥", "description": "कथा", "tags": ["#hanuman"]})
        yt = types.SimpleNamespace(upload=lambda home, path, title, desc, pub, tags, **kw: up.update(pub=pub) or "V2")
        autopost._cmd_myth(self.home, self.home, myth=myth, yt=yt,
                           now=datetime(2026, 12, 11, 12, 30, tzinfo=timezone.utc))  # 18:00 IST
        self.assertEqual(autopost._iso(up["pub"]), "2026-12-13T02:00:00Z")  # 13 Dec 07:30 IST


if __name__ == "__main__":
    unittest.main()


class MythRetry(MythStep):
    def test_a_failed_day_is_retried_6_times_30_minutes_apart(self):
        t0 = datetime(2026, 11, 24, 4, 0, tzinfo=timezone.utc)
        st, last = self.step(t0), t0
        for mins in (10, 40, 80, 120, 160, 200, 240):  # each try fails 5 minutes after it started
            st["myth"]["2026-11-24"].update(status="failed", at=autopost._iso(last + autopost.timedelta(minutes=5)))
            before, when = len(self.spawned), t0 + autopost.timedelta(minutes=mins)
            self.step(when, state=st)
            last = when if len(self.spawned) > before else last
        self.assertEqual(len(self.spawned), 6)  # first try + retries at 40..200 min (10 was too soon, 240 is the 7th)
        self.assertEqual(st["myth"]["2026-11-24"]["tries"], 6)


class MythThumb(unittest.TestCase):
    def test_uploaded_short_gets_the_best_studio_design_once(self):
        from PIL import Image
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); d = Path(tmp.name)
        calls = []

        def designs(vid, folder):
            folder.mkdir(parents=True, exist_ok=True)
            out = [folder / f"{vid}_{n}.png" for n in (1, 2)]
            for f in out:
                Image.new("RGB", (768, 1365)).save(f)
            return out
        studio = types.SimpleNamespace(gemini_designs=designs, close_chrome=lambda: calls.append("close"))
        gem = types.SimpleNamespace(choose_image=lambda home, t, imgs, m: 1)
        yt = types.SimpleNamespace(set_thumbnail=lambda home, vid, img: calls.append((home.name, vid, img.suffix)))
        state = {"myth": {"2026-11-24": {"status": "uploaded", "video_id": "MV1", "title": "t"}}}
        for _ in range(2):
            autopost._myth_thumb_step(state, {"gemini_models": ["m"]}, d, d, lambda m: None, studio=studio, gem=gem, yt=yt)
        self.assertEqual(calls, [("mythology", "MV1", ".jpg"), "close"])  # set once, on the mythology login
        self.assertTrue(state["myth"]["2026-11-24"]["thumb"])
        self.assertEqual(list((d / "studio_thumbs").iterdir()), [])  # downloads removed


class MythLimitAndSample(MythStep):
    def test_limit_reset_time_is_read(self):
        now = datetime(2026, 11, 23, 19, 50, tzinfo=timezone.utc)  # 01:20 IST
        self.assertEqual(autopost._iso(autopost._limit_reset("Gemini video limit: Limit reached · Resets 3:42 AM", now)),
                         "2026-11-23T22:17:00Z")  # 03:47 IST
        self.assertIsNone(autopost._limit_reset("HTTP 503", now))

    def test_waits_for_the_reset_without_using_a_try(self):
        t = datetime(2026, 11, 24, 4, 0, tzinfo=timezone.utc)
        st = {"myth": {"2026-11-24": {"status": "failed", "tries": 3, "started": autopost._iso(t),
                                      "retry_after": autopost._iso(t + autopost.timedelta(hours=2))}}}
        self.step(t + autopost.timedelta(hours=1), state=st)
        self.assertEqual(self.spawned, [])
        self.step(t + autopost.timedelta(hours=3), state=st)
        self.assertEqual(self.spawned, [["myth"]])

    def test_sample_mode_makes_one_private_short(self):
        cfg = {"mythology": {"enabled": False, "sample": True, "prepare_from_ist": "03:50"}}
        when = datetime(2026, 11, 24, 0, 0, tzinfo=timezone.utc)  # 05:30 IST
        st = self.step(when, config=cfg)
        self.assertEqual(self.spawned, [["myth"]])
        st["myth"]["2026-11-24"].update(status="uploaded")
        self.step(when + autopost.timedelta(days=1), config=cfg, state=st)
        self.assertEqual(len(self.spawned), 1)  # waits for the user's approval

    def test_sample_upload_has_no_publish_time(self):
        (self.home / "config.json").write_text(json.dumps({"mythology": {"enabled": False, "sample": True},
                                                          "gemini_models": ["m"]}))
        (self.home / "state.json").write_text(json.dumps({"jobs": {}, "posts": {}, "skipped": {}}))
        video = self.home / "final.mp4"
        video.write_bytes(b"x")
        up = {}
        myth = types.SimpleNamespace(make_daily_short=lambda h, d, m, **kw: {"video": video, "title": "t", "description": "", "tags": []})
        yt = types.SimpleNamespace(upload=lambda home, path, title, desc, pub, tags, **kw: up.update(pub=pub) or "V")
        msg = autopost._cmd_myth(self.home, self.home, myth=myth, yt=yt, now=datetime(2026, 11, 24, 6, 0, tzinfo=timezone.utc))
        self.assertIsNone(up["pub"])
        self.assertIn("SAMPLE (private", msg)


class MythTitle(unittest.TestCase):
    def test_title_gets_two_story_hashtags(self):
        tags = ["#bhakti", "#ganesha", "#hindumythology", "#mahadev", "#parashurama", "#shorts"]
        self.assertEqual(autopost.myth_title("गणेश जी का दांत? 😱 Lord Ganesha", tags),
                         "गणेश जी का दांत? 😱 Lord Ganesha #ganesha #mahadev #parashurama")
        self.assertLessEqual(len(autopost.myth_title("x" * 99, tags)), 100)
        five = ["#hanuman", "#bajrangbali", "#lankini", "#ramayan", "#jaishreeram"]  # user (10 Dec): 4-5 like the hits
        self.assertEqual(autopost.myth_title("जब लंकिनी ने मार्ग रोका! 👹", five),
                         "जब लंकिनी ने मार्ग रोका! 👹 #hanuman #bajrangbali #lankini #ramayan #jaishreeram")


class OneDayAhead(MythStep):
    def test_with_todays_short_uploaded_tomorrows_is_made(self):
        when = datetime(2026, 11, 24, 4, 30, tzinfo=timezone.utc)  # 10:00 IST
        st = {"myth": {"2026-11-24": {"status": "uploaded", "video_id": "V"}}}
        self.step(when, state=st)
        self.assertEqual(self.spawned, [["myth"]])
        self.assertEqual(st["myth"]["2026-11-25"]["status"], "making")
        st["myth"]["2026-11-25"]["status"] = "uploaded"
        self.step(when + autopost.timedelta(hours=1), state=st)
        self.assertEqual(st["myth"]["2026-11-26"]["status"], "making")  # 23 Dec: two days ahead, a buffer for failures
        st["myth"]["2026-11-26"]["status"] = "uploaded"
        self.step(when + autopost.timedelta(hours=2), state=st)
        self.assertEqual(len(self.spawned), 2)  # three days ready: nothing more today

    def test_target_skips_a_day_whose_time_is_too_close(self):
        cfg = ON
        late = datetime(2026, 11, 24, 13, 10, tzinfo=timezone.utc)  # 18:40 IST, 20 min before 19:00
        self.assertEqual(str(autopost.myth_target({}, cfg, late)), "2026-11-25")


class MythTags(unittest.TestCase):
    def test_story_tags_first_then_the_channels_within_the_limit(self):  # user, 23 Dec: copy the October hits' settings
        tags = autopost.myth_yt_tags(["gandhari", "krishna", "#mahabharat"])
        self.assertEqual(tags[:2], ["gandhari", "krishna"])
        self.assertEqual(len([t for t in tags if t.lower() == "krishna"]), 1)  # no duplicates
        self.assertGreaterEqual(len(tags), 25)
        self.assertLessEqual(sum(len(t) + (3 if " " in t else 1) for t in tags), 480)
        self.assertFalse([t for t in tags if "ai" == t.lower() or "AI " in t])  # never marked as AI (user, 10 Dec)


class MythDescription(unittest.TestCase):
    """User (29 Nov): every mythology Short uses this description layout and these hashtags."""

    def test_layout(self):
        d = autopost.myth_description("अर्जुन और गंगा", "Arjuna and Ganga story\nMahabharata war", ["arjuna", "ganga"])
        self.assertTrue(d.startswith("🔱 Welcome to your destination for Hindu Mythology Shorts.\n\nअर्जुन और गंगा Hindu Mythology\n"
                                     "Arjuna and Ganga story\nMahabharata war\n#arjuna #ganga\n\n🔱 Hindu Mythology\n🕉️ Sanatan Dharma"))
        self.assertIn("Subscribe for daily mythology Shorts and stay connected to the wisdom of Sanatan Dharma. 🙏", d)
        self.assertTrue(d.endswith("#shorts #viral #viralnow #trending"))  # user (10 Dec): the hits' trending block
        self.assertNotIn("AI Cinematic", d)  # user (10 Dec): never mark the videos as AI
        self.assertNotIn("#ai", d.split())
        self.assertLessEqual(d.count("#"), 60 - 5)  # YouTube ignores every hashtag past 60


class MythHookThumbnail(unittest.TestCase):
    """User (2 Dec): the mythology thumbnail is a hook: the story's question in big Hindi text, drawn by the Gemini app."""

    def test_prompt_and_upload(self):
        from PIL import Image
        p = autopost.myth_thumb_prompt("गणेश जी की तीन पत्नियां कौन थीं? 😱 Lord Ganesha #ganesha")
        self.assertIn("'गणेश जी की तीन पत्नियां कौन थीं?'", p)
        self.assertIn("Lord Ganesha", p)
        face_off = autopost.myth_thumb_prompt("जब लंकिनी ने मार्ग रोका! 👹", "Hanuman face to face with Lankini.", "एक मुक्का!")
        self.assertIn("Hanuman face to face with Lankini.", face_off)  # user (10 Dec): hero vs opponent, 2-3 words
        self.assertNotIn("एक मुक्का!", face_off)  # user (22 Dec): the picture carries no text
        self.assertIn("no text", face_off)
        self.assertIn("BRIGHT clear daylight", face_off)  # user (31 Dec): like their Surasa Short
        self.assertNotIn("लंकिनी", face_off)
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            drawn, set_ = [], []

            def draw(prompt, out):
                out.parent.mkdir(parents=True, exist_ok=True); Image.new("RGB", (768, 1376)).save(out); drawn.append(prompt)
                return out
            state = {"myth": {"2026-12-03": {"status": "uploaded", "video_id": "V1", "title": "कौन थीं? Lord X"},
                              "2026-12-05": {"status": "uploaded", "video_id": "V2", "title": "जब...! 👹",
                                             "thumb_text": "एक मुक्का!", "thumb_scene": "Hanuman faces Lankini."}}}
            for _ in range(2):  # one Short per run
                autopost._myth_thumb_step(state, {"mythology": {"thumb": "gemini_app"}}, d, d, lambda m: None,
                                          studio=types.SimpleNamespace(close_chrome=lambda: None),
                                          yt=types.SimpleNamespace(set_thumbnail=lambda home, vid, img: set_.append((vid, img.suffix))),
                                          app=types.SimpleNamespace(gemini_image=draw))
            self.assertEqual((len(drawn), set_), (2, [("V2", ".jpg"), ("V1", ".jpg")]))
            self.assertTrue(state["myth"]["2026-12-03"]["thumb"])
            self.assertIn("Hanuman faces Lankini.", drawn[0])  # the story's own hook reaches the Gemini app


class HookThumbnailChromeNotReady(unittest.TestCase):
    def test_chrome_not_reachable_does_not_use_up_a_try(self):  # 23 Dec: 3 tries burnt in 3 minutes while Chrome was closing
        import autopost_myth

        def draw(prompt, out):
            raise autopost_myth.MythError("the Studio Chrome is not reachable: closed")
        with tempfile.TemporaryDirectory() as d, mock.patch.object(autopost.time, "sleep", lambda s: None):
            state = {"myth": {"2026-12-05": {"status": "uploaded", "video_id": "V2", "title": "x", "thumb_scene": "Hanuman."}}}
            autopost._myth_thumb_step(state, {"mythology": {"thumb": "gemini_app"}}, Path(d), Path(d), lambda m: None,
                                      studio=types.SimpleNamespace(close_chrome=lambda: None), yt=types.SimpleNamespace(),
                                      app=types.SimpleNamespace(gemini_image=draw))
            rec = state["myth"]["2026-12-05"]
            self.assertEqual((rec["thumb_tries"], rec["thumb_unreach"]), (0, 1))


class HookThumbnailNetwork(unittest.TestCase):
    def test_a_dropped_upload_is_retried_without_redrawing(self):  # user, 22 Dec: SSLEOFError on the token call
        from PIL import Image
        drawn, tries = [], []

        def draw(prompt, out):
            out.parent.mkdir(parents=True, exist_ok=True); Image.new("RGB", (64, 64)).save(out); drawn.append(1)
            return out

        def set_thumbnail(home, vid, img):
            tries.append(1)
            if len(tries) < 3:
                raise OSError("SSL: UNEXPECTED_EOF_WHILE_READING")
        with tempfile.TemporaryDirectory() as d, mock.patch.object(autopost.time, "sleep", lambda s: None):
            state = {"myth": {"2026-12-05": {"status": "uploaded", "video_id": "V2", "title": "x", "thumb_scene": "Hanuman."}}}
            autopost._myth_thumb_step(state, {"mythology": {"thumb": "gemini_app"}}, Path(d), Path(d), lambda m: None,
                                      studio=types.SimpleNamespace(close_chrome=lambda: None),
                                      yt=types.SimpleNamespace(set_thumbnail=set_thumbnail),
                                      app=types.SimpleNamespace(gemini_image=draw))
            self.assertEqual((len(drawn), len(tries), state["myth"]["2026-12-05"].get("thumb")), (1, 3, True))


class EveryOtherDay(unittest.TestCase):
    """User (3 Dec): a mythology Short daily up to 5 Dec, then every other day."""

    def test_days(self):
        from datetime import date
        m = {"every_days": 2, "every_from": "2026-12-05"}
        days = [d for d in range(3, 11) if autopost.myth_day(m, date(2026, 12, d))]
        self.assertEqual(days, [3, 4, 5, 7, 9])
        self.assertTrue(autopost.myth_day({}, date(2026, 12, 6)))  # not set: daily


class UnlistedFirst(unittest.TestCase):
    """User (2 Jan): no uploads for 7 days; then unlisted for 24 h and a few more, scheduled for 6:30 AM, two free days
    between videos."""
    M = {"enabled": True, "time_ist": "06:30", "prepare_from_ist": "00:00", "every_days": 3, "every_from": "2027-01-12",
         "not_before": "2027-01-12", "unlisted_hours": 27}
    UP = datetime(2027, 1, 9, 19, 40, tzinfo=timezone.utc)  # 10 Jan 01:10 IST

    def test_seven_quiet_days_then_a_video_every_third_day(self):
        from datetime import date
        ist = lambda d, h=0: datetime(2027, 1, d, h, 5, tzinfo=autopost.IST)
        cfg = {"mythology": self.M}
        self.assertEqual([autopost.myth_target({}, cfg, ist(d, 12)) for d in range(2, 10)], [None] * 8)
        self.assertEqual(autopost.myth_target({}, cfg, ist(10)), date(2027, 1, 12))  # day 8: made two days ahead
        self.assertEqual([d for d in range(1, 25) if autopost.myth_day(self.M, date(2027, 1, d))], [12, 15, 18, 21, 24])

    def make(self, now):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); home = Path(tmp.name)
        (home / "config.json").write_text(json.dumps({"mythology": self.M, "gemini_models": ["m"]}))
        (home / "state.json").write_text(json.dumps({"jobs": {}, "posts": {}, "skipped": {}}))
        video, up = home / "final.mp4", {}
        video.write_bytes(b"x")
        myth = types.SimpleNamespace(make_daily_short=lambda *a, **k: {"video": video, "title": "क्यों?", "tags": ["#shriram"]})
        yt = types.SimpleNamespace(upload=lambda home, path, title, desc, pub, tags, **kw: up.update(pub=pub, **kw) or "V1")
        msg = autopost._cmd_myth(home, home, myth=myth, yt=yt, now=now)
        return up, msg, json.loads((home / "state.json").read_text(encoding="utf-8"))["myth"]["2027-01-12"]

    def test_uploaded_unlisted_with_its_planned_day(self):
        up, msg, rec = self.make(self.UP)
        self.assertEqual((up["privacy"], up["pub"], up["synthetic"]), ("unlisted", None, True))
        self.assertEqual(rec["publish_at"], "2027-01-12T01:00:00Z")  # 12 Jan 06:30 IST
        self.assertTrue(rec["unlisted_at"])
        self.assertIn("UNLISTED", msg)

    def test_made_late_it_goes_out_a_day_later(self):
        late = datetime(2027, 1, 11, 6, 0, tzinfo=timezone.utc)  # 11 Jan 11:30 IST: 27 h do not fit before 12 Jan 06:30
        self.assertEqual(self.make(late)[2]["publish_at"], "2027-01-13T01:00:00Z")

    def flip(self, hours, privacy="unlisted", fail=None):
        rec = {"status": "uploaded", "video_id": "V1", "title": "t", "publish_at": "2027-01-12T01:00:00Z",
               "unlisted_at": autopost._iso(self.UP)}
        state, sent, reads = {"myth": {"2027-01-12": rec}}, [], []

        def read(home, vid):
            reads.append(vid)
            if fail:
                raise fail
            return {"privacyStatus": privacy}

        yt = types.SimpleNamespace(read_status=read, set_schedule=lambda home, vid, pub, **kw: sent.append((vid, autopost._iso(pub), kw)))
        for h in (hours, hours, hours + 0.1):  # the task runs every minute
            autopost._myth_public_step(state, {"mythology": self.M}, Path("h"), lambda m: None,
                                       self.UP + autopost.timedelta(hours=h), yt)
        return rec, sent, reads, state

    def test_scheduled_once_after_the_unlisted_hours(self):
        self.assertEqual(self.flip(26)[1:3], ([], []))
        rec, sent, reads, state = self.flip(28)
        self.assertEqual(sent, [("V1", "2027-01-12T01:00:00Z", {"synthetic": True})])
        self.assertTrue(rec["scheduled"])
        self.assertEqual(len(state["bot_events"]), 1)

    def test_laptop_off_past_its_morning_goes_to_the_next_one(self):
        self.assertEqual(self.flip(60)[1][0][1], "2027-01-13T01:00:00Z")

    def test_a_video_the_user_changed_or_deleted_is_left_alone(self):
        for privacy in ("public", "private"):
            self.assertEqual(self.flip(28, privacy)[1], [])
        rec, sent, _, _ = self.flip(28, fail=IndexError())
        self.assertEqual((rec["status"], sent), ("deleted", []))

    def test_an_error_is_tried_again_after_30_minutes_not_every_minute(self):
        rec, sent, reads, _ = self.flip(28, fail=OSError("no internet"))
        self.assertEqual((sent, len(reads), rec["status"]), ([], 1, "uploaded"))
