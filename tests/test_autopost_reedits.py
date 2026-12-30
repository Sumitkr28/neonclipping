import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import autopost as A


class ReeditsCache(unittest.TestCase):
    def test_job_files_are_read_again_only_when_one_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            for name in ("new1", "newer22"):
                (data / f"{name}.mp4").write_bytes(b"x")

            def save(new):
                (data / "a.state.json").write_text(json.dumps(
                    {"kind": "reedit", "status": "done", "clips": [{"file": new, "previous": "old"}]}), encoding="utf-8")

            save("new1")
            with mock.patch.object(A, "_read_reedits", wraps=A._read_reedits) as read:
                self.assertEqual(A.reedits(data), {"old": "new1"})
                A.reedits(data)["old"] = "spoiled by a caller"
                self.assertEqual(A.reedits(data), {"old": "new1"})
                self.assertEqual(read.call_count, 1)
                save("newer22")
                self.assertEqual(A.reedits(data), {"old": "newer22"})  # the newest edit is the one posted
                self.assertEqual(read.call_count, 2)


if __name__ == "__main__":
    unittest.main()
