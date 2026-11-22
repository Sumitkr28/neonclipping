import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app


class AiFoundScore(unittest.TestCase):
    def test_a_valid_rank_is_kept_and_anything_else_is_50(self):
        found, _ = app.ai_found([{'start': 10, 'end': 50, 'score': 90}, {'start': 60, 'end': 100},
                                 {'start': 110, 'end': 150, 'score': True}, {'start': 160, 'end': 200, 'score': 500}],
                                None, 1000)
        self.assertEqual([c['score'] for c in found], [90, 50, 50, 50])
        self.assertEqual([c['ranked'] for c in found], [True, False, False, False])  # only ranked ones skip re-ranking


if __name__ == '__main__':
    unittest.main()
