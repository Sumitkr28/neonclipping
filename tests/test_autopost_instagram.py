import json
import shutil
import subprocess
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

import autopost_instagram as ig


class FakeHttp:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, req):
        self.calls.append(req)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return json.dumps(r).encode()


def flow(status2="FINISHED"):
    return [
        {"id": "c1"}, {"success": True}, {"status_code": "IN_PROGRESS"},
        {"status_code": status2}, {"id": "m1"},
        {"permalink": "https://www.instagram.com/reel/xyz/"},
    ]


class InstagramTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.mp4 = self.home / "a.mp4"
        self.mp4.write_bytes(b"x" * 1234)
        self.now = datetime(2026, 11, 21, tzinfo=timezone.utc)
        ig.save(self.home, {"access_token": "tok", "user_id": "123", "username": "u",
                            "obtained_at": self.now.isoformat().replace("+00:00", "Z")})

    def test_prepare_reel_returns_container_without_publishing(self):
        fake = FakeHttp(flow()[:4])
        cid = ig.prepare_reel(self.home, self.mp4, "cap", http=fake, sleep=lambda s: None)
        self.assertEqual(cid, "c1")
        self.assertFalse(any("media_publish" in c.full_url for c in fake.calls))

    def test_post_reel_still_publishes(self):
        fake = FakeHttp(flow())
        self.assertEqual(ig.post_reel(self.home, self.mp4, "cap", http=fake, sleep=lambda s: None),
                         ("m1", "https://www.instagram.com/reel/xyz/"))
        self.assertTrue(any("media_publish" in c.full_url for c in fake.calls))

    def test_post_reel_flow(self):
        fake = FakeHttp(flow())
        mid, link = ig.post_reel(self.home, self.mp4, "cap", http=fake, sleep=lambda s: None)
        self.assertEqual((mid, link), ("m1", "https://www.instagram.com/reel/xyz/"))
        create = fake.calls[0]
        self.assertEqual(create.method, "POST")
        self.assertIn(f"/{ig.API_VERSION}/123/media", create.full_url)
        self.assertIn(b"media_type=REELS", create.data)
        self.assertIn(b"upload_type=resumable", create.data)
        up = fake.calls[1]
        self.assertTrue(up.full_url.startswith(f"{ig.RUPLOAD}/{ig.API_VERSION}/c1"))
        self.assertEqual(up.get_header("Offset"), "0")
        self.assertEqual(up.get_header("File_size"), str(self.mp4.stat().st_size))
        self.assertEqual(up.get_header("Authorization"), "OAuth tok")
        self.assertEqual(up.data, b"x" * 1234)
        self.assertIn(b"creation_id=c1", fake.calls[4].data)
        self.assertEqual(len(fake.calls), 6)

    def test_permalink_failure_after_publish_is_not_an_error(self):
        responses = flow()[:-1] + [ig.InstagramError("permalink down")]
        mid, link = ig.post_reel(self.home, self.mp4, "cap", http=FakeHttp(responses),
                                 sleep=lambda s: None)
        self.assertEqual((mid, link), ("m1", ""))

    def test_publish_reply_lost_but_container_published_is_success(self):
        responses = [{"id": "c1"}, {}, {"status_code": "FINISHED"},
                     ig.InstagramError("reply lost", network=True), {"status_code": "PUBLISHED"}]
        out = ig.post_reel(self.home, self.mp4, "cap", http=FakeHttp(responses), sleep=lambda s: None)
        self.assertEqual(out, ("c1", ""))

    def test_publish_failure_with_unpublished_container_raises(self):
        responses = [{"id": "c1"}, {}, {"status_code": "FINISHED"},
                     ig.InstagramError("nope"), {"status_code": "FINISHED"}]
        with self.assertRaises(ig.InstagramError):
            ig.post_reel(self.home, self.mp4, "cap", http=FakeHttp(responses), sleep=lambda s: None)

    def test_error_carries_meta_code_and_status(self):
        body = json.dumps({"error": {"message": "Invalid OAuth", "code": 190}}).encode()
        err = urllib.error.HTTPError("u", 400, "Bad", {}, __import__("io").BytesIO(body))
        real = ig.urllib.request.urlopen
        ig.urllib.request.urlopen = lambda *a, **k: (_ for _ in ()).throw(err)
        self.addCleanup(setattr, ig.urllib.request, "urlopen", real)
        with self.assertRaises(ig.InstagramError) as cm:
            ig._default_http(object())
        self.assertEqual((cm.exception.code, cm.exception.status), (190, 400))
        self.assertFalse(cm.exception.transient)
        self.assertTrue(ig.InstagramError("x", status=503).transient)
        self.assertTrue(ig.InstagramError("x", network=True).transient)

    def test_save_is_atomic(self):
        ig.save(self.home, {"a": 1})
        self.assertEqual(ig.load(self.home), {"a": 1})
        self.assertFalse((self.home / "instagram.json.tmp").exists())

    def test_post_reel_error_status_raises(self):
        fake = FakeHttp(flow("ERROR"))
        with self.assertRaises(ig.InstagramError):
            ig.post_reel(self.home, self.mp4, "cap", http=fake, sleep=lambda s: None)

    def test_post_reel_timeout_raises(self):
        fake = FakeHttp([{"id": "c1"}, {}] + [{"status_code": "IN_PROGRESS"}] * 60)
        with self.assertRaises(ig.InstagramError):
            ig.post_reel(self.home, self.mp4, "cap", http=fake, sleep=lambda s: None)
        self.assertEqual(len(fake.calls), 62)

    def test_http_error_carries_meta_message(self):
        body = json.dumps({"error": {"message": "Bad token"}}).encode()
        import io
        err = urllib.error.HTTPError("u", 400, "Bad", {}, io.BytesIO(body))
        fake = FakeHttp([ig.InstagramError("Bad token")])
        with self.assertRaises(ig.InstagramError):
            ig.post_reel(self.home, self.mp4, "c", http=fake, sleep=lambda s: None)
        # default transport maps HTTPError -> InstagramError with Meta's message
        def boom(req, timeout=None):
            raise err
        orig = ig.urllib.request.urlopen
        ig.urllib.request.urlopen = boom
        try:
            with self.assertRaises(ig.InstagramError) as cm:
                ig._default_http(ig.urllib.request.Request("http://x"))
        finally:
            ig.urllib.request.urlopen = orig
        self.assertIn("Bad token", str(cm.exception))

    def test_connect_saves_page_token_and_account(self):
        fake = FakeHttp([{"data": [
            {"name": "NoIG", "access_token": "pt0"},
            {"name": "Neon Page", "access_token": "pt1",
             "instagram_business_account": {"id": "999", "username": "neon"}}]}])
        name = ig.connect(self.home, "usertok", http=fake)
        self.assertEqual(name, "neon")
        cfg = ig.load(self.home)
        self.assertEqual((cfg["access_token"], cfg["user_token"], cfg["user_id"],
                          cfg["username"], cfg["page_name"]),
                         ("pt1", "usertok", "999", "neon", "Neon Page"))
        self.assertIn("obtained_at", cfg)
        url = fake.calls[0].full_url
        self.assertIn(f"/{ig.API_VERSION}/me/accounts?", url)
        self.assertIn("access_token=usertok", url)
        self.assertIn("instagram_business_account", url)

    def test_connect_no_linked_account_raises(self):
        fake = FakeHttp([{"data": [{"name": "NoIG", "access_token": "pt0"}]}])
        with self.assertRaises(ig.InstagramError) as cm:
            ig.connect(self.home, "usertok", http=fake)
        self.assertIn("No Instagram professional account", str(cm.exception))
        self.assertEqual(ig.load(self.home)["access_token"], "tok")

    def test_refresh_is_noop(self):
        cfg = ig.load(self.home)
        cfg["obtained_at"] = (self.now - timedelta(days=90)).isoformat().replace("+00:00", "Z")
        ig.save(self.home, cfg)
        fake = FakeHttp([])
        self.assertFalse(ig.refresh_if_needed(self.home, self.now, http=fake))
        self.assertEqual(fake.calls, [])


if __name__ == "__main__":
    unittest.main()


class SmallCopy(unittest.TestCase):
    """Meta rejects long 1080x1920 Reels: Instagram gets a 720x1280 copy, deleted after the upload."""

    def video(self, folder, w, h):
        p = Path(folder) / f"v{h}.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=size={w}x{h}:rate=60:duration=1",
                        "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", "1", "-pix_fmt", "yuv420p", str(p)],
                       check=True)
        return p

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_only_1080p_gets_a_720p_copy(self):
        with tempfile.TemporaryDirectory() as d:
            small = ig._small_copy(self.video(d, 1080, 1920))
            self.assertEqual(small.name, "v1920-ig.mp4")
            h = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=height",
                                "-of", "csv=p=0", str(small)], capture_output=True, text=True).stdout.strip()
            self.assertEqual(h, "1280")
            self.assertIsNone(ig._small_copy(self.video(d, 720, 1280)))
            junk = Path(d) / "x.mp4"
            junk.write_bytes(b"x" * 100)
            self.assertIsNone(ig._small_copy(junk))
