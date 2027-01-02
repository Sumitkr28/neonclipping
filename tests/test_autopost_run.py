import hashlib
import json
import os
import contextlib
import io
import unittest
from datetime import datetime, timedelta, timezone

import autopost
import autopost_bot
from unittest import mock
import autopost_instagram
import autopost_youtube
from tests.test_autopost import Base

UTC = timezone.utc
NOW = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)         # 07:00 ET
IG_NOW = datetime(2026, 11, 21, 13, 30, tzinfo=UTC)     # 08:30 ET, inside the 08:00 ET Instagram slot


class FakeYouTube:
    QuotaExceeded = autopost_youtube.QuotaExceeded
    AuthError = autopost_youtube.AuthError

    def __init__(self, fail=None, locked=False):
        self.fail, self.locked, self.uploads = fail, locked, []

    def service(self, home):
        if self.fail is autopost_youtube.AuthError:
            raise autopost_youtube.AuthError("x")
        return object()

    def upload(self, home, path, title, description, publish_at, tags, svc=None):
        if self.fail:
            raise self.fail("boom")
        self.uploads.append((path.stem, title, publish_at))
        return f"vid{len(self.uploads)}"

    def top_shorts(self, home, query, after_iso, svc=None):
        self.searches = getattr(self, "searches", []) + [(query, after_iso)]
        if self.top_error:
            raise self.top_error
        return self.top

    top, top_error = [{"title": "GTA 6 a #gta6 #funny", "description": "#funny #pov", "views": 5}] * 2, None

    def read_status(self, home, video_id, svc=None):
        return {} if self.locked else {"publishAt": "x", "uploadStatus": "uploaded"}

    def is_locked(self, status):
        return autopost_youtube.is_locked(status)


class FakeInstagram:
    InstagramError = autopost_instagram.InstagramError

    def __init__(self, connected=True, fail=None, load_error=None,
                 link="https://instagram.com/reel/abc"):
        self.connected, self.fail, self.posts = connected, fail, []
        self.load_error, self.link = load_error, link

    def load(self, home):
        if self.load_error:
            raise self.load_error
        return {"access_token": "t"} if self.connected else {}

    def refresh_if_needed(self, home, now, http=None):
        return False

    def prepare_reel(self, home, path, caption, http=None, sleep=None):
        if self.fail:
            raise self.fail("boom")
        self.prepared = getattr(self, "prepared", []) + [path.stem]
        return f"ct_{path.stem}"

    def post_reel(self, home, path, caption, http=None, sleep=None):
        if self.fail:
            raise self.fail("boom")
        self.posts.append((path.stem, caption))
        return "m1", self.link


def queued(start, end):
    return {"job": "j", "start": start, "end": end, "title": "T", "hook": "H", "viral": 1}


class Run(Base):
    def go(self, yt=None, ig=None, now=NOW):
        autopost.save_state(self.state, self.home)
        self.yt, self.ig = yt or FakeYouTube(), ig or FakeInstagram()
        log = autopost.run(now, self.yt, self.ig, self.home, self.data)
        self.state = autopost.load_state(self.home)
        return log, self.state

    def six_clips(self):
        self.write_job("j", [self.clip(f"c{i}", i * 100, i * 100 + 40, viral=50 + i) for i in range(6)])

    def queue_one(self, cid, start, end):
        self.state["instagram_queue"] = [cid]
        self.state["posts"][cid] = queued(start, end)


