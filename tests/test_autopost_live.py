import json
import tempfile
import unittest
from pathlib import Path

import autopost
import autopost_live as live

CONFIG = {**autopost.DEFAULT_CONFIG, "credit_on_screen": True, "review": True,
          "make": {**autopost.DEFAULT_CONFIG["make"], "hook_style": "pop", "hook_duration": 3}}


class FakeNeon:
    def __init__(self, status="recording", clips=(), fail=False):
        self.status, self.clips, self.fail = status, list(clips), fail
        self.started, self.stopped, self.made = None, False, None

    def ensure_running(self):
        pass

    def detect(self, sid):
        return {"found": True, "confidence": 0.9, "cam": {"x": 0}, "game": {"y": 1}}

    def live_start(self, body):
        self.started = body
        return "L1"

    def live(self, lid):
        if self.fail:
            raise OSError("404 session not found")
        return {"status": self.status, "clips": self.clips}

    def live_stop(self, lid):
        self.stopped = True

    def make(self, body):
        self.made = body
        return "J9"


class Live(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.state = {"jobs": {}}

    def sample(self, url, out):
        out.write_bytes(b"x" * 100)
        return True

    def test_start_finds_the_webcam_records_the_job_and_cleans_the_sample(self):
        neon = FakeNeon()
        lid = live.start("https://www.twitch.tv/kaicenat", self.state, CONFIG, neon, self.data, sample=self.sample)
        b = neon.started
        self.assertEqual((lid, b["layout"], b["cam"], b["credit"], b["hook_style"]),
                         ("L1", "bottom", {"x": 0}, "Clip: twitch.tv/kaicenat", "pop"))
        self.assertEqual((b["before"], b["after"]), (live.BEFORE, live.AFTER))
        self.assertEqual(self.state["live"]["id"], "L1")
        self.assertTrue(self.state["jobs"]["L1"]["live"])
        self.assertFalse(self.state["jobs"]["L1"]["approved"])  # review on: the user approves
        self.assertEqual(list(self.data.iterdir()), [])  # the 12 s sample is gone
        with self.assertRaises(RuntimeError):  # one live stream at a time
            live.start("https://kick.com/x", self.state, CONFIG, neon, self.data, sample=self.sample)

    def test_each_run_saves_finished_clips_and_keeps_watching(self):
        self.state["live"] = {"id": "L1"}
        (self.data / "c1.mp4").write_bytes(b"x")
        neon = FakeNeon(clips=[{"file": "c1", "start": 5}, {"file": "rendering"}])
        msg = live.step(self.state, CONFIG, neon, self.data, print)
        saved = json.loads((self.data / "L1.state.json").read_text())
        self.assertEqual((saved["status"], [c["file"] for c in saved["clips"]]), ("done", ["c1"]))
        self.assertIn("Watching: 1 clips", msg)
        self.assertEqual(self.state["live"]["id"], "L1")
        self.assertEqual([c.id for c in autopost.job_clips("L1", self.data)], ["c1"])  # autopost sees it

    def test_stop_builds_the_whole_recording_and_finishes(self):
        self.state["live"] = {"id": "L1"}
        built = []
        neon = FakeNeon()
        msg = live.step(self.state, CONFIG, neon, self.data, print, stop=True,
                        build=lambda s, c, n, d: built.append(1) or "J9")
        self.assertTrue(neon.stopped)
        self.assertEqual(built, [1])
        self.assertIsNone(self.state["live"])
        self.assertIn("full recording is being clipped (job J9)", msg)

    def test_a_lost_session_still_finishes_and_builds_what_was_recorded(self):
        self.state["live"] = {"id": "L1"}
        msg = live.step(self.state, CONFIG, FakeNeon(fail=True), self.data, lambda m: None,
                        build=lambda s, c, n, d: None)
        self.assertIsNone(self.state["live"])
        self.assertIn("Live finished", msg)

    def test_who_reads_twitch_and_kick_links(self):
        self.assertEqual(live.who("https://www.twitch.tv/xqc"), ("twitch.tv/xqc", ""))
        self.assertEqual(live.who("https://kick.com/adinross"), ("kick.com/adinross", ""))


if __name__ == "__main__":
    unittest.main()
