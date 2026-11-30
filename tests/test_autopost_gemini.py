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
        self.assertEqual((out, model), ({"a": {"title": "T", "hook": "H", "description": "",
                                               "thumb": "", "extra_hashtags": []}}, "gemini-4-hydrogen"))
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
            (self.home / "gemini_busy.json").unlink(missing_ok=True)
            http = FakeHttp(first, reply([{"id": "a", "title": "T", "hook": "H"}]))
            _, model = G.write_titles(self.home, "V", [("a", "t")], G.MODELS_DEFAULT, http)
            self.assertEqual(model, "gemini-3.8-flash")
            self.assertEqual(len(http.reqs), 2)

    def test_an_overloaded_model_is_skipped_for_a_while(self):
        """29 Nov: the big models answered 503/timeouts for hours; every request waited on them first."""
        ok = lambda: reply([{"id": "a", "title": "T", "hook": "H"}])
        G.write_titles(self.home, "V", [("a", "t")], G.MODELS_DEFAULT, FakeHttp(http_error(503, "UNAVAILABLE"), ok()))
        http = FakeHttp(ok())
        _, model = G.write_titles(self.home, "V", [("a", "t")], G.MODELS_DEFAULT, http)
        self.assertEqual((model, len(http.reqs)), ("gemini-3.8-flash", 1))  # straight to the one that works
        busy = {m: 9e12 for m in G.MODELS_DEFAULT}  # every model overloaded: all are tried anyway
        (self.home / "gemini_busy.json").write_text(json.dumps(busy))
        _, model = G.write_titles(self.home, "V", [("a", "t")], G.MODELS_DEFAULT, FakeHttp(ok()))
        self.assertEqual(model, G.MODELS_DEFAULT[0])

    def test_bare_list_reply_parses_and_junk_falls_through(self):
        items = [{"id": "a", "title": "T", "hook": "H"}]
        bare = json.dumps({"candidates": [{"content": {"parts": [{"text": json.dumps(items)}]}}]}).encode()
        out, model = G.write_titles(self.home, "V", [("a", "t")], G.MODELS_DEFAULT, FakeHttp(bare))
        self.assertEqual((out, model), ({"a": {"title": "T", "hook": "H", "description": "",
                                               "thumb": "", "extra_hashtags": []}}, "gemini-4-hydrogen"))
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
            {"id": "a", "title": "GTA 6 He <jumps> off!", "hook": "Watch <this>",
             "description": "Would you? Tell me <below>", "extra_hashtags": ["#GTAVI", "funny", "notinpool"]},
            {"id": "b", "title": "Epic gaming moment!", "hook": "h"},
            {"id": "c", "title": "x" * 71, "hook": "h"}]))
        lines = self.ensure(http)
        t = self.state["titles"]
        self.assertEqual(t["a"], {"title": "GTA 6 He jumps off!", "hook": "Watch this",
                                  "model": "gemini-4-hydrogen", "description": "Would you? Tell me below",
                                  "tags": ["gtavi", "funny"], "thumb": ""})
        self.assertIn("invalid", t["b"])
        self.assertIn("invalid", t["c"])
        self.assertEqual(len(http.reqs), 1)
        self.assertTrue(lines)
        prompt = json.loads(http.reqs[0].data)["contents"][0]["parts"][0]["text"]
        self.assertIn("oh no he jumped", prompt)

    def test_duplicate_title_invalid_and_missing_result_retried(self):
        self.state["posts"]["old"] = {"title": "GTA 6 Same Title"}
        self.ensure(FakeHttp(reply([{"id": "a", "title": "GTA 6 same title", "hook": "h"},
                                    {"id": "b", "title": "Fresh", "hook": "h", "description": "d?"}])))
        t = self.state["titles"]
        self.assertIn("invalid", t["a"])
        self.assertIn("title", t["b"])
        self.assertNotIn("c", t)  # left out by Gemini: asked again next run, never skipped for it

    def test_failure_sets_retry_and_is_respected(self):
        http = FakeHttp(http_error(503, "UNAVAILABLE"))
        lines = self.ensure(http)
        self.assertEqual(self.state["titles_retry_at"]["j"], autopost._iso(NOW + autopost.TITLES_RETRY))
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
        self.assertEqual(yt.uploads[0][1], "Titled A #gta6 #gamingclips")
        self.assertNotIn("b", state["skipped"])
        self.assertIn("j", state["titles_retry_at"])
        self.assertTrue(any("Gemini" in line for line in log))

    def test_preview_stores_titles_and_run_posts_them_without_new_request(self):
        self.write_job("j", [self.clip("a", 0, 40, 70)])
        self.words("a")
        autopost.save_state(self.state, self.home)
        http = FakeHttp(reply([{"id": "a", "title": "GTA 6 Previewed title", "hook": "Previewed hook", "description": "Thoughts?"}]))
        text = autopost._cmd_preview("j", self.home, self.data, fake_gemini(http))
        self.assertIn("GTA 6 Previewed title", text)
        self.assertEqual(len(http.reqs), 1)
        yt = FakeYouTube()
        down = fake_gemini(error=AssertionError("run must not call Gemini again"))
        log = autopost.run(NOW, yt, FakeInstagram(connected=False), self.home, self.data, gemini=down)
        self.assertEqual(yt.uploads[0][1], "GTA 6 Previewed title #gta6 #gamingclips")
        self.assertFalse(any("failed" in line for line in log))

    def test_no_key_run_unchanged(self):
        (self.home / "gemini_key.txt").unlink()
        self.write_job("j", [self.clip("a", 0, 40, 70)])
        autopost.save_state(self.state, self.home)
        yt = FakeYouTube()
        autopost.run(NOW, yt, FakeInstagram(connected=False), self.home, self.data)
        self.assertEqual(yt.uploads[0][1], "Huge jump a #gta6 #gamingclips")

    def test_status_shows_gemini_and_waiting_count(self):
        self.write_job("j", [self.clip("a", 0, 40, 70)])
        text = autopost.status_text(self.state, self.home, NOW, self.data, self.config)
        self.assertIn("Gemini: connected; 1 clip waiting for titles", text)
        (self.home / "gemini_key.txt").unlink()
        self.assertIn("Gemini: NOT connected", autopost.status_text(self.state, self.home, NOW))


