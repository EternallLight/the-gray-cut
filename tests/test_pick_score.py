import contextlib
import io
import json
import shutil
import unittest
from pathlib import Path
from types import SimpleNamespace

import test_broll_server as fixtures
from graycut.cli import main
from graycut.pick_score import cut, load_pieces, pieces, project_pieces, score

REFERENCE = Path(__file__).resolve().parents[1] / 'fixtures' / 'pick-reference' / 'ponytail-caveman-rtk-codex.json'


def line(start_s, end_s, take_in_s, take='take'):
    return {'take': take, 'start_s': start_s, 'end_s': end_s, 'take_in_s': take_in_s,
            'take_out_s': take_in_s + end_s - start_s}


def shot(start_s, end_s, source_in_s, source_out_s, file='screen'):
    return {'file': file, 'start_s': start_s, 'end_s': end_s, 'source_in_s': source_in_s, 'source_out_s': source_out_s}


def result(reference_shots, candidate_shots, candidate_lines=None):
    lines = [line(0, 10, 100)]
    return score(cut(lines, reference_shots), cut(lines if candidate_lines is None else candidate_lines, candidate_shots))


class PickScoreTests(unittest.TestCase):
    def test_narration_is_cut_at_shot_edges_and_source_times_follow_the_speed(self):
        self.assertEqual(cut([line(0, 4, 100), line(4, 6, 200, 'other')], [shot(1, 5, 50, 58)]), [
            {'take': 'take', 'take_in_s': 100, 'take_out_s': 101, 'seconds': 1, 'picks': []},
            {'take': 'take', 'take_in_s': 101, 'take_out_s': 104, 'seconds': 3,
             'picks': [{'file': 'screen', 'source_in_s': 50, 'source_out_s': 56}]},
            {'take': 'other', 'take_in_s': 200, 'take_out_s': 201, 'seconds': 1,
             'picks': [{'file': 'screen', 'source_in_s': 56, 'source_out_s': 58}]},
            {'take': 'other', 'take_in_s': 201, 'take_out_s': 202, 'seconds': 1, 'picks': []}])

    def test_a_cut_scores_100_against_itself(self):
        self.assertEqual(result([shot(2, 6, 30, 34)], [shot(2, 6, 30, 34)]), {
            'covered_s': 4.0, 'same_s': 4.0, 'other_moment_s': 0.0, 'other_file_s': 0.0, 'no_pick_s': 0.0,
            'no_narration_s': 0.0, 'score': 100.0})

    def test_footage_within_five_seconds_counts_and_beyond_does_not(self):
        self.assertEqual(result([shot(2, 6, 30, 34)], [shot(2, 6, 35, 39)])['score'], 100.0)
        self.assertEqual(result([shot(2, 6, 30, 34)], [shot(2, 6, 25, 29)])['score'], 100.0)
        late = result([shot(2, 6, 30, 34)], [shot(2, 6, 35.2, 39.2)])
        self.assertEqual((late['score'], late['other_moment_s']), (0.0, 4.0))

    def test_each_reference_second_gets_one_outcome(self):
        got = result([shot(0, 8, 30, 38)],
                     [shot(0, 2, 30, 32), shot(2, 4, 90, 92), shot(4, 6, 30, 32, 'other')],
                     [line(0, 6, 100), line(20, 22, 108)])
        self.assertEqual(got, {'covered_s': 8.0, 'same_s': 2.0, 'other_moment_s': 2.0, 'other_file_s': 2.0,
                               'no_pick_s': 0.0, 'no_narration_s': 2.0, 'score': 25.0})
        self.assertEqual(result([shot(0, 8, 30, 38)], [])['no_pick_s'], 8.0)

    def test_narration_is_matched_by_take_time_not_by_place_on_the_timeline(self):
        moved = result([shot(2, 6, 30, 34)], [shot(52, 56, 30, 34)], [line(50, 60, 100)])
        self.assertEqual(moved['score'], 100.0)
        self.assertEqual(result([shot(2, 6, 30, 34)], [shot(2, 6, 30, 34)], [line(0, 10, 100, 'retake')])['no_narration_s'], 4.0)

    def test_only_seconds_the_reference_covers_are_counted(self):
        self.assertEqual(result([shot(2, 6, 30, 34)], [shot(0, 10, 28, 38)]),
                         result([shot(2, 6, 30, 34)], [shot(2, 6, 30, 34)]))
        with self.assertRaisesRegex(ValueError, 'covers no narration'):
            result([], [shot(2, 6, 30, 34)])

    def test_layout_pieces_use_visible_screencasts_and_the_narration_audio(self):
        def clip(identity, kind, policy, track, start, frames, source, **more):
            return {'id': identity, 'kind': kind, 'policy': policy, 'track_id': track, 'asset_id': more.pop('asset', 'take'),
                    'start_frame': start, 'duration_frames': frames, 'source_in_s': source, 'speed': 1.0,
                    'visible': True, 'suppressed': False, 'opacity': 1.0, 'origin_kind': 'overlay', 'origin_id': identity, **more}
        layout = {'tracks': [{'id': 'v2', 'visible': True}, {'id': 'v3', 'visible': True}, {'id': 'v4', 'visible': False},
                             {'id': 'a1', 'visible': True}],
                  'clips': [clip('audio:segment:1', 'audio', 'speech', 'a1', 0, 120, 10, speed=1.5),
                            clip('segment:1', 'video', 'speech', 'v1', 0, 120, 10),
                            clip('shown', 'video', 'screencast', 'v2', 30, 60, 40, asset='screen', speed=2.0),
                            clip('graphic', 'video', 'motion_graphics', 'v3', 0, 120, 0, asset='screen'),
                            clip('hidden clip', 'video', 'screencast', 'v3', 0, 30, 0, asset='screen', visible=False),
                            clip('transparent clip', 'video', 'screencast', 'v3', 90, 30, 0, asset='screen', opacity=0.0),
                            clip('hidden track', 'video', 'screencast', 'v4', 90, 30, 0, asset='screen'),
                            clip('audio:shown', 'audio', 'screencast', 'a3', 30, 60, 40, asset='screen')]}
        assets = {'take': SimpleNamespace(sha256='t' * 64), 'screen': SimpleNamespace(sha256='s' * 64)}
        self.assertEqual(pieces(layout, assets), [
            {'take': 't' * 64, 'take_in_s': 10, 'take_out_s': 11.5, 'seconds': 1, 'picks': []},
            {'take': 't' * 64, 'take_in_s': 11.5, 'take_out_s': 14.5, 'seconds': 2,
             'picks': [{'file': 's' * 64, 'source_in_s': 40, 'source_out_s': 44}]},
            {'take': 't' * 64, 'take_in_s': 14.5, 'take_out_s': 16, 'seconds': 1, 'picks': []}])

    def test_the_frozen_reference_scores_100_against_itself(self):
        data = json.loads(REFERENCE.read_text())
        self.assertEqual((data['schema_version'], data['video']), (1, 'ponytail-caveman-rtk-codex'))
        reference = load_pieces(REFERENCE)
        self.assertTrue(all(piece['picks'] for piece in reference))
        self.assertTrue({pick['file'] for piece in reference for pick in piece['picks']} <= set(data['files']))
        got = score(reference, reference)
        self.assertEqual((got['score'], got['same_s'], got['covered_s']), (100.0, data['covered_s'], data['covered_s']))
        self.assertLess(REFERENCE.stat().st_size, 100_000)

    def test_the_command_scores_a_pick_file_and_needs_one_thing_to_score(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(['pick-score', '--reference', str(REFERENCE), '--candidate', str(REFERENCE), '--json'])
        self.assertEqual((code, json.loads(out.getvalue())['score']), (0, 100.0))
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(['pick-score', '--reference', str(REFERENCE)]), 2)
        self.assertIn('exactly one of --project and --candidate', err.getvalue())