class TestRun(Run):
    def test_an_unlisted_mythology_short_is_scheduled_by_the_run(self):  # user (2 Jan)
        class YT(FakeYouTube):
            sent = []

            def read_status(self, home, video_id, svc=None):
                return {"privacyStatus": "unlisted"}

            def set_schedule(self, home, video_id, publish_at, svc=None, synthetic=False):
                self.sent.append((home.name, video_id, synthetic))

        self.state["myth"] = {"2026-01-01": {"status": "uploaded", "video_id": "V1", "title": "t", "thumb": True,
                                             "unlisted_at": "2026-01-01T00:00:00Z", "publish_at": "2026-01-03T01:00:00Z"}}
        log, st = self.go(yt=YT())
        self.assertEqual(YT.sent, [("mythology", "V1", True)])
        self.assertTrue(st["myth"]["2026-01-01"]["scheduled"])
        self.assertNotIn("Mythology step failed", "\n".join(log))

    def test_run_uploads_six_and_queues_top3_for_instagram(self):
        self.six_clips()
        _, st = self.go()
        self.assertEqual(len(self.yt.uploads), 6)
        self.assertEqual(st["instagram_queue"], ["c5", "c4", "c3", "c0"])  # c0 lands on the next ET day
        self.assertEqual(len(st["youtube_slots"]), 6)
        self.assertEqual(st["posts"]["c5"]["youtube"]["video_id"], "vid1")

    def test_run_pauses_youtube_when_locked_and_instagram_continues(self):
        self.six_clips()
        self.queue_one("q", 900, 940)
        (self.data / "q.mp4").write_bytes(b"x")
        _, st = self.go(yt=FakeYouTube(locked=True), now=IG_NOW)
        self.assertEqual(len(self.yt.uploads), 1)
        self.assertIn("apply for the API audit", st["youtube_paused"])
        self.assertIn("youtube", st["posts"]["c5"])
        self.assertEqual(len(self.ig.posts), 1)
        self.assertEqual(st["instagram_queue"], [])

    def test_run_quota_exceeded_stops_youtube_without_failing_clip(self):
        self.six_clips()
        _, st = self.go(yt=FakeYouTube(fail=autopost_youtube.QuotaExceeded))
        self.assertEqual(st["skipped"], {})
        self.assertEqual(st["posts"], {})
        self.assertIsNone(st["youtube_paused"])
        self.assertFalse(st.get("attempts"))

    def test_run_other_youtube_error_counts_attempts_then_fails(self):
        self.six_clips()
        for _ in range(3):
            _, st = self.go(yt=FakeYouTube(fail=ValueError))
        self.assertIn("c5", st["skipped"])
        self.assertEqual(st["attempts"]["c5"]["youtube"], 3)

    def test_run_youtube_auth_error_still_posts_instagram(self):
        self.write_job("j", [self.clip("c1", 0, 40)])
        self.queue_one("c1", 0, 40)
        log, st = self.go(yt=FakeYouTube(fail=autopost_youtube.AuthError), now=IG_NOW)
        self.assertEqual(len(self.ig.posts), 1)
        self.assertEqual(st["posts"]["c1"]["instagram"]["permalink"], "https://instagram.com/reel/abc")
        self.assertIn("YouTube not connected: run connect-youtube", log)

    def test_run_instagram_error_fails_clip_after_three_and_youtube_unaffected(self):
        self.write_job("j", [self.clip("c1", 0, 40), self.clip("c2", 100, 140, viral=10)])
        self.queue_one("c2", 100, 140)
        for _ in range(3):
            _, st = self.go(ig=FakeInstagram(fail=KeyError), now=IG_NOW)
        self.assertNotIn("c2", st["instagram_queue"])
        self.assertTrue(st["posts"]["c2"]["failed"].startswith("instagram"))
        self.assertIn("c1", st["posts"])

    def test_run_instagram_not_connected_is_logged(self):
        log, _ = self.go(ig=FakeInstagram(connected=False))
        self.assertIn("Instagram not connected: run connect-instagram <token>", log)

    def test_run_exits_when_lock_held(self):
        autopost.acquire_lock(self.home)
        self.yt, self.ig = FakeYouTube(), FakeInstagram()
        log = autopost.run(NOW, self.yt, self.ig, self.home, self.data)
        self.assertEqual(log, ["another run is active"])
        self.assertEqual(self.yt.uploads, [])

    def test_run_refuses_damaged_state(self):
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "state.json").write_text("{nope")
        with self.assertRaises(autopost.DamagedFile):
            autopost.run(NOW, FakeYouTube(), FakeInstagram(), self.home, self.data)
        self.assertFalse((self.home / "run.lock").exists())
        self.assertIn("damaged", (self.home / "autopost.log").read_text())

    def test_missing_file_at_instagram_time_fails_cleanly(self):
        self.queue_one("gone", 0, 40)
        _, st = self.go(now=IG_NOW)
        self.assertEqual(st["instagram_queue"], [])
        self.assertEqual(st["posts"]["gone"]["failed"], "file missing")
        self.assertEqual(self.ig.posts, [])

    def test_corrupt_instagram_config_does_not_stop_youtube(self):
        self.six_clips()
        log, _ = self.go(ig=FakeInstagram(load_error=ValueError("bad json")))
        self.assertEqual(len(self.yt.uploads), 6)
        self.assertTrue(any(l.startswith("Instagram unavailable") for l in log))

    def test_unexpected_crash_is_logged_then_raised_and_lock_released(self):
        real = autopost.candidates
        autopost.candidates = lambda *a, **k: 1 / 0
        self.addCleanup(setattr, autopost, "candidates", real)
        with self.assertRaises(ZeroDivisionError):
            autopost.run(NOW, FakeYouTube(), FakeInstagram(), self.home, self.data)
        self.assertIn("Run failed", (self.home / "autopost.log").read_text())
        self.assertFalse((self.home / "run.lock").exists())

    def test_reel_published_without_permalink_is_recorded_and_not_reposted(self):
        self.write_job("j", [self.clip("c1", 0, 40)])
        self.queue_one("c1", 0, 40)
        self.state["posts"]["c1"].update(title="T", hook="H", viral=1)
        _, st = self.go(ig=FakeInstagram(link=""), now=IG_NOW)
        self.assertEqual(st["posts"]["c1"]["instagram"]["media_id"], "m1")
        self.assertEqual(st["instagram_queue"], [])
        self.go(ig=self.ig, now=IG_NOW)
        self.assertEqual(len(self.ig.posts), 1)

    def test_lock_held_line_goes_to_log_file(self):
        autopost.acquire_lock(self.home)
        autopost.run(NOW, FakeYouTube(), FakeInstagram(), self.home, self.data)
        self.assertIn("another run is active", (self.home / "autopost.log").read_text())

    def test_status_shows_full_ids_and_instagram_failures(self):
        self.state["jobs"]["a" * 32] = {"approved": True, "title": "T"}
        self.state["posts"]["bad"] = {"failed": "file missing"}
        text = autopost.status_text(self.state, self.home)
        self.assertIn("a" * 32, text)
        self.assertIn("bad FAILED: file missing", text)

    def test_network_errors_do_not_count_attempts(self):
        self.six_clips()
        for _ in range(4):
            _, st = self.go(yt=FakeYouTube(fail=OSError))
        self.assertEqual(st["skipped"], {})
        self.assertFalse(st.get("attempts"))
        _, st = self.go()
        self.assertEqual(len(self.yt.uploads), 6)

    def test_instagram_network_error_counts_no_attempt(self):
        self.queue_one("c1", 0, 40)
        (self.data / "c1.mp4").write_bytes(b"x")
        self.state["posts"]["c1"].update(title="T", hook="H", viral=1)
        net = lambda m: autopost_instagram.InstagramError(m, network=True)
        for _ in range(4):
            _, st = self.go(ig=FakeInstagram(fail=net), now=IG_NOW)
        self.assertEqual(st["instagram_queue"], ["c1"])
        self.assertFalse(st.get("attempts"))

    def test_instagram_dead_token_logs_reconnect_and_counts_nothing(self):
        self.queue_one("c1", 0, 40)
        (self.data / "c1.mp4").write_bytes(b"x")
        self.state["posts"]["c1"].update(title="T", hook="H", viral=1)
        dead = lambda m: autopost_instagram.InstagramError(m, code=190)
        log, st = self.go(ig=FakeInstagram(fail=dead), now=IG_NOW)
        self.assertTrue(any("reconnect Instagram" in l for l in log))
        self.assertEqual(st["instagram_queue"], ["c1"])
        self.assertFalse(st.get("attempts"))

    def test_instagram_queue_is_capped(self):
        self.six_clips()
        (self.home).mkdir(parents=True, exist_ok=True)
        (self.home / "config.json").write_text('{"instagram_per_day": 1}')
        _, st = self.go()
        self.assertLessEqual(len(st["instagram_queue"]), 2)

    def test_crash_after_upload_does_not_reupload(self):
        self.six_clips()
        real, calls = autopost.save_state, []

        def flaky(state, home=autopost.HOME):
            calls.append(1)
            if len(calls) == 2:  # call 1 is the test helper; 2 is the save right after the upload
                raise PermissionError("held")
            real(state, home)
        autopost.save_state = flaky
        self.addCleanup(setattr, autopost, "save_state", real)
        self.go()
        first = [u[0] for u in self.yt.uploads]
        autopost.save_state = real
        self.go()
        second = [u[0] for u in self.yt.uploads]
        self.assertEqual(len(first), 1)
        self.assertFalse(set(first) & set(second))
        self.assertEqual(len(first) + len(second), 6)

    def test_instagram_success_saved_immediately(self):
        self.queue_one("c1", 0, 40)
        (self.data / "c1.mp4").write_bytes(b"x")
        self.state["posts"]["c1"].update(title="T", hook="H", viral=1)
        real, seen = autopost.save_state, []

        def spy(state, home=autopost.HOME):
            seen.append(bool(state["posts"]["c1"].get("instagram")))
            real(state, home)
        autopost.save_state = spy
        self.addCleanup(setattr, autopost, "save_state", real)
        self.go(now=IG_NOW)
        self.assertTrue(seen[1])  # seen[0] is the test helper's own save

    def test_below_min_score_is_not_remembered(self):
        self.write_job("j", [self.clip("c1", 0, 40, viral=10)])
        (self.home).mkdir(parents=True, exist_ok=True)
        (self.home / "config.json").write_text('{"min_score": 50}')
        _, st = self.go()
        self.assertEqual(st["skipped"], {})
        self.assertEqual(self.yt.uploads, [])
        (self.home / "config.json").write_text('{"min_score": 5}')
        self.go()
        self.assertEqual(len(self.yt.uploads), 1)

    def test_last_run_recorded_even_when_nothing_to_do(self):
        _, st = self.go()
        self.assertEqual(st["last_run"], "2026-11-21T12:00:00Z")

    def test_status_warns_when_posting_stopped_and_survives_damaged_instagram(self):
        self.state["last_run"] = "2026-11-21T08:00:00Z"
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "instagram.json").write_text("{bad")
        (self.home / "autopost.log").write_text("\n".join(f"line{i}" for i in range(9)) + "\n")
        text = autopost.status_text(self.state, self.home, NOW)
        self.assertIn("WARNING", text)
        self.assertIn("Instagram: config damaged", text)
        self.assertIn("YouTube: NOT connected", text)
        self.assertIn("line8", text)
        self.assertNotIn("line3", text)

    def test_status_lists_only_future_youtube_posts(self):
        self.state["posts"]["old"] = {"youtube": {"video_id": "OLDV", "publish_at": "2026-11-20T12:00:00Z"}}
        self.state["posts"]["new"] = {"youtube": {"video_id": "NEWV", "publish_at": "2026-11-22T12:00:00Z"}}
        text = autopost.status_text(self.state, self.home, NOW)
        self.assertIn("NEWV", text)
        self.assertNotIn("OLDV", text)
        self.assertIn("1 already published", text)

    def test_run_writes_log_file(self):
        log, _ = self.go(ig=FakeInstagram(connected=False))
        self.assertIn(log[0], (self.home / "autopost.log").read_text())


