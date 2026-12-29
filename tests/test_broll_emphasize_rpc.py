import hashlib
import json
import unittest
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_adding_takes import ProjectSteps
from graycut.broll_run import result_path
from graycut.broll_timeline import OverlayClip
from graycut.edits import load_history, save_history
from graycut.models import Asset, EditSegment, SpokenToken
from graycut.script_norm import normalize_script
from graycut.server import GRAPHICS_BEHIND, RpcError, Server
from graycut.words import CorrectedWord


class BrollEmphasizeTests(ProjectSteps, unittest.TestCase):
    def setUp(self):
        self.start(lambda: self.asset(self.root/'1.mp4'))
        self.script.write_text('# Hook\nOpen the settings panel.\n# Demo\nSave the new changes.')
        for name in ('1.mp4', 'screen.mp4'):
            (self.root/name).write_bytes(name.encode())
        self.enterContext(patch('graycut.broll_media.ingest.external_asset', side_effect=self.asset))
        self.enterContext(patch('graycut.broll_run.screencast_status', return_value={'readiness': 'ready', 'words': []}))
        self.enterContext(patch('graycut.broll_run.inspect_frames', side_effect=self.frames))
        self.enterContext(patch('graycut.broll_run.region_change', return_value=None))
        self.contexts, self.failed_section, self.partial = [], None, None

    def asset(self, path, *args, **kwargs):
        return Asset(Path(path).stem, str(Path(path).resolve()), Path(path).name, 100, '30/1', '30/1', 30,
                     1920, 1080, 48000, 1, 'a'*64, is_external=True)

    def build(self, *args, **kwargs):
        spans, tokens = normalize_script(self.script.read_text())
        take = self.take()
        scale = getattr(self, 'word_time_scale', 1)
        words = [CorrectedWord(token.idx, take.id, span.span_id, span.span_id*40+(.5+offset)*scale,
                               span.span_id*40+(1.3+offset)*scale, span.text[token.char_lo:token.char_hi],
                               token.char_lo, token.char_hi)
                 for span in spans for offset, token in enumerate(tokens[span.lo:span.hi])]
        spoken = [SpokenToken(w.idx, take.id, w.start, w.end, w.text, 1) for w in words]
        state = SimpleNamespace(assets=[take], by_id={take.id: take}, spoken_by_asset={take.id: spoken},
                                corrected={take.id: words}, regions_by_asset={}, tokens=tokens,
                                script_sha=hashlib.sha256(self.script.read_bytes()).hexdigest(), spans=spans, attempts=[])
        segments = [EditSegment(take.id, s.span_id, s.span_id*40, s.span_id*40+30*scale, 0, 0, 1,
                                seg_id=str(s.span_id)) for s in spans]
        return state, segments, {s.span_id: s for s in spans}, {}, {}

    def frames(self, asset, start, end, *args, **kwargs):
        return {'inspected': [{'asset_id': asset.id, 'time': start, 'image_id': str(start)}],
                'next_start': None, 'content': []}

    def plan(self, mode='plan', effects=False):
        from graycut.visual_brief import estimate_times
        from graycut.broll_sections import parse_sections
        md = self.script.read_text()
        spans = normalize_script(md)[0]
        sections = parse_sections(md, spans)
        times = estimate_times(sections, spans)
        owners = {i: section.id for section in sections for i in section.span_ids}
        clips = [OverlayClip('plan'+str(i), 'screen', 10+i*10, 10+i*10+(round(b*30)-round(a*30))/30,
                             round(a*30), round(b*30)-round(a*30), 1, owners[i], 'plan',
                             effects=[self.effect(10+i*10)] if effects else []) for i, (a, b) in times.items()]
        op = dict(kind='broll_replace', run_id='plan', section_ids=['section:0', 'section:1'],
                  clips=[asdict(c) for c in clips], results=[{'section_id': 'section:0'}, {'section_id': 'section:1'}])
        session = self.server._session
        path = result_path(self.project, 'plan')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(op))
        (path.parent/'capture.json').write_text(json.dumps(dict(mode=mode,
            script_sha256=hashlib.sha256(self.script.read_bytes()).hexdigest())))
        saved = session.history.append(op)
        save_history(self.project, saved, session.history.revision)
        session.history = saved
        self.server._reapply()

    @staticmethod
    def effect(source):
        return dict(id='old', kind='highlight', in_s=source, out_s=source+1,
                    rect=[.1, .1, .1, .1], enabled=True)

    def prepared(self, curated=False, effects=False):
        self.open(media=[('screen.mp4', 'screencast')])
        self.plan(effects=effects)
        if curated:
            self.edit(action='move', clip_id='overlay:plan0', start_frame=6)
            self.edit(action='place', asset_id='screen', track_id='v3', start_frame=450,
                      source_in_s=40, source_out_s=42)
        self.open(takes=True)

    def provider(self, provider, prompt, tools, call, **kwargs):
        context = json.loads(prompt.split('Context:\n', 1)[1])
        self.contexts.append(context)
        sid = context['section']['id']
        if sid == self.failed_section:
            raise ValueError('Section failed on purpose')
        effects = []
        for clip in context['clips']:
            start = clip['source_in_s']+.1
            end = min(start+1, clip['source_out_s'])
            rect = [.1, .1, .1, .1]
            call('screencast_frames', dict(asset_id=clip['asset_id'], start=start, end=end, crop=rect))
            effects.append(dict(clip_id=clip['clip_id'], kind='highlight', in_s=start, out_s=end, rect=rect))
        reply = call('emphasis_draft', {'effects': effects})
        self.assertTrue(json.loads(reply['content'][0]['text'])['valid'], reply)
        if sid == self.partial:
            raise ValueError('Stopped after a valid draft')
        return {'text': 'Done'}

    def emphasize(self, **params):
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            return self.server._emphasize_broll(dict(provider='fake', model='fake',
                **(params or {'section_ids': ['section:0', 'section:1']})))['broll']

    def views(self):
        from graycut.screencast_update import screencast_clips
        last = self.server._last
        return screencast_clips(last.layout, last.overlays, last.media.values())

    def test_a_zoom_on_a_clicked_corner_hides_the_head_until_it_is_turned_on_by_hand(self):
        self.prepared()
        clicks = self.project/'cache'/'clicks'/f'{"a"*64}.json'
        clicks.parent.mkdir(parents=True, exist_ok=True)
        clicks.write_text(json.dumps([[10.5, .875, .85], [20.5, .175, .15]]))
        def provider(name, prompt, tools, call, **kwargs):
            context = json.loads(prompt.split('Context:\n', 1)[1])
            clip, = context['clips']
            _, x, y = clip['clicks'][0]
            rect = [x-.075, y-.05, .15, .1]
            start = clip['source_in_s']
            call('screencast_frames', dict(asset_id='screen', start=start, end=start+1))
            reply = call('emphasis_draft', {'effects': [
                dict(clip_id=clip['clip_id'], kind='zoom', in_s=start, rect=rect, stays_in=True)]})
            self.assertTrue(json.loads(reply['content'][0]['text'])['valid'], reply)
            return {}
        heads = lambda: [(c.clip_id, len(c.effects), c.talking_head) for c in self.server._last.overlays]
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            self.server._emphasize_broll(dict(provider='fake', model='fake', section_ids=['section:0', 'section:1']))
        self.assertEqual(heads(), [('plan0', 1, False), ('plan1', 1, True)])
        self.server.m_edits_apply(dict(kind='overlay_props', clip_id='plan0', talking_head=True))
        self.open(takes=True)
        self.assertEqual(heads(), [('plan0', 1, True), ('plan1', 1, True)])

    def test_first_cut_snapshot_and_write_failure(self):
        from graycut.screencast_update import script_estimates, write_first_cut
        self.prepared(curated=True)
        path = self.project/'broll/first-cut.json'
        before = path.read_bytes()
        snapshot = json.loads(before)
        self.assertEqual(snapshot['estimates'], {str(i): list(v) for i, v in script_estimates(self.script.read_text()).items()})
        self.assertEqual([c['origin'] for c in snapshot['clips']], ['ai', 'ai', 'hand'])
        self.assertEqual(snapshot['clips'][0]['plan_sha256'], hashlib.sha256(self.script.read_bytes()).hexdigest())
        write_first_cut(self.project, b'other', None, [], [])
        self.assertEqual(path.read_bytes(), before)
        self.project = self.root/'failed-snapshot'
        self.open(media=[('screen.mp4', 'screencast')])
        with patch('graycut.screencast_update.atomic_write', side_effect=OSError('Disk unavailable')):
            self.open(takes=True)
        self.assertTrue(self.server._last.segments)
        self.assertFalse((self.project/'broll/first-cut.json').exists())

    def test_stale_is_read_only_and_reports_hand_placement(self):
        self.prepared(curated=True)
        before = {str(p): p.read_bytes() for p in self.project.rglob('*') if p.is_file()}
        revision = self.server._session.history.revision
        result = self.server.m_broll_stale({})
        self.assertEqual(result['stale'], 3)
        self.assertEqual(result['moves'], 2)
        self.assertEqual(result['report']['left'][0]['reason'], 'placed_by_hand')
        self.assertEqual(self.server._session.history.revision, revision)
        self.assertEqual({str(p): p.read_bytes() for p in self.project.rglob('*') if p.is_file()}, before)

    def test_move_emphasize_undo_redo_and_reopen(self):
        from graycut.broll_run import span_frames, word_frames
        from graycut.screencast_update import script_estimates, time_map
        self.prepared(curated=True)
        before, original = self.server.m_timeline_get({}), {v['id']: v for v in self.views()}
        revision = self.server._session.history.revision
        mapping = time_map(script_estimates(self.script.read_text()), span_frames(word_frames(self.server._broll_words())))
        result = self.emphasize()
        self.assertEqual(result['revision'], revision+1)
        for view in self.views():
            old = original[view['id']]
            self.assertEqual(view['asset_id'], old['asset_id'])
            self.assertEqual(view['source_in_s'], old['source_in_s'])
            self.assertEqual(view['start_frame'], round(mapping.to_real(old['start_frame'])) if old['origin'] == 'ai'
                             else old['start_frame'])
            self.assertEqual(bool(view['effects']), old['origin'] == 'ai')
        self.assertTrue(all(c.effects for c in self.server._last.overlays))
        self.assertEqual([op['kind'] for op in self.server._session.history.ops][-1], 'screencast_update')
        after = self.server.m_timeline_get({})
        self.server._move_history(-1)
        self.assertEqual(self.server.m_timeline_get({}), before)
        self.server._move_history(1)
        self.assertEqual(self.server.m_timeline_get({}), after)
        with patch('graycut.broll_run.region_change', side_effect=AssertionError('No decoding during replay')):
            self.open(takes=True)
        self.assertEqual(self.server.m_timeline_get({}), after)
        capture = json.loads((result_path(self.project, result['run_id']).parent/'capture.json').read_text())
        self.assertEqual(capture['mode'], 'emphasis')

    def test_first_alignment_uses_estimated_bounds_after_restoring_a_pause(self):
        from graycut.broll_run import span_frames, word_frames
        from graycut.screencast_update import script_estimates, time_map
        self.word_time_scale = 1/30
        self.prepared()
        estimated = {v['id']: v for v in self.views()}
        self.server.m_edits_apply(dict(kind='group', footprint=True, ops=[
            dict(kind='restore_pause', seg_id='0', edge='out', ms=240)]))
        shifted = {v['id']: v for v in self.views()}
        self.assertEqual(shifted['overlay:plan0']['duration_frames'], estimated['overlay:plan0']['duration_frames']+7)
        self.assertEqual(shifted['overlay:plan1']['start_frame'], estimated['overlay:plan1']['start_frame']+7)
        mapping = time_map(script_estimates(self.script.read_text()), span_frames(word_frames(self.server._broll_words())))

        self.assertEqual(self.server.m_broll_stale({})['moves'], 2)
        self.edit(action='move', clip_id='overlay:plan1', start_frame=shifted['overlay:plan1']['start_frame']+6)
        self.assertEqual(self.server.m_broll_stale({})['report']['moved'], ['overlay:plan0'])
        self.server._move_history(-1)
        self.assertCountEqual(self.emphasize()['report']['moved'], estimated)
        for view in self.views():
            old = estimated[view['id']]
            start, end = (round(mapping.to_real(frame)) for frame in
                          (old['start_frame'], old['start_frame']+old['duration_frames']))
            self.assertEqual((view['start_frame'], view['duration_frames']), (start, end-start))
        self.assertEqual(self.server.m_broll_stale({})['moves'], 0)

    def test_alignment_keeps_screencasts_cut_by_hand_before_building_cut(self):
        for action in ('split_clips', 'overlay_split', 'ripple_delete', 'place', 'overlay_place'):
            with self.subTest(action=action):
                self.project = self.root/action
                self.word_time_scale = 1/30
                self.open(media=[('screen.mp4', 'screencast')])
                self.plan()
                clip = next(v for v in self.views() if v['id'] == 'overlay:plan1')
                middle = clip['start_frame']+clip['duration_frames']//2
                if action == 'overlay_split':
                    self.server.m_edits_apply(dict(kind='overlay_split', clip_id='plan1', at_frame=middle))
                elif action == 'overlay_place':
                    session = self.server._session
                    history = session.history.append(dict(kind='overlay_place',
                        clip=asdict(OverlayClip('hand', 'screen', 40, 40.1, middle, 3, 1))))
                    save_history(self.project, history, session.history.revision)
                elif action == 'ripple_delete':
                    self.edit(action='batch', steps=[dict(action=action, clip_id=clip['id'], asset_id='screen',
                        source_in_s=clip['source_in_s']+10/30, source_out_s=clip['source_in_s']+20/30)])
                elif action == 'place':
                    self.edit(action=action, asset_id='screen', track_id='v2', start_frame=middle,
                              source_in_s=40, source_out_s=40.1)
                else:
                    self.edit(action=action, clip_ids=[clip['id']], at_frame=middle)
                self.open(takes=True)
                self.server.m_edits_apply(dict(kind='group', footprint=True, ops=[
                    dict(kind='restore_pause', seg_id='0', edge='out', ms=240)]))
                self.assertEqual(sum(v['id'].startswith(clip['id']) for v in self.views()), 2)
                self.assertEqual(self.server.m_broll_stale({})['report']['moved'], ['overlay:plan0'])

    def test_alignment_keeps_screencast_pieces_cut_by_narration_shorten(self):
        self.word_time_scale = 1/30
        self.prepared()
        self.server.m_edits_apply(dict(kind='group', footprint=True, ops=[
            dict(kind='adjust', seg_id='0', edge='out', delta_ms=-333)]))
        pieces = {v['id'] for v in self.views() if v['id'].startswith('overlay:plan0')}
        self.assertEqual(len(pieces), 2)
        report = self.server.m_broll_stale({})['report']
        self.assertTrue(pieces.isdisjoint(report['moved'] + report['removed']), report)

    def test_align_meets_the_next_clip_without_covering_the_section_break(self):
        from graycut.broll_run import span_frames, word_frames
        self.script.write_text('# Hook\nOpen the settings panel. Save the new changes.\n'
                               '# Demo\nOpen the second panel. Close the last window.')
        self.prepared()
        spoken = span_frames(word_frames(self.server._broll_words()))
        result = self.emphasize()
        actual = {v['id']: (v['start_frame'], v['start_frame']+v['duration_frames']) for v in self.views()}
        self.assertEqual(actual, {
            'overlay:plan0': (spoken[0][0], spoken[1][0]),
            'overlay:plan1': spoken[1],
            'overlay:plan2': (spoken[2][0], spoken[3][0]),
            'overlay:plan3': spoken[3],
        })
        self.assertEqual(set(result['report']['moved']), set(actual))

    def test_align_joins_planned_clips_shifted_by_a_pause(self):
        from graycut.broll_run import span_frames, word_frames
        self.word_time_scale = 1/30
        self.script.write_text('# Hook\nOpen the settings panel. Save the new changes.')
        self.prepared()
        self.server.m_edits_apply(dict(kind='group', footprint=True, ops=[
            dict(kind='restore_pause', seg_id='0', edge='out', ms=240)]))
        spoken = span_frames(word_frames(self.server._broll_words()))
        result = self.emphasize(section_ids=['section:0'])
        actual = {v['id']: (v['start_frame'], v['start_frame']+v['duration_frames']) for v in self.views()}
        self.assertEqual(actual, {'overlay:plan0': (spoken[0][0], spoken[1][0]), 'overlay:plan1': spoken[1]})
        self.assertCountEqual(result['report']['moved'], actual)

    def test_align_can_move_when_the_join_is_occupied(self):
        from graycut.broll_run import span_frames, word_frames
        self.script.write_text('# Hook\nOpen the settings panel. Save the new changes.')
        self.prepared()
        spoken = span_frames(word_frames(self.server._broll_words()))
        self.edit(action='place', asset_id='screen', track_id='v2', start_frame=spoken[0][1],
                  source_in_s=40, source_out_s=41)
        result = self.emphasize(section_ids=['section:0'])
        actual = {v['id']: (v['start_frame'], v['start_frame']+v['duration_frames']) for v in self.views()
                  if v['origin'] == 'ai'}
        self.assertEqual(actual, {f'overlay:plan{i}': bounds for i, bounds in spoken.items()})
        self.assertEqual(set(result['report']['moved']), set(actual))

    def test_align_leaves_unassigned_narration_uncovered(self):
        from graycut.broll_run import span_frames, word_frames
        self.script.write_text('# Hook\nOpen the settings panel. Save the new changes.')
        self.prepared()
        words = self.server._broll_words()
        spoken = span_frames(word_frames(words))
        words.append({**words[0], 'span_id': None, 'start_ms': 10_000, 'end_ms': 11_000,
                      'text': 'A new sentence goes here.'})
        with patch.object(self.server, '_broll_words', return_value=sorted(words, key=lambda w: w['start_ms'])):
            result = self.emphasize(section_ids=['section:0'])
        actual = {v['id']: (v['start_frame'], v['start_frame']+v['duration_frames']) for v in self.views()}
        self.assertEqual(actual, {f'overlay:plan{i}': bounds for i, bounds in spoken.items()})
        self.assertEqual(set(result['report']['moved']), set(actual))

    def test_align_stops_at_spoken_end_when_the_next_clip_stays_put(self):
        from graycut.broll_run import span_frames, word_frames
        self.script.write_text('# Hook\nOpen the "settings panel." Save the new changes.')
        self.prepared()
        words = [{**w, 'start_ms': w['start_ms']/4, 'end_ms': w['end_ms']/4} if w['span_id'] == 0 else w
                 for w in self.server._broll_words()]
        self.enterContext(patch.object(self.server, '_broll_words', return_value=words))
        spoken = span_frames(word_frames(words))
        self.edit(action='place', asset_id='screen', track_id='v2', start_frame=spoken[1][0],
                  source_in_s=40, source_out_s=41)
        result = self.emphasize(section_ids=['section:0'])
        first = next(v for v in self.views() if v['id'] == 'overlay:plan0')
        self.assertEqual((first['start_frame'], first['start_frame']+first['duration_frames']), spoken[0])
        self.assertEqual([r['reason'] for r in result['report']['left']], ['blocked'])

    def test_section_targets_hand_placed_motion_and_neighbour_effects(self):
        self.prepared(curated=True, effects=True)
        self.edit(action='clip_effect', clip_id='overlay:plan0', effect_id='old', remove=True)
        self.edit(action='place', asset_id='screen', track_id='v3', start_frame=1200,
                  source_in_s=50, source_out_s=52)
        unticked = self.views()[-1]['id']
        self.edit(action='place', asset_id='screen', track_id='v3', start_frame=0,
                  source_in_s=60, source_out_s=62)
        motion = self.views()[-1]['id']
        self.edit(action='clip_motion', clip_id=motion, motion={'offset_x': 0, 'offset_y': 0, 'scale': 1.1})
        self.assertEqual(self.server.m_broll_stale({})['emphasis_targets'], {'section:0': ['overlay:plan0']})
        self.emphasize(section_ids=['section:0'])
        by_id = {v['id']: v for v in self.views()}
        self.assertFalse(by_id[unticked]['effects'])
        self.assertFalse(by_id[motion]['effects'])
        self.assertFalse(next(v for v in by_id.values() if v['source_in_s'] == 40)['effects'])
        self.assertTrue(by_id['overlay:plan0']['effects'])
        self.assertTrue(self.contexts[0]['existing_effects'])

    def test_named_clips_skip_existing_effects(self):
        self.prepared(effects=True)
        self.edit(action='clip_effect', clip_id='overlay:plan1', effect_id='old', remove=True)
        target = 'overlay:plan1'
        result = self.emphasize(clip_ids=['overlay:plan0', target])
        self.assertIn('overlay:plan0', result['skipped'])
        self.assertEqual([c['clip_id'] for c in self.contexts[0]['clips']], [target])

    def test_hand_placements_and_pasted_copies_keep_every_component(self):
        self.prepared(curated=True)
        snapshot = self.server.m_clipboard_copy(dict(clip_ids=['overlay:plan0'],
            expected_revision=self.server._session.history.revision))
        self.edit(action='paste_clips', snapshot=snapshot, start_frame=2000)
        before = deepcopy([c for c in self.server._last.layout['clips'] if c['origin_kind'] == 'placed'])
        result = self.emphasize()
        after = [c for c in self.server._last.layout['clips'] if c['origin_kind'] == 'placed']
        self.assertTrue(any(c['id'].startswith('copy:') for c in before))
        self.assertTrue(any(c['kind'] == 'audio' for c in before))
        self.assertEqual(after, before)
        self.assertTrue({c['id'] for c in before if c['kind'] == 'video'} <= set(result['skipped']))

    def test_unlinked_audio_stays_during_emphasis_and_replay(self):
        self.prepared(curated=True)
        self.edit(action='unlink', clip_id='overlay:plan0')
        self.edit(action='move', clip_id='audio:overlay:plan0', start_frame=300)
        before = deepcopy(next(c for c in self.server._last.layout['clips'] if c['id'] == 'audio:overlay:plan0'))
        self.emphasize()
        self.assertEqual(next(c for c in self.server._last.layout['clips'] if c['id'] == before['id']), before)

    def test_align_keeps_trimmed_relinked_audio_and_its_picture(self):
        self.prepared()
        video, audio = 'overlay:plan0', 'audio:overlay:plan0'
        fields = ('start_frame', 'duration_frames', 'source_in_s', 'source_out_s')

        def bounds():
            return {c['id']: tuple(c[k] for k in fields) for c in self.server._last.layout['clips']
                    if c['id'] in (video, audio)}

        self.edit(action='unlink', clip_id=video)
        self.edit(action='trim', clip_id=audio, source_in_s=10.2, source_out_s=self.views()[0]['source_out_s'])
        self.edit(action='link', clip_id=video)
        before = bounds()
        self.assertNotEqual(before[video], before[audio])
        preview = self.server.m_broll_stale({})['report']
        result = self.emphasize(section_ids=['section:0'])
        self.assertEqual(bounds(), before)
        for report in (preview, result['report']):
            self.assertEqual(report['moved'], ['overlay:plan1'])
            self.assertEqual(report['left'], [
                dict(clip_id=video, filename='screen.mp4', start_frame=before[video][0], reason='linked_audio_edited')
            ])
        self.open(takes=True)
        self.assertEqual(bounds(), before)

    def test_failed_and_partial_sections_keep_moves_and_other_effects(self):
        self.prepared()
        self.failed_section = 'section:1'
        result = self.emphasize()
        self.assertEqual(result['failed'][0]['section_id'], 'section:1')
        self.assertEqual(len(result['report']['moved']), 2)
        self.assertTrue(self.views()[0]['effects'])
        self.assertFalse(self.views()[1]['effects'])
        self.server._move_history(-1)
        self.failed_section, self.partial = None, 'section:1'
        result = self.emphasize()
        self.assertTrue(all(v['effects'] for v in self.views()))
        self.assertTrue(any('emphasis_warning' in r for r in result['results']))

    def test_removed_sentence_and_emphasis_commit_without_a_track_layout(self):
        self.prepared()
        self.server.m_edits_apply(dict(kind='delete', seg_id='0'))
        self.assertIsNone(self.server._last.layout)
        before = self.server.m_timeline_get({})
        revision = self.server._session.history.revision
        result = self.emphasize(section_ids=['section:1'])
        self.assertEqual(result['report']['removed'], ['overlay:plan0'])
        self.assertEqual(result['revision'], revision+1)
        self.assertEqual([v['id'] for v in self.views()], ['overlay:plan1'])
        self.assertTrue(self.views()[0]['effects'])
        after = self.server.m_timeline_get({})
        self.server._move_history(-1)
        self.assertEqual(self.server.m_timeline_get({}), before)
        self.server._move_history(1)
        self.assertEqual(self.server.m_timeline_get({}), after)

    def test_only_moves_needs_no_provider_then_nothing_is_refused(self):
        self.prepared(effects=True)
        stale = self.server.m_broll_stale({})
        self.assertEqual(stale['emphasis_targets'], {})
        self.assertEqual(stale['moves'], 2)
        with patch('graycut.broll_run.run_provider', side_effect=AssertionError('No provider')):
            result = self.server._emphasize_broll(dict(provider='fake', model='fake', section_ids=['section:0']))['broll']
        self.assertEqual(len(result['report']['moved']), 2)
        revision = self.server._session.history.revision
        with self.assertRaisesRegex(RpcError, 'Nothing to move, and every clip already has zooms or highlights'):
            self.emphasize()
        self.assertEqual(self.server._session.history.revision, revision)
        self.assertEqual(self.server.m_broll_stale({})['emphasis_targets'], {})

    def test_only_moves_in_another_sequence_writes_to_that_sequence(self):
        from graycut.sequences import sequence_folder
        self.prepared(effects=True)
        moves = self.server._screencast_moves()
        copy = self.server.m_sequences_duplicate({'id': 'main'})['sequence']['id']
        self.server.m_sequences_open({'id': copy})
        main_runs = set(Path(self.project, 'broll', 'runs').glob('*'))
        with patch('graycut.broll_run.run_provider', side_effect=AssertionError('No provider')), \
                patch.object(Server, '_screencast_moves', return_value=moves):
            result = self.server._emphasize_broll(dict(provider='fake', model='fake', section_ids=[f'sequence:{copy}']))['broll']
        self.assertEqual(len(result['report']['moved']), 2)
        self.assertEqual(set(Path(self.project, 'broll', 'runs').glob('*')), main_runs)
        self.assertTrue((sequence_folder(self.project, copy)/'broll'/'runs'/result['run_id']/'result.json').exists())

    def test_stale_reports_only_eligible_targets_without_writing(self):
        self.prepared(curated=True)
        before = {str(p): p.read_bytes() for p in self.project.rglob('*') if p.is_file()}
        revision = self.server._session.history.revision
        targets = self.server.m_broll_stale({})['emphasis_targets']
        self.assertEqual(targets, {'section:0': ['overlay:plan0'], 'section:1': ['overlay:plan1']})
        self.assertEqual(self.server._session.history.revision, revision)
        self.assertEqual({str(p): p.read_bytes() for p in self.project.rglob('*') if p.is_file()}, before)
        self.edit(action='track_settings', track_id='v2', locked=True)
        self.assertEqual(self.server.m_broll_stale({})['emphasis_targets'], {})
        self.edit(action='track_settings', track_id='v2', locked=False)
        self.emphasize(section_ids=['section:0'])
        self.assertEqual(self.server.m_broll_stale({})['emphasis_targets'], {'section:1': ['overlay:plan1']})

    def test_fill_clips_stay_at_real_times(self):
        self.open(media=[('screen.mp4', 'screencast')])
        self.plan(mode='fill')
        self.open(takes=True)
        before = {v['id']: v['start_frame'] for v in self.views()}
        result = self.emphasize()
        self.assertEqual(result['report']['moved'], [])
        self.assertEqual({v['id']: v['start_frame'] for v in self.views()}, before)

    def test_run_artifact_must_match_and_locked_targets_are_skipped(self):
        from graycut.edits import HistoryError
        self.prepared(curated=True)
        self.edit(action='track_settings', track_id='v3', locked=True)
        result = self.emphasize()
        hand = next(v for v in self.views() if v['origin'] == 'hand')
        self.assertIn(hand['id'], result['skipped'])
        self.assertFalse(hand['effects'])
        path = result_path(self.project, result['run_id'])
        data = json.loads(path.read_text())
        data['elapsed_s'] += 1
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(HistoryError, 'artifact does not match'):
            load_history(self.project)

    def test_export_warning_reads_effects_from_the_layout(self):
        from graycut.server import _effects_enabled
        self.prepared(curated=True)
        self.emphasize()
        last = self.server._last
        last.overlays = []
        self.assertTrue(_effects_enabled(last))
        for clip in last.layout['clips']:
            clip['effects'] = []
        self.assertFalse(_effects_enabled(last))

    def test_params_refusals_and_busy_label(self):
        from graycut import chat
        self.prepared()
        with self.assertRaisesRegex(RpcError, 'validated AI run'):
            self.server.m_edits_apply({'kind': 'screencast_update'})
        for params in (dict(section_ids=['unknown']), dict(clip_ids=['unknown']), dict(section_ids=[]),
                       dict(section_ids=['section:0'], clip_ids=['overlay:plan0']),
                       dict(section_ids=['section:0'], extra=True)):
            with self.subTest(params=params), self.assertRaises(RpcError):
                self.emphasize(**params)
        self.server._last.behind = True
        with self.assertRaisesRegex(RpcError, GRAPHICS_BEHIND):
            self.emphasize()
        self.assertEqual(Server._TIMELINE_JOBS['broll.emphasize'], 'Zooms and highlights')
        self.server._busy, self.server._job, self.server._timeline_job = True, 'broll.emphasize', 'Zooms and highlights'
        with self.assertRaisesRegex(RpcError, 'The chat waits until Zooms and highlights is done'):
            chat._waiting(self.server)


if __name__ == '__main__':
    unittest.main()
