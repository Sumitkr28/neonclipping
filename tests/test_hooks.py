from pathlib import Path
import tempfile
import unittest
import captions,hooks
class HookHeadings(unittest.TestCase):
    def test_heading_lasts_eight_seconds_and_has_separate_black_backing(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp);captions.write([],'gta',p,'hook','THE PLAN WENT WRONG',width=1080,height=1920)
            text=(p/'hook.ass').read_text(encoding='utf-8')
            self.assertIn('Dialogue: 2,0:00:00.00,0:00:08.00',text)
            self.assertIn('Dialogue: 3,0:00:00.00,0:00:08.00',text)
            self.assertIn('\\1c&H000000&',text)
    def test_duration_and_background_are_explicit(self):
        self.assertEqual(hooks.settings({'hook_duration':12,'hook_background':False}),(12,False))
        events=hooks.events(['HELLO'],720,1280,200,.667,{'hook_background':False,'hook_duration':12})
        self.assertEqual(len(events),1);self.assertIn('0:00:12.00',events[0])
        for duration in (0,1,61,float('nan')):
            with self.assertRaises(ValueError):hooks.settings({'hook_duration':duration})
if __name__=='__main__':unittest.main()


class PopHook(unittest.TestCase):
    def test_pop_style_is_one_big_outlined_line_without_a_box(self):
        ev = hooks.events(['WAIT FOR IT'], 1080, 1920, 300, 1.0, {'hook_style': 'pop', 'hook_duration': 3})
        self.assertEqual(len(ev), 1)  # no background box layer
        self.assertIn('fs96', ev[0]); self.assertIn('bord9', ev[0]); self.assertIn('0:00:03', ev[0])
        with self.assertRaises(ValueError):
            hooks.settings({'hook_style': 'wobble'})

    def test_pop_hook_starts_below_the_credit_line(self):
        ev = hooks.events(['WAIT'], 1080, 1920, 120, 1.0, {'hook_style': 'pop', 'credit': 'Clip: X'})[0]
        self.assertIn('pos(540,326)', ev)  # 17% of 1920, under the credit at 13.5%

