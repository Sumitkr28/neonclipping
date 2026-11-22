import json
import subprocess
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import autopost
import autopost_bot
from tests.test_autopost import Base
from tests.test_autopost_run import FakeYouTube

UTC = timezone.utc
NOW = datetime(2026, 11, 22, 10, 0, tzinfo=UTC)
FUTURE = "2026-11-23T13:00:00Z"
PAST = "2026-11-21T13:00:00Z"
SECRET = "LAPTOP-SECRET-xyz"
TOKEN = "123456:FAKE-TELEGRAM-TOKEN"


class FakeYT:
    def __init__(self):
        self.calls = []

    def service(self, home):
        return "svc"

    def set_schedule(self, home, vid, at, svc=None):
        self.calls.append((vid, at))

    def upload(self, *a, **k):
        raise AssertionError("reschedule must not upload")


def post(**kw):
    return {"job": "j", "start": 0, "end": 30, "title": "T", "hook": "h", "viral": 70, **kw}


class Apply(Base):
    def apply(self, resp, yt=None):
        self.events, self.lines = [], []
        self.yt = yt or FakeYT()
        autopost.apply_sync_response(self.state, self.config, resp, NOW, self.yt, self.home,
                                     self.data, self.lines.append, self.events)

    def test_apply_published_records_instagram(self):
        self.state["posts"]["c1"] = post()
        self.state["ig_prepared"]["2026-11-22T13:00:00Z"] = {
            "clip": "c1", "container_id": "k1", "title": "T", "prepared_at": "x"}
        self.apply({"ig_results": [{"container_id": "k1", "clip": "c1", "status": "published",
                                    "slot_utc": "2026-11-22T13:00:00Z", "media_id": "m1",
                                    "permalink": "https://ig/p", "at": "2026-11-22T13:01:00Z"}]})
        self.assertEqual(self.state["posts"]["c1"]["instagram"],
                         {"media_id": "m1", "permalink": "https://ig/p",
                          "posted_at": "2026-11-22T13:01:00Z", "slot": "2026-11-22T13:00:00Z"})
        self.assertEqual(self.state["ig_prepared"], {})
        self.assertEqual(self.state["bot_acks"]["ig_results"], ["k1"])

    def test_apply_published_creates_missing_fallback_post(self):
        self.state["ig_prepared"]["s"] = {"clip": "c9", "container_id": "k9", "title": "Fall", "prepared_at": "x"}
        self.apply({"ig_results": [{"container_id": "k9", "clip": "c9", "status": "published",
                                    "slot_utc": "s", "media_id": "m", "permalink": "p", "at": "a"}]})
        self.assertEqual(self.state["posts"]["c9"]["instagram"]["slot"], "s")
        self.assertEqual(self.state["posts"]["c9"]["title"], "Fall")

    def test_apply_expired_hands_back_without_attempt(self):
        for i, status in enumerate(("expired", "missed", "failed")):
            k = f"k{i}"
            self.state["posts"]["c1"] = post()
            self.state["ig_prepared"]["s"] = {"clip": "c1", "container_id": k, "title": "T", "prepared_at": "x"}
            self.apply({"ig_results": [{"container_id": k, "clip": "c1", "status": status,
                                        "slot_utc": "s", "error": "e"}]})
            self.assertEqual(self.state["ig_prepared"], {}, status)
            self.assertNotIn("instagram", self.state["posts"]["c1"])
            self.assertNotIn("attempts", self.state)
            self.assertIn(k, self.state["bot_acks"]["ig_results"])

    def test_apply_skip_unschedules_youtube(self):
        self.state["posts"]["c1"] = post(youtube={"video_id": "v1", "publish_at": FUTURE, "uploaded_at": "x"})
        self.state["youtube_slots"][FUTURE] = "c1"
        self.state["ig_prepared"]["s"] = {"clip": "c1", "container_id": "k1", "title": "T", "prepared_at": "x"}
        self.apply({"commands": [{"id": "cmd1", "cmd": "skip", "args": ["c1"]}]})
        self.assertEqual(self.yt.calls, [("v1", None)])
        self.assertIn("c1", self.state["skipped"])
        self.assertEqual(self.state["ig_prepared"], {})
        self.assertEqual(self.state["bot_acks"]["commands"], ["cmd1"])
        self.assertEqual(self.events[0]["kind"], "command_result")

    def test_skip_published_video_is_not_touched(self):
        self.state["posts"]["c1"] = post(youtube={"video_id": "v1", "publish_at": PAST, "uploaded_at": "x"})
        self.apply({"commands": [{"id": "cmd1", "cmd": "skip", "args": ["c1"]}]})
        self.assertEqual(self.yt.calls, [])

    def test_approve_command(self):
        self.state["jobs"]["j"] = {"approved": False}
        self.config["review"] = True
        self.apply({"commands": [{"id": "a", "cmd": "approve", "args": ["j"]},
                                 {"id": "b", "cmd": "approve", "args": ["nope"]}]})
        self.assertTrue(self.state["jobs"]["j"]["approved"])
        self.assertEqual(self.state["bot_acks"]["commands"], ["a", "b"])
        self.assertEqual(len(self.events), 2)

    def test_command_already_applied_is_not_repeated(self):
        self.state["posts"]["c1"] = post(youtube={"video_id": "v1", "publish_at": FUTURE, "uploaded_at": "x"})
        self.state["bot_acks"] = {"commands": ["cmd1"], "ig_results": []}
        self.apply({"commands": [{"id": "cmd1", "cmd": "skip", "args": ["c1"]}]})
        self.assertEqual(self.yt.calls, [])
        self.assertEqual(self.state["bot_acks"]["commands"], ["cmd1"])

    def test_reschedule_uses_set_schedule_not_upload(self):
        self.state["posts"]["c1"] = post(youtube={"video_id": "v1", "publish_at": PAST, "uploaded_at": "x"})
        self.state["posts"]["c2"] = post(youtube={"video_id": "v2", "publish_at": FUTURE, "uploaded_at": "x"})
        self.state["youtube_slots"][PAST] = "c1"
        self.apply({"reschedule": [{"video_id": "v1", "clip": "c1"}, {"video_id": "v2", "clip": "c2"}]})
        self.assertEqual([c[0] for c in self.yt.calls], ["v1"])  # v2 already has a future slot
        at = self.yt.calls[0][1]
        self.assertGreater(at, NOW)
        new = autopost._iso(at)
        self.assertEqual(self.state["posts"]["c1"]["youtube"]["publish_at"], new)
        self.assertEqual(self.state["youtube_slots"][new], "c1")
        self.assertNotIn(PAST, self.state["youtube_slots"])
        # idempotent: the entry persists in the Worker until the snapshot shows it
        self.apply({"reschedule": [{"video_id": "v1", "clip": "c1"}]}, yt=self.yt)
        self.assertEqual(len(self.yt.calls), 1)

    def test_paused_and_held(self):
        held = [{"video_id": "v1", "clip": "c1", "publish_at": FUTURE}]
        self.apply({"paused": True, "held": held})
        self.assertTrue(self.state["bot_paused"])
        self.assertEqual(self.state["youtube_held"], held)
        self.apply({"paused": False, "held": []})
        self.assertFalse(self.state["bot_paused"])

    def test_add_command_spawns_detached(self):
        with mock.patch("autopost.subprocess.Popen") as popen:
            self.apply({"commands": [{"id": "a", "cmd": "add", "args": ["https://youtu.be/abc", "Bobby VanRiper"]},
                                     {"id": "b", "cmd": "add", "args": ["https://youtu.be/def"]},
                                     {"id": "c", "cmd": "add", "args": ["--evil"]}]})
        self.assertEqual(popen.call_count, 2)
        argv = popen.call_args_list[0].args[0]
        self.assertEqual(argv[2:], ["add", "https://youtu.be/abc", "--campaign", "Bobby VanRiper"])
        self.assertEqual(popen.call_args_list[1].args[0][2:], ["add", "https://youtu.be/def"])
        self.assertEqual(popen.call_args_list[0].kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(self.state["bot_acks"]["commands"], ["a", "b", "c"])
        self.assertIn("started", self.events[0]["text"].lower())


class Payload(Base):
    def test_payload_shape_matches_protocol(self):
        self.write_job("j", [self.clip("c1", 0, 30), self.clip("c2", 40, 70), self.clip("c3", 80, 110)])
        self.state["jobs"]["j"]["campaign"] = "Bobby VanRiper"
        self.config["campaigns"] = [{"name": "Bobby VanRiper", "rate_per_1k": 1.5, "min_views": 1500,
                                     "max_payout": 150, "platforms": ["youtube"]}]
        self.state["posts"]["c1"] = post(viral=74, youtube={"video_id": "v1", "publish_at": FUTURE,
                                                            "uploaded_at": "2026-11-22T09:00:00Z"})
        self.state["posts"]["c2"] = post(youtube={"video_id": "v2", "publish_at": PAST,
                                                  "uploaded_at": "2026-11-20T09:00:00Z"},
                                         instagram={"media_id": "m", "permalink": "https://ig/p",
                                                    "posted_at": "2026-11-21T13:00:00Z", "slot": "x"})
        self.state["posts"]["old"] = post(youtube={"video_id": "v0", "publish_at": "2026-09-01T00:00:00Z",
                                                   "uploaded_at": "2026-09-01T00:00:00Z"})
        self.state["skipped"]["c3"] = "below min score"
        self.state["ig_prepared"]["2026-11-22T13:00:00Z"] = {"clip": "c1", "container_id": "k1",
                                                             "title": "T", "prepared_at": "x"}
        self.state["bot_acks"] = {"commands": ["x"], "ig_results": ["y"]}
        self.state["last_run"] = "2026-11-22T09:50:00Z"
        ev = [{"kind": "added", "text": "hi"}]
        p = autopost.build_sync_payload(self.state, self.config, self.home, self.data, NOW, ev)
        self.assertEqual(set(p), {"now", "snapshot", "events", "ig_plan", "acks"})
        self.assertEqual(p["now"], "2026-11-22T10:00:00Z")
        self.assertEqual(p["events"], ev)
        self.assertEqual(p["acks"], {"commands": ["x"], "ig_results": ["y"]})
        self.assertEqual(p["ig_plan"], [{"slot_utc": "2026-11-22T13:00:00Z", "container_id": "k1",
                                         "clip": "c1", "title": "T"}])
        s = p["snapshot"]
        self.assertEqual(set(s), {"last_run", "paused", "youtube", "instagram", "gemini", "jobs",
                                  "scheduled", "fb_scheduled", "facebook", "posts", "campaigns", "disks"})
        self.assertEqual(set(s["youtube"]), {"connected", "paused_reason", "backlog_until"})
        self.assertEqual(s["youtube"]["backlog_until"], FUTURE)
        self.assertEqual(set(s["gemini"]), {"connected", "waiting"})
        self.assertEqual(s["campaigns"], self.config["campaigns"])
        self.assertEqual(s["scheduled"], [{"clip": "c1", "title": "T", "video_id": "v1", "publish_at": FUTURE}])
        self.assertEqual(sorted(x["clip"] for x in s["posts"]), ["c1", "c2"])  # last 30 days only
        c2 = next(x for x in s["posts"] if x["clip"] == "c2")
        self.assertEqual(c2, {"clip": "c2", "job": "j", "title": "T", "viral": 70, "campaign": "Bobby VanRiper",
                              "youtube_id": "v2", "youtube_at": PAST, "instagram_id": "m",
                              "instagram_link": "https://ig/p", "instagram_at": "2026-11-21T13:00:00Z",
                              "facebook_id": "", "facebook_at": ""})
        job = s["jobs"][0]
        self.assertEqual(set(job), {"job", "title", "channel", "approved", "campaign", "clips"})
        self.assertEqual(job["campaign"], "Bobby VanRiper")
        states = {c["clip"]: c["state"] for c in job["clips"]}
        self.assertEqual(states, {"c1": "scheduled", "c2": "posted", "c3": "skipped", "old": "posted"})
        self.assertEqual(set(job["clips"][0]), {"clip", "title", "viral", "state", "reason"})
        json.dumps(p)


class SyncClient(Base):
    def test_sync_error_hides_secret(self):
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "bot.json").write_text(json.dumps({"worker_url": "https://w.workers.dev", "secret": SECRET}))
        seen = {}

        def http(req):
            seen["h"] = dict(req.header_items())
            seen["url"] = req.full_url
            raise OSError(f"boom while sending {SECRET}")
        with self.assertRaises(autopost_bot.BotError) as cm:
            autopost_bot.sync(self.home, {"a": 1}, http=http)
        self.assertNotIn(SECRET, str(cm.exception))
        self.assertTrue(cm.exception.transient)
        self.assertEqual(seen["url"], "https://w.workers.dev/sync")
        self.assertEqual(seen["h"]["X-autopost-secret"], SECRET)

        def http401(req):
            raise urllib.error.HTTPError(req.full_url, 401, "no", {}, None)
        with self.assertRaises(autopost_bot.BotError) as cm:
            autopost_bot.sync(self.home, {}, http=http401)
        self.assertFalse(cm.exception.transient)
        self.assertNotIn(SECRET, str(cm.exception))

    def test_sync_ok_and_missing_config(self):
        with self.assertRaises(autopost_bot.BotError):
            autopost_bot.sync(self.home, {})
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "bot.json").write_text(json.dumps({"worker_url": "https://w/", "secret": "s"}))
        self.assertEqual(autopost_bot.sync(self.home, {}, http=lambda r: b'{"commands": []}'), {"commands": []})


