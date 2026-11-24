import types
import unittest
from pathlib import Path

import autopost


class DeleteOwnUpload(unittest.TestCase):
    def setUp(self):
        self.deleted = []
        self.yt = types.SimpleNamespace(delete_video=lambda home, vid: self.deleted.append(vid))
        self.state = {"posts": {"live": {"youtube": {"video_id": "PUBLIC1"}}},
                      "withdrawn": {"wrong": {"youtube": {"video_id": "OURS1", "unscheduled": True}}}}

    def test_only_withdrawn_autopost_uploads_can_be_deleted(self):
        for clip in ("live", "someone_elses_video", "OURS1"):  # a posted clip, an unknown id, a raw video id
            with self.assertRaises(PermissionError):
                autopost.delete_own_upload(self.state, clip, Path("."), self.yt)
        self.assertEqual(self.deleted, [])

    def test_deletes_once_and_records_it(self):
        autopost.delete_own_upload(self.state, "wrong", Path("."), self.yt)
        autopost.delete_own_upload(self.state, "wrong", Path("."), self.yt)
        self.assertEqual(self.deleted, ["OURS1"])
        self.assertIn("deleted", self.state["withdrawn"]["wrong"]["youtube"])



class FollowsReedits(unittest.TestCase):
    """NeonClipping's "Edit clip" saves the new render in a separate job: post the newest render."""

    def test_job_clips_follow_edits_to_the_newest_existing_file(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "J.state.json").write_text(json.dumps({"status": "done", "clips": [
                {"file": "A", "start": 1, "end": 40, "title": "t", "hook": "h"}, {"file": "X", "start": 50, "end": 90}]}))
            (d / "R1.state.json").write_text(json.dumps({"kind": "reedit", "status": "done", "clips": [
                {"file": "B", "previous": "A"}, {"file": "Y", "previous": "X"}]}))  # Y.mp4 never written
            (d / "R2.state.json").write_text(json.dumps({"kind": "reedit", "status": "done", "clips": [
                {"file": "C", "previous": "B"}]}))
            (d / "OTHER.state.json").write_text(json.dumps({"status": "done", "clips": [{"file": "Z", "previous": "X"}]}))
            for f in ("A", "B", "C", "X", "Z"):
                (d / f"{f}.mp4").write_bytes(b"x")
            clips = autopost.job_clips("J", d)
            self.assertEqual([c.id for c in clips], ["C", "X"])  # A -> B -> C; X's edit is missing / not a reedit job
            self.assertEqual((clips[0].start, clips[0].end), (1, 40))  # the moment stays the original's
            self.assertEqual(clips[0].was, ("A", "B"))  # oldest first

    def test_an_edited_clip_inherits_its_older_renders_skip_and_post(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            clip = {"start": 1, "end": 40, "title": "Big jump", "hook": "Wait for it", "axes": {"ai": 1}, "viral": 50}
            (d / "J.state.json").write_text(json.dumps({"status": "done", "clips": [
                {"file": "A", **clip}, {"file": "P", **clip, "start": 50, "end": 90}, {"file": "N", **clip, "start": 100, "end": 140}]}))
            (d / "R.state.json").write_text(json.dumps({"kind": "reedit", "status": "done", "clips": [
                {"file": "A2", "previous": "A"}, {"file": "P2", "previous": "P"}]}))
            for f in ("A", "A2", "P", "P2", "N"):
                (d / f"{f}.mp4").write_bytes(b"x")
            state = {"jobs": {"J": {"approved": True, "url": "u"}}, "skipped": {"A": "reserve"},
                     "posts": {"P": {"job": "J", "start": 50, "end": 90}}, "titles": {}}
            eligible, _ = autopost.candidates(state, {"min_score": 0, "topic": ""}, d)
            self.assertEqual([c.id for c in eligible], ["N"])  # A2 inherits the reserve skip, P2 the post


if __name__ == "__main__":
    unittest.main()


class ParseTimes(unittest.TestCase):
    def test_parse_accepts_javascript_milliseconds(self):
        self.assertEqual(autopost._iso(autopost._parse("2026-11-23T02:00:41.124Z")), "2026-11-23T02:00:41Z")
        self.assertEqual(autopost._iso(autopost._parse("2026-11-23T02:00:00Z")), "2026-11-23T02:00:00Z")


class CreditHandle(unittest.TestCase):
    def test_credit_prefers_the_handle(self):
        self.assertEqual(autopost._credit({"channel": "MrBeast Gaming", "handle": "@MrBeastGaming"}), "@MrBeastGaming")
        self.assertEqual(autopost._credit({"channel": "MrBeast Gaming"}), "MrBeast Gaming")
        c = autopost.Clip("a", "j", "Big jump", "hook", 1, 0, 1, True)
        self.assertIn("Credit: @MrBeastGaming", autopost.youtube_description(c, "@MrBeastGaming", autopost.DEFAULT_CONFIG))
        self.assertIn("#mrbeastgaming", autopost.youtube_description(c, "@MrBeastGaming", autopost.DEFAULT_CONFIG))


class ChannelNames(unittest.TestCase):
    def test_names_are_looked_up_once_a_day_and_kept_on_errors(self):
        import tempfile, types
        from datetime import datetime, timezone, timedelta
        with tempfile.TemporaryDirectory() as d:
            home = Path(d); (home / "mythology").mkdir()
            for h in (home, home / "mythology"):
                (h / "youtube_token.json").write_text("{}")
            calls = []
            def service(h):
                calls.append(h.name)
                title = {"mythology": "Myth Stories"}.get(h.name, "SnipX gaming clips")
                return types.SimpleNamespace(channels=lambda: types.SimpleNamespace(list=lambda **k: types.SimpleNamespace(
                    execute=lambda: {"items": [{"snippet": {"title": title}}]})))
            yt = types.SimpleNamespace(service=service)
            st, now = {}, datetime(2026, 11, 24, tzinfo=timezone.utc)
            n = autopost.channel_names(st, home, now, yt)
            autopost.channel_names(st, home, now + timedelta(hours=5), yt)
            self.assertEqual((n["main"], n["myth"], len(calls)), ("SnipX gaming clips", "Myth Stories", 2))
