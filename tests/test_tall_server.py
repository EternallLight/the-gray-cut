import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

from test_broll_effects import highlight, zoom
from test_caption_clip_xml import prores_clip
from test_sequence_server import Fixture
from test_waveform_async import Wire

from types import SimpleNamespace

from graycut import chat
from graycut.broll_inset import CropRect, InsetFraming, _save_framing, display_size
from graycut.sequences import MAIN, load_sequences, save_sequences
from graycut.server import INVALID_EDIT, RpcError
from graycut.tall import ATTENTION, CARD_MASK_WARNING, backdrop_path, screencast_placement, with_motion

NO_EFFECTS = 'Zooms and highlights are not used in tall sequences.'
OTIO = 'OTIO cannot show the stacked layout of a tall sequence. Use Premiere XML.'


class TallServerTests(Fixture):
    def setUp(self):
        super().setUp()
        verify = patch('graycut.export_tracks._verify_sources')
        verify.start()
        self.addCleanup(verify.stop)
        self.screen = self.root / 'screen.mp4'
        self.screen.write_bytes(b'screen')

    def apply(self, op):
        return self.server.m_edits_apply(op)

    def placed(self):
        return next(c['id'] for c in self.server._last.layout['clips'] if c['asset_id'] == 'screen' and c['kind'] == 'video')

    def tall(self, place=True):
        self.ready(media=[{'path': str(self.screen), 'role': 'screencast'}])
        self.main_before = self.timeline()
        short = self.short('Tall', 3)
        self.switch(short)
        if place:
            self.apply({'kind': 'timeline_edit', 'action': 'place', 'asset_id': 'screen', 'track_id': 'v2', 'start_frame': 30})
        return short

    def test_tall_reply_carries_the_facts_and_no_inset(self):
        short = self.tall()
        self.assertNotIn('shorts_layout', load_sequences(self.project)[-1])
        listed = {item['id']: item for item in self.server.m_sequences_list({})['sequences']}
        self.assertEqual(listed[short].get('shorts_layout'), 'face_card')
        self.assertNotIn('shorts_layout', listed[MAIN])
        placed = self.placed()
        clip = next(c for c in self.server._last.layout['clips'] if c['id'] == placed)
        reply = self.timeline()
        self.assertEqual(reply['tall'], {'stacked': [[30, 30 + clip['duration_frames']]], 'panel_clips': [placed],
                                         'faces': {'1': {'x': 0.5, 'y': 0.5, 'found': False}},
                                         'head_track': 'v1', 'backdrop': str(backdrop_path()), 'layout': 'face_card'})
        self.apply({'kind': 'timeline_edit', 'action': 'clip_props', 'clip_id': placed, 'talking_head': True})
        _save_framing(str(self.project), InsetFraming('a' * 64, 'ready', 32, 32, CropRect(0.1, 0, 0.5, 0.67)))
        clip = next(c for c in self.server._last.layout['clips'] if c['id'] == placed)
        clip['effects'] = [zoom('z', 0.5, 1.5), highlight('h', 2, 3)]
        reply = self.timeline()
        self.assertEqual(reply['tall']['faces']['1'], {'x': 0.35, 'y': 0.335, 'found': True})
        self.assertTrue(reply['include_talking_head'])
        for key in ('insets', 'inset_crops', 'inset_warnings'):
            self.assertNotIn(key, reply)
        plans = [c['effect_plan'] for c in reply['track_layout']['clips'] if 'effect_plan' in c]
        self.assertTrue(plans)
        self.assertTrue(all(not plan['zooms'] and not plan['highlights'] for plan in plans))
        self.switch(MAIN)
        self.assertNotIn('tall', self.timeline())
        self.assertEqual(self.timeline(), self.main_before)

    def test_duplicate_keeps_the_saved_layout(self):
        self.tall()
        entries = load_sequences(self.project)
        entries[-1]['shorts_layout'] = 'headless'
        save_sequences(self.project, entries)
        copy = self.duplicate()
        saved = {item['id']: item for item in load_sequences(self.project)}
        self.assertEqual(saved[copy].get('shorts_layout'), 'headless')
        self.switch(copy)
        self.assertEqual(self.timeline()['tall'].get('layout'), 'headless')

    def test_list_falls_back_to_face_card_for_an_unknown_saved_layout(self):
        short = self.tall(place=False)
        for stored in ('split_screen', ['headless']):
            with self.subTest(stored=stored):
                entries = load_sequences(self.project)
                next(item for item in entries if item['id'] == short)['shorts_layout'] = stored
                save_sequences(self.project, entries)
                listed = {item['id']: item for item in self.server.m_sequences_list({})['sequences']}
                self.assertEqual(listed[short]['shorts_layout'], 'face_card')
                self.assertEqual(self.timeline()['tall']['layout'], 'face_card')
                copy = self.server.m_sequences_duplicate({'id': short})['sequence']
                self.assertEqual(copy['shorts_layout'], 'face_card')
                self.assertEqual(load_sequences(self.project)[-1]['shorts_layout'], 'face_card')

    def test_export_passes_the_saved_layout_to_the_writer(self):
        self.tall()
        entries = load_sequences(self.project)
        entries[-1]['shorts_layout'] = 'talking_head_below'
        save_sequences(self.project, entries)
        with patch('graycut.export_tracks.write_tracks', return_value=[]) as writer:
            self.server.m_export({'out_xml': str(self.root / 'tall.xml')})
        self.assertEqual(writer.call_args.kwargs['tall'].get('layout'), 'talking_head_below')

    def test_export_rpc_writes_the_saved_split_and_captions(self):
        short = self.tall()
        entries = load_sequences(self.project)
        entries[-1]['shorts_layout'] = 'talking_head_below'
        save_sequences(self.project, entries)
        self.switch(MAIN)
        self.switch(short)
        frames = max(c['start_frame'] + c['duration_frames'] for c in self.timeline()['track_layout']['clips'])
        captions = prores_clip(self.root, 1080, 1920, frames)
        out = self.root / 'split.xml'
        wire = self.server._out = Wire()
        self.server._dispatch({'jsonrpc': '2.0', 'id': 7, 'method': 'export', 'params': {
            'sequence': short, 'out_xml': str(out), 'track_export': True, 'captions_clip': captions}})
        while (message := wire.responses.get(timeout=10)).get('id') != 7:
            pass
        self.assertIn('result', message, message)
        self.assertEqual(message['result']['xml'], str(out))
        self.assertNotIn(CARD_MASK_WARNING, message['result']['warnings'])
        root = ET.parse(out).getroot()
        by_name = {q.findtext('name'): q for q in root.iter('sequence')}
        self.assertNotIn('Face Card', by_name)
        for name, height in (('Screencast', '1280'), ('Face', '640')):
            self.assertIn(name, by_name)
            sample = by_name[name].find('media/video/format/samplecharacteristics')
            self.assertEqual((sample.findtext('width'), sample.findtext('height')), ('1080', height))
        video = root.findall('./sequence/media/video/track')
        self.assertEqual(video[-1].findtext('name'), 'Captions')
        self.assertEqual(video[-1].findtext('clipitem/end'), str(frames))
        self.assertTrue(root.findall('./sequence/media/audio/track/clipitem'))

    def test_chat_places_and_reports_a_panel_clip_where_it_is_drawn(self):
        self.tall()
        placed, last, turn = self.placed(), self.server._last, SimpleNamespace(server=self.server)
        display, size = display_size(last.assets['screen']), (1080, 1920)

        def drawn(clip):
            rest = screencast_placement(display, size)
            scale, cx, cy = with_motion(rest, ATTENTION, clip['motion'])
            return tuple(round(c + scale * (a - r) / rest[0], 6) for c, a, r in zip((cx, cy), ATTENTION, rest[1:]))
        draft = chat._Draft(self.server, last, self.server._session)
        chat._do_set(draft, {'do': 'set', 'clip_id': placed, 'x': 500, 'y': 400, 'scale': 20}, turn, last)
        clip = next(c for c in draft.layout['clips'] if c['id'] == placed)
        self.assertEqual(drawn(clip), (500, 400))
        rows = chat._clip_rows(draft.layout, 0, 60, last.assets, chat._size(last), last.segments,
                               shorts_layout=self.server._shorts_layout())
        self.assertIn('x 500 y 400', next(text for identity, text in rows if identity == placed))
        draft = chat._Draft(self.server, last, self.server._session)
        chat._do_key(draft, {'do': 'key', 'clip_id': placed, 'setting': 'position', 'at': 1.5, 'x': 485, 'y': 1010}, turn, last)
        key = next(c for c in draft.layout['clips'] if c['id'] == placed)['keyframes']['position'][0]
        self.assertEqual(key[1:], [0, 0])

    def test_chat_measures_a_key_from_the_area_where_the_key_sits(self):
        self.tall()
        last = self.server._last
        head = dict(next(c for c in last.layout['clips'] if c['id'] == 'segment:0'))
        rest = chat._resting_centres(last.layout, chat._size(last), self.server._shorts_layout())
        self.assertEqual([rest(head), rest(head, 20), rest(head, 45), rest(head, 999)],
                         [(485, 960), (485, 960), (860, 595), (860, 595)])
        head['keyframes'] = {'position': [[head['source_in_s'] + 15 / 30, 0, 0], [head['source_in_s'] + 1, 0, 0]]}
        layout = {**last.layout, 'clips': [head if c['id'] == head['id'] else c for c in last.layout['clips']]}
        rows = chat._clip_rows(layout, 0, 60, last.assets, chat._size(last), last.segments, shorts_layout='face_card')
        self.assertIn('x 485 y 960 / 1.0 s x 860 y 595', next(text for identity, text in rows if identity == head['id']))

    def test_chat_prompt_uses_the_saved_layout(self):
        self.tall()
        entries = load_sequences(self.project)
        cases = [
            ('face_card', 'the whole frame and rests at x 485 y 1010', 'face card at x 860 y 595'),
            ('wide_slice', '1080 by 1080 square starting at y 350 and rests at x 540 y 890', 'face card at x 860 y 595'),
            ('talking_head_below', '1080 by 1280 top panel starting at y 0 and rests at x 540 y 640',
             'bottom panel at x 540 y 1600'),
            ('headless', 'the whole frame and rests at x 485 y 1010', 'Narration audio still plays'),
        ]
        for layout, screen, head in cases:
            with self.subTest(layout=layout):
                entries[-1]['shorts_layout'] = layout
                save_sequences(self.project, entries)
                question = {'role': 'user', 'parts': [{'text': 'What is on screen?'}]}
                turn = chat.Turn(self.server, self.server._session, question, {'provider': 'fake'}, [], 0, [])
                turn._build([])
                self.assertIn(screen, turn.prompt)
                self.assertIn(head, turn.prompt)
                if layout in ('talking_head_below', 'headless'):
                    self.assertNotIn('face card', turn.prompt)

    def test_chat_saves_and_reports_keys_from_the_split_layout_centres(self):
        self.tall()
        entries = load_sequences(self.project)
        entries[-1]['shorts_layout'] = 'talking_head_below'
        save_sequences(self.project, entries)
        placed, last = self.placed(), self.server._last
        draft = chat._Draft(self.server, last, self.server._session)
        turn = SimpleNamespace(server=self.server)
        chat._do_key(draft, {'do': 'key', 'clip_id': placed, 'setting': 'position', 'at': 1.5, 'x': 540, 'y': 640}, turn, last)
        clips = {c['id']: c for c in draft.layout['clips']}
        self.assertEqual(clips[placed]['keyframes']['position'][0][1:], [0, 0])
        rest = chat._resting_centres(draft.layout, chat._size(last), draft.shorts_layout)
        self.assertEqual(rest(clips['segment:0'], 20), (485, 960))
        self.assertEqual(rest(clips['segment:0'], 45), (540, 1600))
        rows = dict(chat._clip_rows(draft.layout, 0, 60, last.assets, chat._size(last), last.segments,
                                    shorts_layout=draft.shorts_layout))
        self.assertIn('position keys 1.5 s x 540 y 640', rows[placed])

    def test_face_arrives_after_analysis(self):
        self.tall()
        events = []
        self.server._notify = lambda method, event: events.append((method, event))
        face = {'time': 1, 'faces': [{'x': 0.2, 'y': 0.2, 'width': 0.2, 'height': 0.25, 'confidence': 0.9}]}
        with patch('graycut.broll_inset._source_error', return_value=None):
            self.server.m_inset_analyze({'asset_id': '1', 'source_sha256': 'a' * 64, 'display_width': 32,
                                         'display_height': 32, 'samples': [face]})
        timeline = next(event['timeline'] for method, event in events if method == 'timeline')
        self.assertTrue(timeline['tall']['faces']['1']['found'])
        self.assertAlmostEqual(timeline['tall']['faces']['1']['x'], 0.3, delta=0.01)

    def test_export_routing(self):
        self.tall()
        refusals = self.timeline()['export_refusals']
        self.assertIn('mp4', refusals)
        self.assertEqual(refusals['otio'], OTIO)
        with self.assertRaises(RpcError):
            self.server._render({'out': str(self.root / 'tall.mp4')})
        out = self.root / 'tall.xml'
        reply = self.server.m_export({'out_xml': str(out)})
        self.assertIn(CARD_MASK_WARNING, reply['warnings'])
        root = ET.parse(out).getroot()
        self.assertEqual('Backdrop', root.findtext('./sequence/media/video/track/name'))
        self.assertIn('Face Card', [q.findtext('name') for q in root.iter('sequence')])
        self.assertEqual(root.findtext('./sequence/media/video/format/samplecharacteristics/height'), '1920')
        with self.assertRaisesRegex(RpcError, 'stacked layout'):
            self.server.m_export({'out_otio': str(self.root / 'tall.otio')})

        self.switch(MAIN)
        wide = self.short('Wide', 2, (32, 32))
        wide_info = self.server.m_sequences_list({})['sequences'][-1]
        self.assertEqual(wide_info['id'], wide)
        self.assertNotIn('shorts_layout', wide_info)
        self.switch(wide)
        self.assertIsNone(self.server._last.layout)
        refusals = self.timeline()['export_refusals']
        self.assertEqual(set(refusals), {'mp4'})
        self.assertNotIn('tall', self.timeline())
        with patch('graycut.export_tracks.write_tracks') as tracks, patch('graycut.server.write_xmeml') as plain:
            self.server.m_export({'out_xml': str(self.root / 'wide.xml')})
        self.assertTrue(tracks.called)
        self.assertFalse(plain.called)
        self.server.m_export({'out_otio': str(self.root / 'wide.otio')})

        self.switch(MAIN)
        self.assertIsNone(self.server._last.layout)
        self.assertEqual(self.timeline()['export_refusals'], {})
        with patch('graycut.export_tracks.write_tracks') as tracks, patch('graycut.server.write_xmeml') as plain:
            self.server.m_export({'out_xml': str(self.root / 'main.xml')})
        self.assertEqual((tracks.called, plain.called), (False, True))
        self.server.m_sequences_update({'id': MAIN, 'captions': {'on': True, 'style': 'default'}})
        self.assertEqual(set(self.timeline()['export_refusals']), {'mp4'})
        with patch('graycut.export_tracks.write_tracks') as tracks, patch('graycut.server.write_xmeml') as plain:
            self.server.m_export({'out_xml': str(self.root / 'main.xml')})
        self.assertEqual((tracks.called, plain.called), (True, False))

    def refused(self, op):
        with self.assertRaisesRegex(RpcError, NO_EFFECTS) as caught:
            self.apply(op)
        self.assertEqual(caught.exception.code, INVALID_EDIT)

    def test_zooms_and_highlights_refused_in_tall(self):
        self.ready(media=[{'path': str(self.screen), 'role': 'screencast'}])
        self.apply({'kind': 'timeline_edit', 'action': 'place', 'asset_id': 'screen', 'track_id': 'v2', 'start_frame': 0})
        placed = self.placed()
        self.apply({'kind': 'timeline_edit', 'action': 'clip_effect_set', 'clip_id': placed, 'effect': zoom('z', 0.5, 1.5)})
        self.apply({'kind': 'timeline_edit', 'action': 'clip_effect', 'clip_id': placed, 'effect_id': 'z', 'enabled': False})
        self.apply({'kind': 'timeline_edit', 'action': 'clip_effect', 'clip_id': placed, 'effect_id': 'z', 'enabled': True})
        snapshot = self.server.m_clipboard_copy({'clip_ids': [placed], 'expected_revision': self.server._session.history.revision})
        short = self.short('Tall', 3)
        self.switch(short)
        self.apply({'kind': 'timeline_edit', 'action': 'paste_clips', 'snapshot': snapshot, 'track_id': 'v2', 'start_frame': 0})
        pasted = self.placed()
        with self.assertRaisesRegex(RpcError, NO_EFFECTS):
            self.server._emphasize_broll({'clip_ids': [pasted], 'provider': 'fake', 'model': 'fake'})
        self.refused({'kind': 'overlay_effect_set', 'clip_id': 'x', 'effect': zoom('y', 0.5, 1.5)})
        self.refused({'kind': 'timeline_edit', 'action': 'clip_effect_set', 'clip_id': pasted, 'effect': highlight('h', 1, 2)})
        self.refused({'kind': 'timeline_edit', 'action': 'clip_effect', 'clip_id': pasted, 'effect_id': 'z', 'enabled': True})
        self.refused({'kind': 'overlay_effect', 'clip_id': 'x', 'effect_id': 'z', 'enabled': True})
        self.refused({'kind': 'timeline_edit', 'action': 'batch', 'steps': [
            {'action': 'clip_effect', 'clip_id': pasted, 'effect_id': 'z', 'enabled': True}]})
        self.refused({'kind': 'group', 'label': 'x', 'ops': [
            {'kind': 'timeline_edit', 'action': 'clip_effect', 'clip_id': pasted, 'effect_id': 'z', 'enabled': True}]})
        self.apply({'kind': 'timeline_edit', 'action': 'clip_effect', 'clip_id': pasted, 'effect_id': 'z', 'enabled': False})
        self.apply({'kind': 'timeline_edit', 'action': 'clip_effect', 'clip_id': pasted, 'effect_id': 'z', 'remove': True})
        self.assertEqual(next(c for c in self.server._last.layout['clips'] if c['id'] == pasted)['effects'], [])
        with self.assertRaisesRegex(RpcError, 'first sequence'):
            self.server.m_graphics_migrate({})

    def test_batched_effect_still_applies_in_main(self):
        self.ready(media=[{'path': str(self.screen), 'role': 'screencast'}])
        self.apply({'kind': 'timeline_edit', 'action': 'place', 'asset_id': 'screen', 'track_id': 'v2', 'start_frame': 0})
        self.apply({'kind': 'timeline_edit', 'action': 'batch', 'steps': [
            {'action': 'clip_effect_set', 'clip_id': self.placed(), 'effect': highlight('h', 1, 2)}]})
        self.assertEqual([e['id'] for c in self.server._last.layout['clips'] if c['id'] == self.placed()
                          for e in c['effects']], ['h'])


if __name__ == '__main__':
    unittest.main()