class BotRun(Base):
    def test_bot_failure_does_not_stop_posting_and_keeps_events(self):
        self.write_job("j", [self.clip("c1", 0, 30)])
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "bot.json").write_text(json.dumps({"worker_url": "https://w", "secret": "s"}))
        (self.home / "config.json").write_text(json.dumps({"instagram_enabled": False}))
        autopost.save_state(self.state, self.home)

        class DownBot:
            def sync(self, home, payload, http=None):
                raise autopost_bot.BotError("bot network error: OSError", transient=True)
        yt = FakeYouTube()
        lines = autopost.run(NOW, youtube=yt, home=self.home, data=self.data, bot=DownBot())
        self.assertEqual(len(yt.uploads), 1)  # posting went ahead
        self.assertTrue(any("Bot sync failed" in l for l in lines))
        state = autopost.load_state(self.home)
        self.assertIn("scheduled", [e["kind"] for e in state["bot_events"]])
        # next run: the bot is back, gets the kept events once, then they are cleared
        got = {}

        class UpBot:
            def sync(self, home, payload, http=None):
                got.update(payload)
                return {"commands": [], "ig_results": [], "paused": False, "held": [], "reschedule": []}
        autopost.run(NOW + timedelta(minutes=15), youtube=yt, home=self.home, data=self.data, bot=UpBot())
        self.assertIn("scheduled", [e["kind"] for e in got["events"]])
        self.assertEqual(autopost.load_state(self.home)["bot_events"], [])

    def test_no_bot_configured_means_no_sync(self):
        class Boom:
            def sync(self, *a, **k):
                raise AssertionError("must not sync")
        autopost.save_state(self.state, self.home)
        autopost.run(NOW, youtube=FakeYouTube(), home=self.home, data=self.data, bot=Boom())

    def test_clips_ready_once_for_unapproved_job(self):
        self.write_job("j", [self.clip("c1", 0, 30)], approve=False)
        self.state["jobs"]["j"] = {"url": "u", "title": "T", "channel": "c", "approved": False}
        ev = []
        autopost._clips_ready_events(self.state, self.config, self.data, self.home, ev)
        autopost._clips_ready_events(self.state, self.config, self.data, self.home, ev)
        self.assertEqual([e["kind"] for e in ev], ["clips_ready"])