PREP_NOW = datetime(2026, 11, 21, 23, 0, tzinfo=UTC)  # 18:00 ET Nov 21; slots 02:00Z, 13:00Z, 17:00Z


class TestPrepare(Run):
    def setUp(self):
        super().setUp()
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "bot.json").write_text(json.dumps({"worker_url": "https://w", "secret": "s"}))
        p = mock.patch("autopost_bot._request", side_effect=autopost_bot.BotError("offline", transient=True))
        p.start()  # no network in tests: the pause check and the end-of-run sync fail fast, isolated
        self.addCleanup(p.stop)

    def post(self, cid, viral, at, **extra):
        (self.data / f"{cid}.mp4").write_bytes(b"x")
        self.state["posts"][cid] = {**queued(0, 30), "viral": viral,
                                    "youtube": {"video_id": "v" + cid, "publish_at": at}, **extra}

    def two_days(self):
        self.post("a", 50, "2026-11-21T20:00:00Z")
        self.post("a2", 99, "2026-11-21T21:00:00Z", failed="x")
        self.post("b", 90, "2026-11-22T15:00:00Z")
        self.post("c", 70, "2026-11-22T18:00:00Z")
        self.post("d", 60, "2026-11-23T15:00:00Z")

    def test_prepare_pairs_same_et_day_top_viral(self):
        self.two_days()
        log, st = self.go(now=PREP_NOW)
        got = {slot: e["clip"] for slot, e in st["ig_prepared"].items()}
        self.assertEqual(got, {"2026-11-22T02:00:00Z": "a", "2026-11-22T13:00:00Z": "b",
                               "2026-11-22T17:00:00Z": "c"})
        self.assertEqual(st["ig_prepared"]["2026-11-22T13:00:00Z"]["container_id"], "ct_b")
        self.assertEqual(self.ig.posts, [])

    def test_prepare_respects_per_day_and_window(self):
        self.two_days()
        (self.home / "config.json").write_text(
            '{"instagram_slots_et": ["08:00","09:00","10:00","11:00","12:00","21:00"]}')
        for i in range(6):
            self.post(f"x{i}", 10 + i, "2026-11-22T15:00:00Z")
        _, st = self.go(now=PREP_NOW)
        slots = sorted(st["ig_prepared"])
        self.assertTrue(all(autopost._parse(s) <= PREP_NOW + autopost.timedelta(hours=20) for s in slots))
        per_date = {}
        for s in slots:
            d = autopost.et_date(autopost._parse(s))
            per_date[d] = per_date.get(d, 0) + 1
        self.assertEqual(per_date, {"2026-11-21": 1, "2026-11-22": 3})

    def test_prepare_skipped_while_bot_paused(self):
        self.two_days()
        self.state["bot_paused"] = True
        _, st = self.go(now=PREP_NOW)
        self.assertEqual(st.get("ig_prepared", {}), {})
        self.assertFalse(hasattr(self.ig, "prepared"))

    def test_youtube_skips_uploads_while_bot_paused(self):
        self.six_clips()
        self.state["bot_paused"] = True
        log, st = self.go()
        self.assertEqual(self.yt.uploads, [])
        self.assertIn("Paused from Telegram", " ".join(log))

    def test_bot_off_uses_old_instagram_path(self):
        (self.home / "bot.json").unlink()
        self.two_days()
        self.queue_one("q", 900, 940)
        (self.data / "q.mp4").write_bytes(b"x")
        _, st = self.go(now=IG_NOW)
        self.assertEqual([p[0] for p in self.ig.posts], ["q"])
        self.assertFalse(hasattr(self.ig, "prepared"))
        self.assertEqual(st.get("ig_prepared", {}), {})

    def test_fallback_when_youtube_paused(self):
        self.six_clips()
        self.state["youtube_paused"] = "locked"
        _, st = self.go(now=PREP_NOW)
        self.assertEqual({e["clip"] for e in st["ig_prepared"].values()}, {"c5", "c4", "c3"})
        self.assertEqual(set(st["posts"]), {"c5", "c4", "c3"})

    def test_fallback_when_youtube_not_connected(self):
        self.six_clips()
        _, st = self.go(yt=FakeYouTube(fail=autopost_youtube.AuthError), now=PREP_NOW)
        self.assertEqual(len(st["ig_prepared"]), 3)

    def test_fallback_failure_keeps_clip_eligible_and_strands_nothing(self):
        self.six_clips()
        self.state["youtube_paused"] = "locked"
        for fail in (OSError, RuntimeError):
            _, st = self.go(ig=FakeInstagram(fail=fail), now=PREP_NOW)
            self.assertEqual((st["ig_prepared"], st["posts"], st["skipped"]), ({}, {}, {}))
        self.assertEqual(st["attempts"], {"c5": {"instagram": 1}})
        _, st = self.go(now=PREP_NOW)
        self.assertEqual({e["clip"] for e in st["ig_prepared"].values()}, {"c5", "c4", "c3"})

    def test_fallback_third_counted_failure_skips_clip(self):
        self.six_clips()
        self.state["youtube_paused"] = "locked"
        for _ in range(3):
            _, st = self.go(ig=FakeInstagram(fail=RuntimeError), now=PREP_NOW)
        self.assertIn("c5", st["skipped"])
        _, st = self.go(now=PREP_NOW)
        self.assertNotIn("c5", {e["clip"] for e in st["ig_prepared"].values()})

    def test_second_run_prepares_nothing_again(self):
        self.two_days()
        _, st = self.go(now=PREP_NOW)
        first = dict(st["ig_prepared"])
        self.go(now=PREP_NOW)
        self.assertEqual(self.ig.prepared if hasattr(self.ig, "prepared") else [], [])
        self.assertEqual(self.state["ig_prepared"], first)

    def test_prepare_network_error_counts_no_attempt(self):
        self.two_days()
        _, st = self.go(ig=FakeInstagram(fail=OSError), now=PREP_NOW)
        self.assertEqual(st.get("attempts", {}), {})
        self.assertEqual(st["ig_prepared"], {})