class ProjectPickTests(unittest.TestCase):
    asset = fixtures.BrollServerTests.asset
    build = fixtures.BrollServerTests.build
    open = fixtures.BrollServerTests.open
    add = fixtures.BrollServerTests.add
    place = fixtures.BrollServerTests.place

    def setUp(self):
        fixtures.BrollServerTests.setUp(self)
        self.open()
        self.server._align()
        self.add()
        self.place()
        self.project = self.root / 'project'
        shutil.copyfile(self.script, self.project / 'script.md')
        (self.project / 'project.json').write_text(json.dumps({'inputs': [str(self.take)], 'script': 'script.md'}))

    def snapshot(self):
        return {str(path.relative_to(self.project)): path.read_bytes()
                for path in sorted(self.project.rglob('*')) if path.is_file()}

    def test_a_project_is_read_through_a_copy_and_gives_its_picks(self):
        before = self.snapshot()
        got = project_pieces(self.project)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual([(p['take_in_s'], p['take_out_s'], [(k['source_in_s'], k['source_out_s']) for k in p['picks']])
                          for p in got], [(0, 1, []), (1, 2, [(0, 1)]), (2, 3, [(1, 2)]), (3, 4, []), (4, 6, [])])
        self.assertEqual(score(got, got)['covered_s'], 2.0)
        with contextlib.chdir(self.project):
            self.assertEqual(project_pieces('.'), got)

    def test_an_earlier_cursor_gives_the_cut_before_later_edits(self):
        edits = len(self.server._session.history.ops)
        self.assertEqual(project_pieces(self.project, edits), project_pieces(self.project))
        self.assertEqual([p['picks'] for p in project_pieces(self.project, edits - 1)], [[], [], []])
        with self.assertRaisesRegex(ValueError, 'cursor must be between 0 and'):
            project_pieces(self.project, edits + 1)

    def test_the_command_scores_a_project_and_saves_its_picks(self):
        reference, saved = self.root / 'reference.json', self.root / 'saved.json'
        reference.write_text(json.dumps({'schema_version': 1, 'pieces': [p for p in project_pieces(self.project) if p['picks']]}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(['pick-score', '--reference', str(reference), '--project', str(self.project), '--save', str(saved)])
        self.assertEqual(code, 0)
        self.assertIn('Score: 100.0% of 2.0 reference seconds', out.getvalue())
        self.assertEqual(len(load_pieces(saved)), 5)


if __name__ == '__main__':
    unittest.main()
