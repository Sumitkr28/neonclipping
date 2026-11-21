import io
import json
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone

import autopost
import autopost_gemini as G
from tests.test_autopost import Base
from tests.test_autopost_run import FakeInstagram, FakeYouTube

UTC = timezone.utc
NOW = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)


def reply(clips):
    return json.dumps({"candidates": [{"content": {"parts": [{"text": json.dumps({"clips": clips})}]}}]}).encode()


def err(code, status):
    return json.dumps({"error": {"code": code, "status": status, "message": "m"}}).encode()


class FakeHttp:
    """Each response is bytes, or an Exception to raise; the last one repeats."""

    def __init__(self, *responses):
        self.responses, self.reqs = list(responses), []

    def __call__(self, req):
        self.reqs.append(req)
        r = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(r, Exception):
            raise r
        return r


def http_error(code, status):
    return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(err(code, status)))


def fake_gemini(http=None, error=None):
    def write_titles(*a, **k):
        if error:
            raise error
        return G.write_titles(*a, **k, http=http)
    return type("FakeGemini", (), {"write_titles": staticmethod(write_titles),
                                   "GeminiError": G.GeminiError, "load_key": staticmethod(G.load_key),
                                   "MODELS_DEFAULT": G.MODELS_DEFAULT})


class GeminiBase(Base):
    def setUp(self):
        super().setUp()
        self.home.mkdir(parents=True)
        (self.home / "gemini_key.txt").write_text(" SECRETKEY \n")

    def words(self, cid, text="oh no he jumped"):
        (self.data / f"{cid}.json").write_text(json.dumps(
            {"settings": {"words": [{"start": 0, "end": 1, "text": w} for w in text.split()]}}))

    def ensure(self, http):
        return autopost.ensure_titles(self.state, self.config, self.data, self.home, NOW, fake_gemini(http))


