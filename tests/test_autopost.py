import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import autopost
from autopost import Clip

UTC = timezone.utc


def iso(dt):
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data = Path(self._tmp.name)
        self.home = self.data / "autopost"
        self.config = json.loads(json.dumps(autopost.DEFAULT_CONFIG))
        self.state = autopost.load_state(self.home)

    def clip(self, cid, start, end, viral=60, title=None,
             hook="He did not see this coming", ai=7):
        title = f"Huge jump {cid}" if title is None else title
        (self.data / f"{cid}.mp4").write_bytes(b"x")
        return {"file": cid, "start": start, "end": end, "viral": viral,
                "title": title, "hook": hook, "axes": {"ai": ai}, "error": None}

    def write_job(self, job, clips, status="done", approve=True):
        (self.data / f"{job}.state.json").write_text(json.dumps(
            {"id": job, "status": status, "clips": clips,
             "source": {"url": "https://youtu.be/x"}}))
        if approve:
            self.state["jobs"][job] = {"url": "https://youtu.be/x", "title": "T",
                                       "channel": "MrBeast Gaming", "added": "x",
                                       "approved": True, "layout": {}}

    def cands(self):
        return autopost.candidates(self.state, self.config, self.data)

    @staticmethod
    def mk(cid, start=0, end=30, viral=60, job="j"):
        return Clip(cid, job, "Huge jump", "hook", viral, start, end, True)


class CandidateTests(Base):
    def test_candidates_only_from_approved_jobs(self):
        self.write_job("j", [self.clip("a", 0, 30)], approve=False)
        self.assertEqual(self.cands(), ([], {}))

    def test_candidates_skip_without_ai_writing(self):
        self.write_job("j", [
            self.clip("a", 0, 30, title="Activity highlight 1"),
            self.clip("b", 100, 130, hook=""),
            self.clip("c", 200, 230, ai=None),
            self.clip("d", 300, 330)])
        ok, skipped = self.cands()
        self.assertEqual([c.id for c in ok], ["d"])
        self.assertEqual(skipped, {k: "no AI title/hook" for k in "abc"})

    def test_candidates_drop_overlaps_keep_higher_viral(self):
        self.write_job("j", [self.clip("a", 0, 40, 50), self.clip("b", 30, 70, 80),
                             self.clip("c", 100, 130, 40)])
        ok, _ = self.cands()
        self.assertEqual([c.id for c in ok], ["b", "c"])

    def test_candidates_skip_missing_file_and_unfinished_jobs(self):
        self.write_job("j", [self.clip("a", 0, 30)])
        (self.data / "a.mp4").unlink()
        ok, skipped = self.cands()
        self.assertEqual((ok, skipped), ([], {"a": "file missing"}))
        for status in ("running", "error"):
            self.write_job("j", [self.clip("a", 0, 30)], status=status)
            self.assertEqual(self.cands(), ([], {}))

    def test_candidates_respect_min_score_posted_and_overlap_with_posted(self):
        self.write_job("j", [
            self.clip("low", 0, 30, viral=10), self.clip("posted", 100, 130),
            self.clip("sk", 200, 230), self.clip("ov", 120, 150),
            self.clip("fine", 300, 330)])
        self.config["min_score"] = 20
        self.state["posts"]["posted"] = {"job": "j", "start": 100, "end": 130}
        self.state["skipped"]["sk"] = "whatever"
        ok, skipped = self.cands()
        self.assertEqual([c.id for c in ok], ["fine"])
        self.assertEqual(skipped, {"low": "below min score"})

    def test_missing_job_file_is_no_clips(self):
        self.assertEqual(autopost.job_clips("nope", self.data), [])


