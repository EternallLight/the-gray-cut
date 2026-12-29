import hashlib
import json
import math
import unittest
from collections import Counter
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from graycut import graphics_scenes
from graycut.broll_run import result_path
from graycut.server import RpcError, Server
from graycut.store import atomic_write
import test_broll_emphasize_rpc as emphasis_fixture
from test_adding_takes import ProjectSteps


class KeepRpcTests(ProjectSteps, unittest.TestCase):
    asset = emphasis_fixture.BrollEmphasizeTests.asset
    build = emphasis_fixture.BrollEmphasizeTests.build
    frames = emphasis_fixture.BrollEmphasizeTests.frames
    effect = staticmethod(emphasis_fixture.BrollEmphasizeTests.effect)

    def setUp(self):
        emphasis_fixture.BrollEmphasizeTests.setUp(self)
        (self.root/'new.mp4').write_bytes(b'new')
        self.enterContext(patch('graycut.broll_run.MAX_SCREENCAST_RUN_S', 3600))
        self.prompts = []
        self.partial_keep = False
        self.fail_pick = False
        self.fail_emphasis = False
        self.no_matches = False
        self.short_source = False
        self.reassess_unplaced = False

    def provider(self, provider, prompt, tools, call, **kwargs):
        self.prompts.append(prompt)
        if any(t['name'] == 'emphasis_draft' for t in tools):
            if self.fail_emphasis:
                raise ValueError('No emphasis today')
            return emphasis_fixture.BrollEmphasizeTests.provider(self, provider, prompt, tools, call, **kwargs)
        if self.fail_pick:
            raise ValueError('No picks today')
        context = json.loads(prompt.split('Context:\n', 1)[1])
        keep = 'Only new screencast files are offered' in prompt
        aid = context['source_labels'][0]['asset_id'] if keep else 'screen'
        duration = max(((b-a)/30 for a, b in context['eligible']), default=0)
        if keep and self.short_source:
            duration = .5
        for start in range(math.ceil(duration)):
            call('screencast_frames', dict(asset_id=aid, start=start, end=min(start+1, duration)))
        draft = dict(matches=[], unmatched=[], excluded=[], graphics=[])
        for a, b in context['eligible']:
            if keep and self.reassess_unplaced and context['section']['id'] == 'section:1':
                draft['unmatched'].append(dict(start_frame=a, end_frame=b, reason='A new assessment',
                    record=dict(kind='app', where='Another screen', what='A different request')))
                continue
            if keep and self.no_matches:
                draft['unmatched'].append(dict(start_frame=a, end_frame=b, reason='Nothing better'))
                continue
            end = (a+b)//2 if keep and self.partial_keep else b
            item = dict(start_frame=a, end_frame=end, reason='Settings', asset_id=aid, source_in_s=0,
                        source_out_s=.5 if keep and self.short_source else (end-a)/30, confidence='confident' if keep else 'weak')
            if not keep:
                item['record'] = dict(kind='app', where='Settings', what='Show settings')
            draft['matches'].append(item)
            if end < b:
                draft['unmatched'].append(dict(start_frame=end, end_frame=b, reason='No better footage'))
        reply = call('section_draft', draft)
        self.assertTrue(json.loads(reply['content'][0]['text'])['valid'], reply)
        return {}

    def initial(self, takes=False):
        self.open(media=[('screen.mp4', 'screencast')])
        atomic_write(self.project/'project.json', dict(script=str(self.script)))
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            self.server._plan_coverage(dict(provider='fake', model='fake'))
        if takes:
            self.open(takes=True)
        self.server.m_media_add(dict(paths=[str(self.root/'new.mp4')], role='screencast'))

    def keep(self):
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            return self.server._keep_broll(dict(provider='fake', model='fake', section_ids=['section:0', 'section:1']))

    def test_new_files_says_when_the_plan_used_another_script(self):
        text = self.script.read_text()
        self.project.mkdir(exist_ok=True)
        self.script = self.project/'script.md'
        self.script.write_text(text)
        self.initial()

        def check(expected):
            before = {str(p): p.read_bytes() for p in self.project.rglob('*') if p.is_file()}
            revision = self.server._session.history.revision
            self.assertEqual(self.server.m_broll_new_files({})['plan_script_changed'], expected)
            self.assertEqual(self.server._session.history.revision, revision)
            self.assertEqual({str(p): p.read_bytes() for p in self.project.rglob('*') if p.is_file()}, before)

        check(False)
        replacement = self.root/'replacement.md'
        replacement.write_text(self.script.read_text().replace('Open', 'Close'))
        self.server.m_script_replace(dict(path=str(replacement)))
        check(True)
        coverage = self.project/'coverage.json'
        original = coverage.read_bytes()
        coverage.unlink()
        check(False)
        for content in (b'bad json', b'[]', b'{"script_sha256": 2}'):
            coverage.write_bytes(content)
            check(False)
        coverage.write_bytes(original)
        from graycut.section_script import document
        atomic_write(self.project/'section-script.json', document('sections.md', '# Other\nDifferent words.'))
        check(False)


    def test_keep_new_only_one_op_and_undo(self):
        self.initial()
        coverage = (self.project/'coverage.json').read_bytes()
        self.assertEqual([f['asset_id'] for f in self.server.m_broll_new_files({})['files']], ['new'])
        before = self.server.m_timeline_get({})
        history = self.server._session.history
        old_record = (self.project/'record-this.md').read_text()
        result = self.keep()['broll']
        self.assertEqual((self.project/'coverage.json').read_bytes(), coverage)
        self.assertTrue(result['added'])
        self.assertNotEqual(old_record, (self.project/'record-this.md').read_text())
        op = self.server._session.history.active[-1]
        self.assertEqual(op['kind'], 'screencast_update')
        self.assertEqual(len(self.server._session.history.active), len(history.active)+1)
        capture = json.loads((result_path(self.project, op['keep_run_id']).parent/'capture.json').read_text())
        self.assertEqual([s['asset_id'] for s in capture['source_labels']], ['new'])
        picks = [p for p in self.prompts if 'Only new screencast files are offered' in p]
        self.assertTrue(picks)
        self.assertTrue(all('## screen ' not in p and '## new ' in p for p in picks))
        with self.assertRaisesRegex(RpcError, 'No new footage since the last run'):
            self.keep()
        undo = self.server._move_history(-1)
        self.assertIn('plan_files', undo)
        self.assertEqual(self.server.m_timeline_get({}), before)
        self.assertEqual([f['asset_id'] for f in self.server.m_broll_new_files({})['files']], ['new'])
        self.assertEqual((self.project/'record-this.md').read_text(), old_record)
        self.assertIn('plan_files', self.server._move_history(1))

    def test_keep_reopen_undo_and_repeat_share_the_plan(self):
        from graycut.keep_mode import effective_plan
        for takes in (False, True):
            with self.subTest(takes=takes):
                self.project = self.root/f'reopen-{takes}'
                self.initial(takes=takes)
                script = self.script.read_bytes()
                before = effective_plan(self.project, self.server._session.history, script)
                first = self.keep()['broll']
                applied = effective_plan(self.project, self.server._session.history, script)
                timeline = self.server.m_timeline_get({})
                self.open(takes=takes)
                self.assertEqual(self.server.m_timeline_get({}), timeline)
                self.assertEqual(effective_plan(self.project, self.server._session.history, script), applied)
                self.server._move_history(-1)
                self.assertEqual(effective_plan(self.project, self.server._session.history, script), before)
                repeated = self.keep()['broll']
                geometry = lambda result: [{k: v for k, v in c.items() if k != 'clip_id'} for c in result['added']]
                self.assertEqual(geometry(repeated), geometry(first))
                self.assertEqual(effective_plan(self.project, self.server._session.history, script), applied)

    def test_start_over_does_not_reuse_an_earlier_keep(self):
        from graycut.keep_mode import effective_plan
        self.initial()
        before = json.loads((self.project/'coverage.json').read_bytes())['passages']
        self.keep()
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            self.server._plan_coverage(dict(provider='fake', model='fake'))
        self.assertEqual(effective_plan(self.project, self.server._session.history,
                                      self.script.read_bytes())['passages'], before)
        self.assertIn('Show settings', (self.project/'record-this.md').read_text())

    def test_partial_keep_without_a_record_request_stays_weak(self):
        from graycut.keep_mode import candidate_sentences, effective_plan
        from graycut.broll_sections import parse_sections
        from graycut.screencast_update import script_estimates
        from graycut.script_norm import normalize_script
        self.initial()
        data = json.loads((self.project/'coverage.json').read_bytes())
        for passage in data['passages']:
            passage.pop('record', None)
        atomic_write(self.project/'coverage.json', data)
        self.partial_keep = True
        self.assertTrue(self.keep()['broll']['added'])
        script = self.script.read_text()
        plan = effective_plan(self.project, self.server._session.history, script.encode())
        self.assertEqual([p['verdict'] for p in plan['passages']], ['weak', 'weak'])
        sections = parse_sections(script, normalize_script(script)[0])
        self.assertEqual([i for _, i, _, _ in candidate_sentences(plan, sections, script_estimates(script))], [0, 1])

    def test_keep_after_takes_and_emphasis_failure(self):
        for failure in (False, True):
            with self.subTest(failure=failure):
                self.project = self.root/('after'+str(failure))
                self.initial(takes=True)
                coverage = json.loads((self.project/'coverage.json').read_text())
                coverage['passages'][1]['verdict'] = 'screencast'
                coverage['passages'][1].pop('record')
                atomic_write(self.project/'coverage.json', coverage)
                before = self.server.m_timeline_get({})
                self.fail_emphasis = failure
                result = self.keep()['broll']
                op = self.server._session.history.active[-1]
                self.assertTrue(op['moves'])
                self.assertTrue(op['clips'])
                self.assertEqual(bool(op['effects']), not failure)
                if failure:
                    self.assertIn('emphasis_warning', result)
                self.assertEqual([c['start_frame'] for c in result['added']], [0])
                self.server._move_history(-1)
                self.assertEqual(self.server.m_timeline_get({}), before)

    def test_keep_after_the_cut_fills_to_the_narration_clip_edges(self):
        self.initial(takes=True)
        before = self.server.m_timeline_get({})
        slots = self.server._broll_slots()
        result = self.keep()['broll']
        self.assertEqual([(c['start_frame'], c['start_frame']+c['duration_frames']) for c in result['added']],
                         [(slot.start_frame, slot.end_frame) for slot in slots])
        self.assertFalse(any(c.asset_id == 'screen' for c in self.server._last.overlays))
        self.server._move_history(-1)
        self.assertEqual(self.server.m_timeline_get({}), before)

    def test_keep_failed_pick_changes_no_history_or_plan(self):
        self.initial()
        before = self.server._session.history
        coverage = (self.project/'coverage.json').read_bytes()
        self.fail_pick = True
        with self.assertRaises(ValueError):
            self.keep()
        self.assertEqual(self.server._session.history, before)
        self.assertEqual((self.project/'coverage.json').read_bytes(), coverage)

    def test_keep_can_replace_later_weak_footage_after_a_ripple(self):
        edits = {
            'pause': dict(kind='group', footprint=True, ops=[dict(kind='restore_pause', seg_id='0', edge='out', ms=240)]),
            'delete': dict(kind='timeline_edit', action='batch', steps=[dict(action='ripple_delete',
                clip_id='segment:0', asset_id='1', source_in_s=0, source_out_s=.1)]),
        }
        for name, edit in edits.items():
            with self.subTest(edit=name):
                self.project = self.root/name
                self.initial(takes=True)
                with patch('graycut.broll_run.run_provider', side_effect=self.provider):
                    self.server._emphasize_broll(dict(provider='fake', model='fake', section_ids=['section:0', 'section:1']))
                later = max(self.server._last.overlays, key=lambda c: c.start_frame)
                self.server.m_edits_apply(edit)
                shifted = next(c for c in self.server._last.overlays if c.clip_id == later.clip_id)
                self.assertNotEqual(shifted.start_frame, later.start_frame)
                slot = next(s for s in self.server._broll_slots() if s.section_id == 'section:1')
                result = self.keep()['broll']
                self.assertIn('overlay:'+later.clip_id, result['trimmed'])
                self.assertIn((slot.start_frame, slot.end_frame),
                              [(c['start_frame'], c['start_frame']+c['duration_frames']) for c in result['added']])

    def test_keep_preserves_hand_edits_and_enabled_linked_audio(self):
        for takes in (False, True):
            for change in ('audio', 'motion', 'trim', 'track', 'opacity', 'visible', 'fade_in',
                           'fade_out', 'keys', 'unlink'):
                with self.subTest(takes=takes, change=change):
                    self.project = self.root/f'protected-{takes}-{change}'
                    self.initial(takes=takes)
                    clip = self.server._last.overlays[0]
                    identity = 'overlay:'+clip.clip_id
                    if change == 'audio':
                        self.edit(action='audio_enabled', clip_id='audio:'+identity, enabled=True)
                    elif change == 'motion':
                        self.edit(action='clip_motion', clip_id=identity,
                                  motion=dict(offset_x=10, offset_y=0, scale=1.1))
                    elif change == 'track':
                        self.edit(action='move', clip_id=identity, track_id='v3')
                    elif change in ('opacity', 'visible'):
                        self.edit(action='clip_props', clip_id=identity,
                                  **{change: .35 if change == 'opacity' else False})
                    elif change in ('fade_in', 'fade_out'):
                        self.edit(action='clip_opacity', clip_id=identity, **{'video_'+change+'_frames': 5})
                    elif change == 'keys':
                        self.edit(action='clip_keyframes', clip_id=identity, setting='opacity',
                                  keys=[[clip.source_in_s, .35]])
                    elif change == 'unlink':
                        self.edit(action='unlink', clip_id=identity)
                    else:
                        self.edit(action='trim', clip_id=identity, source_in_s=clip.source_in_s,
                                  source_out_s=clip.source_in_s+20/30)
                        self.edit(action='speed', clip_id=identity, speed=20/clip.duration_frames)
                    before = [deepcopy(c) for c in self.server._last.layout['clips']
                              if c['id'] in (identity, 'audio:'+identity)]
                    self.assertTrue(self.keep()['broll']['added'])
                    self.assertEqual([c for c in self.server._last.layout['clips']
                                      if c['id'] in (identity, 'audio:'+identity)], before)

    def test_planning_after_takes_protects_hand_clips_on_the_script_clock(self):
        from graycut.broll_run import span_frames, word_frames
        for fill, reordered in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(fill=fill, reordered=reordered):
                self.project = self.root/f'hand-clock-{fill}-{reordered}'
                self.initial(takes=True)
                if reordered:
                    self.edit(action='move', clip_id='segment:0', start_frame=1800)
                protected_span = 0 if reordered else 1
                a, b = span_frames(word_frames(self.server._broll_words()))[protected_span]
                self.edit(action='place', asset_id='screen', track_id='v3', start_frame=a,
                          source_in_s=50, source_out_s=50+(b-a)/30)
                old = json.loads((self.project/'coverage.json').read_bytes())['passages'][protected_span]
                (start, end), = [(s.start_frame, s.end_frame) for s in self.server._broll_slots()
                                 if s.section_id == f'section:{protected_span}']
                self.prompts = []
                with patch('graycut.broll_run.run_provider', side_effect=self.provider):
                    if fill:
                        self.server._run_broll(dict(provider='fake', model='fake',
                            section_ids=['section:0', 'section:1'], replan_graphics=True))
                    else:
                        self.server._plan_coverage(dict(provider='fake', model='fake'))
                contexts = [json.loads(p.split('Context:\n', 1)[1]) for p in self.prompts[:2]]
                by_section = {c['section']['id']: c['eligible'] for c in contexts}
                self.assertEqual(by_section[f'section:{protected_span}'], [] if fill else [[start, a], [b, end]])
                self.assertTrue(by_section[f'section:{1-protected_span}'])
                self.assertEqual(json.loads((self.project/'coverage.json').read_bytes())['passages'][protected_span], old)

    def test_keep_uses_the_real_bounds_of_reordered_sentences(self):
        self.initial(takes=True)
        self.edit(action='move', clip_id='segment:0', start_frame=1800)
        self.keep()
        self.assertEqual({c['owner_section_id']: (c['start_frame'], c['start_frame']+c['duration_frames'])
                          for c in self.server._session.history.active[-1]['clips']},
                         {'section:0': (1800, 2700), 'section:1': (900, 1800)})

    def test_keep_splits_a_pick_across_adjacent_sentences(self):
        self.script.write_text('# Demo\nHe said "show everything." Then he saved the changes.')
        self.initial(takes=True)
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            result = self.server._keep_broll(dict(provider='fake', model='fake', section_ids=['section:0']))['broll']
        self.assertEqual(len(result['added']), 2)
        clips = self.server._session.history.active[-1]['clips']
        self.assertEqual(len({c['clip_id'] for c in clips}), 2)
        self.assertEqual({(c['start_frame'], c['start_frame']+c['duration_frames']) for c in clips},
                         {(0, 900), (900, 1800)})

    def test_keep_does_not_bridge_separated_pieces_of_a_sentence(self):
        self.initial(takes=True)
        self.edit(action='split_clips', clip_ids=['segment:0'], at_frame=60)
        right = next(c for c in self.server._last.layout['clips']
                     if c['id'].startswith('segment:0:'))
        self.edit(action='move', clip_id=right['id'], start_frame=1800)
        self.server._last.assets['new'].duration_s = 30
        self.keep()
        first = [c for c in self.server._last.overlays
                 if c.owner_section_id == 'section:0' and c.asset_id == 'new']
        self.assertEqual([(c.start_frame, c.end_frame) for c in first], [(0, 60), (1800, 2640)])
        self.assertEqual([(c.source_in_s, c.source_out_s) for c in first], [(0, 2), (2, 30)])

    def test_keep_extends_over_a_silent_piece_of_the_same_sentence(self):
        self.initial(takes=True)
        self.edit(action='split_clips', clip_ids=['segment:0'], at_frame=150)
        self.keep()
        self.assertEqual([(c.start_frame, c.end_frame) for c in self.server._last.overlays
                          if c.owner_section_id == 'section:0' and c.asset_id == 'new'], [(0, 900)])

    def test_keep_protects_overlapping_picture_from_the_next_section(self):
        self.initial(takes=True)
        self.edit(action='unlink', clip_id='segment:1')
        self.edit(action='move', clip_id='segment:1', track_id='v2', start_frame=880)
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            added = self.server._keep_broll(dict(provider='fake', model='fake', section_ids=['section:0']))['broll']['added']
        self.assertTrue(added)
        self.assertEqual(max(c['start_frame']+c['duration_frames'] for c in added), 880)

    def test_keep_protects_an_intro_moved_onto_a_higher_track(self):
        self.initial(takes=True)
        intro = self.root/'intro.mp4'
        intro.write_bytes(b'intro')
        self.server.m_media_add(dict(paths=[str(intro)], role='intro'))
        identity = 'segment:'+next(s.seg_id for s in self.server._last.segments if s.asset_id == 'intro')
        self.edit(action='unlink', clip_id=identity)
        self.edit(action='move', clip_id=identity, track_id='v2', start_frame=880)
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            added = self.server._keep_broll(dict(provider='fake', model='fake', section_ids=['section:0']))['broll']['added']
        self.assertTrue(added)
        self.assertEqual(max(c['start_frame']+c['duration_frames'] for c in added), 880)

    def test_keep_follows_audio_when_the_talking_head_is_unlinked_and_moved(self):
        self.initial(takes=True)
        self.edit(action='unlink', clip_id='segment:0')
        self.edit(action='move', clip_id='segment:0', start_frame=1800)
        picture = deepcopy(next(c for c in self.server._last.layout['clips'] if c['id'] == 'segment:0'))
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            added = self.server._keep_broll(dict(provider='fake', model='fake', section_ids=['section:0']))['broll']['added']
        self.assertEqual([(c['start_frame'], c['duration_frames']) for c in added], [(0, 900)])
        self.assertIn(picture, self.server._last.layout['clips'])

    def test_keep_fills_an_unlinked_talking_head_still_in_sync(self):
        self.initial(takes=True)
        self.edit(action='unlink', clip_id='segment:0')
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            added = self.server._keep_broll(dict(provider='fake', model='fake', section_ids=['section:0']))['broll']['added']
        self.assertEqual([(c['start_frame'], c['duration_frames']) for c in added], [(0, 900)])

    def test_keep_fills_around_picture_placed_on_the_talking_head_track(self):
        self.initial(takes=True)
        self.edit(action='place', asset_id='screen', track_id='v1', start_frame=300,
                  source_in_s=50, source_out_s=51)
        picture = deepcopy(next(c for c in self.server._last.layout['clips']
                                if c['origin_kind'] == 'placed' and c['kind'] == 'video'))
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            added = self.server._keep_broll(dict(provider='fake', model='fake', section_ids=['section:0']))['broll']['added']
        self.assertEqual([(c['start_frame'], c['duration_frames']) for c in added], [(0, 300), (330, 570)])
        self.assertIn(picture, self.server._last.layout['clips'])

    def test_keep_preserves_weak_picture_and_audio_from_the_next_section(self):
        self.initial(takes=True)
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            self.server._emphasize_broll(dict(provider='fake', model='fake', section_ids=['section:0', 'section:1']))
        self.edit(action='move', clip_id='segment:1', start_frame=1800)
        self.edit(action='move', clip_id='segment:0', start_frame=28)
        neighbor = next(c for c in self.server._last.overlays if c.owner_section_id == 'section:1')
        identity = 'overlay:'+neighbor.clip_id
        components = {identity, 'audio:'+identity}
        before = [deepcopy(c) for c in self.server._last.layout['clips'] if c['id'] in components]
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            added = self.server._keep_broll(dict(provider='fake', model='fake', section_ids=['section:0']))['broll']['added']
        self.assertEqual([(c['start_frame'], c['duration_frames']) for c in added], [(28, 887)])
        self.assertEqual([c for c in self.server._last.layout['clips'] if c['id'] in components], before)

    def test_keep_picks_only_outside_the_planned_graphic_for_a_split_sentence(self):
        filler = ('These are all the details that came up when we first opened this tool and looked at every feature, '
                  'including the settings and shortcuts we tried while making the first recording.')
        self.script.write_text(f'# Hook\n\nGo now. {filler} Show the menu.\n')
        self.word_time_scale = .1
        self.initial(takes=True)
        self.edit(action='move', clip_id='segment:1', start_frame=360)
        self.edit(action='split_clips', clip_ids=['segment:2'], at_frame=184)
        self.edit(action='move', clip_id='segment:2', start_frame=90)
        self.edit(action='move', clip_id='segment:1', start_frame=94)
        atomic_write(self.project/'coverage.json', {
            'schema_version': 1, 'script_sha256': hashlib.sha256(self.script.read_bytes()).hexdigest(),
            'passages': [
                dict(span_id=0, verdict='motion_graphics', reason='Title', mode='full', idea='Title card'),
                dict(span_id=2, verdict='talking_head', reason='Missing',
                     record=dict(kind='app', where='Settings', what='Show the menu')),
            ],
        })
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            added = self.server._keep_broll(dict(provider='fake', model='fake', section_ids=['section:0']))['broll']['added']
        self.assertEqual([(c['start_frame'], c['start_frame']+c['duration_frames']) for c in added], [(184, 270)])

    def test_partial_planning_does_not_convert_stale_unticked_clips_twice(self):
        from graycut.screencast_update import script_estimates
        for fill in (False, True):
            with self.subTest(fill=fill):
                self.project = self.root/f'stale-unticked-{fill}'
                self.initial(takes=True)
                self.edit(action='move', clip_id='segment:1', start_frame=4000)
                self.edit(action='speed', clip_id='segment:0', speed=.4)
                (start, end), = [(s.start_frame, s.end_frame) for s in self.server._broll_slots() if s.section_id == 'section:0']
                (lo, hi), = [(c.start_frame, c.end_frame) for c in self.server._last.overlays
                             if c.owner_section_id == 'section:1' and start < c.end_frame and c.start_frame < end]
                self.prompts = []
                with patch('graycut.broll_run.run_provider', side_effect=self.provider):
                    params = dict(provider='fake', model='fake', section_ids=['section:0'])
                    if fill:
                        self.server._run_broll({**params, 'replan_graphics': True})
                    else:
                        self.server._plan_coverage(params)
                context = json.loads(self.prompts[0].split('Context:\n', 1)[1])
                self.assertEqual(context['eligible'], [list(script_estimates(self.script.read_text())[0])] if fill
                                 else [[start, lo], [hi, end]])

    def confident(self, name, prompt, tools, call, **kwargs):
        if any(tool['name'] == 'emphasis_draft' for tool in tools):
            call('emphasis_draft', dict(effects=[]))
            return {}
        context = json.loads(prompt.split('Context:\n', 1)[1])
        self.matched.append(context['section']['id'])
        for start in range(30):
            call('screencast_frames', dict(asset_id='screen', start=start, end=start+1))
        slot = context['slots'][0]
        reply = call('section_draft', dict(unmatched=[], excluded=[], graphics=[], matches=[dict(
            start_frame=slot['start_frame'], end_frame=slot['end_frame'], source_in_s=0,
            source_out_s=(slot['end_frame']-slot['start_frame'])/30, asset_id='screen', reason='Settings', confidence='confident')]))
        self.assertTrue(json.loads(reply['content'][0]['text'])['valid'], reply)
        return {}

    def test_planning_again_from_fill_leaves_no_gap_where_a_stale_clip_moves_away(self):
        self.initial(takes=True)
        self.assertTrue(self.server._screencast_moves()[2])
        self.matched = []
        with patch('graycut.broll_run.run_provider', side_effect=self.confident):
            self.server._run_broll(dict(provider='fake', model='fake', section_ids=['section:0'], replan_graphics=True))
        covered = sorted((c.start_frame, c.end_frame) for c in self.server._last.overlays if c.owner_section_id == 'section:0')
        self.assertEqual([(lo, hi) for (_, lo), (hi, _) in zip(covered, covered[1:]) if lo < hi], [])
        self.assertEqual((covered[0][0], max(end for _, end in covered)), (0, 900))

    def test_fill_reuses_a_section_plan_kept_by_an_earlier_plan_with_no_passages(self):
        self.open(takes=True, media=[('screen.mp4', 'screencast')])
        atomic_write(self.project/'project.json', dict(script=str(self.script)))
        self.edit(action='place', asset_id='screen', track_id='v3', start_frame=15, source_in_s=50, source_out_s=53.8)
        self.matched = []
        with patch('graycut.broll_run.run_provider', side_effect=self.confident):
            self.server._plan_coverage(dict(provider='fake', model='fake', section_ids=['section:0']))
            self.assertEqual(json.loads((self.project/'coverage.json').read_text())['passages'], [])
            self.server._plan_coverage(dict(provider='fake', model='fake', section_ids=['section:1']))
            self.matched = []
            self.server._run_broll(dict(provider='fake', model='fake', section_ids=['section:0', 'section:1']))
        self.assertEqual(self.matched, [])

    def test_partial_start_over_protects_moved_unticked_footage(self):
        self.initial()
        old = next(c for c in self.server._last.overlays if c.owner_section_id == 'section:1')
        self.edit(action='move', clip_id='overlay:'+old.clip_id, track_id='v3', start_frame=0)
        protected = deepcopy(next(c for c in self.server._last.layout['clips'] if c['id'] == 'overlay:'+old.clip_id))
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            self.server._plan_coverage(dict(provider='fake', model='fake', section_ids=['section:0']))
        self.assertIn(protected, self.server._last.layout['clips'])
        for clip in self.server._session.history.active[-1]['clips']:
            self.assertGreaterEqual(clip['start_frame'], protected['duration_frames'])

    def test_no_ready_new_source_fails_before_the_provider(self):
        self.initial()
        history = self.server._session.history
        with patch('graycut.broll_run.screencast_status', return_value=dict(readiness='transcribing', words=[])):
            with patch('graycut.broll_run.run_provider', side_effect=AssertionError('provider called')):
                with self.assertRaisesRegex(RpcError, 'ready'):
                    self.server._keep_broll(dict(provider='fake', model='fake', section_ids=['section:0', 'section:1']))
        self.assertEqual(self.server._session.history, history)

    def test_stacked_protected_clips_do_not_fail_coverage_runs(self):
        from graycut.broll_run import span_frames, word_frames
        for operation in ('keep', 'plan', 'fill'):
            with self.subTest(operation=operation):
                self.project = self.root/f'stacked-{operation}'
                self.initial(takes=True)
                self.edit(action='add_track', track_kind='video')
                track_id = next(t['id'] for t in self.server._last.layout['tracks'] if t['id'].startswith('track:'))
                a, _ = span_frames(word_frames(self.server._broll_words()))[0]
                for target in ('v3', track_id):
                    self.edit(action='place', asset_id='screen', track_id=target, start_frame=a+20,
                              source_in_s=50, source_out_s=50+20/30)
                protected = [deepcopy(c) for c in self.server._last.layout['clips'] if c['origin_kind'] == 'placed']
                self.assertTrue(protected)
                with patch('graycut.broll_run.run_provider', side_effect=self.provider):
                    params = dict(provider='fake', model='fake', section_ids=['section:0', 'section:1'])
                    if operation == 'keep':
                        self.server._keep_broll(params)
                    elif operation == 'plan':
                        self.server._plan_coverage(params)
                    else:
                        self.server._run_broll(params)
                self.assertTrue(all(c in self.server._last.layout['clips'] for c in protected))

    def test_locked_destination_fails_before_any_provider_call(self):
        for takes in (False, True):
            for operation in ('keep', 'start_over'):
                with self.subTest(takes=takes, operation=operation):
                    self.project = self.root/f'locked-{takes}-{operation}'
                    self.initial(takes=takes)
                    self.edit(action='track_settings', track_id='v2', locked=True)
                    history = self.server._session.history
                    coverage = (self.project/'coverage.json').read_bytes()
                    with patch('graycut.broll_run.run_provider', side_effect=AssertionError('provider called')):
                        with self.assertRaisesRegex(RpcError, 'locked'):
                            params = dict(provider='fake', model='fake', section_ids=['section:0', 'section:1'])
                            if operation == 'keep':
                                self.server._keep_broll(params)
                            elif takes:
                                self.server._run_broll({**params, 'replan_graphics': True})
                            else:
                                self.server._plan_coverage(params)
                    self.assertEqual(self.server._session.history, history)
                    self.assertEqual((self.project/'coverage.json').read_bytes(), coverage)

    def test_new_files_refusals_are_read_only(self):
        self.open(media=[('screen.mp4', 'screencast')])
        before = {str(p): p.read_bytes() for p in self.project.rglob('*') if p.is_file()}
        self.assertEqual(self.server.m_broll_new_files({})['refusal'], 'Nothing has been planned yet')
        self.assertEqual({str(p): p.read_bytes() for p in self.project.rglob('*') if p.is_file()}, before)
        self.initial()
        self.script.write_text(self.script.read_text()+'\nChanged script.')
        self.assertEqual(self.server.m_broll_new_files({})['refusal'], 'The script changed after the plan; use Start over')
        self.assertTrue(self.server._methods['broll.keep'][1])
        self.assertFalse(self.server._methods['broll.new_files'][1])
        self.assertEqual(Server._TIMELINE_JOBS['broll.keep'], 'Keep and add')

    def test_partial_start_over_and_script_change(self):
        self.initial()
        old = [deepcopy(c) for c in self.server._last.overlays if c.owner_section_id == 'section:1']
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            self.server._plan_coverage(dict(provider='fake', model='fake', section_ids=['section:0']))
        self.assertEqual([c for c in self.server._last.overlays if c.owner_section_id == 'section:1'], old)
        self.script.write_text(self.script.read_text()+'\nNew sentence.')
        with patch('graycut.broll_run.run_provider', side_effect=AssertionError('provider called')):
            with self.assertRaisesRegex(RpcError, 'Tick every section'):
                self.server._plan_coverage(dict(provider='fake', model='fake', section_ids=['section:0']))

    def test_fill_moves_and_replan_graphics(self):
        self.initial(takes=True)
        before = self.server.m_timeline_get({})
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            self.server._run_broll(dict(provider='fake', model='fake', section_ids=['section:0'], replan_graphics=True))
        op = self.server._session.history.active[-1]
        self.assertEqual(op['kind'], 'screencast_update')
        self.assertTrue(op['moves'])
        self.assertEqual(op['fill']['section_ids'], ['section:0'])
        brief = json.loads((self.project/'motion-graphics-brief.json').read_text())
        self.assertEqual(brief['timing'], 'recorded')
        self.server._move_history(-1)
        self.assertEqual(self.server.m_timeline_get({}), before)

    def test_replan_graphics_drops_the_chat_scenes_file_and_a_plain_fill_keeps_it(self):
        self.initial(takes=True)
        chat = self.project/graphics_scenes.FILE
        graphics_scenes.save(self.project, Path(self.server._session.script).read_bytes(), [], ['Hook/SceneX'])
        for replan in (False, True):
            with patch('graycut.broll_run.run_provider', side_effect=self.provider):
                self.server._run_broll(dict(provider='fake', model='fake', section_ids=['section:0'], replan_graphics=replan))
            self.assertEqual(chat.exists(), not replan)

    def test_replan_graphics_drops_the_chat_scenes_file_under_the_state_lock(self):
        self.initial(takes=True)
        held = []
        with patch('graycut.broll_run.run_provider', side_effect=self.provider), \
                patch.object(graphics_scenes, 'clear', side_effect=lambda project: held.append(self.server._state_lock._is_owned())):
            self.server._run_broll(dict(provider='fake', model='fake', section_ids=['section:0'], replan_graphics=True))
        self.assertEqual(held, [True])

    def test_partial_keep_keeps_record_and_undo_restores_slots(self):
        self.initial()
        self.partial_keep = True
        before = self.server.m_timeline_get({})
        result = self.keep()['broll']
        keep = json.loads((result_path(self.project, result['keep_run_id']).parent/'keep.json').read_text())
        self.assertEqual(keep['resolved'], [])
        self.assertIn('Show settings', (self.project/'record-this.md').read_text())
        first_slots = sorted(json.loads(p.split('Context:\n', 1)[1])['eligible'] for p in self.prompts
                             if 'Only new screencast files are offered' in p)
        self.server._move_history(-1)
        self.assertEqual(self.server.m_timeline_get({}), before)
        self.prompts = []
        self.keep()
        next_slots = sorted(json.loads(p.split('Context:\n', 1)[1])['eligible'] for p in self.prompts
                            if 'Only new screencast files are offered' in p)
        self.assertEqual(first_slots, next_slots)

    def test_keep_leaves_new_footage_for_unchecked_sections(self):
        for nothing_placed in (False, True):
            with self.subTest(nothing_placed=nothing_placed):
                self.project = self.root/f'section-keep-{nothing_placed}'
                self.initial()
                self.no_matches = nothing_placed
                with patch('graycut.broll_run.run_provider', side_effect=self.provider):
                    self.server._keep_broll(dict(provider='fake', model='fake', section_ids=['section:0']))
                self.open()
                self.assertEqual([f['asset_id'] for f in self.server.m_broll_new_files({})['files']], ['new'])
                self.assertEqual(self.server.m_broll_new_files({'section_ids': ['section:0']})['refusal'],
                                 'No new footage since the last run')
                with patch('graycut.broll_run.run_provider', side_effect=AssertionError('Repeated provider call')):
                    with self.assertRaisesRegex(RpcError, 'No new footage'):
                        self.server._keep_broll(dict(provider='fake', model='fake', section_ids=['section:0']))
                self.prompts = []
                with patch('graycut.broll_run.run_provider', side_effect=self.provider):
                    self.server._keep_broll(dict(provider='fake', model='fake', section_ids=['section:1']))
                contexts = [json.loads(p.split('Context:\n', 1)[1]) for p in self.prompts
                            if 'Only new screencast files are offered' in p]
                self.assertEqual([c['section']['id'] for c in contexts], ['section:1'])
                self.assertEqual(self.server.m_broll_new_files({})['refusal'], 'No new footage since the last run')

    def test_mixed_keep_offers_each_section_only_its_unused_files(self):
        self.initial()
        self.no_matches = True
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            self.server._keep_broll(dict(provider='fake', model='fake', section_ids=['section:0']))
        extra = self.root/'extra.mp4'
        extra.write_bytes(b'extra')
        self.server.m_media_add(dict(paths=[str(extra)], role='screencast'))
        contexts = {}
        def provider(name, prompt, tools, call, **options):
            context = json.loads(prompt.split('Context:\n', 1)[1])
            sid = context['section']['id']
            contexts[sid] = context
            if sid == 'section:0':
                self.assertNotIn('## new ', prompt)
                with self.assertRaisesRegex(ValueError, 'ready screencast source'):
                    call('screencast_frames', dict(asset_id='new', start=0, end=1))
                a, b = context['eligible'][0]
                reply = call('section_draft', dict(matches=[dict(start_frame=a, end_frame=b,
                    reason='Forbidden repeat', asset_id='new', source_in_s=0, source_out_s=(b-a)/30)],
                    unmatched=[], excluded=[], graphics=[]))
                self.assertFalse(json.loads(reply['content'][0]['text'])['valid'])
            return self.provider(name, prompt, tools, call, **options)
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            self.server._keep_broll(dict(provider='fake', model='fake', section_ids=['section:0', 'section:1']))
        self.assertEqual({f['asset_id'] for f in contexts['section:0']['source_labels']}, {'extra'})
        self.assertEqual({f['asset_id'] for f in contexts['section:1']['source_labels']}, {'new', 'extra'})

    def test_keep_skips_sections_that_have_already_considered_every_file(self):
        self.initial()
        self.no_matches = True
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            self.server._keep_broll(dict(provider='fake', model='fake', section_ids=['section:0']))
        self.prompts = []
        self.keep()
        contexts = [json.loads(p.split('Context:\n', 1)[1]) for p in self.prompts
                    if 'Only new screencast files are offered' in p]
        self.assertEqual([c['section']['id'] for c in contexts], ['section:1'])

    def test_nothing_placed_counts_files_without_commit(self):
        self.initial()
        self.no_matches = True
        revision = self.server._session.history.revision
        result = self.keep()['broll']
        self.assertEqual(result['added'], [])
        self.assertEqual(self.server._session.history.revision, revision)
        self.assertEqual(self.server.m_broll_new_files({})['refusal'], 'No new footage since the last run')

    def test_keep_preserves_hand_trims_after_an_automatic_update(self):
        for grouped in (False, True):
            with self.subTest(grouped=grouped):
                self.project = self.root/f'hand-trim-before-update-{grouped}'
                self.initial()
                clip = self.server._last.overlays[0]
                identity = 'overlay:'+clip.clip_id
                step = dict(action='trim', clip_id=identity, source_in_s=clip.source_in_s,
                            source_out_s=clip.source_in_s+20/30)
                if grouped:
                    self.server.m_edits_apply(dict(kind='group', ops=[dict(kind='timeline_edit',
                        action='batch', steps=[step])]))
                else:
                    self.edit(**step)
                self.open(takes=True)
                with patch('graycut.broll_run.run_provider', side_effect=self.provider):
                    self.server._emphasize_broll(dict(provider='fake', model='fake', section_ids=['section:0']))
                before = deepcopy(next(c for c in self.server._last.layout['clips'] if c['id'] == identity))
                self.keep()
                self.assertIn(before, self.server._last.layout['clips'])

    def test_keep_preserves_a_hand_overwrite_after_an_automatic_update(self):
        self.initial()
        clip = self.server._last.overlays[0]
        identity = 'overlay:'+clip.clip_id
        self.edit(action='place', asset_id='screen', track_id='v3', start_frame=300,
                  source_in_s=0, source_out_s=.5, policy='screencast')
        placed = [c for c in self.server._last.layout['clips'] if c['origin_kind'] == 'placed']
        video = next(c['id'] for c in placed if c['kind'] == 'video')
        audio = next(c['id'] for c in placed if c['kind'] == 'audio')
        self.edit(action='move_clips', clip_ids=[video, audio], delta_frames=-300,
                  track_targets={video: 'v2', audio: 'a3'})
        shortened = next(c for c in self.server._last.layout['clips'] if c['id'] == identity)
        self.assertLess(shortened['duration_frames'], clip.duration_frames)
        self.open(takes=True)
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            self.server._emphasize_broll(dict(provider='fake', model='fake', section_ids=['section:0']))
        before = deepcopy(next(c for c in self.server._last.layout['clips'] if c['id'] == identity))
        self.keep()
        self.assertIn(before, self.server._last.layout['clips'])
        self.server._move_history(-1)
        self.assertIn(before, self.server._last.layout['clips'])
        self.server._move_history(1)
        self.assertIn(before, self.server._last.layout['clips'])

    def test_keep_with_only_automatic_moves_restores_files_on_undo(self):
        self.initial(takes=True)
        self.no_matches = True
        params = {'section_ids': ['section:0']}
        self.assertEqual([f['asset_id'] for f in self.server.m_broll_new_files(params)['files']], ['new'])
        revision = self.server._session.history.revision
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            result = self.server._keep_broll(dict(provider='fake', model='fake', **params))['broll']
        self.assertEqual(result['added'], [])
        self.assertTrue(result['report']['moved'])
        self.assertEqual(self.server._session.history.revision, revision+1)
        self.assertEqual(self.server.m_broll_new_files(params)['refusal'], 'No new footage since the last run')
        self.server._move_history(-1)
        self.assertEqual([f['asset_id'] for f in self.server.m_broll_new_files(params)['files']], ['new'])
        self.server._move_history(1)
        self.assertEqual(self.server.m_broll_new_files(params)['refusal'], 'No new footage since the last run')

    def test_hand_clips_protect_keep_and_start_over(self):
        for origin in ('overlay', 'placed'):
            with self.subTest(origin=origin):
                self.project = self.root/origin
                self.initial()
                if origin == 'placed':
                    self.edit(action='place', asset_id='screen', track_id='v3', start_frame=0,
                              source_in_s=50, source_out_s=50.5)
                else:
                    from graycut.edits import save_history
                    session = self.server._session
                    history = session.history.append(dict(kind='overlay_place', clip=dict(clip_id='hand', asset_id='screen',
                        source_in_s=50, source_out_s=50.5, start_frame=0, duration_frames=15, speed=1, track_id='v3')))
                    save_history(self.project, history, session.history.revision)
                    session.history = history
                    self.server._reapply()
                    self.edit(action='track_settings', track_id='v3', visible=True)
                last = self.server._last
                hand = deepcopy(next(c for c in last.layout['clips'] if c['kind'] == 'video' and c['track_id'] == 'v3'))
                result = self.keep()['broll']
                self.assertTrue(all(not (c['start_frame'] < 15 and c['start_frame']+c['duration_frames'] > 0)
                                    for c in result['added']))
                self.assertIn(hand, self.server._last.layout['clips'])
                self.server._move_history(-1)
                with patch('graycut.broll_run.run_provider', side_effect=self.provider):
                    self.server._plan_coverage(dict(provider='fake', model='fake', section_ids=['section:0']))
                self.assertIn(hand, self.server._last.layout['clips'])

    def test_fill_protects_placed_clips_and_plain_fill_stays_plain(self):
        self.initial(takes=True)
        self.edit(action='place', asset_id='screen', track_id='v3', start_frame=35,
                  source_in_s=60, source_out_s=62)
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            self.server._run_broll(dict(provider='fake', model='fake', section_ids=['section:0', 'section:1']))
        self.assertEqual(self.server._log_entries()[-1]['status'], 'applied')
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            self.server._run_broll(dict(provider='fake', model='fake', section_ids=['section:0', 'section:1']))
        self.assertEqual(self.server._session.history.active[-1]['kind'], 'broll_replace')
        before = {p.name: p.stat().st_mtime_ns for p in self.project.glob('motion-graphics-brief.*')}
        before['record-this.md'] = (self.project/'record-this.md').stat().st_mtime_ns
        target = next(c for c in self.server._last.layout['clips'] if c['kind'] == 'video' and c['origin_kind'] == 'placed')
        self.edit(action='move', clip_id=target['id'], start_frame=36)
        result = self.server._move_history(-1)
        self.assertNotIn('plan_files', result)
        self.assertEqual(before, {n: (self.project/n).stat().st_mtime_ns for n in before})

    def test_replan_failure_says_plan_saved_and_keeps_history(self):
        self.initial(takes=True)
        before = self.server._session.history
        provider = self.provider
        def fail_fill(name, prompt, tools, call, **options):
            if 'confidence' not in next(t for t in tools if t['name'] == 'section_draft')['inputSchema']['properties']['matches']['items']['properties']:
                raise ValueError('Fill failed')
            return provider(name, prompt, tools, call, **options)
        with patch('graycut.broll_run.run_provider', side_effect=fail_fill):
            with self.assertRaisesRegex(RpcError, 'The graphics plan was saved, but the screencasts did not change'):
                self.server._run_broll(dict(provider='fake', model='fake', section_ids=['section:0'], replan_graphics=True))
        self.assertEqual(self.server._session.history, before)
        self.assertEqual(json.loads((self.project/'motion-graphics-brief.json').read_text())['timing'], 'recorded')

    def test_counted_empty_source_run_still_allows_keep(self):
        self.initial()
        for capture in (self.project/'broll/runs').glob('*/capture.json'):
            data = json.loads(capture.read_text())
            data['source_labels'] = []
            atomic_write(capture, data)
        self.assertIsNone(self.server.m_broll_new_files({})['refusal'])

    def test_new_files_reads_each_run_once_for_all_sections(self):
        self.initial()
        self.no_matches = True
        with patch('graycut.broll_run.run_provider', side_effect=self.provider):
            self.server._keep_broll(dict(provider='fake', model='fake', section_ids=['section:0']))
        reads = Counter()
        read_bytes = Path.read_bytes
        read_text = Path.read_text

        def track_capture(path, *args, **kwargs):
            if path.name == 'capture.json':
                reads[path] += 1
            return read_bytes(path, *args, **kwargs)

        def track_events(path, *args, **kwargs):
            if path.name == 'events.jsonl':
                reads[path] += 1
            return read_text(path, *args, **kwargs)

        with patch.object(Path, 'read_bytes', track_capture), patch.object(Path, 'read_text', track_events):
            reply = self.server.m_broll_new_files({})
        self.assertIsNone(reply['refusal'])
        self.assertEqual([(f['asset_id'], f['section_ids']) for f in reply['files']], [('new', ['section:1'])])
        paths = [path for directory in (self.project/'broll/runs').iterdir()
                 for path in (directory/'capture.json', directory/'events.jsonl')]
        self.assertCountEqual([(path.name, reads[path]) for path in paths],
                              [('capture.json', 1), ('events.jsonl', 1)]*2)
        entry = next(e for e in self.server._last.media.values() if e.asset.id == 'new')
        self.server.m_media_enable(dict(media_id=entry.id, enabled=False))
        self.assertEqual(self.server.m_broll_new_files({})['files'], [])

    def test_source_exhaustion_keeps_record_request(self):
        self.initial(takes=True)
        self.short_source = True
        self.server._last.assets['new'].duration_s = 1
        result = self.keep()['broll']
        self.assertTrue(result['added'])
        self.assertIn('Show settings', (self.project/'record-this.md').read_text())
        data = json.loads((result_path(self.project, result['keep_run_id']).parent/'keep.json').read_text())
        self.assertEqual(data['resolved'], [])

    def test_first_keep_aligns_a_planned_clip_stretched_by_pause(self):
        self.word_time_scale = 1/30
        self.initial(takes=True)
        first = min(self.server._last.overlays, key=lambda c: c.start_frame)
        self.server.m_edits_apply(dict(kind='group', footprint=True, ops=[
            dict(kind='restore_pause', seg_id='0', edge='out', ms=240)]))
        stretched = next(c for c in self.server._last.overlays if c.clip_id == first.clip_id)
        self.assertEqual(stretched.duration_frames, first.duration_frames+7)
        self.assertIn('overlay:'+first.clip_id, self.keep()['broll']['report']['moved'])

    def test_first_alignment_includes_old_footage_trimmed_by_keep_before_the_cut(self):
        self.initial()
        self.partial_keep = True
        self.keep()
        leftovers = {c.clip_id for c in self.server._last.overlays if c.asset_id == 'screen'}
        self.assertEqual(len(leftovers), 2)
        self.open(takes=True)
        moved = self.server.m_broll_stale({})['report']['moved']
        self.assertTrue({'overlay:'+identity for identity in leftovers} <= set(moved), moved)

    def test_keep_uses_original_script_bytes(self):
        self.script.write_bytes(self.script.read_bytes().replace(b'\n', b'\r\n'))
        self.initial()
        self.assertTrue(self.keep()['broll']['added'])

    def test_keep_does_not_pick_for_a_sentence_cut_from_the_video(self):
        self.initial(takes=True)
        self.server.m_edits_apply(dict(kind='delete', seg_id='0'))
        self.prompts = []
        result = self.keep()['broll']
        contexts = [json.loads(p.split('Context:\n', 1)[1]) for p in self.prompts
                    if 'Only new screencast files are offered' in p]
        self.assertEqual({c['section']['id'] for c in contexts}, {'section:1'})
        self.assertTrue(result['added'])

    def test_unplaced_sentence_keeps_its_passage_and_record_through_history(self):
        from graycut.keep_mode import effective_plan
        for takes in (False, True):
            with self.subTest(takes=takes):
                self.project = self.root/('untouched-'+str(takes))
                self.initial(takes=takes)
                self.reassess_unplaced = True
                self.server.m_motion_graphics_brief({})
                script = self.script.read_bytes()
                before = effective_plan(self.project, self.server._session.history, script)
                before_timeline = self.server.m_timeline_get({})
                before_record = (self.project/'record-this.md').read_bytes()
                result = self.keep()['broll']
                self.assertTrue(result['added'])
                applied = effective_plan(self.project, self.server._session.history, script)
                self.assertEqual(applied['passages'][1], before['passages'][1])
                self.assertNotIn('record', applied['passages'][0])
                self.assertNotIn(b'A different request', (self.project/'record-this.md').read_bytes())
                after_timeline = self.server.m_timeline_get({})
                after_record = (self.project/'record-this.md').read_bytes()
                saved = json.loads((result_path(self.project, result['keep_run_id']).parent/'keep.json').read_text())
                self.assertEqual(saved['placed'], [0])
                self.server._move_history(-1)
                self.assertEqual(effective_plan(self.project, self.server._session.history, script), before)
                self.assertEqual(self.server.m_timeline_get({}), before_timeline)
                self.assertEqual((self.project/'record-this.md').read_bytes(), before_record)
                self.server._move_history(1)
                self.assertEqual(effective_plan(self.project, self.server._session.history, script), applied)
                self.assertEqual(self.server.m_timeline_get({}), after_timeline)
                self.assertEqual((self.project/'record-this.md').read_bytes(), after_record)


if __name__ == '__main__':
    unittest.main()
