import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import autopost_cover as ac  # noqa: E402

HERE = Path(__file__).resolve().parent  # temp dirs stay on this drive, never the system temp


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg missing")
class CoverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(dir=HERE)
        cls.dir = Path(cls.tmp.name)
        cls.clip = cls.dir / "clip.mp4"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=1080x1920:rate=10:duration=6",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=6,volume='if(between(t,3,4),1,0.05)':eval=frame",
             "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
             str(cls.clip)], check=True, stdin=subprocess.DEVNULL)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_cover_is_1080x1920_jpeg_under_2mb_and_no_temp_left(self):
        out_dir = self.dir / "out"
        out = ac.make_cover(self.clip, "Escaping a 3-star GTA 6 boat chase \U0001F602 #gta6", out_dir / "c.jpg")
        self.assertEqual(out, out_dir / "c.jpg")
        with Image.open(out) as im:
            self.assertEqual((im.format, im.size), ("JPEG", (1080, 1920)))
        self.assertLess(out.stat().st_size, 2_000_000)
        self.assertEqual([p.name for p in out_dir.iterdir()], ["c.jpg"])

    def test_loud_second_is_chosen_moment(self):
        t = ac.pick_moment(self.clip)
        self.assertTrue(3.0 <= t <= 4.0, t)
        self.assertEqual([p.name for p in self.dir.iterdir() if p.name.startswith(".cover_")], [])

    def test_clean_hook(self):
        self.assertEqual(ac.clean_hook("POV: robbing a pawn shop in GTA 6 🔥"), "ROBBING A PAWN SHOP")
        h = ac.clean_hook("Escaping a 3-star GTA 6 boat chase 😂 #gta6 #Shorts")
        self.assertEqual(h, "ESCAPING 3-STAR BOAT CHASE")
        self.assertEqual(ac.clean_hook("GTA 6 airport police have machine guns 😱"), "AIRPORT POLICE MACHINE GUNS")
        self.assertEqual(ac.clean_hook("🔥 #gta6 GTA 6"), "")

    def test_label_text(self):
        self.assertEqual(ac.label_text("Escaping a 3-star GTA 6 boat chase \U0001F602 #gta6 #Shorts"), "3-STAR BOAT CHASE")
        self.assertEqual(ac.label_text("BOAT CHASE"), "BOAT CHASE")
        self.assertEqual(ac.label_text("MACHINE GUNS?!"), "MACHINE GUNS?!")
        self.assertEqual(ac.label_text("\U0001F525 #gta6"), "")

    def test_junk_file_raises_cover_error(self):
        junk = self.dir / "junk.mp4"
        junk.write_bytes(b"not a video at all")
        out_dir = self.dir / "out_junk"
        with self.assertRaises(ac.CoverError):
            ac.make_cover(junk, "x", out_dir / "c.jpg")
        self.assertEqual(list(out_dir.iterdir()), [])
        with self.assertRaises(ac.CoverError):
            ac.make_cover(self.dir / "missing.mp4", "x", out_dir / "c.jpg")


if __name__ == "__main__":
    unittest.main()