class CaptionFormatTests(Base):
    def vc(self, **kw):
        return Clip("a", "j", "GTA 6 Driving Was Way Too Close! 😭", "He clips the wall at full speed",
                    1, 0, 1, True, description="Would you drive it like this?", tags=kw.get("tags", ("gtavi", "funny")))

    def test_youtube_and_social_text_formats(self):
        c = self.vc()
        self.assertEqual(autopost.youtube_title(c), "GTA 6 Driving Was Way Too Close! 😭 #gamingclips")
        self.assertEqual(
            autopost.youtube_description(c, "MrBeast Gaming", self.config),
            "He clips the wall at full speed\nWould you drive it like this?\n\nCredit: MrBeast Gaming\n\n"
            "#gta6 #gta #shorts #gaming #gtavi #funny #mrbeastgaming")
        self.assertEqual(
            autopost.instagram_caption(c, "MrBeast Gaming", self.config),
            "GTA 6 Driving Was Way Too Close! 😭\nHe clips the wall at full speed\nWould you drive it like this?"
            "\n\nCredit: MrBeast Gaming\n\n#gta6 #gta #reels #gaming #gtavi #funny #mrbeastgaming")

    def test_creator_tag_from_channel(self):
        self.assertEqual(autopost.creator_tag("MrBeast Gaming!"), "mrbeastgaming")
        self.assertEqual(autopost.creator_tag("  "), "")
        tags = autopost.hashtags(self.vc(), "Nick's 3D-Games", self.config, False)
        self.assertIn("nicks3dgames", tags)
        self.assertNotIn("", autopost.hashtags(self.vc(), "", self.config, False))

    def test_hashtag_order_and_dedupe_and_cap(self):
        self.config["campaigns"] = [{"name": "Camp", "hashtags": ["#Ad", "GTA6", "Sponsor"]}]
        c = self.vc(tags=("Gaming", "funny"))  # "gaming" duplicates a core tag
        self.assertEqual(autopost.hashtags(c, "Gaming", self.config, False, "Camp"),
                         ["gta6", "gta", "shorts", "gaming", "funny", "ad", "sponsor"])
        self.assertEqual(autopost.hashtags(c, "x", self.config, True, "Missing")[-1], "x")

    def test_campaign_tags_never_dropped_by_cap(self):
        c = self.vc(tags=("gtavi", "funny"))
        self.config["campaigns"] = [{"name": "C", "hashtags": ["dasgasdom3", "#Req2", "req3"]}]
        got = autopost.hashtags(c, "Chan", self.config, False, "C")  # 4 core + 2 + creator + 3 = 10
        self.assertEqual(got, ["gta6", "gta", "shorts", "gaming", "gtavi", "funny", "chan", "dasgasdom3", "req2", "req3"])
        self.config["campaigns"][0]["hashtags"] += ["req4", "req5"]  # 12 -> the cap trims creator and a pick
        got = autopost.hashtags(c, "Chan", self.config, True, "C")
        self.assertEqual(len(got), 10)
        self.assertTrue({"dasgasdom3", "req2", "req3", "req4", "req5", "gta6", "reels"} <= set(got))
        self.assertNotIn("chan", got)
        self.config["campaigns"][0]["hashtags"] = [f"c{i}" for i in range(14)]  # more than the cap: all stay
        got = autopost.hashtags(c, "Chan", self.config, True, "C")
        self.assertTrue({f"c{i}" for i in range(14)} <= set(got) and {"gta6", "reels"} <= set(got))

    def test_tags_sanitised(self):
        self.assertEqual([autopost.clean_tag(t) for t in ["#Ab1", "123", "a-b", "", "a b", "#", "éa", "x"]],
                         ["ab1", "", "", "", "", "", "", "x"])
        self.config["campaigns"] = [{"name": "C", "hashtags": ["#ok", "2024", "bad!", "a_b"]}]
        self.assertEqual(autopost.campaign_tags(self.config, "C"), ["ok"])
        self.assertEqual(autopost.creator_tag("2024 !!"), "")

    def test_instagram_limit_keeps_hashtags(self):
        c = Clip("a", "j", "t", "h" * 3000, 1, 0, 1, True, description="d")
        cap = autopost.instagram_caption(c, "Ch", self.config)
        self.assertLessEqual(len(cap), 2200)
        self.assertTrue(cap.endswith("#ch"))

    def test_youtube_title_limit(self):
        c = Clip("a", "j", "x" * 150, "h", 1, 0, 1, True)
        t = autopost.youtube_title(c)
        self.assertTrue(len(t) <= 100 and t.endswith(" #gamingclips"))
        self.assertEqual(autopost.youtube_title(self.mk("a")), "Huge jump #gamingclips")
        self.assertEqual(autopost.youtube_title(self.mk("a"), "GTA 6"), "Huge jump #gta6 #gamingclips")
        t = autopost.youtube_title(c, "GTA 6")
        self.assertTrue(len(t) <= 100 and t.endswith(" #gta6 #gamingclips"))