class Connect(Base):
    WHOAMI_OK = "Getting User settings...\n You are logged in with an OAuth Token, associated with the email x@y.z."
    KV_OUT = ('Creating namespace with title "snipx-bot-AUTOPOST"\nSuccess!\n'
              'Add the following to your configuration file in your kv_namespaces array:\n'
              '{\n  "kv_namespaces": [\n    {\n      "binding": "AUTOPOST",\n'
              '      "id": "0123456789abcdef0123456789abcdef"\n    }\n  ]\n}')
    DEPLOY_OUT = ("Total Upload: 20.1 KiB\nUploaded snipx-bot (3.1 sec)\n"
                  "Deployed snipx-bot triggers (1.2 sec)\n  https://snipx-bot.some-acct.workers.dev\n"
                  "  schedule: */5 * * * *\nCurrent Version ID: abc")

    def setUp(self):
        super().setUp()
        self.root = self.data / "root"
        (self.root / "bot").mkdir(parents=True)
        (self.root / "bot" / "wrangler.template.toml").write_text(
            'name = "snipx-bot"\n[[kv_namespaces]]\nbinding = "KV"\nid = "__KV_ID__"\n')
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "telegram_token.txt").write_text(TOKEN + "\n")
        (self.home / "gemini_key.txt").write_text("GEM-KEY\n")
        (self.home / "instagram.json").write_text(json.dumps({"access_token": "IGTOK", "user_id": "42"}))
        (self.home / "youtube_token.json").write_text(json.dumps({"refresh_token": "YTREF"}))
        (self.home / "client_secret.json").write_text(
            json.dumps({"installed": {"client_id": "YTID", "client_secret": "YTSEC"}}))
        self.calls, self.said, self.tg = [], [], []
        self.whoami = self.WHOAMI_OK

    def run_cmd(self, argv, **kw):
        self.calls.append((list(argv), kw))
        out = ""
        if "whoami" in argv:
            out = self.whoami
        elif "create" in argv:
            out = self.KV_OUT
        elif "deploy" in argv:
            out = self.DEPLOY_OUT
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    def http(self, req):
        body = json.loads(req.data) if req.data else None
        self.tg.append((req.full_url.rsplit("/", 1)[1], body))
        return json.dumps({"ok": True, "result": {"username": "SnipXClipsBot"}}).encode()

    def go(self):
        return autopost.connect_telegram(self.home, self.root, run_cmd=self.run_cmd,
                                         http=self.http, say=self.said.append)

    def test_connect_telegram_command_sequence(self):
        self.assertEqual(self.go(), 0)
        skip = ("npx", "npx.cmd", "npm", "npm.cmd", "wrangler")
        subs = [[a for a in argv if a not in skip][:2] for argv, _ in self.calls]
        self.assertEqual(subs, [["install", "--cache"], ["whoami"], ["kv", "namespace"],
                                ["deploy", "--config"], ["secret", "bulk"]])
        self.assertEqual([m for m, _ in self.tg], ["getMe", "setWebhook"])
        deploy = next(a for a, _ in self.calls if "deploy" in a)
        self.assertEqual(deploy[-2:], ["--config", "wrangler.generated.toml"])
        self.assertTrue(all(Path(kw["cwd"]) == self.root / "bot" for _, kw in self.calls))
        gen = (self.root / "bot" / "wrangler.generated.toml").read_text()
        self.assertIn("0123456789abcdef0123456789abcdef", gen)
        self.assertNotIn("__KV_ID__", gen)
        cfg = json.loads((self.home / "bot.json").read_text())
        self.assertEqual(cfg["worker_url"], "https://snipx-bot.some-acct.workers.dev")
        self.assertEqual(cfg["kv_id"], "0123456789abcdef0123456789abcdef")
        self.assertGreaterEqual(len(cfg["secret"]), 32)
        # secrets travel by stdin only
        bulk_kw = next(k for a, k in self.calls if "bulk" in a)
        pushed = json.loads(bulk_kw["input"])
        self.assertEqual(set(pushed), {"TELEGRAM_TOKEN", "WEBHOOK_SECRET", "LAPTOP_SECRET", "PAIR_CODE",
                                       "IG_TOKEN", "IG_USER_ID", "YT_CLIENT_ID", "YT_CLIENT_SECRET",
                                       "YT_REFRESH_TOKEN", "GEMINI_KEY"})
        self.assertEqual(pushed["LAPTOP_SECRET"], cfg["secret"])
        self.assertRegex(pushed["PAIR_CODE"], r"^\d{6}$")
        everything = json.dumps([a for a, _ in self.calls])
        for v in pushed.values():
            self.assertNotIn(v, everything)
        hook = dict(self.tg)["setWebhook"]
        self.assertEqual(hook["url"], "https://snipx-bot.some-acct.workers.dev/telegram")
        self.assertEqual(hook["secret_token"], pushed["WEBHOOK_SECRET"])
        self.assertEqual(hook["allowed_updates"], ["message"])
        said = "\n".join(self.said)
        self.assertIn(f"/start {pushed['PAIR_CODE']}", said)
        self.assertIn("@SnipXClipsBot", said)
        self.assertNotIn(TOKEN, said)

    def test_connect_skips_kv_create_and_logs_in_when_needed(self):
        (self.home / "bot.json").write_text(json.dumps({"worker_url": "x", "secret": "s", "kv_id": "f" * 32}))
        self.whoami = "You are not authenticated. Please run `wrangler login`."
        self.assertEqual(self.go(), 0)
        flat = [" ".join(a) for a, _ in self.calls]
        self.assertTrue(any("login" in f for f in flat))
        self.assertFalse(any("namespace" in f for f in flat))
        self.assertIn("f" * 32, (self.root / "bot" / "wrangler.generated.toml").read_text())

    def test_bad_token_stops_before_anything_runs(self):
        def bad(req):
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, None)
        rc = autopost.connect_telegram(self.home, self.root, run_cmd=self.run_cmd, http=bad,
                                       say=self.said.append)
        self.assertEqual(rc, 1)
        self.assertEqual(self.calls, [])
        self.assertNotIn(TOKEN, "\n".join(self.said))

    def test_failed_step_returns_1_without_leaking(self):
        def rc(argv, **kw):
            return subprocess.CompletedProcess(argv, 1, stdout=TOKEN, stderr=TOKEN)
        r = autopost.connect_telegram(self.home, self.root, run_cmd=rc, http=self.http, say=self.said.append)
        self.assertEqual(r, 1)
        self.assertNotIn(TOKEN, "\n".join(self.said))
        self.assertFalse(autopost.bot_configured(self.home))

    def test_every_npm_npx_call_gets_drive_local_env(self):
        self.go()
        self.assertGreaterEqual(len(self.calls), 5)
        for argv, kw in self.calls:
            env = kw["env"]
            self.assertEqual(env["NPM_CONFIG_CACHE"], str(self.root / "bot" / ".npm-cache"))
            self.assertEqual(env["XDG_CONFIG_HOME"], str(self.home / "wrangler-home"))
            self.assertEqual(env["WRANGLER_LOG_PATH"], str(self.home / "wrangler-logs"))
            self.assertEqual(env["WRANGLER_SEND_METRICS"], "false")
            for secret in ("GEM-KEY", "IGTOK", "YTREF", TOKEN):
                self.assertNotIn(secret, env.values())
        self.calls.clear()
        autopost.push_bot_secrets(self.home, self.root, self.run_cmd)
        self.assertEqual(self.calls[0][1]["env"]["WRANGLER_SEND_METRICS"], "false")

    def test_kv_created_deploy_failed_rerun_reuses_kv_and_completes(self):
        fail = {"deploy": True}
        orig = self.run_cmd

        def rc(argv, **kw):
            if "deploy" in argv and fail["deploy"]:
                self.calls.append((list(argv), kw))
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom")
            return orig(argv, **kw)
        self.run_cmd = rc
        self.assertEqual(self.go(), 1)
        saved = json.loads((self.home / "bot.json").read_text())
        self.assertEqual(saved["kv_id"], "0123456789abcdef0123456789abcdef")
        self.assertFalse(autopost.bot_configured(self.home))  # half set up: not "connected"
        fail["deploy"] = False
        self.calls.clear()
        self.assertEqual(self.go(), 0)
        self.assertFalse(any("namespace" in a for argv, _ in self.calls for a in argv))
        self.assertTrue(autopost.bot_configured(self.home))

    def test_kv_already_exists_falls_back_to_list(self):
        orig = self.run_cmd

        def rc(argv, **kw):
            if "create" in argv:
                self.calls.append((list(argv), kw))
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="A namespace with this account ID and title \"snipx-bot-AUTOPOST\" already exists. [code: 10014]")
            if "list" in argv:
                self.calls.append((list(argv), kw))
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps([
                    {"id": "a" * 32, "title": "other"}, {"id": "b" * 32, "title": "snipx-bot-AUTOPOST"}]), stderr="")
            return orig(argv, **kw)
        self.run_cmd = rc
        self.assertEqual(self.go(), 0)
        self.assertEqual(json.loads((self.home / "bot.json").read_text())["kv_id"], "b" * 32)
        self.assertIn("b" * 32, (self.root / "bot" / "wrangler.generated.toml").read_text())

    def test_failure_after_bulk_keeps_same_laptop_secret_on_rerun(self):
        def bad(req):
            if req.full_url.endswith("setWebhook"):
                raise urllib.error.HTTPError(req.full_url, 500, "x", {}, None)
            return self.http(req)
        self.assertEqual(autopost.connect_telegram(self.home, self.root, run_cmd=self.run_cmd, http=bad,
                                                   say=self.said.append), 1)
        first = json.loads((self.home / "bot.json").read_text())
        pushed1 = json.loads(next(k for a, k in self.calls if "bulk" in a)["input"])
        self.assertEqual(first["secret"], pushed1["LAPTOP_SECRET"])  # bot.json matches the Worker
        self.assertTrue(autopost.bot_configured(self.home))
        self.calls.clear()
        self.assertEqual(self.go(), 0)
        pushed2 = json.loads(next(k for a, k in self.calls if "bulk" in a)["input"])
        self.assertEqual(pushed2["LAPTOP_SECRET"], pushed1["LAPTOP_SECRET"])
        self.assertEqual(pushed2["WEBHOOK_SECRET"], pushed1["WEBHOOK_SECRET"])
        self.assertEqual(json.loads((self.home / "bot.json").read_text())["secret"], pushed1["LAPTOP_SECRET"])

    def test_bot_configured_false_for_half_set_up(self):
        self.assertFalse(autopost.bot_configured(self.home))
        for cfg in ({}, {"kv_id": "x"}, {"worker_url": "https://w"}, {"secret": "s"}):
            (self.home / "bot.json").write_text(json.dumps(cfg))
            self.assertFalse(autopost.bot_configured(self.home), cfg)
        (self.home / "bot.json").write_text("not json")
        self.assertFalse(autopost.bot_configured(self.home))
        (self.home / "bot.json").write_text(json.dumps({"worker_url": "https://w", "secret": "s"}))
        self.assertTrue(autopost.bot_configured(self.home))

    def test_push_bot_secrets_repushes_without_pair_code(self):
        self.go()
        self.calls.clear()
        autopost.push_bot_secrets(self.home, self.root, self.run_cmd)
        self.assertEqual(len(self.calls), 1)
        pushed = json.loads(self.calls[0][1]["input"])
        self.assertNotIn("PAIR_CODE", pushed)
        self.assertEqual(pushed["IG_TOKEN"], "IGTOK")
        self.assertIn("LAPTOP_SECRET", pushed)


