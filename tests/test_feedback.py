import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from graycut.broll_timeline import OverlayClip
from graycut.edits import EditHistory
from graycut.feedback import listing, notes, save_note
from graycut.models import Asset, EditSegment
from graycut.references import capture, resolve
from graycut.tracks import apply_layout, default_layout


def layout(*segments):
    return default_layout(list(segments), [], {}, 30)


class FeedbackTests(unittest.TestCase):
    def test_cut_anchors_ripple_splits_deleted_targets_and_undo(self):
        left = EditSegment('take', None, 10, 20, 0, 0, 1, seg_id='left', kind='source')
        right = replace(left, source_in_s=30, source_out_s=40, seg_id='right')
        both = layout(left, right)
        cut = capture(both, dict(kind='cut', clip_id='segment:right', edge='in'))
        self.assertEqual([(a['clip_id'], a['start']) for a in cut['anchors']], [('segment:left', 20), ('segment:right', 30)])
        self.assertEqual(capture(both, dict(kind='point', at=12.5))['anchors'][0]['start'], 32.5)
        history = EditHistory(source_generation='a' * 64)
        with tempfile.TemporaryDirectory() as project:
            note = save_note(project, history, 'Bad cut', reference=cut)
            trimmed = layout(replace(left, source_in_s=15), right)
            self.assertNotIn('unresolved', resolve(note, trimmed))
            self.assertEqual(listing(project, history, trimmed)[0]['timeline_start'], 5)
            self.assertNotIn('unresolved', resolve(note, layout(replace(left, source_out_s=17),
                                                                replace(left, source_in_s=17, seg_id='left:1'), right)))
            self.assertIn('unresolved', resolve(note, layout(right)))
            self.assertEqual(listing(project, history, layout(right))[0]['unresolved'],
                             'This moment is no longer on the timeline. It was at 0:10.')
            outcome = {'id': note['id'], 'version': 1, 'status': 'applied', 'reason': 'Expanded pause'}
            updated = history.append({'kind': 'snapshot', 'run_id': 'run', 'feedback_outcomes': [outcome]})
            self.assertEqual(listing(project, updated, both)[0]['outcome']['status'], 'applied')
            self.assertEqual(listing(project, updated, both)[0]['outcome']['run_id'], 'run')
            self.assertIsNone(listing(project, updated.move(-1), both)[0]['outcome'])
            save_note(project, updated, 'New feedback', identity=note['id'])
            self.assertIsNone(listing(project, updated, both)[0]['outcome'])
            self.assertEqual(listing(project, updated, both)[0]['version'], 2)
            self.assertEqual(listing(project, updated, both)[0]['anchors'], cut['anchors'])
            save_note(project, updated, 'New location', identity=note['id'],
                      reference=capture(layout(right), dict(kind='point', at=3)))
            moved = listing(project, updated, layout(right))[0]
            self.assertIsNone(moved['unresolved'])
            self.assertEqual(moved['timeline_start'], 3)
            self.assertEqual(moved['anchors'][0]['start'], 33)
            self.assertEqual(moved['version'], 3)
            with self.assertRaisesRegex(ValueError, 'Feedback target must be'):
                save_note(project, updated, 'No place')
            with self.assertRaisesRegex(ValueError, 'Unknown feedback note'):
                save_note(project, updated, 'Lost', identity='missing')

    def test_clip_and_cut_notes_resolve_when_edges_are_off_the_frame_grid(self):
        left = EditSegment('take', None, 0, 12.333, 0, 0, 1, seg_id='left', kind='source')
        right = replace(left, source_in_s=20.012, source_out_s=25.004, seg_id='right')
        both = layout(left, right)
        clip = capture(both, dict(kind='clip', clip_id='segment:left'))
        cut = capture(both, dict(kind='cut', clip_id='segment:left', edge='out'))
        self.assertNotIn('unresolved', resolve(clip, both))
        self.assertNotIn('unresolved', resolve(cut, both))
        self.assertIn('unresolved', resolve(clip, layout(right)))
        self.assertIn('unresolved', resolve(cut, layout(left)))

    def test_a_version_1_file_lists_as_before_and_is_saved_as_version_2(self):
        take = EditSegment('1', None, 80.0, 190.0, 0, 0, 1, seg_id='ai:run:3', kind='source')
        later = replace(take, source_in_s=400.0, source_out_s=440.0, seg_id='source:0')
        cut = layout(take, later)
        history = EditHistory(source_generation='a' * 64)
        old = [{'id': 'n1', 'version': 1, 'text': 'Tighten this', 'kind': 'point', 'revision': 4,
                'source_generation': 'a' * 64, 'timeline_start': 8.25, 'timeline_end': None, 'dismissed': False,
                'anchors': [{'seg_id': 'ai:run:3', 'asset_id': '1', 'start': 88.25, 'end': 88.25}]},
               {'id': 'n2', 'version': 2, 'text': 'Cut the aside', 'kind': 'range', 'revision': 4,
                'source_generation': 'a' * 64, 'timeline_start': 112.0, 'timeline_end': 120.0, 'dismissed': False,
                'anchors': [{'seg_id': 'source:0', 'asset_id': '1', 'start': 402.0, 'end': 410.0}]}]
        with tempfile.TemporaryDirectory() as project:
            path = Path(project) / 'ai' / 'feedback.json'
            path.parent.mkdir()
            path.write_text(json.dumps({'schema_version': 1, 'notes': old}))
            listed = listing(project, history, cut)
            self.assertEqual([(n['timeline_start'], n['timeline_end'], n['unresolved'], n['ai_edit']) for n in listed],
                             [(8.25, 8.25, None, True), (112.0, 120.0, None, True)])
            self.assertEqual([[t['clip_id'] for t in n['targets']] for n in listed],
                             [['segment:ai:run:3'], ['segment:source:0']])
            renamed = layout(replace(take, seg_id='source:1'), later)
            self.assertEqual(listing(project, history, renamed)[0]['timeline_start'], 8.25)
            self.assertEqual([(n['unresolved'], n['ai_edit']) for n in listing(project, history, layout())],
                             [('This moment is no longer on the timeline. It was at 0:08.', True),
                              ('This moment is no longer on the timeline. It was at 1:52.', True)])
            save_note(project, history, 'A new one', reference=capture(cut, dict(kind='point', at=1.0)))
            saved = json.loads(path.read_text())
            self.assertEqual((saved['schema_version'], saved['notes'][:2]), (2, old))
            self.assertEqual([n['timeline_start'] for n in listing(project, history, cut)], [8.25, 112.0, 1.0])
            path.write_text(json.dumps({'schema_version': 3, 'notes': []}))
            with self.assertRaisesRegex(ValueError, 'Unsupported feedback document'):
                notes(project)

    def test_a_note_from_another_source_transcript_stays_unresolved(self):
        take = EditSegment('take', None, 10, 20, 0, 0, 1, seg_id='a', kind='source')
        with tempfile.TemporaryDirectory() as project:
            save_note(project, EditHistory(source_generation='a' * 64), 'Old take',
                      reference=capture(layout(take), dict(kind='point', at=1.0)))
            listed = listing(project, EditHistory(source_generation='b' * 64), layout(take))[0]
            self.assertEqual((listed['unresolved'], listed['timeline_start'], listed['targets'], listed['ai_edit']),
                             ('Source transcript changed', None, [], True))

    def test_which_notes_the_ai_edit_takes(self):
        take = Asset('take', '/take.mov', 'take.mov', 600, '30/1', '30/1', 30, 160, 90, 48000, 2, 'a' * 64)
        assets = {'take': take, 'cast': replace(take, id='cast', has_audio=False)}
        head = EditSegment('take', None, 10, 20, 0, 0, 1, seg_id='a', kind='source')
        clips = [OverlayClip('sc1', 'cast', 100.0, 106.0, 60, 180, 1.0, kind='screencast'),
                 OverlayClip('mg:5:1', 'cast', 0.0, 4.0, 300, 120, 1.0, talking_head=False, kind='motion_graphics')]
        base = default_layout([head], clips, assets, 30)
        base = {**base, 'baseline': base}
        step = iter(range(1, 99))
        edit = lambda layout, action, **values: apply_layout(
            layout, dict(id=next(step), kind='timeline_edit', action=action, **values), assets, 30)
        copied = edit(base, 'clone_clips', clip_ids=['segment:a'], delta_frames=600)
        copy = next(c['id'] for c in copied['clips'] if c['id'].startswith('copy:') and c['kind'] == 'video')
        voice = edit(edit(base, 'unlink', clip_id='segment:a'), 'delete', clip_id='segment:a')
        renamed = default_layout([replace(head, seg_id='ai:run:0')], clips, assets, 30)
        point = dict(kind='point', at=4.0)
        cases = [('a talking-head clip', base, point, base, True, ['segment:a']),
                 ('after a run renamed the clip', base, point, renamed, True, ['segment:ai:run:0']),
                 ('a screencast', base, dict(kind='clip', clip_id='overlay:sc1'), base, False, ['overlay:sc1']),
                 ('a graphic', base, dict(kind='point', at=11.0), base, False, ['overlay:mg:5:1']),
                 ('a pasted copy of talking head', copied, dict(kind='point', at=24.0), copied, False, [copy]),
                 ('the sound of a talking-head clip', base, dict(kind='clip', clip_id='audio:segment:a'), base, False,
                  ['audio:segment:a']),
                 ('a voice whose picture was deleted', voice, point, voice, False, ['audio:segment:a']),
                 ('a note that follows a copy', base, point, edit(copied, 'delete_clips', clip_ids=['segment:a']), False,
                  [copy]),
                 ('a talking-head note with nothing left', base, point, default_layout([], clips, assets, 30), True, []),
                 ('a screencast note with nothing left', base, dict(kind='clip', clip_id='overlay:sc1'),
                  default_layout([head], [], assets, 30), False, [])]
        history = EditHistory(source_generation='a' * 64)
        for name, made_on, target, now, expected, targets in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as project:
                save_note(project, history, name, reference=capture(made_on, target))
                listed = listing(project, history, now)[0]
                self.assertEqual((listed['ai_edit'], [t['clip_id'] for t in listed['targets']]), (expected, targets))


if __name__ == '__main__':
    unittest.main()