class ScheduleTests(Base):
    def test_slots_utc_handles_dst(self):
        self.assertEqual(autopost.slots_utc(date(2026, 11, 21), ["08:00"]),
                         [datetime(2026, 11, 21, 13, 0, tzinfo=UTC)])
        self.assertEqual(autopost.slots_utc(date(2026, 7, 1), ["08:00"]),
                         [datetime(2026, 7, 1, 12, 0, tzinfo=UTC)])

    def test_et_date(self):
        self.assertEqual(autopost.et_date(datetime(2026, 11, 22, 2, 0, tzinfo=UTC)), "2026-11-21")

    def test_open_youtube_slots_window(self):
        now = datetime(2026, 11, 21, 12, 50, tzinfo=UTC)
        self.config["youtube_window_hours"] = 26
        want = [datetime(2026, 11, 21, 17, 0, tzinfo=UTC), datetime(2026, 11, 21, 20, 0, tzinfo=UTC),
                datetime(2026, 11, 21, 23, 0, tzinfo=UTC), datetime(2026, 11, 22, 2, 0, tzinfo=UTC),
                datetime(2026, 11, 22, 13, 0, tzinfo=UTC)]
        self.assertEqual(autopost.open_youtube_slots(self.state, self.config, now), want)
        self.state["youtube_slots"]["2026-11-21T17:00:00Z"] = "x"
        self.assertEqual(autopost.open_youtube_slots(self.state, self.config, now), want[1:])

    def test_open_youtube_slots_never_in_past(self):
        now = datetime(2026, 11, 21, 17, 0, tzinfo=UTC)
        for s in autopost.open_youtube_slots(self.state, self.config, now):
            self.assertGreater(s, now + timedelta(minutes=20))

    def test_plan_youtube_best_first_and_daily_cap(self):
        now = datetime(2026, 11, 21, 12, 50, tzinfo=UTC)
        clips = [self.mk(f"c{i}", viral=i) for i in range(7, 0, -1)]
        plan = autopost.plan_youtube(self.state, self.config, clips, now)
        self.assertEqual(len(plan), 6)
        self.assertEqual([c.id for _, c in plan], ["c7", "c6", "c5", "c4", "c3", "c2"])
        self.assertEqual([s for s, _ in plan], sorted(s for s, _ in plan))
        for i in range(3):
            self.state["posts"][f"u{i}"] = {"youtube": {
                "video_id": "v", "publish_at": "x",
                "uploaded_at": iso(now - timedelta(hours=1 + i))}}
        self.state["posts"]["old"] = {"youtube": {
            "video_id": "v", "publish_at": "x", "uploaded_at": iso(now - timedelta(hours=30))}}
        self.assertEqual(autopost.uploads_last_24h(self.state, now), 3)
        self.assertEqual(len(autopost.plan_youtube(self.state, self.config, clips, now)), 3)

    def test_youtube_window_48h_and_cap_6(self):
        now = datetime(2026, 11, 21, 12, 50, tzinfo=UTC)
        slots = autopost.open_youtube_slots(self.state, self.config, now)
        self.assertGreater(len(slots), 5)
        self.assertTrue(all(s <= now + timedelta(hours=48) for s in slots))
        self.assertEqual(self.config["uploads_per_24h"], 6)
        self.assertEqual((self.config["youtube_window_hours"], self.config["instagram_prepare_hours"],
                          self.config["campaigns"]), (48, 20, []))
        clips = [self.mk(f"c{i}", viral=i) for i in range(9, 0, -1)]
        for i in range(5):
            self.state["posts"][f"u{i}"] = {"youtube": {
                "video_id": "v", "publish_at": "x", "uploaded_at": iso(now - timedelta(hours=1 + i))}}
        self.assertEqual(len(autopost.plan_youtube(self.state, self.config, clips, now)), 1)

    def test_due_instagram_slot_grace_and_once(self):
        t = datetime(2026, 11, 21, 14, 0, tzinfo=UTC)
        self.assertEqual(autopost.due_instagram_slot(self.state, self.config, t),
                         datetime(2026, 11, 21, 13, 0, tzinfo=UTC))
        self.state["instagram_last_slot"] = "2026-11-21T13:00:00Z"
        self.assertIsNone(autopost.due_instagram_slot(self.state, self.config, t))
        self.state["instagram_last_slot"] = None
        self.assertIsNone(autopost.due_instagram_slot(
            self.state, self.config, datetime(2026, 11, 21, 16, 0, tzinfo=UTC)))


