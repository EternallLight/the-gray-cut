import hashlib
import io
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import opentimelineio as otio

from broll_fixtures import tiny_media
from graycut.broll_timeline import OverlayClip
from graycut.ingest import ingest, external_asset
from graycut.models import EditSegment, SpokenToken
from graycut.script_norm import normalize_script
from graycut.server import Server
from graycut.words import CorrectedWord


class BrollEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.take = tiny_media(self.root, 'take.mp4')
        self.screen = tiny_media(self.root, 'screen.mp4', color='red')
        self.intro = tiny_media(self.root, 'intro.mp4', color='green')
        self.silent = tiny_media(self.root, 'silent.mp4', audio=False)
        self.script = self.root / 'script.md'
        self.script.write_text('# Hook\nOpen settings.\n# Demo\nSave changes.\n# Finish\nClose settings.')
        self.asset = ingest([self.take], self.root / 'take-cache')[0]
        self.screen_id = external_asset(self.screen, 30).id
        self.intro_id = external_asset(self.intro, 30).id
        self.silent_id = external_asset(self.silent, 30).id
        self.originals = {p: hashlib.sha256(Path(p).read_bytes()).hexdigest()
                          for p in (self.take, self.screen, self.intro, self.silent)}
        self.server = Server(io.StringIO())
        builder = patch('graycut.server.build_segments', side_effect=self.build)
        builder.start()
        self.addCleanup(builder.stop)
        transcriber = patch('graycut.asr.transcribe', side_effect=self.transcribe)
        transcriber.start()
        self.addCleanup(transcriber.stop)
        self.transcribed = []
        self.contexts = []
        self.emphasis = []

    def build(self, *args, **kwargs):
        spans, tokens = normalize_script(self.script.read_text())
        base = [EditSegment(self.asset.id, span.span_id, i, i + 1, 0, 0, 1,
                            seg_id=str(i)) for i, span in enumerate(spans)]
        words = [CorrectedWord(token.idx, self.asset.id, span.span_id,
                               span.span_id + offset * .5, span.span_id + (offset + 1) * .5,
                               span.text[token.char_lo:token.char_hi], token.char_lo, token.char_hi)
                 for span in spans for offset, token in enumerate(tokens[span.lo:span.hi])]
        spoken = [SpokenToken(word.idx, self.asset.id, word.start, word.end, word.text, 1)
                  for word in words]
        state = SimpleNamespace(assets=[self.asset], by_id={self.asset.id: self.asset},
                                spoken_by_asset={self.asset.id: spoken}, corrected={self.asset.id: words},
                                regions_by_asset={}, tokens=tokens, script_sha='fixture', spans=spans,
                                attempts=[])
        return state, base, {s.span_id: s for s in spans}, {}, {}

    def transcribe(self, asset_id, *args, **kwargs):
        self.transcribed.append(asset_id)
        return [SpokenToken(0, asset_id, 0, 1, 'settings', 1),
                SpokenToken(1, asset_id, 2, 3, 'changes', 1)], [[0, 3]]

    def merged_build(self, *args, **kwargs):
        state, base, spans, stats, forces = self.build(*args, **kwargs)
        return state, [replace(base[0], source_out_s=2), base[2]], spans, stats, forces

    def open(self, seed=True, merged=False):
        if merged:
            self.enterContext(patch('graycut.server.build_segments', side_effect=self.merged_build))
        payload = {'project': str(self.root / 'project'), 'inputs': [self.take],
                   'script': str(self.script)}
        if seed:
            payload['media'] = [{'path': self.screen, 'role': 'screencast'},
                                {'path': self.silent, 'role': 'screencast'},
                                {'path': self.intro, 'role': 'intro'}]
        self.server.m_project_open(payload)
        self.server._align()

    def provider(self, provider, prompt, tools, call, **kwargs):
        context = json.loads(prompt.split('Context:\n', 1)[1])
        def invoke(name, args):
            return json.loads(call(name, args)['content'][0]['text'])
        if 'existing_effects' in context:
            self.emphasis.append((prompt.split('Script:\n', 1)[1].split('\n\nContext:\n')[0], context))
            self.assertTrue(invoke('emphasis_draft', {'effects': []})['valid'])
            return {'summary': 'No emphasis'}
        self.contexts.append(context)
        invoke('screencast_frames', {'asset_id': self.screen_id, 'start': 0, 'end': 2})
        matches = [{'asset_id': self.screen_id, 'source_in_s': 0,
                    'source_out_s': min(2, (slot['end_frame'] - slot['start_frame']) / 15), 'waiting': True,
                    'start_frame': slot['start_frame'], 'end_frame': slot['end_frame'],
                    'reason': 'Generated corresponding action'} for slot in context['slots']]
        self.assertTrue(invoke('section_draft', {'matches': matches, 'unmatched': [], 'excluded': []})['valid'])
        return {'summary': 'Generated match'}

    def fill(self, *sections):
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            return self.server._run_broll({'section_ids': list(sections), 'provider': 'fake', 'model': 'fake'})

    def place(self, clip):
        return self.server.m_edits_apply({'kind': 'overlay_place', 'clip': asdict(clip)})

    def test_headed_raw_source_uses_cached_narration_for_intro_fill_and_reopen(self):
        from graycut.source import save_generation
        _, _, _, _, _ = self.build()
        words = [SpokenToken(i, self.asset.id, i * .5, (i + 1) * .5, text, 1)
                 for i, text in enumerate(['Open', 'settings.', 'Save', 'changes.', 'Close', 'settings.'])]
        project = self.root / 'project'
        generation = save_generation(project, [self.asset], {self.asset.id: words},
                                     {self.asset.id: [[0, 3]]}, 'local', None, [])
        self.server.m_project_open({'project': str(project), 'inputs': [self.take], 'script': str(self.script),
                                    'media': [{'path': self.screen, 'role': 'screencast'},
                                              {'path': self.intro, 'role': 'intro'}]})
        from graycut.edits import save_history
        self.server._session.history = replace(self.server._session.history, source_generation=generation, revision=1)
        save_history(project, self.server._session.history, 0)
        self.server._align()
        clips = self.server._last.segments
        self.assertEqual([(c.kind, c.span_id, c.source_in_s, c.source_out_s) for c in clips],
                         [('source', None, 0, 1), ('external', None, 0, 3), ('source', None, 1, 3)])
        sections = self.server.m_broll_sections({})['sections']
        self.assertEqual([s['spoken_ranges'] for s in sections],
                         [[{'start_frame': 0, 'end_frame': 30}],
                          [{'start_frame': 120, 'end_frame': 150}],
                          [{'start_frame': 150, 'end_frame': 180}]])
        self.assertTrue(all(w['span_id'] is None for w in self.server._words()))
        self.server._prepare_media({'media_ids': [self.screen_id]})
        self.server.m_edits_apply({'kind': 'adjust', 'seg_id': clips[-1].seg_id, 'edge': 'in', 'delta_ms': 500})
        sections = self.server.m_broll_sections({})['sections']
        self.assertEqual(sections[1]['slots'][0]['text'], 'changes.')
        self.assertEqual(sections[1]['spoken_ranges'], [{'start_frame': 120, 'end_frame': 135}])
        self.fill('section:1')
        self.assertEqual(self.contexts[-1]['slots'][0]['text'], 'changes.')
        before = self.server.m_timeline_get({})
        self.server = Server(io.StringIO())
        self.open()
        self.assertEqual(self.server.m_timeline_get({}), before)
        self.assertEqual(self.server.m_broll_sections({})['sections'][1]['slots'][0]['text'], 'changes.')
        self.assertEqual(self.server._session.history.source_generation, generation)

    def test_raw_source_intro_splits_at_hook_end_before_a_pause(self):
        from graycut.edits import save_history
        from graycut.source import save_generation
        timings = [(0, .4), (.4, .9), (1, 1.5), (1.5, 2), (2, 2.5), (2.5, 3)]
        words = [SpokenToken(i, self.asset.id, start, end, text, 1) for i, ((start, end), text)
                 in enumerate(zip(timings, ['Open', 'settings.', 'Save', 'changes.', 'Close', 'settings.']))]
        project = self.root / 'project'
        generation = save_generation(project, [self.asset], {self.asset.id: words},
                                     {self.asset.id: [[0, 3]]}, 'local', None, [])
        self.server.m_project_open({'project': str(project), 'inputs': [self.take], 'script': str(self.script),
                                    'media': [{'path': self.intro, 'role': 'intro'}]})
        self.server._session.history = replace(self.server._session.history, source_generation=generation, revision=1)
        save_history(project, self.server._session.history, 0)
        self.server._align()
        self.assertEqual([(c.kind, c.source_in_s, c.source_out_s) for c in self.server._last.segments],
                         [('source', 0, .9), ('external', 0, 3), ('source', .9, 3)])

    def test_ai_edit_replay_keeps_the_setup_intro(self):
        from graycut.ai_edit import EditRun
        self.test_raw_source_intro_splits_at_hook_end_before_a_pause()
        run = EditRun(str(self.root / 'project'), 'Keep the intro')
        self.assertIn(self.intro_id, [segment.asset_id for segment in run.current])

    def test_cli_replay_keeps_the_setup_intro_and_overlays(self):
        from graycut.pipeline import apply_project_edits
        self.open()
        self.place(OverlayClip('manual', self.screen_id, 0, 1, 120, 30, 1))
        state, base, _, _, _ = self.build()
        segments, _, _, overlays = apply_project_edits(base, state, str(self.root / 'project'))
        self.assertEqual(segments, self.server._last.segments)
        self.assertEqual(overlays, self.server._last.overlays)

    def test_complete_fixture_workflow(self):
        self.open()
        self.assertEqual([(c.asset_id, c.source_in_s, c.source_out_s) for c in self.server._last.segments],
                         [('take', 0, 1), (self.intro_id, 0, 3), ('take', 1, 2), ('take', 2, 3)])
        self.assertEqual(self.server._session.history.cursor, 1)
        prepared = self.server._prepare_media({'media_ids': [self.screen_id, self.silent_id, self.intro_id]})
        self.assertEqual([m['readiness'] for m in prepared['media']], ['ready'])
        self.assertEqual(self.transcribed, [self.screen_id])
        self.assertEqual({m['id']: m['readiness'] for m in self.server.m_media_list({})['media']},
                         {self.screen_id: 'ready', self.silent_id: 'no_audio', self.intro_id: 'pending'})
        self.place(OverlayClip('manual-old', self.screen_id, 0, 1, 120, 30, 1))
        self.place(OverlayClip('manual-new', self.screen_id, 0, .5, 130, 15, 1))
        protected = list(self.server._last.overlays)
        self.assertEqual([(c.start_frame, c.end_frame) for c in protected], [(120, 130), (130, 145), (145, 150)])
        before = self.server._session.history.cursor
        self.fill('section:1', 'section:2')
        self.assertEqual(self.server._session.history.cursor, before + 1)
        self.assertEqual([(script, context['section']['id']) for script, context in self.emphasis],
                         [('# Hook\nOpen settings.\n\n# Demo\nSave changes.\n\n# Finish\nClose settings.', 'section:2')])
        self.assertEqual([(c.start_frame, c.end_frame, c.owner_section_id) for c in self.server._last.overlays],
                         [(120, 130, None), (130, 145, None), (145, 150, None), (150, 180, 'section:2')])
        owned = self.server._last.overlays[-1]
        self.server.m_edits_apply({'kind': 'overlay_split', 'clip_id': owned.clip_id, 'at_frame': 165})
        fragment = self.server._last.overlays[-1]
        self.server.m_edits_apply({'kind': 'overlay_move', 'clip_id': fragment.clip_id, 'start_frame': 60})
        fragment = next(c for c in self.server._last.overlays if c.start_frame == 60)
        self.server.m_edits_apply({'kind': 'overlay_speed', 'clip_id': fragment.clip_id, 'speed': 3})
        self.assertEqual((self.server._last.overlays[0].owner_section_id, self.server._last.overlays[0].speed),
                         ('section:2', 3))
        self.fill('section:1')
        self.assertEqual(len([c for c in self.server._last.overlays if c.owner_section_id == 'section:2']), 2)
        self.fill('section:2')
        self.assertEqual([c for c in self.server._last.overlays if c.owner_section_id is None], protected)
        self.assertEqual([(c.start_frame, c.end_frame, c.speed) for c in self.server._last.overlays
                          if c.owner_section_id == 'section:2'], [(150, 180, 2)])
        before = self.server.m_timeline_get({})
        cursor = self.server._session.history.cursor
        hidden = self.server.m_media_hide({'media_id': self.screen_id})
        self.assertEqual(hidden['timeline'], before)
        self.assertEqual(self.server._session.history.cursor, cursor)
        self.server = Server(io.StringIO())
        self.open()
        self.assertEqual(self.server.m_timeline_get({}), before)
        self.server.m_edits_apply({'kind': 'delete', 'seg_id': '0'})
        self.assertEqual(self.server.m_timeline_get({})['overlays'], before['overlays'])
        self.assertEqual(len(self.server._last.segments), 3)
        xml, output = self.root / 'edit.xml', self.root / 'edit.otio'
        self.server.m_export({'out_xml': str(xml), 'out_otio': str(output)})
        v2 = ET.parse(xml).findall('./sequence/media/video/track')[1].findall('clipitem')
        self.assertEqual([(int(c.findtext('start')), int(c.findtext('end'))) for c in v2],
                         [(120, 130), (130, 145), (145, 150), (150, 180)])
        timeline = otio.adapters.read_from_file(str(output))
        self.assertEqual([c.effects[0].time_scalar for c in timeline.tracks[1].find_clips()], [1, 1, 1, 2])
        def render_v1(segments, assets, out, cache, **kwargs):
            self.assertEqual(segments, self.server._last.segments)
            self.assertEqual([c.asset_id for c in segments], [self.intro_id, 'take', 'take'])
            self.assertNotIn('overlays', kwargs)
            return {'rendered_frames': 150}
        with patch('graycut.render.render', side_effect=render_v1):
            self.assertEqual(self.server._render({'out': str(self.root / 'v1.mp4')})['rendered_frames'], 150)
        self.assertEqual({p: hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in self.originals}, self.originals)

    def test_cross_heading_clip_keeps_corrected_word_section_context(self):
        self.open(seed=False, merged=True)
        self.server.m_media_add({'paths': [self.screen], 'role': 'screencast'})
        self.server._prepare_media({'media_ids': [self.screen_id]})
        self.assertEqual([w['span_id'] for w in self.server.m_words_get({})['words']], [0, 0, 1, 1, 2, 2])
        sections = self.server.m_broll_sections({})['sections']
        self.assertEqual([s['slots'] for s in sections], [
            [{'section_id': 'section:0', 'start_frame': 0, 'end_frame': 30, 'text': 'Open settings.'}],
            [{'section_id': 'section:1', 'start_frame': 30, 'end_frame': 60, 'text': 'Save changes.'}],
            [{'section_id': 'section:2', 'start_frame': 60, 'end_frame': 90, 'text': 'Close settings.'}]])
        self.fill('section:0', 'section:1')
        self.assertEqual({c['section']['id']: c['slots'][0]['text'] for c in self.contexts},
                         {'section:0': 'Open settings.', 'section:1': 'Save changes.'})

    def test_late_intro_after_cross_heading_clip_precedes_next_section(self):
        self.open(seed=False, merged=True)
        self.server.m_media_add({'paths': [self.screen], 'role': 'screencast'})
        wire = self.place(OverlayClip('fixed', self.screen_id, 0, 1, 30, 30, 1))['timeline']['overlays']
        self.server.m_media_add({'paths': [self.intro], 'role': 'intro'})
        self.assertEqual([(c.asset_id, c.source_in_s, c.source_out_s) for c in self.server._last.segments],
                         [('take', 0, 1), (self.intro_id, 0, 3), ('take', 1, 2), ('take', 2, 3)])
        self.server._move_history(-1)
        self.assertEqual([(c.source_in_s, c.source_out_s) for c in self.server._last.segments], [(0, 2), (2, 3)])
        self.assertEqual([m['id'] for m in self.server.m_media_list({})['media']], [self.screen_id, self.intro_id])
        self.server._move_history(1)
        before = self.server.m_timeline_get({})
        self.assertEqual(before['overlays'], [{**wire[0], 'timeline_start': {'num': 120, 'den': 30}}])
        self.server.m_media_hide({'media_id': self.intro_id})
        self.assertEqual(self.server.m_timeline_get({}), before)
        self.server = Server(io.StringIO())
        self.open(seed=False)
        self.assertEqual(self.server.m_timeline_get({}), before)

    def test_late_intro_splits_a_hand_edited_cross_heading_clip_and_pushes_later_clips(self):
        self.open(seed=False, merged=True)
        self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'trim', 'clip_id': 'segment:2',
                                  'source_in_s': 2.0, 'source_out_s': 2.9})
        self.server.m_media_add({'paths': [self.screen], 'role': 'screencast'})
        self.place(OverlayClip('fixed', self.screen_id, 0, 1, 45, 30, 1))
        before = {c['id']: c for c in self.server.m_timeline_get({})['track_layout']['clips']}
        self.server.m_media_add({'paths': [self.intro], 'role': 'intro'})
        op = self.server._session.history.active[-1]
        right = 'segment:' + op['intro_split']['right_seg_id']
        clips = {c['id']: c for c in self.server.m_timeline_get({})['track_layout']['clips']}
        self.assertEqual([(c.asset_id, c.source_in_s, c.source_out_s) for c in self.server._last.segments],
                         [('take', 0, 1), (self.intro_id, 0, 3), ('take', 1, 2), ('take', 2, 2.9)])
        self.assertEqual([(i, clips[i]['track_id'], clips[i]['start_frame'], clips[i]['duration_frames'])
                          for i in ('segment:0', 'segment:intro:' + str(op['id']), right, 'segment:2')],
                         [('segment:0', 'v1', 0, 30), ('segment:intro:' + str(op['id']), 'v1', 30, 90),
                          (right, 'v1', 120, 30), ('segment:2', 'v1', 150, 27)])
        self.assertEqual([clips['audio:' + i]['start_frame'] for i in ('segment:0', right, 'segment:2')], [0, 120, 150])
        self.assertEqual(clips['audio:' + right]['link_id'], right)
        self.assertEqual(clips['overlay:fixed']['start_frame'], before['overlay:fixed']['start_frame'] + 90)
        self.server._move_history(-1)
        self.assertEqual({c['id']: c for c in self.server.m_timeline_get({})['track_layout']['clips']}, before)

    def test_late_intro_after_a_sped_up_hook_lands_at_its_timeline_end_and_pushes_every_track(self):
        self.open(seed=False)
        self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'speed', 'clip_id': 'segment:0', 'speed': 2.0})
        self.server.m_media_add({'paths': [self.screen], 'role': 'screencast'})
        self.place(OverlayClip('early', self.screen_id, 0, 1, 0, 10, 1))
        self.place(OverlayClip('late', self.screen_id, 0, 1, 45, 30, 1))
        before = self.server.m_timeline_get({})['track_layout']['clips']
        self.server.m_media_add({'paths': [self.intro], 'role': 'intro'})
        op = self.server._session.history.active[-1]
        self.assertEqual((op['kind'], op['after_seg_id'], 'intro_split' in op), ('intro_place', '0', False))
        clips = {c['id']: c for c in self.server.m_timeline_get({})['track_layout']['clips']}
        intro = 'segment:intro:' + str(op['id'])
        self.assertEqual([(clips[i]['track_id'], clips[i]['start_frame'], clips[i]['duration_frames'])
                          for i in (intro, 'audio:' + intro)], [('v1', 15, 90), ('a1', 15, 90)])
        for clip in before:
            with self.subTest(clip=clip['id']):
                self.assertEqual((clips[clip['id']]['track_id'], clips[clip['id']]['start_frame']),
                                 (clip['track_id'], clip['start_frame'] + (90 if clip['start_frame'] >= 15 else 0)))

    def test_late_intro_splits_a_moved_sped_up_cross_heading_clip_at_the_hook_end(self):
        self.open(seed=False, merged=True)
        self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'speed', 'clip_id': 'segment:0', 'speed': 2.0})
        self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'move', 'clip_id': 'segment:0', 'start_frame': 10})
        self.server.m_media_add({'paths': [self.screen], 'role': 'screencast'})
        self.place(OverlayClip('early', self.screen_id, 0, 1, 0, 10, 1))
        self.place(OverlayClip('late', self.screen_id, 0, 1, 45, 30, 1))
        before = {c['id']: c for c in self.server.m_timeline_get({})['track_layout']['clips']}
        self.server.m_media_add({'paths': [self.intro], 'role': 'intro'})
        op = self.server._session.history.active[-1]
        self.assertEqual(op['intro_split']['source_at_s'], 1.0)
        self.assertEqual([(c.asset_id, c.source_in_s, c.source_out_s) for c in self.server._last.segments],
                         [('take', 0, 1), (self.intro_id, 0, 3), ('take', 1, 2), ('take', 2, 3)])
        clips = {c['id']: c for c in self.server.m_timeline_get({})['track_layout']['clips']}
        intro, right = 'segment:intro:' + str(op['id']), 'segment:' + op['intro_split']['right_seg_id']
        self.assertEqual([(i, clips[i]['track_id'], clips[i]['start_frame'], clips[i]['duration_frames'])
                          for i in ('segment:0', intro, right, 'segment:2')],
                         [('segment:0', 'v1', 10, 15), (intro, 'v1', 25, 90), (right, 'v1', 115, 15),
                          ('segment:2', 'v1', before['segment:2']['start_frame'] + 90, 30)])
        self.assertEqual([clips[i]['start_frame'] for i in ('overlay:early', 'overlay:late')],
                         [0, before['overlay:late']['start_frame'] + 90])

    def test_seeded_intro_splits_aligned_cross_heading_clip(self):
        with patch('graycut.server.build_segments', side_effect=self.merged_build):
            self.open()
            self.assertEqual([(c.asset_id, c.source_in_s, c.source_out_s) for c in self.server._last.segments],
                             [('take', 0, 1), (self.intro_id, 0, 3), ('take', 1, 2), ('take', 2, 3)])
            self.assertEqual(self.server._session.history.cursor, 1)
            self.server._move_history(-1)
            self.assertEqual([(c.source_in_s, c.source_out_s) for c in self.server._last.segments], [(0, 2), (2, 3)])
            self.server._move_history(1)
            self.assertEqual(len(self.server._last.segments), 4)

    def test_invalid_intro_split_is_atomic(self):
        self.open(seed=False, merged=True)
        self.server.m_media_add({'paths': [self.intro], 'role': 'intro'})
        op = self.server._session.history.ops[-1]
        self.server._move_history(-1)
        before = self.server._session.history
        for split in ({'source_at_s': 2, 'right_seg_id': 'new', 'right_span_id': 1},
                      {'source_at_s': float('nan'), 'right_seg_id': 'new', 'right_span_id': 1},
                      {'source_at_s': 1, 'right_seg_id': '2', 'right_span_id': 1}):
            with self.subTest(split=split):
                from graycut.server import RpcError
                with self.assertRaises(RpcError):
                    self.server.m_edits_apply({**op, 'intro_split': split})
                self.assertEqual(self.server._session.history, before)
                self.assertEqual([m['role'] for m in self.server.m_media_list({})['media']], ['intro'])

    def test_malformed_intro_metadata_with_split_is_rejected(self):
        self.open(seed=False, merged=True)
        self.server.m_media_add({'paths': [self.intro], 'role': 'intro'})
        op = self.server._session.history.ops[-1]
        self.server._move_history(-1)
        from graycut.server import RpcError
        with self.assertRaises(RpcError):
            self.server.m_edits_apply({**op, 'intro_segment': None})

    def test_realign_keeps_import_when_accepted_intro_split_is_unavailable(self):
        self.open(seed=False, merged=True)
        self.server.m_media_add({'paths': [self.intro], 'role': 'intro'})
        original_build = self.build
        def shorter_build(*args, **kwargs):
            state, base, spans, stats, forces = original_build(*args, **kwargs)
            return state, [replace(base[0], source_out_s=.5)], spans, stats, forces
        with patch('graycut.server.build_segments', side_effect=shorter_build):
            self.server._align()
        self.assertEqual([m['id'] for m in self.server.m_media_list({})['media']], [self.intro_id])
        self.assertEqual([(c.source_in_s, c.source_out_s) for c in self.server._last.segments], [(0, .5)])
        self.assertEqual(self.server._last.edit_log[-1]['status'], 'orphaned')

    def test_intro_right_span_uses_next_owner_when_word_starts_snap_together(self):
        original_build = self.merged_build
        def colliding_build(*args, **kwargs):
            state, base, spans, stats, forces = original_build(*args, **kwargs)
            words = state.corrected[self.asset.id]
            words[1] = replace(words[1], start=.985, end=1)
            return state, base, spans, stats, forces
        with patch('graycut.server.build_segments', side_effect=colliding_build):
            self.open(seed=False)
            self.server.m_media_add({'paths': [self.intro], 'role': 'intro'})
            self.assertEqual(self.server._session.history.ops[-1]['intro_split']['right_span_id'], 1)
            self.server.m_edits_apply({'kind': 'drop_span', 'span_id': 0})
            self.assertEqual([(c.asset_id, c.source_in_s, c.source_out_s) for c in self.server._last.segments],
                             [(self.intro_id, 0, 3), ('take', 1, 2), ('take', 2, 3)])

    def test_intro_split_accepts_snapped_frames_near_fractional_source_edges(self):
        original_build = self.build
        for source_out, boundary, timings in (
                (1.01, 1, [(.01, .015), (.02, .03), (.04, .45), (.5, 1)]),
                (.99, 29, [(.01, .45), (.5, .96), (.97, .98), (.985, .99)])):
            with self.subTest(boundary=boundary):
                def fractional_build(*args, **kwargs):
                    state, base, spans, stats, forces = original_build(*args, **kwargs)
                    state.corrected[self.asset.id] = [replace(word, start=start, end=end)
                        for word, (start, end) in zip(state.corrected[self.asset.id], timings)]
                    return state, [replace(base[0], source_in_s=.01, source_out_s=source_out)], spans, stats, forces
                self.root = self.root / f'edge-{boundary}'
                self.root.mkdir()
                self.server = Server(io.StringIO())
                with patch('graycut.server.build_segments', side_effect=fractional_build):
                    self.open()
                    self.assertEqual([(c.asset_id, c.source_in_s, c.source_out_s) for c in self.server._last.segments],
                                     [('take', .01, boundary / 30), (self.intro_id, 0, 3),
                                      ('take', boundary / 30, source_out)])
                    before = self.server.m_timeline_get({})
                    self.assertEqual([c['duration']['num'] for c in before['segments']],
                                     [boundary, 90, 30 - boundary])
                    self.server._move_history(-1)
                    self.assertEqual([(c.source_in_s, c.source_out_s) for c in self.server._last.segments],
                                     [(.01, source_out)])
                    self.server._move_history(1)
                    self.server = Server(io.StringIO())
                    self.open()
                    self.assertEqual(self.server.m_timeline_get({}), before)


if __name__ == '__main__':
    unittest.main()