class ViralTitleTests(GeminiBase):
    def one(self, title, **extra):
        self.write_job("j", [self.clip("a", 0, 40, 70)])
        self.words("a")
        self.state["titles"].clear()
        http = FakeHttp(reply([{"id": "a", "title": title, "hook": "h", **{"description": "Would you?", **extra}}]))
        self.ensure(http)
        return self.state["titles"]["a"], http

    def test_title_must_contain_topic_or_gets_prefix(self):
        t, http = self.one("Driving Was Way Too Close!")
        self.assertEqual(t["title"], "GTA 6: Driving Was Way Too Close!")
        t, _ = self.one("GTA6 Airport Sneak Goes Wrong")  # already says the topic, spacing aside
        self.assertEqual(t["title"], "GTA6 Airport Sneak Goes Wrong")
        prompt = json.loads(http.reqs[0].data)["contents"][0]["parts"][0]["text"]
        self.assertIn("'GTA 6'", prompt)
        self.assertIn("#gtavi", prompt)  # the pool comes from config

    def test_title_over_45_after_prefix_invalid(self):
        t, _ = self.one("x" * 40)  # 40 + "GTA 6: " is 47
        self.assertIn("invalid", t)
        t, _ = self.one("GTA 6 " + "y" * 40)  # has the topic but is 46 long
        self.assertIn("invalid", t)

    def test_generic_titles_rejected_even_with_topic(self):
        for bad in ["GTA 6 Epic gaming moment", "GTA 6: Watch till the end", "GTA 6 You won't believe this",
                    "GTA6 - Epic Gaming Moment!", "Epic gaming moment", "GTA 6: \U0001F62D", "GTA 6", "!!!",
                    "\U0001F62D", "GTA 6 !!!"]:
            t, _ = self.one(bad)
            self.assertIn("invalid", t, bad)
        t, _ = self.one("GTA 6 Epic gaming moment in the rain")  # only an exact generic title is rejected
        self.assertIn("title", t)

    def test_candidates_skip_generic_title_with_topic(self):
        self.write_job("j", [self.clip("a", 0, 40, 70)])
        self.state["titles"]["a"] = {"title": "GTA 6 Epic gaming moment", "hook": "h", "model": "m"}
        _, skipped = autopost.candidates(self.state, self.config, self.data, self.home)
        self.assertEqual(skipped, {"a": "no AI title/hook"})

    def test_at_most_one_emoji(self):
        t, _ = self.one("GTA 6 Close Call \U0001F62D")
        self.assertIn("title", t)
        t, _ = self.one("GTA 6 Close Call \U0001F62D\U0001F480")
        self.assertEqual(t, {"invalid": "more than one emoji"})
        t, _ = self.one("GTA 6 \U0001F525 Close \U0001F480")
        self.assertIn("invalid", t)

    def test_description_must_be_one_nonempty_line(self):
        t, _ = self.one("GTA 6 Fun", description="")
        self.assertIn("invalid", t)
        t, _ = self.one("GTA 6 Fun", description="  \n ")
        self.assertIn("invalid", t)
        t, _ = self.one("GTA 6 Fun", description="d" * 151)
        self.assertIn("invalid", t)
        t, _ = self.one("GTA 6 Fun", description="Line one.\n\nWould   you?  ")
        self.assertEqual(t["description"], "Line one. Would you?")
        self.write_job("j", [self.clip("a", 0, 40, 70)])
        self.state["titles"].clear()
        self.ensure(FakeHttp(reply([{"id": "a", "title": "GTA 6 Fun", "hook": "h"}])))  # key absent
        self.assertIn("invalid", self.state["titles"]["a"])

    def test_extra_hashtags_only_from_pool(self):
        t, _ = self.one("GTA 6 Fun", extra_hashtags=["electriccar", "#PS5", "ps5", "viral", "pov"])
        self.assertEqual(t["tags"], ["ps5", "pov"])  # #viral is generic: never picked (30 Nov)
        self.state["hashtag_pool"] = {"tags": ["electriccar"], "refreshed_at": "x"}
        t, _ = self.one("GTA 6 Fun", extra_hashtags=["electriccar", "ps5"])
        self.assertEqual(t["tags"], ["electriccar"])  # the state pool overrides the config pool

    def test_old_titles_still_work(self):
        self.write_job("j", [self.clip("a", 0, 40, 70)])
        self.state["titles"]["a"] = {"title": "Old title", "hook": "Old hook", "model": "m"}
        (c,), _ = autopost.candidates(self.state, self.config, self.data, self.home)
        self.assertEqual((c.title, c.hook, c.description, c.tags), ("Old title", "Old hook", "", ()))
        self.assertEqual(autopost.youtube_description(c, "Ch", self.config),
                         "Old hook\n\nCredit: Ch\n\n#gta6 #gta #shorts #gaming #ch")


if __name__ == "__main__":
    unittest.main()
