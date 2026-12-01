import unittest

import captions


class Swears(unittest.TestCase):
    """User (30 Nov): swear words are muted and masked; YouTube showed Shorts with early swearing to fewer people."""

    def test_swears_are_masked_and_their_times_returned(self):
        words = [{"start": 0.0, "end": 0.4, "text": "What"}, {"start": 0.4, "end": 0.8, "text": "the"},
                 {"start": 0.8, "end": 1.2, "text": "FUCK!"}, {"start": 1.3, "end": 1.6, "text": "[ __ ]"},
                 {"start": 2.0, "end": 2.4, "text": "shitty"}, {"start": 2.5, "end": 2.9, "text": "Dickens"}]
        masked, mute = captions.mask_swears(words)
        self.assertEqual([w["text"] for w in masked], ["What", "the", "F***!", "[ __ ]", "s*****", "Dickens"])
        self.assertEqual(mute, [(0.8, 1.2), (1.3, 1.6), (2.0, 2.4)])

    def test_mute_filter(self):
        self.assertIsNone(captions.mute_filter([]))
        self.assertEqual(captions.mute_filter([(0.8, 1.2)]), "volume=enable='between(t,0.75,1.25)':volume=0")


if __name__ == "__main__":
    unittest.main()


class YouTubeCut(unittest.TestCase):
    """User (30 Nov): YouTube gets the best 20-25 s part (Studio's advice); Instagram keeps the full clip."""

    def test_cut_uses_geminis_window_and_falls_back_to_the_full_clip(self):
        import subprocess, tempfile
        from pathlib import Path
        import autopost
        d = Path(tempfile.mkdtemp())
        clip = d / "c1.mp4"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=180x320:rate=15", "-f", "lavfi",
                        "-i", "sine", "-t", "42", "-c:v", "libx264", "-c:a", "aac", "-shortest", str(clip)], check=True)
        out = autopost.youtube_cut(clip, {"score": 8, "best_start": 6, "best_end": 28})
        self.assertEqual(out.name, "c1-yt.mp4")
        self.assertAlmostEqual(autopost.media_seconds(out), 22, delta=0.6)
        self.assertEqual(autopost.youtube_cut(clip, {"score": 8}), clip)  # no window: the whole clip
        self.assertEqual(autopost.youtube_cut(clip, {"score": 8, "best_start": 0, "best_end": 9}), clip)  # too short


class FrozenRunIsStopped(unittest.TestCase):
    """User (1 Dec): runs frozen by a laptop sleep kept everything stuck; the next run takes over and stops it."""

    def test_stale_lock_holder_is_killed_and_the_lock_taken(self):
        import subprocess, sys, tempfile, time
        from pathlib import Path
        import autopost
        home = Path(tempfile.mkdtemp())
        frozen = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        self.addCleanup(frozen.kill)
        (home / "run.lock").write_text(f"{time.time() - autopost.LOCK_STALE_SECONDS - 5} {frozen.pid}")
        self.assertTrue(autopost.acquire_lock(home))
        frozen.wait(timeout=10)  # stopped, not left running next to the new run
        self.assertIsNotNone(frozen.returncode)
        self.assertFalse(autopost.acquire_lock(home))  # the new run holds it now


class NeonIsNeverAutoStarted(unittest.TestCase):
    """User (2 Dec): no window popping up; they start NeonClipping with the `neon` command."""

    def test_off_means_a_clear_message_not_a_new_window(self):
        from unittest import mock
        import autopost
        neon = autopost.Neon({"neon_url": "http://127.0.0.1:9"})
        with mock.patch.object(neon, "_req", side_effect=OSError("refused")), mock.patch("subprocess.Popen") as popen:
            with self.assertRaises(RuntimeError) as e:
                neon.ensure_running()
        self.assertIn("type  neon", str(e.exception))
        popen.assert_not_called()