class KeepTests(Base):
    def test_files_to_keep(self):
        self.write_job("job", [self.clip("k", 0, 30)])
        self.state["posts"]["p"] = {"job": "job", "start": 100, "end": 130,
                                    "youtube": {"video_id": "v"}, "instagram": {"media_id": "m"}}
        self.state["posts"]["q"] = {"job": "job", "start": 200, "end": 230,
                                    "youtube": {"video_id": "v"}, "instagram": None}
        self.state["posts"]["y"] = {"job": "job", "start": 300, "end": 330,
                                    "youtube": None, "instagram": {"media_id": "m"}}
        keep = autopost.files_to_keep(self.state, self.config, self.data)
        self.assertTrue({"job.state.json", "k.mp4", "k.json"} <= keep)
        self.assertNotIn("p.mp4", keep)
        self.assertNotIn("q.mp4", keep)
        self.assertNotIn("y.mp4", keep)  # Instagram-only record: nothing is waiting for it
        self.state["instagram_queue"] = ["q"]
        self.assertIn("q.mp4", autopost.files_to_keep(self.state, self.config, self.data))


class KeepPreparedTests(Base):
    def test_keep_prepared_and_ig_eligible_files(self):
        now = datetime(2026, 11, 21, 15, 0, tzinfo=UTC)   # 10:00 ET
        yt = lambda at: {"video_id": "v", "publish_at": at}
        self.state["jobs"]["j"] = {}
        P = self.state["posts"]
        P["prep"] = {"job": "j", "start": 0, "end": 1, "youtube": yt("2026-11-20T12:00:00Z")}
        self.state["ig_prepared"] = {"2026-11-21T17:00:00Z": {"clip": "prep", "container_id": "c"}}
        P["today"] = {"job": "j", "start": 0, "end": 1, "youtube": yt("2026-11-21T13:00:00Z")}      # ET today, no instagram
        P["future"] = {"job": "j", "start": 0, "end": 1, "youtube": yt("2026-11-23T13:00:00Z")}
        P["posted"] = {"job": "j", "start": 0, "end": 1, "youtube": yt("2026-11-22T13:00:00Z"), "instagram": {"media_id": "m"}}
        P["old"] = {"job": "j", "start": 0, "end": 1, "youtube": yt("2026-11-19T13:00:00Z")}
        keep = autopost.files_to_keep(self.state, self.config, self.data, now=now)
        self.assertTrue({"prep.mp4", "today.mp4", "future.mp4"} <= keep)
        self.assertFalse({"posted.mp4", "old.mp4"} & keep)


class KeepUnapprovedTests(Base):
    def test_unapproved_job_files_are_kept(self):
        self.write_job("rev", [self.clip("r1", 0, 30), self.clip("r2", 100, 130)], approve=False)
        self.state["jobs"]["rev"] = {"approved": False}
        self.state["skipped"]["r2"] = "no AI title/hook"
        keep = autopost.files_to_keep(self.state, self.config, self.data)
        self.assertTrue({"rev.state.json", "r1.mp4", "r1.json"} <= keep)
        self.assertNotIn("r2.mp4", keep)


