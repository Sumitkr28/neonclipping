import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import httplib2
from googleapiclient.errors import HttpError

import autopost_youtube as yt

UTC = timezone.utc


class FakeRequest:
    def __init__(self, exc=None):
        self.exc = exc

    def next_chunk(self, num_retries=0):
        self.calls = getattr(self, "calls", 0) + 1
        if self.exc and not getattr(self, "recover", False):
            raise self.exc
        if self.exc and getattr(self, "recover", False) and self.calls == 1:
            raise self.exc
        return None, {"id": "abc"}


class FakeVideos:
    def __init__(self, parent):
        self.parent = parent

    def insert(self, part, body, media_body):
        self.parent.part = part
        self.parent.body = body
        self.parent.media = media_body
        return FakeRequest(self.parent.exc)


class FakeSvc:
    def __init__(self, exc=None):
        self.exc = exc

    def videos(self):
        return FakeVideos(self)


def http_error(reason):
    body = ('{"error":{"errors":[{"reason":"%s"}]}}' % reason).encode()
    return HttpError(httplib2.Response({"status": 403}), body)


class YouTubeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.mp4 = self.home / "clip.mp4"
        self.mp4.write_bytes(b"x")

    def _upload(self, fake):
        return yt.upload(self.home, self.mp4, "Title #viral", "desc",
                         datetime(2026, 11, 21, 17, 0, tzinfo=UTC), ["GTA6"], svc=fake)

    def test_upload_body(self):
        fake = FakeSvc()
        self.assertEqual(self._upload(fake), "abc")
        b = fake.body
        self.assertEqual(fake.part, "snippet,status")
        self.assertEqual(b["snippet"]["categoryId"], "20")
        self.assertEqual(b["snippet"]["defaultLanguage"], "en")
        self.assertEqual(b["snippet"]["defaultAudioLanguage"], "en")
        self.assertEqual(b["snippet"]["tags"], ["GTA6"])
        self.assertEqual(b["status"], {"privacyStatus": "private",
                                       "publishAt": "2026-11-21T17:00:00Z",
                                       "selfDeclaredMadeForKids": False})

    def test_publish_at_converted_to_utc(self):
        from zoneinfo import ZoneInfo
        fake = FakeSvc()
        yt.upload(self.home, self.mp4, "t", "d",
                  datetime(2026, 11, 21, 12, 0, 5, 999, tzinfo=ZoneInfo("America/New_York")),
                  [], svc=fake)
        self.assertEqual(fake.body["status"]["publishAt"], "2026-11-21T17:00:05Z")

    def test_dropped_connection_resumes_same_request_not_a_new_upload(self):
        made = []

        class Videos:
            def insert(s, part, body, media_body):
                req = FakeRequest(OSError("connection reset"))
                req.recover = True
                made.append(req)
                return req

        class Svc:
            def videos(s):
                return Videos()
        self.assertEqual(self._upload(Svc()), "abc")
        self.assertEqual(len(made), 1)
        self.assertEqual(made[0].calls, 2)
        made[0].exc = None  # the exception's traceback would keep the mp4 open (Windows cleanup)

    def test_persistent_connection_failure_raises_after_retries(self):
        with self.assertRaises(OSError):
            self._upload(FakeSvc(OSError("down")))

    def test_quota_exceeded(self):
        for reason in ("quotaExceeded", "uploadLimitExceeded"):
            with self.assertRaises(yt.QuotaExceeded):
                self._upload(FakeSvc(http_error(reason)))

    def test_other_http_error_propagates(self):
        with self.assertRaises(HttpError):
            self._upload(FakeSvc(http_error("backendError")))

    def test_set_schedule_body(self):
        class V:
            def update(self, part, body):
                self.args = (part, body)
                return type("R", (), {"execute": lambda s: {}})()

        class S:
            v = V()

            def videos(self):
                return self.v
        s = S()
        yt.set_schedule(self.home, "vid", datetime(2026, 11, 23, 13, 0, tzinfo=UTC), svc=s)
        self.assertEqual(s.v.args, ("status", {"id": "vid", "status": {
            "privacyStatus": "private", "publishAt": "2026-11-23T13:00:00Z",
            "embeddable": True, "publicStatsViewable": True, "selfDeclaredMadeForKids": False}}))
        yt.set_schedule(self.home, "vid", None, svc=s)
        self.assertEqual(s.v.args[1]["status"],
                         {"privacyStatus": "private", "embeddable": True, "publicStatsViewable": True, "selfDeclaredMadeForKids": False})

    def test_is_locked(self):
        self.assertFalse(yt.is_locked({"privacyStatus": "private", "publishAt": "2026-11-21T17:00:00Z", "uploadStatus": "uploaded"}))
        self.assertTrue(yt.is_locked({"privacyStatus": "private", "uploadStatus": "uploaded"}))
        self.assertTrue(yt.is_locked({"privacyStatus": "private", "publishAt": "x", "uploadStatus": "rejected"}))
        self.assertTrue(yt.is_locked({"privacyStatus": "private", "publishAt": "x", "uploadStatus": "failed"}))

    def test_read_status(self):
        class V:
            def list(self, part, id):
                self.args = (part, id)
                return type("R", (), {"execute": lambda s: {"items": [{"status": {"uploadStatus": "uploaded"}}]}})()

        class S:
            v = V()

            def videos(self):
                return self.v
        s = S()
        self.assertEqual(yt.read_status(self.home, "vid1", svc=s), {"uploadStatus": "uploaded"})
        self.assertEqual(s.v.args, ("status", "vid1"))

    def test_service_without_token_raises_auth_error(self):
        with self.assertRaises(yt.AuthError) as cm:
            yt.service(self.home)
        self.assertEqual(str(cm.exception), "Reconnect YouTube: python autopost.py connect-youtube")


class TopShortsTests(unittest.TestCase):
    def test_top_shorts_search_then_videos_list(self):
        calls = []

        class Exec:
            def __init__(s, out):
                s.out = out

            def execute(s):
                return s.out

        class Search:
            def list(s, **kw):
                calls.append(("search", kw))
                return Exec({"items": [{"id": {"videoId": "v1"}}, {"id": {"videoId": "v2"}}, {"id": {}}]})

        class Videos:
            def list(s, **kw):
                calls.append(("videos", kw))
                return Exec({"items": [{"snippet": {"title": "T1", "description": "D1"},
                                        "statistics": {"viewCount": "123"}},
                                       {"snippet": {"title": "T2"}, "statistics": {}}]})

        class Svc:
            search, videos = (lambda s: Search()), (lambda s: Videos())

        out = yt.top_shorts(Path("."), "GTA 6", "2026-11-14T12:00:00Z", svc=Svc())
        self.assertEqual(out, [{"title": "T1", "description": "D1", "views": 123},
                               {"title": "T2", "description": "", "views": 0}])
        s, v = calls[0][1], calls[1][1]
        self.assertEqual((s["q"], s["order"], s["regionCode"], s["publishedAfter"], s["videoDuration"]),
                         ("GTA 6", "viewCount", "US", "2026-11-14T12:00:00Z", "short"))
        self.assertEqual(v["id"], "v1,v2")

    def test_top_shorts_no_results_skips_videos_call(self):
        class Search:
            def list(s, **kw):
                return type("E", (), {"execute": lambda s: {}})()

        class Svc:
            search = lambda s: Search()  # noqa: E731

        self.assertEqual(yt.top_shorts(Path("."), "q", "t", svc=Svc()), [])


if __name__ == "__main__":
    unittest.main()