class StatusAndCli(Base):
    def test_status_shows_bot(self):
        self.home.mkdir(parents=True, exist_ok=True)
        self.assertIn("Telegram bot: NOT connected", autopost.status_text(self.state, self.home, now=NOW))
        (self.home / "bot.json").write_text(json.dumps({"worker_url": "https://w", "secret": "s"}))
        self.assertIn("Telegram bot: connected", autopost.status_text(self.state, self.home, now=NOW))
        self.state["bot_paused"] = True
        self.state["youtube_held"] = [{"video_id": "v1", "clip": "c1", "publish_at": FUTURE}]
        self.state["posts"]["c1"] = post(youtube={"video_id": "v1", "publish_at": FUTURE, "uploaded_at": "x"})
        t = autopost.status_text(self.state, self.home, now=NOW)
        self.assertIn("PAUSED", t.split("Telegram bot:")[1].splitlines()[0])
        self.assertIn("held", t)
        self.assertIn("private", t)

    def test_cli_campaign_flag(self):
        with mock.patch("autopost._cmd_add") as add:
            self.assertEqual(autopost.main(["add", "https://youtu.be/x", "--campaign", "Bobby VanRiper"]), 0)
        add.assert_called_once_with("https://youtu.be/x", "Bobby VanRiper")
        with mock.patch("autopost._cmd_add") as add:
            autopost.main(["add", "https://youtu.be/x"])
        add.assert_called_once_with("https://youtu.be/x", "")


if __name__ == "__main__":
    unittest.main()
