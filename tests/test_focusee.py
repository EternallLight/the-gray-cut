import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier

from graycut.focusee import CLICK_INSTRUCTIONS, click_hints, clicks_note, find_recording, load_clicks
from graycut.models import Asset

START_MS = 5000.0
BOUNDS = {'x': 100, 'y': 50, 'width': 1870, 'height': 1000}
CENTRE, CORNER = (1035, 550), (110, 60)


def press(second, x, y, kind='mouseDown'):
    return {'type': kind, 'button': 'left', 'processTimeMs': START_MS + second * 1000, 'x': x, 'y': y, 'cursorId': 'made-up'}


def make_recording(folder, clicks=(press(1, *CENTRE), press(1.1, *CENTRE, 'mouseUp'), press(12.5, *CORNER)), *,
                   seconds=20.0, padding=.013, bounds=BOUNDS, displays=1, parts=1):
    recording = Path(folder) / 'recording'
    recording.mkdir(parents=True)
    part = {'processTimeStartMs': START_MS, 'processTimeEndMs': START_MS + seconds * 1000,
            'durationMs': seconds * 1000, 'bounds': bounds, 'outputFilename': 'made-up.mp4'}
    (recording / 'metadata.json').write_text(json.dumps({'recorders': [
        {'id': 'cursor', 'type': 'cursor'}, {'id': 'input', 'type': 'input', 'sessions': [{'processTimeStartMs': 0.0}]},
        *({'id': f'display-{i}', 'type': 'display', 'sessions': [part] * parts} for i in range(displays))]}))
    (recording / 'mouseclicks.json').write_text(json.dumps(list(clicks)))
    (Path(folder) / 'configure.focuseeproj').write_text(json.dumps({'background': {'padding': padding}}))
    return Path(folder)


class FocuseeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = self.root / 'project'
        self.video = self.root / 'videos' / 'demo 1.2.mp4'
        self.folder = self.video.with_name('demo 1.2.focusee')
        self.asset = Asset('screen', str(self.video), self.video.name, 20.0, '30/1', '30/1', 30, 3840, 2160,
                           48000, 1, 'a' * 64, is_external=True)

    def note(self, asset=None, folder=None):
        return clicks_note(self.project, asset or self.asset, folder)

    def test_a_click_with_a_known_place_lands_within_two_pixels(self):
        make_recording(self.folder)
        self.assertEqual(self.note(), '2 clicks found')
        saved = json.loads((self.project / 'cache' / 'clicks' / f'{"a" * 64}.json').read_text())
        for (t, x, y), (second, left, top) in zip(saved, [(1, 1920, 1080), (12.5, 70, 100)], strict=True):
            self.assertAlmostEqual(t, second, places=3)
            self.assertAlmostEqual(x * 3840, left, delta=2)
            self.assertAlmostEqual(y * 2160, top, delta=2)

    def test_looks_beside_the_video_first_and_then_in_the_chosen_folder(self):
        chosen = self.root / 'FocuSee'
        self.assertIsNone(find_recording(self.video, chosen))
        self.assertIsNone(self.note(folder=str(chosen)))
        self.assertIsNone(self.note(folder=''))
        make_recording(chosen / self.folder.name, [press(1, *CENTRE)])
        self.assertEqual(find_recording(self.video, chosen), chosen / self.folder.name)
        make_recording(self.folder)
        self.assertEqual(find_recording(self.video, chosen), self.folder)
        self.assertEqual(self.note(folder=str(chosen)), '2 clicks found')

    def test_an_unsure_recording_imports_nothing_and_says_why(self):
        off_picture = [press(1, *CENTRE)] * 18 + [press(2, 5000, 60)] * 2
        cases = {
            'the recording is 20.20 s long but the video is 20.00 s': dict(seconds=20.2),
            'the FocuSee padding is 0.05, not 0.013': dict(padding=.05),
            'more than one display was recorded': dict(displays=2),
            'FocuSee did not record a whole display': dict(displays=0),
            'the recording has more than one part': dict(parts=2),
            '2 of 20 clicks fall outside the picture': dict(clicks=off_picture),
            'the recorded screen is taller than 16:9': dict(bounds={'x': 0, 'y': 0, 'width': 1600, 'height': 1000}),
            'none were recorded': dict(clicks=[press(1, *CENTRE, 'mouseUp')]),
            'the FocuSee files could not be read': dict(bounds={}),
        }
        for index, (reason, changes) in enumerate(cases.items()):
            with self.subTest(reason):
                video = self.root / str(index) / 'demo.mp4'
                make_recording(video.with_suffix('.focusee'), **changes)
                asset = replace(self.asset, path=str(video))
                self.assertEqual(self.note(asset), f'No clicks: {reason}')
                self.assertEqual(load_clicks(self.project, asset), [])
        make_recording(self.folder)
        self.assertEqual(self.note(replace(self.asset, width=1920, height=1080)),
                         'No clicks: the video is 1920×1080, not 3840×2160')
        self.assertFalse((self.project / 'cache').exists())

    def test_small_differences_and_a_few_clicks_off_the_picture_are_fine(self):
        make_recording(self.folder, [press(i / 2, *CENTRE) for i in range(19)] + [press(15, 5000, 60)],
                       seconds=20.09, padding=.013000000268220901)
        self.assertEqual(self.note(), '19 clicks found')

    def test_broken_files_give_a_reason(self):
        make_recording(self.folder)
        for name in ('recording/metadata.json', 'recording/mouseclicks.json', 'configure.focuseeproj'):
            with self.subTest(name):
                path = self.folder / name
                whole = path.read_text()
                for text in ('{', '[]', '{"recorders": 1}', 'null'):
                    path.write_text(text)
                    self.assertRegex(self.note(), '^No clicks: (the FocuSee files could not be read|none were recorded)$')
                path.unlink()
                self.assertEqual(self.note(), 'No clicks: the FocuSee files could not be read')
                path.write_text(whole)

    def test_a_folder_that_cannot_be_reached_counts_as_nothing_found(self):
        closed = self.root / 'closed'
        closed.mkdir()
        closed.chmod(0)
        self.addCleanup(closed.chmod, 0o700)
        self.assertIsNone(self.note(folder=str(closed)))
        self.assertIsNone(self.note(replace(self.asset, path=str(self.root / ('n' * 250 + '.mp4')))))

    def test_two_threads_can_ask_at_the_same_moment(self):
        make_recording(self.folder)
        for index in range(20):
            asset, together = replace(self.asset, sha256=f'{index:064x}'), Barrier(2)
            def ask():
                together.wait()
                return self.note(asset)
            with ThreadPoolExecutor(2) as pool:
                asked = [pool.submit(ask) for _ in range(2)]
                self.assertEqual([future.result() for future in asked], ['2 clicks found'] * 2)

    def test_the_typed_keys_are_never_opened(self):
        make_recording(self.folder)
        keys = self.folder / 'recording' / 'keystrokes.json'
        keys.write_text('made-up')
        keys.chmod(0)
        with self.assertRaises(PermissionError):
            keys.read_text()
        self.assertEqual(self.note(), '2 clicks found')

    def test_saved_clicks_stay_when_the_recording_is_gone(self):
        make_recording(self.folder, [press(1, *CENTRE)])
        self.assertEqual(self.note(), '1 click found')
        self.folder.rename(self.root / 'gone')
        self.assertEqual(self.note(), '1 click found')

    def test_a_broken_saved_file_is_read_again_from_the_recording(self):
        make_recording(self.folder)
        saved = self.project / 'cache' / 'clicks' / f'{"a" * 64}.json'
        self.note()
        whole = saved.read_text()
        for text in ('{', '42', '{}', 'null', '[1]', '[[1, 0.5]]', '[["1", "0.5", "0.5"]]', whole):
            with self.subTest(text):
                saved.write_text(text)
                saved.chmod(0 if text == whole else 0o600)
                self.assertEqual(load_clicks(self.project, self.asset), [])
                self.assertEqual(self.note(), '2 clicks found')
                self.assertEqual(saved.read_text(), whole)

    def test_hints_join_near_clicks_and_stay_inside_the_clip(self):
        clicks = [[1, .5, .5], [4, .2, .2], [6.9, .25, .22], [9.8, .2, .2], [10.5, .8, .8], [14, .8, .8], [30, .1, .1]]
        self.assertEqual(click_hints(clicks, 3, 20),
                         {'clicks': [[4, .2, .2], [10.5, .8, .8], [14, .8, .8]]})
        self.assertEqual(click_hints(clicks, 15, 20), {})
        self.assertEqual(click_hints([], 0, 20), {})
        many = [[i * 5, .5, .5] for i in range(40)]
        self.assertEqual(click_hints(many, 0, 200)['clicks'], many[:12])

    def test_the_ai_is_told_that_clicks_are_only_hints(self):
        for words in ('only hints', 'the narration decides', 'look at a frame before'):
            self.assertIn(words, CLICK_INSTRUCTIONS)


if __name__ == '__main__':
    unittest.main()