class WriteTitlesTests(GeminiBase):
    def test_request_shape_and_parsing(self):
        http = FakeHttp(reply([{"id": "a", "title": "T", "hook": "H"}]))
        out, model = G.write_titles(self.home, "Vid", [("a", "x" * 3000)], G.MODELS_DEFAULT, http,
                                    banned=["Epic gaming moment"])
        self.assertEqual((out, model), ({"a": {"title": "T", "hook": "H"}}, "gemini-4-hydrogen"))
        req = http.reqs[0]
        self.assertTrue(req.full_url.endswith("/models/gemini-4-hydrogen:generateContent"))
        self.assertEqual(req.get_header("X-goog-api-key"), "SECRETKEY")
        body = json.loads(req.data)
        cfg = body["generationConfig"]
        self.assertEqual((cfg["responseMimeType"], cfg["temperature"]), ("application/json", 0.7))
        self.assertEqual(cfg["responseSchema"]["required"], ["clips"])
        self.assertEqual(cfg["responseSchema"]["properties"]["clips"]["items"]["required"],
                         ["id", "title", "hook"])
        prompt = body["contents"][0]["parts"][0]["text"]
        self.assertIn("Epic gaming moment", prompt)
        self.assertIn("x" * 1500, prompt)
        self.assertNotIn("x" * 1501, prompt)

    def test_falls_back_to_second_model(self):
        garbage = json.dumps({"candidates": [{"content": {"parts": [{"text": "nope"}]}}]}).encode()
        for first in (http_error(503, "UNAVAILABLE"), err(503, "UNAVAILABLE"), b"not json", garbage):
            http = FakeHttp(first, reply([{"id": "a", "title": "T", "hook": "H"}]))
            _, model = G.write_titles(self.home, "V", [("a", "t")], G.MODELS_DEFAULT, http)
            self.assertEqual(model, "gemini-3.8-flash")
            self.assertEqual(len(http.reqs), 2)

    def test_bare_list_reply_parses_and_junk_falls_through(self):
        items = [{"id": "a", "title": "T", "hook": "H"}]
        bare = json.dumps({"candidates": [{"content": {"parts": [{"text": json.dumps(items)}]}}]}).encode()
        out, model = G.write_titles(self.home, "V", [("a", "t")], G.MODELS_DEFAULT, FakeHttp(bare))
        self.assertEqual((out, model), ({"a": {"title": "T", "hook": "H"}}, "gemini-4-hydrogen"))
        junk = json.dumps({"candidates": [{"content": {"parts": [{"text": "[1, 2]"}]}}]}).encode()
        _, model = G.write_titles(self.home, "V", [("a", "t")], G.MODELS_DEFAULT, FakeHttp(junk, bare))
        self.assertEqual(model, "gemini-3.8-flash")

    def test_unknown_model_404_and_default_chain(self):
        self.assertEqual(G.MODELS_DEFAULT, ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"])
        http = FakeHttp(http_error(404, "NOT_FOUND"), http_error(503, "UNAVAILABLE"),
                        reply([{"id": "a", "title": "T", "hook": "H"}]))
        _, model = G.write_titles(self.home, "V", [("a", "t")], G.MODELS_DEFAULT, http)
        self.assertEqual(model, "gemini-3.5-flash-lite")

    def test_all_models_unavailable_is_transient(self):
        with self.assertRaises(G.GeminiError) as cm:
            G.write_titles(self.home, "V", [("a", "t")], G.MODELS_DEFAULT,
                           FakeHttp(http_error(429, "RESOURCE_EXHAUSTED")))
        self.assertTrue(cm.exception.transient)

    def test_bad_key_is_not_transient_and_hides_key(self):
        http = FakeHttp(http_error(403, "PERMISSION_DENIED"))
        with self.assertRaises(G.GeminiError) as cm:
            G.write_titles(self.home, "V", [("a", "t")], G.MODELS_DEFAULT, http)
        self.assertFalse(cm.exception.transient)
        self.assertEqual(len(http.reqs), 1)
        self.assertIn("gemini_key.txt", str(cm.exception))
        self.assertNotIn("SECRETKEY", str(cm.exception))

    def test_network_error_is_transient(self):
        with self.assertRaises(G.GeminiError) as cm:
            G.write_titles(self.home, "V", [("a", "t")], ["m"], FakeHttp(urllib.error.URLError("down")))
        self.assertTrue(cm.exception.transient)

    def test_load_key(self):
        self.assertEqual(G.load_key(self.home), "SECRETKEY")
        (self.home / "gemini_key.txt").write_text("  ")
        self.assertIsNone(G.load_key(self.home))
        self.assertIsNone(G.load_key(self.home / "nope"))


class EnsureTitlesTests(GeminiBase):
    def setUp(self):
        super().setUp()
        self.write_job("j", [self.clip("a", 0, 40, 70), self.clip("b", 100, 140, 60), self.clip("c", 200, 240, 50)])
        for c in "abc":
            self.words(c)

    def test_stores_titles_and_flags_bad_ones(self):
        http = FakeHttp(reply([
            {"id": "a", "title": "He <jumps> off the roof", "hook": "Watch <this>"},
            {"id": "b", "title": "Epic gaming moment!", "hook": "h"},
            {"id": "c", "title": "x" * 71, "hook": "h"}]))
        lines = self.ensure(http)
        t = self.state["titles"]
        self.assertEqual(t["a"], {"title": "He jumps off the roof", "hook": "Watch this",
                                  "model": "gemini-4-hydrogen"})
        self.assertIn("invalid", t["b"])
        self.assertIn("invalid", t["c"])
        self.assertEqual(len(http.reqs), 1)
        self.assertTrue(lines)
        prompt = json.loads(http.reqs[0].data)["contents"][0]["parts"][0]["text"]
        self.assertIn("oh no he jumped", prompt)

    def test_duplicate_title_and_missing_result_invalid(self):
        self.state["posts"]["old"] = {"title": "Same Title"}
        self.ensure(FakeHttp(reply([{"id": "a", "title": "same title", "hook": "h"},
                                    {"id": "b", "title": "Fresh", "hook": "h"}])))
        t = self.state["titles"]
        self.assertIn("invalid", t["a"])
        self.assertIn("title", t["b"])
        self.assertIn("invalid", t["c"])

    def test_failure_sets_retry_and_is_respected(self):
        http = FakeHttp(http_error(503, "UNAVAILABLE"))
        lines = self.ensure(http)
        self.assertEqual(self.state["titles_retry_at"]["j"], autopost._iso(NOW + timedelta(minutes=60)))
        self.assertTrue(any("Gemini" in line for line in lines))
        n = len(http.reqs)
        self.ensure(http)
        self.assertEqual(len(http.reqs), n)

    def test_no_key_or_disabled_does_nothing(self):
        http = FakeHttp(reply([]))
        (self.home / "gemini_key.txt").unlink()
        self.assertEqual(self.ensure(http), [])
        (self.home / "gemini_key.txt").write_text("k")
        self.config["gemini_enabled"] = False
        self.ensure(http)
        self.assertEqual(http.reqs, [])

    def test_budget_stops_new_requests_without_backoff(self):
        self.write_job("k", [self.clip("d", 300, 340, 40)])
        self.words("d")
        http = FakeHttp(reply([{"id": c, "title": f"Title {c}", "hook": "h"} for c in "abcd"]))
        ticks = iter([0, 0, 200, 200, 200])  # the second job starts after the budget is spent
        lines = autopost.ensure_titles(self.state, self.config, self.data, self.home, NOW,
                                       fake_gemini(http), budget=150, clock=lambda: next(ticks))
        self.assertEqual(len(http.reqs), 1)
        self.assertIn("a", self.state["titles"])
        self.assertNotIn("d", self.state["titles"])
        self.assertNotIn("k", self.state["titles_retry_at"])
        self.assertTrue(any("budget" in line for line in lines))

    def test_already_titled_job_makes_no_request(self):
        for c in "abc":
            self.state["titles"][c] = {"title": c, "hook": "h", "model": "m"}
        http = FakeHttp(reply([]))
        self.ensure(http)
        self.assertEqual(http.reqs, [])


class CandidateIntegrationTests(GeminiBase):
    def setUp(self):
        super().setUp()
        self.write_job("j", [self.clip("a", 0, 40, 70, title="Activity highlight 1", hook="")])

    def cands_g(self):
        return autopost.candidates(self.state, self.config, self.data, self.home)

    def test_pending_clip_waits_unskipped(self):
        self.assertEqual(self.cands_g(), ([], {}))

    def test_title_is_used_and_invalid_is_skipped(self):
        self.state["titles"]["a"] = {"title": "Gemini title", "hook": "Gemini hook", "model": "m"}
        ok, _ = self.cands_g()
        self.assertEqual((ok[0].title, ok[0].hook), ("Gemini title", "Gemini hook"))
        self.state["titles"]["a"] = {"invalid": "too long"}
        self.assertEqual(self.cands_g(), ([], {"a": "no good title from Gemini: too long"}))

    def test_no_key_keeps_old_behaviour(self):
        (self.home / "gemini_key.txt").unlink()
        self.assertEqual(self.cands_g()[1], {"a": "no AI title/hook"})

    def test_pending_clip_is_kept_from_clean(self):
        self.assertIn("a.mp4", autopost.files_to_keep(self.state, self.config, self.data, self.home))


class RunTests(GeminiBase):
    def test_gemini_failure_still_posts_titled_clips(self):
        self.write_job("j", [self.clip("a", 0, 40, 70), self.clip("b", 100, 140, 60)])
        self.words("b")
        self.state["titles"]["a"] = {"title": "Titled A", "hook": "H", "model": "m"}
        autopost.save_state(self.state, self.home)
        yt = FakeYouTube()
        down = fake_gemini(error=G.GeminiError("down", transient=True))
        log = autopost.run(NOW, yt, FakeInstagram(connected=False), self.home, self.data, gemini=down)
        state = autopost.load_state(self.home)
        self.assertEqual([u[0] for u in yt.uploads], ["a"])
        self.assertEqual(yt.uploads[0][1], "Titled A #Shorts")
        self.assertNotIn("b", state["skipped"])
        self.assertIn("j", state["titles_retry_at"])
        self.assertTrue(any("Gemini" in line for line in log))

    def test_preview_stores_titles_and_run_posts_them_without_new_request(self):
        self.write_job("j", [self.clip("a", 0, 40, 70)])
        self.words("a")
        autopost.save_state(self.state, self.home)
        http = FakeHttp(reply([{"id": "a", "title": "Previewed title", "hook": "Previewed hook"}]))
        text = autopost._cmd_preview("j", self.home, self.data, fake_gemini(http))
        self.assertIn("Previewed title", text)
        self.assertEqual(len(http.reqs), 1)
        yt = FakeYouTube()
        down = fake_gemini(error=AssertionError("run must not call Gemini again"))
        log = autopost.run(NOW, yt, FakeInstagram(connected=False), self.home, self.data, gemini=down)
        self.assertEqual(yt.uploads[0][1], "Previewed title #Shorts")
        self.assertFalse(any("failed" in line for line in log))

    def test_no_key_run_unchanged(self):
        (self.home / "gemini_key.txt").unlink()
        self.write_job("j", [self.clip("a", 0, 40, 70)])
        autopost.save_state(self.state, self.home)
        yt = FakeYouTube()
        autopost.run(NOW, yt, FakeInstagram(connected=False), self.home, self.data)
        self.assertEqual(yt.uploads[0][1], "Huge jump a #Shorts")

    def test_status_shows_gemini_and_waiting_count(self):
        self.write_job("j", [self.clip("a", 0, 40, 70)])
        text = autopost.status_text(self.state, self.home, NOW, self.data, self.config)
        self.assertIn("Gemini: connected; 1 clip waiting for titles", text)
        (self.home / "gemini_key.txt").unlink()
        self.assertIn("Gemini: NOT connected", autopost.status_text(self.state, self.home, NOW))


if __name__ == "__main__":
    unittest.main()