class FakeNeon:
    def __init__(self, found):
        self.found, self.body = found, None

    def ensure_running(self):
        pass

    def link(self, url):
        return "linkjob"

    def job(self, job):
        return {"status": "done", "id": "src1"}

    def detect(self, sid):
        return ({"found": True, "confidence": 0.8, "cam": {"x": 0}, "game": {"y": 1}}
                if self.found else {"found": False})

    def make(self, body):
        self.body = body
        return "makejob"


def info(url):
    return "Title", "Chan", "vid1"


class TestReviewAndAdd(Run):
    def unapproved(self, clips):
        self.write_job("j", clips, approve=False)
        self.state["jobs"]["j"] = {"url": "u", "title": "T", "channel": "C", "added": "x",
                                   "approved": False, "layout": "blur"}

    def test_review_gate_and_first_approve_turns_review_off(self):
        self.unapproved([self.clip("c1", 0, 40)])
        self.go()
        self.assertEqual(self.yt.uploads, [])
        autopost.approve("j", self.state, self.config, self.home)
        self.assertFalse(self.config["review"])
        self.assertFalse(autopost.load_config(self.home)["review"])
        self.go()
        self.assertEqual(len(self.yt.uploads), 1)

    def test_preview_shows_slot_caption_and_skips(self):
        self.unapproved([self.clip("c1", 0, 40), self.clip("c2", 100, 140, title="Activity highlight 1")])
        text = autopost.preview("j", self.state, self.config, NOW, self.data)
        self.assertIn("IST 2026-11-21 18:30 (ET 2026-11-21 08:00)", text)
        self.assertIn("Credit: C", text)
        self.assertIn("c1.mp4", text)
        self.assertIn("no AI title/hook", text)
        self.assertFalse(self.state["jobs"]["j"]["approved"])

    def test_add_video_make_body(self):
        for found, layout in ((True, "bottom"), (False, "fill")):
            neon, state = FakeNeon(found), {"jobs": {}}
            job = autopost.add_video("https://youtu.be/x", state, self.config, neon, info)
            b = neon.body
            self.assertEqual(job, "makejob")
            self.assertEqual(b["layout"], layout)
            self.assertEqual(("cam" in b, "game" in b), (found, found))
            self.assertEqual((b["language"], b["mode"], b["count"], b["min_len"], b["max_len"],
                              b["caption_style"], b["moment_profile"]),
                             ("en", "deep", 8, 30, 60, "hormozi", "balanced"))
            self.assertEqual(b["url"], "https://youtu.be/x")
            rec = state["jobs"]["makejob"]
            self.assertEqual((rec["title"], rec["channel"], rec["approved"]), ("Title", "Chan", False))

    def test_add_video_looks_up_info_before_making_a_job(self):
        def boom(url):
            raise RuntimeError("yt-dlp failed")
        neon = FakeNeon(False)
        with self.assertRaises(RuntimeError):
            autopost.add_video("u", {"jobs": {}}, self.config, neon, boom)
        self.assertIsNone(neon.body)

    def test_add_reports_unrecorded_job_with_adopt_hint(self):
        names = ("add_video", "load_config", "_mutate_state")
        saved = [getattr(autopost, n) for n in names]
        self.addCleanup(lambda: [setattr(autopost, n, f) for n, f in zip(names, saved)])

        def fake_add(url, state, config, **kw):
            state["jobs"]["J1"] = {"approved": False}
            return "J1"

        def fail(*a, **k):
            raise RuntimeError("busy")
        autopost.add_video, autopost.load_config, autopost._mutate_state = fake_add, lambda *a: {}, fail
        with self.assertRaises(RuntimeError) as cm:
            autopost._cmd_add("u", home=self.home)
        self.assertIn("autopost.py adopt J1", str(cm.exception))

    def test_mutate_state_waits_then_gives_up_while_locked(self):
        autopost.acquire_lock(self.home)
        sleeps = []
        with self.assertRaises(RuntimeError), contextlib.redirect_stdout(io.StringIO()):
            autopost._mutate_state(self.home, lambda s, c: None, tries=3, sleep=sleeps.append)
        self.assertEqual(sleeps, [3, 3, 3])

    def test_install_task_commands_allow_battery(self):
        schtasks, ps = autopost.install_task_commands(autopost.ROOT)
        self.assertEqual(schtasks[:2], ["schtasks", "/Create"])
        self.assertIn("NeonClipping Autopost", schtasks)
        for flag in ("-AllowStartIfOnBatteries", "-DontStopIfGoingOnBatteries", "-StartWhenAvailable",
                     "-MultipleInstances IgnoreNew"):
            self.assertIn(flag, ps[-1])
        self.assertIn("Set-ScheduledTask -TaskName 'NeonClipping Autopost'", ps[-1])
        self.assertIn("-Priority 5", ps[-1])  # 31 Dec: 7 is below normal: any render starved the run and its Chrome

    def test_source_info_disables_playlists(self):
        import sys
        import types
        seen = {}

        class YDL:
            def __init__(self, opts):
                seen.update(opts)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=True):
                return {"title": "T", "uploader": "U", "id": "VID"}
        fake = types.ModuleType("ytdl")
        fake.YDL = YDL
        sys.modules["ytdl"] = fake
        self.addCleanup(sys.modules.pop, "ytdl", None)
        self.assertEqual(autopost.source_info("u"), ("T", "U", "VID"))
        self.assertTrue(seen["noplaylist"])

    def test_add_video_and_adopt_refuse_a_known_source(self):
        self.state["jobs"]["old"] = {"url": "https://youtu.be/x", "video_id": "vid1", "approved": True}
        neon = FakeNeon(False)
        with self.assertRaises(autopost.AlreadyAdded) as cm:
            autopost.add_video("https://youtu.be/x", {"jobs": {}}, self.config, neon, info, known=self.state)
        self.assertIn("job old", str(cm.exception))
        self.assertIsNone(neon.body)
        self.write_job("j", [], approve=False)
        with self.assertRaises(autopost.AlreadyAdded):
            autopost.adopt("j", self.state, self.config, info, self.data)

    def test_add_video_stores_video_id(self):
        state = {"jobs": {}}
        job = autopost.add_video("u", state, self.config, FakeNeon(False), info)
        self.assertEqual(state["jobs"][job]["video_id"], "vid1")

    def test_adopt_reads_url_from_job_state(self):
        self.write_job("j", [], approve=False)
        autopost.adopt("j", self.state, self.config, info, self.data)
        self.assertEqual(self.state["jobs"]["j"]["url"], "https://youtu.be/x")


