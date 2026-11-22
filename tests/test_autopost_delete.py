import types
import unittest
from pathlib import Path

import autopost


class DeleteOwnUpload(unittest.TestCase):
    def setUp(self):
        self.deleted = []
        self.yt = types.SimpleNamespace(delete_video=lambda home, vid: self.deleted.append(vid))
        self.state = {"posts": {"live": {"youtube": {"video_id": "PUBLIC1"}}},
                      "withdrawn": {"wrong": {"youtube": {"video_id": "OURS1", "unscheduled": True}}}}

    def test_only_withdrawn_autopost_uploads_can_be_deleted(self):
        for clip in ("live", "someone_elses_video", "OURS1"):  # a posted clip, an unknown id, a raw video id
            with self.assertRaises(PermissionError):
                autopost.delete_own_upload(self.state, clip, Path("."), self.yt)
        self.assertEqual(self.deleted, [])

    def test_deletes_once_and_records_it(self):
        autopost.delete_own_upload(self.state, "wrong", Path("."), self.yt)
        autopost.delete_own_upload(self.state, "wrong", Path("."), self.yt)
        self.assertEqual(self.deleted, ["OURS1"])
        self.assertIn("deleted", self.state["withdrawn"]["wrong"]["youtube"])


if __name__ == "__main__":
    unittest.main()
