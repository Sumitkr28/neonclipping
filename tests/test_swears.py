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
