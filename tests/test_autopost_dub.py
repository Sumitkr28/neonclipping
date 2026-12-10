"""User (10 Dec): an Indian streamer's clips get an English voice over the game sound before they post."""
import base64
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

import autopost
import autopost_dub as D
from tests.test_autopost_moments import words_of

CONFIG = {"make": {"count": 2, "min_len": 30, "max_len": 60}, "gemini_models": ["m"]}


class Maths(unittest.TestCase):
    def test_stft_round_trip_and_caption_lines(self):
        t = np.sin(np.linspace(0, 2000, D.HOP * (D.DIM_T - 1)))[None].repeat(2, 0)
        self.assertTrue(np.allclose(D._istft(D._stft(t), t.shape[1]), t, atol=1e-6))
        words = [{"start": 0, "end": 0.4, "text": "Bro"}, {"start": 0.5, "end": 0.9, "text": "look!"},
                 {"start": 1.0, "end": 1.3, "text": "He"}, {"start": 1.3, "end": 1.6, "text": "ran"},
                 {"start": 3.0, "end": 3.4, "text": "Run"}]
        self.assertEqual(D.caption_lines(words), [(0, 0.9, "Bro look!"), (1.0, 1.6, "He ran"), (3.0, 3.4, "Run")])

    def test_the_take_is_cut_where_whisper_hears_each_line(self):
        # user (10 Dec): cut at pauses, the voice ran up to 4 s ahead of the captions
        lines = [(0, 1, "Let's go."), (2, 3, "Okay no, not the shotgun."), (4, 5, "Go, go, go."),
                 (6, 7, "Let me take out its driver.")]
        said = "Let's go. You know, not the shotgun. Let me take out its driver.".split()
        times = [(0.0, 0.3), (0.3, 0.5), (1.0, 1.2), (1.2, 1.4), (1.4, 1.6), (1.6, 1.7), (1.7, 2.1),
                 (3.0, 3.2), (3.2, 3.3), (3.3, 3.5), (3.5, 3.6), (3.6, 3.7), (3.7, 4.0)]
        heard = [(a, b, w) for (a, b), w in zip(times, said)]
        # "Okay no" misheard: the line still starts 2 words before "not"; "Go, go, go" was skipped: no time
        self.assertEqual(D.line_cuts(lines, heard, 4.2), [0.0, 0.75, 2.55, 2.55, 4.2])
        self.assertEqual(D.line_cuts(lines, [], 4.2), [0.0, 4.2, 4.2, 4.2, 4.2])  # nothing heard: one part


class DubStep(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        for c in ("c1", "c2"):
            (self.data / f"{c}.mp4").write_bytes(b"x")
        self.state = {"jobs": {"j1": {"lang": "hi"}, "j2": {"lang": "en"}}, "posts": {}, "skipped": {}}
        self.cfg = {"dub": True}
        clips = {"j1": [types.SimpleNamespace(id="c1")], "j2": [types.SimpleNamespace(id="c2")]}
        self.patch = mock.patch.object(autopost, "job_clips", lambda job_id, data, key: clips[job_id])
        self.patch.start()
        self.dubbed = []

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def step(self, dub=None):
        autopost.dub_step(self.state, self.cfg, self.data, self.data, lambda m: None,
                          dub=dub or types.SimpleNamespace(dub_clip=lambda home, data, cid: self.dubbed.append(cid)))

    def test_only_the_hindi_clip_is_dubbed_once_and_waits_until_then(self):
        job = self.state["jobs"]["j1"]
        self.assertTrue(autopost._needs_dub(self.state, self.cfg, job, "c1"))
        self.assertFalse(autopost._needs_dub(self.state, self.cfg, self.state["jobs"]["j2"], "c2"))
        self.assertFalse(autopost._needs_dub(self.state, {}, job, "c1"))  # dubbing off: nothing waits
        self.step()
        self.step()
        self.assertEqual(self.dubbed, ["c1"])
        self.assertFalse(autopost._needs_dub(self.state, self.cfg, job, "c1"))

    def test_three_failures_skip_the_clip(self):
        def boom(home, data, cid):
            raise D.DubError("no captions")
        for _ in range(4):
            self.step(types.SimpleNamespace(dub_clip=boom))
        self.assertIn("no English voice", self.state["skipped"]["c1"])

    def test_the_voice_quota_never_counts_as_a_failure(self):
        def limited(home, data, cid):
            raise D.M.MythError("Gemini TTS failed (gemini-3.8-flash-tts: HTTP 429)")
        for _ in range(5):
            self.step(types.SimpleNamespace(dub_clip=limited))
        self.assertNotIn("c1", self.state["skipped"])  # waits for the quota, then gets its voice
        self.assertTrue(autopost._needs_dub(self.state, self.cfg, self.state["jobs"]["j1"], "c1"))
        self.assertNotIn("c1", self.state.get("dubbed", {}))

    def test_only_a_clip_that_passed_the_boring_check_is_dubbed(self):
        cfg, job = {**self.cfg, "rate_clips": True, "min_clip_score": 8.5}, self.state["jobs"]["j1"]
        self.assertFalse(autopost._needs_dub(self.state, cfg, job, "c1"))  # not rated yet: rated first
        self.state["ratings"] = {"c1": {"score": 7}}
        self.assertFalse(autopost._needs_dub(self.state, cfg, job, "c1"))  # boring: no voice spent on it
        self.state["ratings"] = {"c1": {"score": 9}}
        self.assertTrue(autopost._needs_dub(self.state, cfg, job, "c1"))

    def test_the_voice_tries_the_next_key_when_one_is_used_up(self):
        (self.data / "gemini_key.txt").write_text("k1\nk2\n")
        used = []
        def http(req):
            used.append(req.get_header("X-goog-api-key"))
            if used[-1] == "k1":
                raise D.M.urllib.error.HTTPError(req.full_url, 429, "quota", {}, None)
            return json.dumps({"candidates": [{"content": {"parts": [{"inlineData": {
                "data": base64.b64encode(b"RIFF....").decode(), "mimeType": "audio/wav"}}]}}]})
        D.M.gemini_tts(self.data, "hi", self.data / "v.wav", http=http)
        self.assertEqual(used, ["k1", "k1", "k2"])  # both models on the first key, then the second key
        self.assertEqual((self.data / "v.wav").read_bytes(), b"RIFF....")

    def test_a_hindi_video_is_let_in_when_it_will_be_dubbed(self):
        cfg = {**CONFIG, "english_only": True, "dub": True}
        try:
            autopost.pick_moments("https://youtu.be/6y23cQpanKA", "T", cfg, words_of=words_of("hi"), gem=None)
        except Exception as e:  # it goes on to pick moments (no Gemini here): anything but the refusal
            self.assertNotIn("English only", str(e))


if __name__ == "__main__":
    unittest.main()