class TitleGuardTests(Base):
    @staticmethod
    def mk_clip(title):
        return Clip("x", "j", title, "hook", 5, 0, 10, True)

    def test_copied_prompt_examples_are_not_ai_writing(self):
        for t in ("The keys were in his pocket?!", "why removing sound made THIS cut stronger!",
                  "Why removing sound made the cut stronger", "Wait, this jet has an ejection seat?!",
                  "You wont believe this", "Watch till the end", "EPIC gaming moment!"):
            self.assertFalse(autopost.has_ai_writing(self.mk_clip(t)), t)
        self.assertTrue(autopost.has_ai_writing(self.mk_clip("Ped slams a truck")))

    def test_duplicate_titles_keep_highest_viral_and_posted_titles_block(self):
        self.write_job("j", [self.clip("a", 0, 30, viral=50, title="Same title!"),
                             self.clip("b", 100, 130, viral=70, title="same title"),
                             self.clip("c", 200, 230, viral=10, title="Posted one"),
                             self.clip("d", 300, 330, viral=20, title="Fresh")])
        self.state["posts"]["old"] = {"job": "z", "start": 0, "end": 5, "title": "Posted One"}
        kept, skipped = autopost.candidates(self.state, self.config, self.data)
        self.assertEqual([c.id for c in kept], ["b", "d"])
        self.assertEqual(skipped, {"a": "copied or duplicate title", "c": "copied or duplicate title"})


class SourceTests(Base):
    def two_jobs(self, same_id):
        self.write_job("j1", [self.clip("a", 100, 150, viral=80)])
        self.write_job("j2", [self.clip("b", 101, 151, viral=70)])
        self.state["jobs"]["j1"]["url"] = "https://youtu.be/AAA"
        self.state["jobs"]["j2"]["url"] = "https://www.youtube.com/watch?v=AAA"
        for j, vid in (("j1", "vid1"), ("j2", "vid1" if same_id else "vid2")):
            self.state["jobs"][j]["video_id"] = vid

    def test_overlap_across_jobs_of_same_source_video(self):
        self.two_jobs(same_id=True)
        kept, _ = autopost.candidates(self.state, self.config, self.data)
        self.assertEqual([c.id for c in kept], ["a"])

    def test_different_source_videos_do_not_overlap(self):
        self.two_jobs(same_id=False)
        kept, _ = autopost.candidates(self.state, self.config, self.data)
        self.assertEqual({c.id for c in kept}, {"a", "b"})

    def test_posted_clip_blocks_overlap_from_another_job_of_same_video(self):
        self.two_jobs(same_id=True)
        self.state["posts"]["a"] = {"job": "j1", "start": 100, "end": 150, "title": "x"}
        kept, _ = autopost.candidates(self.state, self.config, self.data)
        self.assertEqual(kept, [])

    def test_job_records_without_video_id_fall_back_to_url(self):
        self.write_job("j1", [self.clip("a", 100, 150, viral=80)])
        self.write_job("j2", [self.clip("b", 101, 151, viral=70)])  # same default url
        kept, _ = autopost.candidates(self.state, self.config, self.data)
        self.assertEqual([c.id for c in kept], ["a"])

    def test_find_source(self):
        self.two_jobs(same_id=False)
        self.assertEqual(autopost.find_source(self.state, "https://youtu.be/AAA"), "j1")
        self.assertEqual(autopost.find_source(self.state, "https://z/none", "vid2"), "j2")
        self.assertIsNone(autopost.find_source(self.state, "https://z/none", "nope"))


