import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import autopost
import autopost_facebook as fbk
import autopost_instagram
from tests.test_autopost import Base
from tests.test_autopost_run import FakeInstagram, FakeYouTube, PREP_NOW, queued

UTC = timezone.utc
AT = datetime(2026, 11, 22, 13, 0, tzinfo=UTC)


def EARLY():
    return AT - autopost.timedelta(hours=2)


class FakeHttp:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def __call__(self, req):
        self.calls.append(req)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return json.dumps(r).encode()


class FacebookApi(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.mp4 = self.home / "a.mp4"
        self.mp4.write_bytes(b"x" * 1234)
        autopost_instagram.save(self.home, {"access_token": "SECRET", "user_id": "1", "page_id": "77"})

    def test_schedule_reel_flow_and_params(self):
        fake = FakeHttp([{"video_id": "v9"}, {"success": True}, {"success": True}])
        self.assertEqual(fbk.schedule_reel(self.home, self.mp4, "cap", AT, http=fake, clock=EARLY), "v9")
        start, up, fin = fake.calls
        self.assertEqual(start.full_url, "https://graph.facebook.com/v26.0/77/video_reels")
        self.assertEqual(start.data, b"upload_phase=start")
        self.assertEqual(up.full_url, "https://rupload.facebook.com/video-upload/v26.0/v9")
        self.assertEqual(up.get_header("Authorization"), "OAuth SECRET")
        self.assertEqual((up.get_header("Offset"), up.get_header("File_size")), ("0", "1234"))
        self.assertEqual(up.data, b"x" * 1234)
        body = fin.data.decode()
        for part in ("upload_phase=finish", "video_id=v9", "video_state=SCHEDULED",
                     f"scheduled_publish_time={int(AT.timestamp())}", "description=cap"):
            self.assertIn(part, body)

    def test_facebook_http_error_not_success(self):
        for err, transient in ((fbk.FacebookError("HTTP 400: bad", transient=False), False),
                               (fbk.FacebookError("HTTP 503: x", transient=True), True)):
            fake = FakeHttp([{"video_id": "v9"}, err])
            with self.assertRaises(fbk.FacebookError) as cm:
                fbk.schedule_reel(self.home, self.mp4, "c", AT, http=fake, clock=EARLY)
            self.assertEqual(cm.exception.transient, transient)
        fake = FakeHttp([{"error": {"message": "bad SECRET here", "code": 190}}])
        with self.assertRaises(fbk.FacebookError) as cm:
            fbk.schedule_reel(self.home, self.mp4, "c", AT, http=fake, clock=EARLY)
        self.assertNotIn("SECRET", str(cm.exception))

    def test_delete_video(self):
        fake = FakeHttp([{"success": True}])
        fbk.delete_video(self.home, "v9", http=fake)
        self.assertEqual((fake.calls[0].get_method(), fake.calls[0].full_url),
                         ("DELETE", "https://graph.facebook.com/v26.0/v9"))

    def test_connect_saves_page_id(self):
        fake = FakeHttp([{"data": [{"id": "55", "name": "P", "access_token": "pt",
                                    "instagram_business_account": {"id": "9", "username": "u"}}]}])
        autopost_instagram.connect(self.home, "ut", http=fake)
        self.assertEqual(autopost_instagram.load(self.home)["page_id"], "55")


class FakeFacebook:
    FacebookError = fbk.FacebookError

    def __init__(self, fail=None, lose_reply=None):
        self.fail, self.lose_reply = fail, lose_reply
        self.scheduled, self.deleted, self.resumed, self.starts = [], [], [], 0

    def schedule_reel(self, home, path, description, publish_at, http=None, resume=None,
                      on_progress=None, clock=None):
        if self.fail:
            raise self.fail
        self.scheduled.append((path.stem, publish_at))
        self.resumed.append(resume)
        if resume:
            vid = resume["video_id"]
        else:
            self.starts += 1
            vid = f"fb_{path.stem}_{self.starts}"
            if on_progress:
                on_progress(vid, "started")
        if self.lose_reply:  # Meta committed, the reply never arrived
            raise self.lose_reply
        return vid

    def delete_video(self, home, video_id, http=None):
        if self.fail:
            raise self.fail
        self.deleted.append(video_id)


class Flow(Base):
    def setUp(self):
        super().setUp()
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "bot.json").write_text(json.dumps({"worker_url": "https://w", "secret": "s"}))
        import autopost_bot
        from unittest import mock
        p = mock.patch("autopost_bot._request", side_effect=autopost_bot.BotError("offline", transient=True))
        p.start()
        self.addCleanup(p.stop)

    def post(self, cid, viral, at, **extra):
        (self.data / f"{cid}.mp4").write_bytes(b"x")
        self.state["posts"][cid] = {**queued(0, 30), "viral": viral,
                                    "youtube": {"video_id": "v" + cid, "publish_at": at}, **extra}

    def go(self, fb, ig=None, now=PREP_NOW):
        autopost.save_state(self.state, self.home)
        self.ig = ig or FakeInstagram()
        autopost.run(now, FakeYouTube(), self.ig, self.home, self.data, facebook=fb)
        self.state = autopost.load_state(self.home)
        return self.state

    def test_prepare_also_schedules_facebook_once(self):
        self.post("b", 90, "2026-11-22T15:00:00Z")
        fb = FakeFacebook()
        st = self.go(fb)
        self.assertEqual(fb.scheduled, [("b", datetime(2026, 11, 22, 13, 0, tzinfo=UTC))])
        f = st["posts"]["b"]["facebook"]
        self.assertEqual((f["video_id"], f["publish_at"]), ("fb_b_1", "2026-11-22T13:00:00Z"))
        # the Instagram container is handed back and prepared again: Facebook keeps its Reel
        st["ig_prepared"].clear()
        self.go(fb)
        self.assertEqual(len(fb.scheduled), 1)
        self.assertEqual(self.state["posts"]["b"]["facebook"]["video_id"], "fb_b_1")

    def test_facebook_failure_does_not_block_instagram(self):
        self.post("b", 90, "2026-11-22T15:00:00Z")
        st = self.go(FakeFacebook(fail=fbk.FacebookError("HTTP 400: no", transient=False)))
        self.assertEqual(len(st["ig_prepared"]), 1)
        self.assertNotIn("facebook", st["posts"]["b"])
        self.assertEqual(st["attempts"]["b"]["facebook"], 1)
        st = self.go(FakeFacebook(fail=fbk.FacebookError("net", transient=True)))  # no attempt counted
        self.assertEqual(st["attempts"]["b"]["facebook"], 1)

    def test_instagram_failure_does_not_upload_facebook(self):
        self.post("b", 90, "2026-11-22T15:00:00Z")
        fb = FakeFacebook()
        self.go(fb, ig=FakeInstagram(fail=autopost_instagram.InstagramError))
        self.assertEqual(fb.scheduled, [])

    def test_fb_reupload_after_pause(self):
        self.post("b", 90, "2026-11-22T15:00:00Z", facebook={
            "video_id": "old", "publish_at": "2026-11-22T13:00:00Z", "uploaded_at": "x"})
        resp = {"paused": False, "fb_reupload": [{"clip": "b", "video_id": "old",
                                                  "publish_at": "2026-11-22T13:00:00Z"}]}
        lines, ev = [], []
        for _ in range(2):  # returned on every sync: applied idempotently
            autopost.apply_sync_response(self.state, self.config, resp, PREP_NOW, None, self.home,
                                         self.data, lines.append, ev)
        p = self.state["posts"]["b"]
        self.assertEqual((p.get("facebook"), p["fb_dropped"]), (None, ["old"]))
        self.state["posts"]["b"]["facebook"] = {"video_id": "old", "publish_at": "x", "uploaded_at": "x"}
        self.state["posts"]["b"]["fb_dropped"] = []
        autopost.apply_sync_response(self.state, self.config, resp, PREP_NOW, None, self.home,
                                     self.data, lines.append, ev)
        fb = FakeFacebook()
        st = self.go(fb)
        self.assertEqual(len(fb.scheduled), 1)
        new = st["posts"]["b"]["facebook"]
        self.assertNotEqual(new["video_id"], "old")
        autopost.apply_sync_response(st, self.config, resp, PREP_NOW, None, self.home,
                                     self.data, lines.append, ev)
        self.assertEqual(st["posts"]["b"]["facebook"], new)
        self.go(fb)
        self.assertEqual(len(fb.scheduled), 1)

    def test_no_reupload_while_paused(self):
        self.post("b", 90, "2026-11-22T15:00:00Z", fb_dropped=["old"])
        self.state["bot_paused"] = True
        fb = FakeFacebook()
        self.go(fb)
        self.assertEqual(fb.scheduled, [])

    def test_skip_deletes_scheduled_facebook(self):
        self.post("b", 90, "2026-11-23T15:00:00Z", facebook={
            "video_id": "fbv", "publish_at": "2026-11-23T13:00:00Z", "uploaded_at": "x"})
        fb, lines, ev = FakeFacebook(), [], []
        cmd = {"id": "1", "cmd": "skip", "args": ["b"]}
        autopost.apply_sync_response(self.state, self.config, {"commands": [cmd]}, PREP_NOW,
                                     FakeYouTube(), self.home, self.data, lines.append, ev, fb)
        self.assertEqual(fb.deleted, ["fbv"])
        self.assertIn("b", self.state["skipped"])
        self.assertNotIn("facebook", self.state["posts"]["b"])

    def test_skip_retries_on_facebook_network_error(self):
        self.post("b", 90, "2026-11-23T15:00:00Z", facebook={
            "video_id": "fbv", "publish_at": "2026-11-23T13:00:00Z", "uploaded_at": "x"})
        fb = FakeFacebook(fail=fbk.FacebookError("net", transient=True))
        autopost.apply_sync_response(self.state, self.config,
                                     {"commands": [{"id": "1", "cmd": "skip", "args": ["b"]}]}, PREP_NOW,
                                     FakeYouTube(), self.home, self.data, [].append, [], fb)
        self.assertNotIn("b", self.state["skipped"])
        self.assertEqual(self.state["bot_acks"]["commands"], [])

    def test_keep_files_while_facebook_scheduled(self):
        self.post("b", 90, "2026-11-19T15:00:00Z", instagram={"media_id": "m", "posted_at": "2026-11-19T16:00:00Z"})
        p = self.state["posts"]["b"]
        p["facebook"] = {"video_id": "f", "publish_at": "2026-11-23T13:00:00Z", "uploaded_at": "x"}
        keep = autopost.files_to_keep(self.state, self.config, self.data, self.home, PREP_NOW)
        self.assertIn("b.mp4", keep)
        self.assertFalse(autopost._clip_finished(self.state, "b", "2026-11-21", PREP_NOW))
        p["facebook"]["publish_at"] = "2026-11-20T13:00:00Z"  # published: no longer blocks
        self.assertNotIn("b.mp4", autopost.files_to_keep(self.state, self.config, self.data, self.home, PREP_NOW))
        self.assertTrue(autopost._clip_finished(self.state, "b", "2026-11-21", PREP_NOW))
        del p["facebook"]
        p["fb_dropped"] = ["old"]  # pending re-upload keeps it too
        self.assertIn("b.mp4", autopost.files_to_keep(self.state, self.config, self.data, self.home, PREP_NOW))
        self.assertFalse(autopost._clip_finished(self.state, "b", "2026-11-21", PREP_NOW))

    def test_payload_has_fb_fields(self):
        self.post("b", 90, "2026-11-22T15:00:00Z", facebook={
            "video_id": "fbv", "publish_at": "2026-11-23T13:00:00Z", "uploaded_at": "2026-11-21T20:00:00Z"})
        pay = autopost.build_sync_payload(self.state, self.config, self.home, self.data, PREP_NOW, [])
        s = pay["snapshot"]
        self.assertEqual(s["fb_scheduled"], [{"clip": "b", "title": "T", "video_id": "fbv",
                                              "publish_at": "2026-11-23T13:00:00Z"}])
        self.assertEqual((s["posts"][0]["facebook_id"], s["posts"][0]["facebook_at"]),
                         ("fbv", "2026-11-23T13:00:00Z"))

    def test_platform_secrets_include_page_id(self):
        autopost_instagram.save(self.home, {"access_token": "t", "user_id": "1", "page_id": "77"})
        self.assertEqual(autopost._platform_secrets(self.home)["FB_PAGE_ID"], "77")

    # ---- fix round 1 ----
    def test_pause_records_drop_and_protects_file(self):
        self.post("b", 90, "2026-11-19T15:00:00Z", instagram={"media_id": "m", "posted_at": "2026-11-19T16:00:00Z"},
                  facebook={"video_id": "old", "publish_at": "2026-11-21T22:00:00Z", "uploaded_at": "x"})
        self.state["bot_paused"] = True
        resp = {"paused": True, "fb_reupload": [{"clip": "b", "video_id": "old", "publish_at": "x"}]}
        for _ in range(2):
            autopost.apply_sync_response(self.state, self.config, resp, PREP_NOW, None, self.home,
                                         self.data, [].append, [])
        self.assertEqual(self.state["posts"]["b"]["fb_dropped"], ["old"])
        later = PREP_NOW + autopost.timedelta(days=2)  # the deleted Reel's own time has passed
        self.assertIn("b.mp4", autopost.files_to_keep(self.state, self.config, self.data, self.home, later))

    def test_half_finished_upload_outside_ig_prepared_is_finished(self):
        # the Instagram Reel already published (entry gone from ig_prepared); its Facebook upload stopped half way
        self.post("b", 90, "2026-11-22T15:00:00Z",
                  instagram={"media_id": "m", "permalink": "p", "posted_at": "2026-11-21T22:00:00Z",
                             "slot": "2026-11-21T22:00:00Z"},
                  facebook={"video_id": "fb_b_1", "phase": "uploaded", "publish_at": "2026-11-22T13:00:00Z",
                            "uploaded_at": "x"})
        ok = FakeFacebook()
        st = self.go(ok)
        self.assertEqual(ok.starts, 0)  # resumed, not a second Reel
        self.assertEqual(ok.resumed[0]["video_id"], "fb_b_1")
        self.assertEqual(st["posts"]["b"]["facebook"]["phase"], "scheduled")

    def test_transient_failure_retried_on_later_runs(self):
        self.post("b", 90, "2026-11-22T15:00:00Z")
        self.go(FakeFacebook(fail=fbk.FacebookError("HTTP 503", transient=True)))
        ok = FakeFacebook()
        st = self.go(ok)
        self.assertEqual(ok.scheduled, [("b", datetime(2026, 11, 22, 13, 0, tzinfo=UTC))])
        self.assertEqual(st["posts"]["b"]["facebook"]["publish_at"], "2026-11-22T13:00:00Z")
        self.go(ok)
        self.assertEqual(len(ok.scheduled), 1)

    def test_lost_reply_resumes_same_video_no_second_start(self):
        self.post("b", 90, "2026-11-22T15:00:00Z")
        lost = FakeFacebook(lose_reply=TimeoutError("read timed out"))
        st = self.go(lost)
        rec = st["posts"]["b"]["facebook"]
        self.assertEqual((rec["video_id"], rec["phase"]), ("fb_b_1", "started"))
        ok = FakeFacebook()
        st = self.go(ok)
        self.assertEqual(ok.starts, 0)
        self.assertEqual(ok.resumed[0]["video_id"], "fb_b_1")
        self.assertEqual(st["posts"]["b"]["facebook"]["video_id"], "fb_b_1")
        self.assertEqual(st["posts"]["b"]["facebook"]["phase"], "scheduled")
        st["ig_prepared"].clear()  # container handed back: still one Reel
        self.go(ok)
        self.assertEqual(ok.starts, 0)

    def test_lost_reply_for_reupload_resumes(self):
        self.post("b", 90, "2026-11-22T15:00:00Z", fb_dropped=["old"])
        self.go(FakeFacebook(lose_reply=TimeoutError("x")))
        ok = FakeFacebook()
        self.go(ok)
        self.assertEqual(ok.starts, 0)
        self.assertEqual(self.state["posts"]["b"]["facebook"]["video_id"], "fb_b_1")

    def test_too_close_slot_moves_to_next_free(self):
        self.post("b", 90, "2026-11-22T15:00:00Z")
        self.go(FakeFacebook(fail=fbk.FacebookError("HTTP 503", transient=True)))
        late = datetime(2026, 11, 22, 12, 55, tzinfo=UTC)  # 5 min before the 13:00 slot
        st = self.go(FakeFacebook(), now=late)
        self.assertEqual(st["posts"]["b"]["facebook"]["publish_at"], "2026-11-22T17:00:00Z")

    def _real_home(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        autopost_instagram.save(home, {"access_token": "T", "user_id": "1", "page_id": "7"})
        (home / "a.mp4").write_bytes(b"x")
        return home, home / "a.mp4"

    def test_finish_time_lead_guard(self):
        home, mp4 = self._real_home()
        fake = FakeHttp([{"video_id": "v1"}, {"success": True}])
        calls = []
        with self.assertRaises(fbk.FacebookError) as cm:
            fbk.schedule_reel(home, mp4, "c", AT, http=fake, on_progress=lambda v, ph: calls.append((v, ph)),
                              clock=lambda: AT - autopost.timedelta(minutes=5))
        self.assertEqual(cm.exception.code, "too_close")
        self.assertEqual(len(fake.calls), 0)  # checked before start too
        fake = FakeHttp([{"success": True}])
        with self.assertRaises(fbk.FacebookError):  # resumed upload, slot passed meanwhile: no finish
            fbk.schedule_reel(home, mp4, "c", AT, http=fake, resume={"video_id": "v1", "phase": "uploaded"},
                              clock=lambda: AT - autopost.timedelta(minutes=5))
        self.assertEqual(len(fake.calls), 0)

    def test_real_resume_repeats_only_finish(self):
        home, mp4 = self._real_home()
        fake = FakeHttp([{"success": True}])
        vid = fbk.schedule_reel(home, mp4, "c", AT, http=fake, resume={"video_id": "v1", "phase": "uploaded"},
                                clock=lambda: AT - autopost.timedelta(hours=1))
        self.assertEqual((vid, len(fake.calls)), ("v1", 1))
        self.assertIn("video_id=v1", fake.calls[0].data.decode())
        fake = FakeHttp([{"success": True}, {"success": True}])  # resumed from "started": upload again, finish
        fbk.schedule_reel(home, mp4, "c", AT, http=fake, resume={"video_id": "v1", "phase": "started"},
                          clock=lambda: AT - autopost.timedelta(hours=1))
        self.assertEqual(len(fake.calls), 2)

    def test_real_progress_saved_before_rupload_and_finish(self):
        home, mp4 = self._real_home()
        seen = []
        fake = FakeHttp([{"video_id": "v1"}, {"success": True}, {"success": True}])
        orig = fake.__call__

        def spy(req):
            seen.append(len(fake.calls))
            return orig(req)
        marks = []
        fbk.schedule_reel(home, mp4, "c", AT, http=spy, on_progress=lambda v, ph: marks.append((ph, len(fake.calls))),
                          clock=lambda: AT - autopost.timedelta(hours=1))
        self.assertEqual(marks, [("started", 1), ("uploaded", 2)])

    def test_success_false_is_failure(self):
        home, mp4 = self._real_home()
        with self.assertRaises(fbk.FacebookError):
            fbk.schedule_reel(home, mp4, "c", AT, http=FakeHttp([{"video_id": "v"}, {"success": True},
                                                                  {"success": False}]),
                              clock=lambda: AT - autopost.timedelta(hours=1))
        with self.assertRaises(fbk.FacebookError):
            fbk.delete_video(home, "v", http=FakeHttp([{"success": False}]))

    def test_attempt_cap_for_real_failures(self):
        self.post("b", 90, "2026-11-22T15:00:00Z")
        calls = FakeFacebook(fail=fbk.FacebookError("HTTP 400", transient=False))
        n = {"n": 0}
        orig = calls.schedule_reel

        def count(*a, **k):
            n["n"] += 1
            return orig(*a, **k)
        calls.schedule_reel = count
        for _ in range(5):
            st = self.go(calls)
        self.assertEqual(st["attempts"]["b"]["facebook"], 3)
        self.assertEqual(n["n"], 3)
        self.assertEqual(len(st["ig_prepared"]), 1)

    def test_file_errors_are_not_network_errors(self):
        self.assertFalse(autopost.is_network_error(FileNotFoundError("x")))
        self.assertFalse(autopost.is_network_error(PermissionError("x")))
        self.assertTrue(autopost.is_network_error(TimeoutError("x")))

    def test_slots_unique_across_clips_and_reuploads(self):
        self.post("b", 90, "2026-11-22T15:00:00Z")
        self.post("c", 80, "2026-11-22T18:00:00Z", fb_dropped=["old"])
        st = self.go(FakeFacebook())
        slots = [p["facebook"]["publish_at"] for p in st["posts"].values() if p.get("facebook")]
        self.assertEqual(len(slots), 2)
        self.assertEqual(len(slots), len(set(slots)))

    def test_no_page_logs_and_emits_one_event(self):
        self.post("b", 90, "2026-11-22T15:00:00Z")
        autopost_instagram.save(self.home, {"access_token": "T", "user_id": "1"})  # no page_id
        autopost.save_state(self.state, self.home)
        for _ in range(2):
            lines = autopost.run(PREP_NOW, FakeYouTube(), FakeInstagram(), self.home, self.data)
        st = autopost.load_state(self.home)
        self.assertTrue(any("page_id" in l and "Facebook" in l for l in lines))
        evs = [e for e in st["bot_events"] if "Facebook" in e["text"]]
        self.assertEqual(len(evs), 1)
        self.assertIn("pages_manage_posts", evs[0]["text"])
        self.assertIn("Facebook", autopost.status_text(st, self.home, PREP_NOW))

    def test_auth_failure_emits_one_event(self):
        self.post("b", 90, "2026-11-22T15:00:00Z")
        bad = FakeFacebook(fail=fbk.FacebookError("Invalid OAuth access token", code=190))
        for _ in range(2):
            st = self.go(bad)
        self.assertEqual(len([e for e in st["bot_events"] if "Facebook" in e["text"]]), 1)

    def test_snapshot_has_facebook_connected_flag(self):
        autopost_instagram.save(self.home, {"access_token": "T", "user_id": "1", "page_id": "7"})
        pay = autopost.build_sync_payload(self.state, self.config, self.home, self.data, PREP_NOW, [])
        self.assertTrue(pay["snapshot"]["facebook"]["connected"])
        autopost_instagram.save(self.home, {"access_token": "T", "user_id": "1"})
        pay = autopost.build_sync_payload(self.state, self.config, self.home, self.data, PREP_NOW, [])
        self.assertFalse(pay["snapshot"]["facebook"]["connected"])

    def _http_fail(self, status, body):
        import io
        import urllib.error
        import urllib.request
        real = urllib.request.urlopen

        def boom(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, status, "x", {}, io.BytesIO(body))
        urllib.request.urlopen = boom
        self.addCleanup(setattr, urllib.request, "urlopen", real)

    def test_http_path_scrubs_token(self):
        self._http_fail(400, b'{"error":{"message":"Malformed access token EAATOKEN123","code":190}}')
        u = "https://graph.facebook.com/v26.0/1"
        for mod, err in ((fbk, fbk.FacebookError), (autopost_instagram, autopost_instagram.InstagramError)):
            with self.assertRaises(err) as cm:
                mod._call(None, "GET", u, "EAATOKEN123")
            self.assertNotIn("EAATOKEN123", str(cm.exception))
        with self.assertRaises(autopost_instagram.InstagramError) as cm:  # connect: user token in the URL
            autopost_instagram._call(None, "GET", u + "/me/accounts?access_token=EAATOKEN123")
        self.assertNotIn("EAATOKEN123", str(cm.exception))

    def test_429_is_transient(self):
        self._http_fail(429, b"{}")
        with self.assertRaises(fbk.FacebookError) as cm:
            fbk._call(None, "GET", "https://graph.facebook.com/v26.0/1", "T")
        self.assertTrue(cm.exception.transient)

    def test_help_and_setup_document_permissions(self):
        for perm in ("pages_manage_posts", "pages_show_list", "pages_read_engagement", "instagram_basic",
                     "instagram_content_publish", "instagram_manage_insights", "business_management"):
            self.assertIn(perm, autopost.HELP)
            self.assertIn(perm, autopost_instagram.__doc__)


if __name__ == "__main__":
    unittest.main()


class CoverApi(FacebookApi):
    def test_set_thumbnail_uploads_the_image_as_preferred(self):
        img = self.home / "c.jpg"
        img.write_bytes(b"JPEGDATA")
        http = FakeHttp([{"success": True}])
        fbk.set_thumbnail(self.home, "V9", img, http=http)
        req = http.calls[0]
        self.assertTrue(req.full_url.endswith("/V9/thumbnails"))
        self.assertIn(b"JPEGDATA", req.data)
        self.assertIn(b'name="is_preferred"\r\n\r\ntrue', req.data)
        self.assertTrue(req.get_header("Content-type").startswith("multipart/form-data; boundary="))

    def test_public_image_url_is_an_unpublished_page_photo_largest_size(self):
        img = self.home / "c.jpg"
        img.write_bytes(b"JPEGDATA")
        http = FakeHttp([{"id": "P1"}, {"images": [{"height": 480, "source": "small"},
                                                   {"height": 1920, "source": "https://cdn/big.jpg"}]}])
        self.assertEqual(fbk.public_image_url(self.home, img, http=http), "https://cdn/big.jpg")
        self.assertTrue(http.calls[0].full_url.endswith("/77/photos"))
        self.assertIn(b'name="published"\r\n\r\nfalse', http.calls[0].data)
