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
