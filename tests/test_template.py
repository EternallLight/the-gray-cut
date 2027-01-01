import unittest

from graycut.tracks import default_layout


class TutorialTests(unittest.TestCase):
    def test_projects_without_a_template_file_keep_their_six_starting_tracks(self):
        tracks = default_layout([], [], {})['tracks']
        self.assertEqual([(t['id'], t['kind'], t['name'], t['required'], t['gain_db']) for t in tracks], [
            ('v1', 'video', 'Talking head', True, 0.0), ('v2', 'video', 'Screencasts', False, 0.0),
            ('v3', 'video', 'Graphics', False, 0.0), ('a1', 'audio', 'Narration', True, 0.0),
            ('a2', 'audio', 'Graphics sound', False, -10.0), ('a3', 'audio', 'Source audio', False, 0.0)])
        self.assertTrue(all(type(t['gain_db']) is float for t in tracks))


if __name__ == '__main__':
    unittest.main()