class CaptionTests(Base):
    def test_angle_brackets_stripped_and_empty_credit_omitted(self):
        c = Clip("a", "j", "Big <b>jump</b>", "Hook <x>", 5, 0, 10, True)
        self.assertEqual(autopost.youtube_title(c), "Big bjump/b #gamingclips")
        self.assertNotIn("<", autopost.youtube_description(c, "Chan<", self.config))
        self.assertNotIn("Credit", autopost.instagram_caption(c, "", self.config))
        self.assertIn("Credit: Chan", autopost.instagram_caption(c, "Chan", self.config))

    def test_empty_normalized_titles_do_not_collide(self):
        self.write_job("j", [self.clip("a", 0, 30, title="?!"), self.clip("b", 100, 130, title="!!")])
        kept, _ = autopost.candidates(self.state, self.config, self.data)
        self.assertEqual({c.id for c in kept}, {"a", "b"})


class SaveTests(Base):
    def test_save_keeps_backup_of_previous_state(self):
        autopost.save_state(self.state, self.home)
        self.state["skipped"]["a"] = "r"
        autopost.save_state(self.state, self.home)
        bak = json.loads((self.home / "state.json.bak").read_text())
        self.assertEqual(bak["skipped"], {})

    def test_replace_retries_on_permission_error(self):
        real, calls = autopost.os.replace, []

        def flaky(a, b):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError("held")
            real(a, b)
        autopost.os.replace = flaky
        self.addCleanup(setattr, autopost.os, "replace", real)
        autopost.time.sleep, orig = (lambda s: None), autopost.time.sleep
        self.addCleanup(setattr, autopost.time, "sleep", orig)
        autopost.save_state(self.state, self.home)
        self.assertEqual(len(calls), 3)
        self.assertTrue((self.home / "state.json").exists())


class StateTests(Base):
    def test_state_roundtrip_and_atomic(self):
        self.state["skipped"]["a"] = "r"
        autopost.save_state(self.state, self.home)
        self.assertEqual(autopost.load_state(self.home), self.state)
        self.assertFalse((self.home / "state.json.tmp").exists())

    def test_load_config_writes_defaults_and_merges(self):
        cfg = autopost.load_config(self.home)
        self.assertEqual(cfg, autopost.DEFAULT_CONFIG)
        self.assertTrue((self.home / "config.json").exists())
        (self.home / "config.json").write_text(json.dumps({"min_score": 33}))
        cfg = autopost.load_config(self.home)
        self.assertEqual(cfg["min_score"], 33)
        self.assertEqual(cfg["per_day"], 5)

    def test_lock(self):
        h = self.home
        self.assertTrue(autopost.acquire_lock(h, now=1000.0))
        self.assertFalse(autopost.acquire_lock(h, now=1000.0 + 60))
        self.assertTrue(autopost.acquire_lock(h, now=1000.0 + 3 * 3600))
        autopost.release_lock(h)
        self.assertFalse((h / "run.lock").exists())
        autopost.release_lock(h)

    def test_stale_lock_taken_over_exactly_once(self):
        h = self.home
        self.assertTrue(autopost.acquire_lock(h, now=1000.0))
        later = 1000.0 + 3 * 3600
        self.assertTrue(autopost.acquire_lock(h, now=later))
        self.assertFalse(autopost.acquire_lock(h, now=later))
        self.assertEqual([p.name for p in h.iterdir()], ["run.lock"])

    def test_corrupt_old_lock_is_stale(self):
        import os
        h = self.home
        h.mkdir(parents=True)
        (h / "run.lock").write_text("")
        old = 1000.0
        os.utime(h / "run.lock", (old, old))
        self.assertFalse(autopost.acquire_lock(h, now=old + 60))
        self.assertTrue(autopost.acquire_lock(h, now=old + 3 * 3600))

    def test_lock_vanishing_mid_check_does_not_raise(self):
        from unittest import mock
        h = self.home
        self.assertTrue(autopost.acquire_lock(h, now=1000.0))
        (h / "run.lock").write_text("")  # force the mtime path

        real_stat = Path.stat

        def vanish(self_, *a, **k):
            if self_.name == "run.lock":
                self_.unlink()
            return real_stat(self_, *a, **k)

        with mock.patch.object(Path, "stat", vanish):
            self.assertTrue(autopost.acquire_lock(h, now=2000.0))
        self.assertTrue((h / "run.lock").exists())


if __name__ == "__main__":
    unittest.main()
