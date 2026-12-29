import unittest
from unittest.mock import patch

from test_sequence_server import Fixture

from graycut import captions as captions_module
from graycut.sequences import MAIN, load_sequences
from graycut.server import INVALID_PARAMS, RpcError


def cue_words(reply):
    return [word['text'] for cue in reply['captions']['cues'] for word in cue['words']]


class CaptionServerTests(Fixture):
    def setUp(self):
        super().setUp()
        self.script.write_text('# Hook\nFirst sentence runs long enough to wrap. Second sentence.\n# Demo\nThird sentence.')

    def captions(self, sequence=MAIN, on=True, style='default'):
        return self.server.m_sequences_update({'id': sequence, 'captions': {'on': on, 'style': style}})

    def narration(self):
        return ' '.join(word['text'] for word in self.server.m_words_get({})['words']).split()

    def history(self):
        return self.server.m_edits_list({}), self.server._session.history.status()

    def test_off_by_default_and_no_key(self):
        self.ready()
        self.assertNotIn('captions', self.timeline())
        result = self.server.m_edits_apply({'kind': 'mark', 'seg_id': '0', 'mark': 'needs-review'})
        self.assertNotIn('captions', result['timeline'])

    def test_switch_on_shows_cues_and_is_not_an_undo_step(self):
        self.ready()
        self.server.m_edits_apply({'kind': 'adjust', 'seg_id': '0', 'edge': 'out', 'delta_ms': -33})
        before = self.history()
        reply = self.captions(style='boxed')
        self.assertEqual(reply['timeline']['captions']['look']['id'], 'boxed')
        self.assertEqual(reply['timeline']['captions']['style'], 'boxed')
        self.assertEqual(cue_words(reply['timeline']), self.narration())
        self.assertEqual(self.history(), before)
        self.server._move_history(-1, None)
        self.assertEqual(self.timeline()['captions']['look']['id'], 'boxed')
        self.assertEqual(self.server._last.segments[0].source_out_s, 2)

    def test_switching_the_look_changes_only_captions(self):
        self.ready()
        punch = self.captions(style='punch')['timeline']
        clean = self.captions(style='clean')['timeline']
        self.assertEqual({k: v for k, v in punch.items() if k != 'captions'},
                         {k: v for k, v in clean.items() if k != 'captions'})
        self.assertEqual(clean, self.timeline())
        lines = lambda reply: {w['line'] for cue in reply['captions']['cues'] for w in cue['words']}
        self.assertEqual(lines(clean), {0})
        self.assertEqual(lines(punch), {0, 1})

    def test_main_with_captions_on_routes_to_the_native_export(self):
        self.ready()
        verify = patch('graycut.export_tracks._verify_sources')
        verify.start()
        self.addCleanup(verify.stop)
        for on, routed in ((True, (True, False)), (False, (False, True))):
            self.captions(on=on)
            self.assertEqual('mp4' in self.timeline()['export_refusals'], on)
            with patch('graycut.export_tracks.write_tracks') as tracks, patch('graycut.server.write_xmeml') as plain:
                self.server.m_export({'out_xml': str(self.root / 'main.xml')})
            self.assertEqual((tracks.called, plain.called), routed)

    def test_word_fix_and_cut_change_the_cues(self):
        self.ready()
        self.captions(style='clean')
        before = self.timeline()['captions']['cues']
        fixed = self.correct(0, 'Fixedword sentence.')
        self.assertEqual(fixed['timeline']['captions']['cues'][0]['words'][0]['text'], 'Fixedword')
        self.server._move_history(-1, None)
        self.assertEqual(self.timeline()['captions']['cues'], before)
        cut = self.server.m_edits_apply({'kind': 'delete', 'seg_id': self.server._last.segments[0].seg_id})
        after = cut['timeline']['captions']['cues']
        self.assertNotIn('First', [w['text'] for cue in after for w in cue['words']])
        words = [w for cue in before for w in cue['words']][7:]
        self.assertEqual([w['text'] for cue in after for w in cue['words']], [w['text'] for w in words])
        self.assertLess(after[0]['start_ms'], words[0]['start_ms'])

    def test_muted_or_switched_off_narration_leaves_the_cues(self):
        self.ready()
        self.captions(style='clean')
        everything = self.narration()
        self.assertEqual(cue_words(self.timeline()), everything)
        edit = lambda **op: self.server.m_edits_apply({'kind': 'timeline_edit', **op})
        audio = f'audio:segment:{self.server._last.segments[0].seg_id}'
        heard = cue_words(edit(action='audio_enabled', clip_id=audio, enabled=False)['timeline'])
        self.assertTrue(0 < len(heard) < len(everything))
        self.assertEqual(heard, everything[-len(heard):])
        edit(action='audio_enabled', clip_id=audio, enabled=True)
        self.assertEqual(cue_words(edit(action='track_settings', track_id='a1', muted=True)['timeline']), [])
        self.assertEqual(self.narration(), everything)
        self.assertEqual(cue_words(edit(action='track_settings', track_id='a1', muted=False)['timeline']), everything)

    def test_unchanged_cut_reuses_the_cues(self):
        self.ready()
        self.captions(style='punch')
        first = self.timeline()
        with patch('graycut.captions.caption_cues', wraps=captions_module.caption_cues) as built:
            for _ in range(3):
                self.assertEqual(self.timeline(), first)
            self.assertEqual(built.call_count, 0)
            self.server.m_edits_apply({'kind': 'adjust', 'seg_id': '0', 'edge': 'out', 'delta_ms': -33})
            self.timeline()
            self.assertEqual(built.call_count, 1)

    def test_captions_are_per_sequence(self):
        self.ready()
        short = self.short('S', 2)
        self.captions(short, on=False)
        self.captions(short, style='boxed')
        self.switch(short)
        timeline = self.timeline()
        self.assertEqual(timeline['captions']['look']['id'], 'boxed')
        self.assertTrue(timeline['captions']['cues'])
        self.switch(MAIN)
        self.assertNotIn('captions', self.timeline())
        listed = self.server.m_sequences_list({})
        self.assertEqual(listed['caption_looks'], [{'id': 'punch', 'name': 'Punch'}, {'id': 'boxed', 'name': 'Boxed'},
                                                   {'id': 'clean', 'name': 'Clean'}])
        self.assertEqual(listed['default_look'], 'punch')
        self.assertEqual([s['captions'] for s in listed['sequences']],
                         [{'on': False, 'style': 'default'}, {'on': True, 'style': 'boxed'}])

    def test_no_pieces_no_cues(self):
        self.ready()
        empty = self.server.m_sequences_create({'name': 'Empty', 'shape': 'tall'})['sequence']['id']
        self.switch(empty)
        reply = self.captions(empty)
        self.assertEqual(reply['timeline']['captions']['cues'], [])
        self.assertEqual(self.timeline()['captions']['cues'], [])

    def test_bad_update_is_refused(self):
        self.ready()
        before = (self.project / 'sequences.json').read_bytes() if (self.project / 'sequences.json').exists() else None
        for captions, message in (({'on': True, 'style': 'neon'}, 'Unknown caption look “neon”. Choose punch, boxed or clean.'),
                                  ({'on': 'yes', 'style': 'punch'}, 'captions.on must be true or false.')):
            with self.assertRaises(RpcError) as refused:
                self.server.m_sequences_update({'id': MAIN, 'captions': captions})
            self.assertEqual((refused.exception.code, refused.exception.message), (INVALID_PARAMS, message))
        after = (self.project / 'sequences.json').read_bytes() if (self.project / 'sequences.json').exists() else None
        self.assertEqual(after, before)
        self.assertEqual(load_sequences(self.project)[0]['captions'], {'on': False, 'style': 'default'})


if __name__ == '__main__':
    unittest.main()