def H(name):
    """A uuid4-style hex id, like the ones NeonClipping makes."""
    return hashlib.md5(name.encode()).hexdigest()


DISKS = {"C": {"free_gb": 34.9, "total_gb": 118.0}, "D": {"free_gb": 571.0, "total_gb": 931.0}}
OLD = "2026-11-19T20:00:00Z"   # ET day already past at NOW
TODAY = "2026-11-21T23:00:00Z"  # ET day still open at NOW
A, B, C_, M, SRC = H("a"), H("b"), H("c"), H("m"), H("src1")
J = H("j")


class TestAutoClean(Run):
    def job(self, cids=(A,), source=SRC, job=J, status="done", tracked=True):
        self.write_job(job, [self.clip(c, i * 100, i * 100 + 40) for i, c in enumerate(cids)], status=status)
        if not tracked:
            del self.state["jobs"][job]
        p = self.data / f"{job}.state.json"
        rec = json.loads(p.read_text())
        rec["source_id"] = source
        p.write_text(json.dumps(rec))
        for name in (f"{source}.mp4", f"{job}-preview/x.bin", f"{job}/t.bin"):
            (self.data / name).parent.mkdir(exist_ok=True)
            (self.data / name).write_bytes(b"y" * 1000)
        for c in cids:
            for ext in (".json", ".srt", ".ass", ".vtt"):
                (self.data / f"{c}{ext}").write_bytes(b"z")

    def post(self, cid, yt_at=OLD, ig=True, **extra):
        self.state["posts"][cid] = {**queued(0, 40), "youtube": {"video_id": "v" + cid, "publish_at": yt_at, **extra},
                                    **({"instagram": {"media_id": "m"}} if ig else {})}

    def clean(self, **cfg):
        return autopost.auto_clean(self.state, {**self.config, **cfg}, self.data, self.home, NOW)

    def exists(self, name):
        return (self.data / name).exists()

    def test_auto_clean_deletes_clip_after_both_platforms(self):
        self.job((A, B))
        self.post(A)
        freed, done = self.clean()
        self.assertGreater(freed, 0)
        self.assertFalse(any(self.exists(f"{A}{e}") for e in autopost.CLIP_EXTS))
        self.assertTrue(self.exists(f"{B}.mp4"))
        self.assertTrue(self.exists(f"{SRC}.mp4"))
        self.assertEqual(done, [])

    def test_auto_clean_keeps_clip_waiting_for_instagram(self):
        self.job()
        self.post(A, yt_at=TODAY, ig=False)
        self.assertEqual(self.clean(), (0, []))
        self.assertTrue(self.exists(f"{A}.mp4"))
        self.assertTrue(self.exists(f"{SRC}.mp4"))

    def test_auto_clean_deletes_clip_when_instagram_day_passed(self):
        self.job()
        self.post(A, ig=False)
        self.clean()
        self.assertFalse(self.exists(f"{A}.mp4"))
        self.state["ig_prepared"] = {"2026-11-22T13:00:00Z": {"clip": A, "container_id": "c"}}
        self.job()
        self.clean()
        self.assertTrue(self.exists(f"{A}.mp4"))  # prepared for Instagram: guard keeps it

    def test_auto_clean_deletes_source_when_all_clips_done(self):
        self.job((A, B, C_))
        self.post(A)
        self.state["skipped"][B] = "no AI title/hook"
        self.state["posts"][C_] = {**queued(200, 240), "failed": "boom"}
        freed, done = self.clean()
        self.assertEqual(done, ["T"])
        for n in (f"{SRC}.mp4", J, f"{J}-preview"):
            self.assertFalse(self.exists(n), n)
        self.assertTrue(self.exists(f"{J}.state.json"))
        self.assertGreaterEqual(freed, 3000)
        self.assertEqual(self.clean(), (0, []))  # second run: nothing new, no repeated title

    def test_auto_clean_never_touches_untracked_or_running_jobs(self):
        U, R, W = H("u"), H("r"), H("w")
        self.job((U,), source=H("srcU"), job=H("untracked"), tracked=False)
        self.post(U)
        self.job((R,), source=H("srcR"), job=H("running"), status="running")
        self.post(R)
        self.job((W,), source=H("srcW"), job=H("waiting"))
        self.state["posts"][W] = queued(0, 40)
        self.assertEqual(self.clean(), (0, []))
        for n in (f"{U}.mp4", f"{H('srcU')}.mp4", f"{R}.mp4", f"{H('srcR')}.mp4", f"{W}.mp4",
                  f"{H('srcW')}.mp4", f"{H('untracked')}-preview"):
            self.assertTrue(self.exists(n), n)

    def test_auto_clean_off_when_config_false(self):
        self.job()
        self.post(A)
        self.assertEqual(self.clean(auto_clean=False), (0, []))
        self.assertTrue(self.exists(f"{A}.mp4"))

    def test_auto_clean_emits_freed_event(self):
        self.job()
        self.post(A)
        autopost.save_state(self.state, self.home)
        seen = []
        with mock.patch.object(autopost, "disk_usage", return_value=DISKS), \
                mock.patch.object(autopost, "_emit", lambda ev, k, t: seen.append((k, t))):
            autopost.run(NOW, FakeYouTube(), FakeInstagram(), self.home, self.data)
        self.assertEqual([k for k, _ in seen if k == "info"], ["info"])
        self.assertIn("Freed", next(t for k, t in seen if k == "info"))
        self.assertFalse(self.exists(f"{SRC}.mp4"))

    def test_freed_event_includes_drive_space(self):
        self.job()
        self.post(A)
        autopost.save_state(self.state, self.home)
        with mock.patch.object(autopost, "disk_usage", return_value=DISKS):
            log = autopost.run(NOW, FakeYouTube(), FakeInstagram(), self.home, self.data)
        line = next(x for x in log if "Freed" in x)
        self.assertIn("C: 34.9/118 GB free · D: 571/931 GB free", line)
        self.assertIn("(T: done on YouTube + Instagram)", line)

    def test_snapshot_has_disks(self):
        with mock.patch.object(autopost, "disk_usage", return_value=DISKS):
            p = autopost.build_sync_payload(self.state, self.config, self.home, self.data, NOW, [])
        self.assertEqual(p["snapshot"]["disks"], DISKS)

    def test_shared_source_kept_while_other_tracked_job_runs(self):
        self.job((A,), source=J, job=J)  # J's own source is also the running job's cached source
        self.post(A)
        self.job((B,), source=J, job=H("run2"), status="running")
        self.clean()
        self.assertTrue(self.exists(f"{J}.mp4"))

    def test_shared_source_kept_when_untracked_job_owns_it(self):
        self.job((M,), source=M, job=M, tracked=False)
        self.job((A,), source=M, job=J)
        self.post(A)
        self.clean()
        self.assertTrue(self.exists(f"{M}.mp4"))

    def test_shared_source_deleted_when_both_tracked_jobs_finished(self):
        self.job((A,), source=SRC, job=J)
        self.job((B,), source=SRC, job=H("j2"))
        self.post(A)
        self.post(B)
        self.clean()
        self.assertFalse(self.exists(f"{SRC}.mp4"))

    def test_held_clip_is_kept_then_posts_after_reschedule(self):
        self.job()
        self.post(A, ig=False)
        autopost.apply_sync_response(self.state, self.config, {"held": [{"video_id": "v" + A}]},
                                     NOW, None, self.home, self.data, lambda *_: None, [])
        self.assertTrue(self.state["posts"][A]["youtube"]["held"])
        self.assertIn(f"{A}.mp4", autopost.files_to_keep(self.state, self.config, self.data, self.home, NOW))
        self.assertEqual(self.clean(), (0, []))
        self.assertTrue(self.exists(f"{A}.mp4"))
        self.state["youtube_slots"] = {}
        autopost._apply_reschedule(self.state, self.config, [{"video_id": "v" + A}], NOW, mock.Mock(),
                                   self.home, lambda *_: None, [])
        self.assertNotIn("held", self.state["posts"][A]["youtube"])
        self.assertIn(f"{A}.mp4", autopost.files_to_keep(self.state, self.config, self.data, self.home, NOW))

    def test_bot_paused_skips_cleanup(self):
        self.job()
        self.post(A)
        self.state["bot_paused"] = True
        self.assertEqual(self.clean(), (0, []))
        self.assertTrue(self.exists(f"{A}.mp4"))

    def test_youtube_paused_skips_cleanup(self):
        self.job()
        self.post(A)
        self.state["youtube_paused"] = "locked"
        self.assertEqual(self.clean(), (0, []))
        self.assertTrue(self.exists(f"{A}.mp4"))

    def test_malformed_ids_refused_and_nothing_deleted(self):
        (self.data / "autopost").mkdir(exist_ok=True)
        (self.data / "autopost" / "state.json").write_text("{}")
        for bad in ("C:zz", "autopost", "../x"):
            self.job()
            p = self.data / f"{J}.state.json"
            rec = json.loads(p.read_text())
            rec["source_id"] = bad
            p.write_text(json.dumps(rec))
            self.post(A)
            self.clean()
            self.assertTrue(self.exists("autopost/state.json"), bad)
            self.assertTrue(self.exists(f"{J}-preview"), bad)
        # a bad job id is refused too
        self.state["jobs"]["autopost"] = self.state["jobs"][J]
        self.clean()
        self.assertTrue(self.exists("autopost/state.json"))

    def test_partial_rmtree_failure_counts_only_what_was_freed(self):
        d = self.data / "folder"
        d.mkdir()
        (d / "a.bin").write_bytes(b"x" * 100)
        (d / "b.bin").write_bytes(b"x" * 300)

        def boom(path, *a, **k):
            (d / "a.bin").unlink()
            raise PermissionError("locked")
        with mock.patch.object(autopost.shutil, "rmtree", boom):
            self.assertEqual(autopost._rm(d), 100)

    def test_sizes_use_gib_like_explorer(self):
        self.assertEqual(autopost._size_text(3 * 2**30 // 2), "1.5 GB")
        self.assertEqual(autopost._size_text(5 * 2**20), "5 MB")

    def bot_home(self, youtube=False):
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "bot.json").write_text(json.dumps({"worker_url": "https://w", "secret": "s"}))
        (self.home / "config.json").write_text(json.dumps({"instagram_enabled": False, "youtube_enabled": youtube}))
        autopost.save_state(self.state, self.home)

    def test_slept_through_pause_and_resume_deletes_nothing_before_sync(self):
        self.job()
        self.post(A, ig=False)  # held clip, ET day passed, laptop state is stale
        self.bot_home()
        order = []

        class Bot:
            def sync(_, home, payload, http=None):
                order.append(("sync", (self.data / f"{A}.mp4").exists()))
                return {"commands": [], "ig_results": [], "paused": False,
                        "held": [{"video_id": "v" + A}], "reschedule": []}
        autopost.run(NOW, FakeYouTube(), FakeInstagram(), self.home, self.data, bot=Bot())
        self.assertEqual(order, [("sync", True)])  # file was still there when the Worker answered
        self.assertTrue(self.exists(f"{A}.mp4"))   # and the held mark kept it afterwards

    def test_cleanup_skipped_when_sync_fails(self):
        self.job()
        self.post(A)
        self.bot_home()

        class Down:
            def sync(self, home, payload, http=None):
                raise autopost_bot.BotError("down", transient=True)
        autopost.run(NOW, FakeYouTube(), FakeInstagram(), self.home, self.data, bot=Down())
        self.assertTrue(self.exists(f"{A}.mp4"))

    def test_cleanup_runs_after_sync_and_event_goes_next_sync(self):
        self.job()
        self.post(A)
        self.bot_home()

        class Up:
            def sync(self, home, payload, http=None):
                return {"commands": [], "ig_results": [], "paused": False, "held": [], "reschedule": []}
        autopost.run(NOW, FakeYouTube(), FakeInstagram(), self.home, self.data, bot=Up())
        self.assertFalse(self.exists(f"{SRC}.mp4"))
        self.assertIn("info", [e["kind"] for e in autopost.load_state(self.home)["bot_events"]])

    def test_normal_resume_clears_held_marks(self):
        self.job((A, B))
        self.post(A, held=True)
        self.post(B, held=True)
        autopost.apply_sync_response(self.state, self.config, {"held": [{"video_id": "v" + B}, {}]},
                                     NOW, None, self.home, self.data, lambda *_: None, [])
        self.assertNotIn("held", self.state["posts"][A]["youtube"])
        self.assertTrue(self.state["posts"][B]["youtube"]["held"])

    def test_reschedule_marks_all_items_even_if_network_breaks(self):
        self.job((A, B))
        self.post(A, ig=False, yt_at=OLD)
        self.post(B, ig=False, yt_at=OLD)
        yt = mock.Mock()
        yt.set_schedule.side_effect = OSError("net")
        autopost._apply_reschedule(self.state, self.config,
                                   [{"video_id": "v" + A}, {"video_id": "v" + B}], NOW, yt, self.home,
                                   lambda *_: None, [])
        self.assertTrue(self.state["posts"][B]["youtube"]["held"])

    def test_link_import_id_record_and_running_job_without_source_id_block_deletion(self):
        self.job((A,), source=SRC, job=J)
        self.post(A)
        link = H("link")  # /link cache hit: {"status": "done", "id": <sid>}, no source_id
        (self.data / f"{link}.state.json").write_text(json.dumps({"status": "done", "id": SRC}))
        self.clean()
        self.assertTrue(self.exists(f"{SRC}.mp4"))
        (self.data / f"{link}.state.json").write_text(json.dumps({"status": "running"}))
        self.clean()
        self.assertTrue(self.exists(f"{SRC}.mp4"))

    def test_error_neighbour_does_not_block_but_running_one_does(self):
        self.job((A,), source=SRC, job=J)
        self.post(A)
        err = self.data / f"{H('err')}.state.json"
        err.write_text(json.dumps({"status": "error", "source_id": SRC, "id": SRC}))
        self.clean()
        self.assertFalse(self.exists(f"{SRC}.mp4"))
        self.job((A,), source=SRC, job=J)
        err.write_text(json.dumps({"status": "running", "source_id": SRC}))
        self.clean()
        self.assertTrue(self.exists(f"{SRC}.mp4"))

    def test_link_import_record_of_own_job_does_not_block_and_is_cleaned(self):
        L = H("link2")
        self.job((A,), source=L, job=J)
        self.state["jobs"][J]["link_job"] = L
        (self.data / f"{L}.state.json").write_text(json.dumps({"status": "done", "id": L}))
        (self.data / f"{L}-preview").mkdir()
        (self.data / f"{L}-preview" / "p.bin").write_bytes(b"p" * 10)
        self.post(A)
        self.clean()
        self.assertFalse(self.exists(f"{L}.mp4"))
        self.assertFalse(self.exists(f"{L}-preview"))
        self.assertTrue(self.exists(f"{L}.state.json"))

    def test_link_record_without_link_job_still_blocks(self):  # adopt(): unchanged behaviour
        L = H("link3")
        self.job((A,), source=L, job=J)
        (self.data / f"{L}.state.json").write_text(json.dumps({"status": "done", "id": L}))
        self.post(A)
        self.clean()
        self.assertTrue(self.exists(f"{L}.mp4"))

    def test_add_video_records_link_job(self):
        neon = FakeNeon(False)
        job = autopost.add_video("https://youtu.be/x", self.state, self.config, neon,
                                 info=lambda u: ("T", "C", "vid"))
        self.assertTrue(self.state["jobs"][job].get("link_job"))

    def test_stale_running_job_does_not_block(self):
        self.job((A,), source=SRC, job=J)
        self.post(A)
        f = self.data / f"{H('crashed')}.state.json"
        f.write_text(json.dumps({"status": "running"}))
        self.clean()
        self.assertTrue(self.exists(f"{SRC}.mp4"))
        self.job((A,), source=SRC, job=J)
        old = NOW.timestamp() - 25 * 3600
        os.utime(f, (old, old))
        self.clean()
        self.assertFalse(self.exists(f"{SRC}.mp4"))

    def test_sync_response_failure_skips_cleanup(self):
        self.job()
        self.post(A)
        self.bot_home()

        class Bad:
            def sync(self, home, payload, http=None):
                return {"commands": ["not-a-dict"], "paused": False}
        autopost.run(NOW, FakeYouTube(), FakeInstagram(), self.home, self.data, bot=Bad())
        self.assertTrue(self.exists(f"{A}.mp4"))

    def test_bot_mode_does_not_queue_instagram_clips(self):
        self.write_job("j", [self.clip("c1", 0, 40)])
        self.bot_home(youtube=True)
        yt = FakeYouTube()
        autopost.run(NOW, yt, FakeInstagram(), self.home, self.data,
                     bot=mock.Mock(sync=lambda *a, **k: {}))
        st = autopost.load_state(self.home)
        self.assertEqual(len(yt.uploads), 1)
        self.assertEqual(st["instagram_queue"], [])


class PoolRefreshTests(Base):
    def vids(self):
        v = lambda t, d, n: {"title": t, "description": d, "views": n}  # noqa: E731
        return [v("GTA 6 #GTA6 #viral #ps5 #viral", "#PS5 #funny #Rockstar", 100),
                v("x #ps5 #viral #funny", "", 50),
                v("y #viral #gaming", "#café #café", 1000),
                v("z #funny #café #solo", "", 10)]

    def refresh(self, yt, now=NOW):
        return autopost.refresh_hashtag_pool(self.state, self.config, self.home, now, yt)

    def test_pool_refresh_weekly_ranks_by_views_ascii_min2_excludes_core(self):
        yt = FakeYouTube()
        yt.top = self.vids()
        lines = self.refresh(yt)
        # views: viral 1150, funny 160, ps5 150; cafe is not ASCII, solo/rockstar used once, core excluded
        self.assertEqual(self.state["hashtag_pool"], {"tags": ["funny", "ps5"],
                                                      "refreshed_at": "2026-11-21T12:00:00Z"})
        self.assertTrue(lines and "#funny" in lines[0] and "#viral" not in lines[0])  # generic tags left out (30 Nov)
        self.assertEqual(yt.searches[0][0], "GTA 6")
        self.assertEqual(yt.searches[0][1], "2026-11-14T12:00:00Z")
        # fresh pool: no new search for 7 days, then one more
        self.refresh(yt, NOW + timedelta(days=6))
        self.assertEqual(len(yt.searches), 1)
        self.refresh(yt, NOW + timedelta(days=7))
        self.assertEqual(len(yt.searches), 2)

    def test_pool_is_capped_at_12(self):
        yt = FakeYouTube()
        yt.top = [{"title": " ".join(f"#t{i:02d}" for i in range(20)), "description": "", "views": 1}] * 2
        self.refresh(yt)
        self.assertEqual(len(self.state["hashtag_pool"]["tags"]), 12)

    def test_pool_refresh_failure_keeps_old_pool(self):
        self.state["hashtag_pool"] = {"tags": ["old"], "refreshed_at": "2026-11-01T00:00:00Z"}
        yt = FakeYouTube()
        yt.top_error = RuntimeError("token=SECRET boom")
        lines = self.refresh(yt)
        self.assertEqual(self.state["hashtag_pool"]["tags"], ["old"])
        self.assertTrue(lines and "SECRET" not in lines[0])
        self.refresh(yt, NOW + timedelta(hours=1))  # backs off: failures do not burn quota every run
        self.assertEqual(len(yt.searches), 1)
        yt.top = []  # an empty result is also a failure
        yt.top_error = None
        self.refresh(yt, NOW + timedelta(days=2))
        self.assertEqual(self.state["hashtag_pool"]["tags"], ["old"])

    def test_pool_refresh_skips_when_youtube_not_connected_or_paused(self):
        yt = FakeYouTube(fail=autopost_youtube.AuthError)
        self.assertEqual(self.refresh(yt), [])
        self.assertNotIn("hashtag_pool", self.state)
        self.state["youtube_paused"] = "quota"
        yt = FakeYouTube()
        self.assertEqual(self.refresh(yt), [])
        self.assertFalse(hasattr(yt, "searches"))


if __name__ == "__main__":
    unittest.main()
