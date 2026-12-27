import unittest
from unittest import mock

import autopost as A


class KeepAwake(unittest.TestCase):
    def test_only_video_jobs_keep_the_laptop_awake(self):
        k = mock.Mock()
        k.SetThreadExecutionState.return_value = 1
        for cmd in ("myth", "story", "story-thumb"):
            self.assertTrue(A._keep_awake(cmd, k))
        self.assertEqual(k.SetThreadExecutionState.call_args[0][0].value, 0x80000001)
        self.assertFalse(A._keep_awake("run", k))
        self.assertEqual(k.SetThreadExecutionState.call_count, 3)

    def test_main_asks_before_the_job_starts(self):
        calls = []
        with mock.patch.object(A, "_keep_awake", lambda c: calls.append(("awake", c))), \
                mock.patch.object(A, "_dispatch", lambda c, a, g: calls.append(("job", c)) or 0):
            self.assertEqual(A.main(["myth"]), 0)
        self.assertEqual(calls, [("awake", "myth"), ("job", "myth")])


if __name__ == "__main__":
    unittest.main()
