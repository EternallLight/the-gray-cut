import hashlib
import json
import os
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import test_broll_server as fixtures
import test_mg_brief_rpc as briefs
from graphics_fixture import Checkout
from graycut import graphics_jobs, graphics_scenes
from graycut.graphics_adapter import BUSY, CheckoutLock, Refused
from graycut.graphics_render import TIMING_OLD
from graycut.sequences import COVERAGE, MAIN, sequence_path
from graycut.server import RpcError

WORDS = ('Alpha Bravo Charlie Delta Echo Foxtrot Golf Hotel India Juliet Kilo Lima Mike November Oscar Papa Quebec '
         'Romeo Sierra Tango Uniform Victor Whiskey Xray Yankee Zulu').split()
VERBS = ('comes', 'goes', 'stays')
SENTENCES = [f'{WORDS[i % 26]} {VERBS[i // 26]} next.' for i in range(60)]
SECTIONS = (('Hook', 0, 12), ('Demo', 12, 36), ('Wrap', 36, 60))
FIVE = b'# Hook\nOne. Two. Three. Four. Five.\n'
SCRIPT = '\n'.join(f'# {title}\n' + ' '.join(SENTENCES[a:b]) for title, a, b in SECTIONS)


def scene_id(span):
    return f'Scene{WORDS[span % 26]}{VERBS[span // 26].capitalize()}Next'


def planned(span, **more):
    return {'span_id': span, 'verdict': 'motion_graphics', 'reason': 'concept', 'idea': f'Idea {span}', **more}


def added(span, idea='Chat idea', mode='overlay', under='talking_head'):
    return {'span_id': span, 'verdict': 'motion_graphics', 'reason': graphics_scenes.ADDED, 'idea': idea, 'mode': mode,
            **({'under': under} if under else {})}


def deleted(span):
    return {'span_id': span, 'verdict': 'talking_head', 'reason': graphics_scenes.DELETED}


class ScenesCase(unittest.TestCase):
    asset = fixtures.BrollServerTests.asset
    open = fixtures.BrollServerTests.open
    write_script = briefs.BriefFromTheCutTests.write_script
    ready = briefs.BriefFromTheCutTests.ready

    def setUp(self):
        fixtures.BrollServerTests.setUp(self)
        self.write_script(SCRIPT)
        self.project = self.root / 'project'
        self.coverage = self.project / 'coverage.json'
        self.chat = self.project / graphics_scenes.FILE

    def build(self, *args, **kwargs):
        st, base, spans, stats, forces = briefs.BriefFromTheCutTests.build(self, *args, **kwargs)
        st.assets = [replace(asset, duration_s=len(spans) * 2) for asset in st.assets]
        st.by_id = {asset.id: asset for asset in st.assets}
        return st, base, spans, stats, forces

    def plan(self, *passages, path=None, script=SCRIPT):
        self.project.mkdir(parents=True, exist_ok=True)
        (path or self.coverage).parent.mkdir(parents=True, exist_ok=True)
        (path or self.coverage).write_text(json.dumps({
            'schema_version': 1, 'script_sha256': hashlib.sha256(script.encode()).hexdigest(),
            'passages': [p if isinstance(p, dict) else planned(p) for p in passages]}))

    def save(self, passages, refit=()):
        graphics_scenes.save(self.project, SCRIPT.encode(), list(passages), list(refit))

    def file(self):
        return json.loads(self.chat.read_text()) if self.chat.exists() else None

    def brief(self, dest=None):
        reply = self.server._write_brief(dest)
        return reply, json.loads(Path(reply['json_path']).read_text())

    def scenes(self, dest=None):
        return {scene['span']: scene for scene in self.brief(dest)[1]['scenes']}


class FileTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name)
        self.chat = self.project / graphics_scenes.FILE

    def test_F1_overlay_replaces_the_same_span_adds_new_ones_and_leaves_the_plan_alone(self):
        plan = {'schema_version': 1, 'passages': [planned(1), {'span_id': 3, 'verdict': 'screencast'}, planned(7)]}
        before = json.loads(json.dumps(plan))
        result = graphics_scenes.overlay(plan, [added(9), deleted(1), added(5)])
        self.assertEqual(result, {'schema_version': 1, 'passages': [
            {'span_id': 3, 'verdict': 'screencast'}, planned(7), deleted(1), added(5), added(9)]})
        self.assertEqual(plan, before)

    def test_F2_a_current_file_loads_and_a_stale_or_unreadable_one_is_deleted(self):
        script = FIVE
        graphics_scenes.save(self.project, script, [added(4), deleted(1)], ['Hook/SceneOne'])
        self.assertEqual(graphics_scenes.load(self.project, script), {
            'version': 1, 'script_sha256': hashlib.sha256(script).hexdigest(),
            'passages': [deleted(1), added(4)], 'refit': ['Hook/SceneOne']})
        self.assertIsNone(graphics_scenes.load(self.project, b'# Hook\nTwo.\n'))
        self.assertFalse(self.chat.exists())
        good = {'version': 1, 'script_sha256': hashlib.sha256(script).hexdigest(), 'passages': [], 'refit': []}
        for broken in ('{not json', json.dumps({**good, 'passages': [added(2), deleted(2)]}),
                       json.dumps({**good, 'passages': [{**added(2), 'verdict': 'screencast'}]}),
                       json.dumps({**good, 'version': 2}), json.dumps({**good, 'refit': 'Hook/SceneOne'}),
                       json.dumps({**good, 'passages': [{**added(2), 'span_id': '2'}]}),
                       json.dumps({**good, 'passages': [{k: v for k, v in added(2).items() if k != 'reason'}]}),
                       json.dumps({**good, 'passages': [{**added(2), 'mode': 'side'}]}),
                       json.dumps({**good, 'passages': [{**added(2), 'idea': 3}]}),
                       json.dumps({**good, 'passages': [{**added(2), 'under': 'captions'}]}),
                       json.dumps({**good, 'passages': [{**added(2), 'mode': []}]}),
                       json.dumps({**good, 'passages': [added(9)]})):
            self.chat.write_text(broken)
            self.assertIsNone(graphics_scenes.load(self.project, script), broken)
            self.assertFalse(self.chat.exists(), broken)

    def test_refit_done_does_not_wait_for_a_running_add(self):
        graphics_scenes.save(self.project, FIVE, [added(1)], ['Hook/SceneOne'])
        with graphics_scenes._lock:
            thread = threading.Thread(target=graphics_scenes.refit_done, args=(self.project, FIVE, ['Hook/SceneOne']))
            thread.start()
            thread.join(2)
            self.assertFalse(thread.is_alive())
        self.assertEqual(graphics_scenes.load(self.project, FIVE)['refit'], [])

    def test_save_deletes_the_file_when_nothing_is_left(self):
        graphics_scenes.save(self.project, b'x', [added(1)], [])
        self.assertTrue(self.chat.exists())
        graphics_scenes.save(self.project, b'x', [], [])
        self.assertFalse(self.chat.exists())

    def test_F7_another_sequence_never_reads_the_file(self):
        plan = {'schema_version': 1, 'passages': [planned(1)]}
        self.chat.write_text('{"stale": true}')
        self.assertEqual(graphics_scenes.apply(self.project, plan, b'x', 'shorts-1'), (plan, []))
        self.assertEqual(graphics_scenes.apply(self.project, None, b'x', MAIN), (None, []))
        self.assertTrue(self.chat.exists())
        self.assertEqual(graphics_scenes.apply(self.project, plan, b'x', MAIN), (plan, []))
        self.assertFalse(self.chat.exists())

    def test_a_trial_overlays_the_given_passages_without_reading_the_file(self):
        plan = {'schema_version': 1, 'passages': [planned(1)]}
        self.chat.write_text('{"stale": true}')
        self.assertEqual(graphics_scenes.apply(self.project, plan, b'x', MAIN, [added(2)]),
                         ({'schema_version': 1, 'passages': [planned(1), added(2)]}, []))
        self.assertTrue(self.chat.exists())


class BriefTests(ScenesCase):
    def test_F3_a_chat_scene_reaches_the_brief_and_the_plan_file_stays_as_it_was(self):
        self.plan(2, 12)
        self.ready()
        coverage = self.coverage.read_bytes()
        self.assertNotIn(18, self.scenes())
        self.save([added(18, idea='Three tools side by side')])
        scenes = self.scenes()
        self.assertEqual(sorted(scenes), [2, 12, 18])
        self.assertEqual((scenes[18]['id'], scenes[18]['idea'], scenes[18]['mode'], scenes[18]['under']),
                         (scene_id(18), 'Three tools side by side', 'overlay', 'talking_head'))
        self.assertEqual(self.coverage.read_bytes(), coverage)

    def test_F4_the_raw_plan_fallback_sees_the_chat_scene_too(self):
        self.plan(2)
        self.ready()
        self.save([added(18)])
        with patch('graycut.keep_mode.effective_plan', return_value=None):
            self.assertEqual(sorted(self.scenes()), [2, 18])

    def test_F5_a_deleted_scene_and_its_continuation_leave_the_brief(self):
        self.plan(2, 12, planned(13, scene_span_id=12))
        self.ready()
        self.assertEqual(sorted(self.scenes()), [2, 12])
        self.save([deleted(12), deleted(13)])
        reply, data = self.brief()
        self.assertEqual([scene['span'] for scene in data['scenes']], [2])
        builds = [line for line in Path(reply['path']).read_text().splitlines() if line.startswith('- **BUILD**')]
        self.assertEqual(len(builds), 1)
        self.assertIn('Charlie comes next', builds[0])

    def test_F6_a_file_for_another_script_is_ignored_and_deleted(self):
        self.plan(2)
        self.ready()
        graphics_scenes.save(self.project, b'an older script', [added(18)], [])
        self.assertEqual(sorted(self.scenes()), [2])
        self.assertFalse(self.chat.exists())

    def test_F7_a_second_sequence_never_reads_or_deletes_the_file(self):
        self.plan(2)
        self.ready()
        second = self.server.m_sequences_create({'name': 'Second', 'shape': 'wide'})['sequence']['id']
        self.server.m_sequences_open({'id': second})
        graphics_scenes.save(self.project, b'an older script', [added(18)], [])
        self.plan(2, path=sequence_path(self.project, second, COVERAGE))
        with self.assertRaises(RpcError):
            self.brief(self.root / 'second')
        self.assertTrue(self.chat.exists())

    def test_F11_the_reply_lists_refit_scenes_of_the_brief_and_refit_done_removes_them(self):
        self.plan(2, 12)
        self.ready()
        name = f'Hook/{scene_id(2)}'
        self.assertNotIn('refit', self.brief()[0])
        self.save([], [name, 'Gone/SceneY'])
        self.assertEqual(self.brief()[0]['refit'], [name])
        self.assertEqual(self.server.m_motion_graphics_refit_done({'scenes': ['Demo/SceneZ']}), {'refit': [name, 'Gone/SceneY']})
        self.assertEqual(self.server.m_motion_graphics_refit_done({'scenes': [name, 'Gone/SceneY']}), {'refit': []})
        self.assertFalse(self.chat.exists())
        self.assertNotIn('refit', self.brief()[0])
        self.assertEqual(self.server.m_motion_graphics_refit_done({'scenes': [name]}), {'refit': []})
        with self.assertRaises(RpcError):
            self.server.m_motion_graphics_refit_done({'scenes': 'Hook/SceneA'})
        self.assertIn('motion_graphics.refit_done', self.server._MUTATORS)
        self.assertIn('motion_graphics.refit_done', self.server._SEQUENCE_BOUND)


def words(*spans):
    return [{'span_id': span, 'start_ms': start, 'end_ms': end, 'text': 'x'} for span, start, end in spans]


class RuleTests(unittest.TestCase):
    def test_place_maps_a_time_or_a_span_to_a_sentence_of_the_cut(self):
        cut = words((None, 0, 300), (4, 700, 1100), (4, 1200, 1600), (9, 2700, 3100))
        self.assertEqual(graphics_scenes.place(cut, at=1.0), 4)
        self.assertEqual(graphics_scenes.place(cut, at=0.1), 4)
        self.assertEqual(graphics_scenes.place(cut, at=2.0), 9)
        self.assertEqual(graphics_scenes.place(cut, span=9), 9)
        for kwargs, reason in (({'at': 3.2}, 'No sentence is spoken at or after that time.'),
                               ({'span': 5}, 'That sentence is not in the cut.'),
                               ({}, graphics_scenes.AT_OR_SPAN), ({'at': 1.0, 'span': 4}, graphics_scenes.AT_OR_SPAN)):
            with self.assertRaises(ValueError) as refused:
                graphics_scenes.place(cut, **kwargs)
            self.assertEqual(str(refused.exception), reason)

    def test_add_passages_replaces_the_span_and_guards_screencasts(self):
        plan = {'passages': [planned(1), {'span_id': 3, 'verdict': 'screencast'}]}
        self.assertEqual(graphics_scenes.add_passages(plan, [deleted(1), added(5)], 5, 'New', 'full', None),
                         [deleted(1), added(5, 'New', 'full', None)])
        self.assertEqual(graphics_scenes.add_passages(plan, [], 3, 'Over', 'overlay', 'screencast'),
                         [added(3, 'Over', 'overlay', 'screencast')])
        for mode, under, reason in (('full', None, graphics_scenes.SCREENCAST),
                                    ('overlay', 'talking_head', graphics_scenes.SCREENCAST),
                                    ('full', 'screencast', 'under works only with mode overlay.')):
            with self.assertRaises(ValueError) as refused:
                graphics_scenes.add_passages(plan, [], 3, 'Idea', mode, under)
            self.assertEqual(str(refused.exception), reason)

    def test_delete_passages_drops_a_chat_scene_or_hides_a_planned_one_with_its_continuations(self):
        plan = {'passages': [planned(1), planned(2, scene_span_id=1), planned(4)]}
        self.assertEqual(graphics_scenes.delete_passages(plan, [added(7), deleted(4)], 7), [deleted(4)])
        self.assertEqual(graphics_scenes.delete_passages(plan, [added(7)], 1), [added(7), deleted(1), deleted(2)])
        self.assertEqual(graphics_scenes.delete_passages(plan, [added(2)], 1), [added(2), deleted(1)])
        self.assertEqual(graphics_scenes.delete_passages(plan, [deleted(2), added(1)], 1), [deleted(2), deleted(1)])
        self.assertEqual(graphics_scenes.delete_passages(plan, [deleted(1), added(2)], 2), [deleted(1), deleted(2)])
        self.assertEqual(graphics_scenes.delete_passages(plan, [added(2)], 2), [])

    def test_lengths_and_neighbours_compare_frames(self):
        before = graphics_scenes.lengths({'Hook': [{'id': 'SceneA', 'in': '0:04.700', 'out': '0:10.450'},
                                                   {'id': 'SceneB', 'in': '1:00.000', 'out': '1:02.000'}]})
        self.assertEqual(before, {'Hook__SceneA': 345, 'Hook__SceneB': 120})
        after = {'Hook__SceneA': 120, 'Demo__SceneN': 300, 'Hook__SceneB': 120}
        self.assertEqual(graphics_scenes.neighbours(before, after, 'Demo__SceneN'), [('Hook__SceneA', 345, 120)])


CHARLIE = 'Hook__SceneCharlieComesNext'


class OperationCase(ScenesCase):
    def setUp(self):
        super().setUp()
        self.c = Checkout(self)
        environment = patch.dict(os.environ, {'PATH': self.c.env['PATH'], 'FAKE_CALLS': str(self.c.calls)})
        environment.start()
        self.addCleanup(environment.stop)

    def ready(self, *passages):
        self.plan(*passages)
        ScenesCase.ready(self)
        self.link()

    def link(self):
        settings = self.project / 'project.json'
        data = json.loads(settings.read_text()) if settings.exists() else {}
        settings.write_text(json.dumps({**data, 'videoFolder': str(self.c.folder)}))
        self.server._graphics_state = Mock()

    def add(self, at=None, span=None, idea='Three tools side by side', mode='full', under=None, confirm=None):
        return graphics_scenes.add(self.server, at, span, idea, mode, under, confirm)

    def delete(self, scene, confirm=None):
        return graphics_scenes.delete(self.server, scene, confirm)

    def refused(self, call, *args, **kwargs):
        before = self.chat.read_bytes() if self.chat.exists() else None
        with self.assertRaises(Refused) as refused:
            call(*args, **kwargs)
        self.assertEqual(self.chat.read_bytes() if self.chat.exists() else None, before)
        self.assertEqual(self.server._graphics_state.request.call_count, 0)
        return str(refused.exception)

    def timings(self):
        return [call for call in self.c.ran() if call['tool'] == 'timing']


class AddTests(OperationCase):
    def test_A1_an_add_at_a_time_writes_one_passage_and_the_next_brief_lists_the_scene(self):
        self.ready(2, 14)
        coverage = self.coverage.read_bytes()
        outcome = self.add(at=41.0, mode='overlay', under='talking_head')
        self.assertEqual(self.file()['passages'], [added(20, 'Three tools side by side')])
        self.assertEqual(self.file()['refit'], [])
        scene = self.scenes()[20]
        self.assertEqual((scene['id'], scene['section'], scene['idea']), ('SceneUniformComesNext', 'Demo', 'Three tools side by side'))
        self.assertTrue(outcome.text.startswith('Added scene Demo__SceneUniformComesNext (Demo) at 0:40.7–0:46.0 for the '
                                                'sentence “Uniform comes next.”. It is built, drafted and placed when '
                                                'Generate runs; Generate starts when this answer ends'), outcome.text)
        self.assertNotIn('change length', outcome.text)
        self.assertNotIn('first scene of section', outcome.text)
        self.assertEqual(outcome.card, {'summary': 'Scene added: Demo__SceneUniformComesNext',
                                        'details': ['0:40.7–0:46.0 · built when Generate runs', 'To take it back, ask to delete it.']})
        self.assertEqual(self.coverage.read_bytes(), coverage)
        self.assertEqual(self.server._graphics_state.request.call_count, 1)
        self.assertFalse((self.project / 'cache/graphics/chat-scenes-trial').exists())

    def test_a_replan_during_the_trial_refuses_the_add(self):
        self.ready(2, 14)
        real = graphics_scenes._changes

        def replanned(*args):
            result = real(*args)
            self.plan(2, 26)
            return result
        with patch.object(graphics_scenes, '_changes', replanned):
            self.assertEqual(self.refused(self.add, at=41.0), graphics_scenes.CHANGED)

    def test_A2_a_pause_maps_to_the_next_sentence_and_bad_places_are_refused(self):
        self.ready(2, 14)
        for kwargs, reason in (({'at': 500.0}, 'No sentence is spoken at or after that time.'),
                               ({'span': 999}, 'That sentence is not in the cut.'),
                               ({}, graphics_scenes.AT_OR_SPAN), ({'at': 41.0, 'span': 20}, graphics_scenes.AT_OR_SPAN)):
            self.assertEqual(self.refused(self.add, **kwargs), reason)
        self.add(at=42.4)
        self.assertEqual([p['span_id'] for p in self.file()['passages']], [21])

    def test_A3_a_sentence_with_a_scene_is_refused(self):
        self.ready(2, 14)
        self.assertEqual(self.refused(self.add, at=5.0), f'That sentence already has the graphics scene {CHARLIE}.')

    def test_A4_an_add_over_the_recorded_cap_is_refused(self):
        self.plan(2, 14)
        ScenesCase.ready(self)
        for span in range(32, 60):
            self.server.m_edits_apply({'kind': 'delete', 'seg_id': str(span)})
        self.link()
        reason = self.refused(self.add, at=41.0)
        self.assertRegex(reason, r'^Graphics cover \d+\.\d% of the recorded narration, over the 30% cap\. Nothing was added\.$')

    def test_A4_an_add_the_brief_writer_cannot_hold_is_refused(self):
        self.ready(2, 14, 26)
        reason = self.refused(self.add, at=81.0)
        self.assertTrue(reason.startswith('The brief cannot hold this scene: coverage plan: graphics are 31.0%'), reason)

    def test_A5_a_sentence_in_two_pieces_is_refused(self):
        self.ready(2, 14)
        self.server.m_edits_apply({'kind': 'split', 'seg_id': '20', 'at_s': 41.15})
        piece = next(s.seg_id for s in self.server._last.segments if s.seg_id.startswith('20:'))
        for op in (dict(action='unlink', clip_id=f'audio:segment:{piece}'),
                   dict(action='move', clip_id=f'audio:segment:{piece}', track_id='a1', start_frame=3700)):
            self.server.m_edits_apply({'op': dict(kind='timeline_edit', **op)})
        self.assertEqual(self.refused(self.add, at=40.8), graphics_scenes.SPLIT)

    def test_A6_a_screencast_sentence_takes_only_an_overlay_above_the_screencast(self):
        self.ready(2, 14, {'span_id': 20, 'verdict': 'screencast', 'reason': 'demo', 'source_in_s': 0, 'source_out_s': 1})
        for kwargs, reason in (({'mode': 'full'}, graphics_scenes.SCREENCAST),
                               ({'mode': 'overlay', 'under': 'talking_head'}, graphics_scenes.SCREENCAST),
                               ({'mode': 'full', 'under': 'screencast'}, 'under works only with mode overlay.')):
            self.assertEqual(self.refused(self.add, at=41.0, **kwargs), reason)
        self.add(at=41.0, mode='overlay', under='screencast')
        self.assertEqual(self.scenes()[20]['under'], 'screencast')

    def test_A7_a_running_fix_or_a_held_checkout_refuses_the_add(self):
        self.ready(2, 14)
        with patch.object(graphics_jobs, 'live', return_value='A graphics job is running. Wait for it to finish.'):
            self.assertEqual(self.refused(self.add, at=41.0), 'A graphics job is running. Wait for it to finish.')
        for kind in ('render', 'build'):
            lock = CheckoutLock(self.c.lock_file, kind, 'r1').acquire()
            try:
                self.assertEqual(self.refused(self.add, at=41.0), BUSY[kind])
            finally:
                lock.release()
        self.assertEqual(self.timings(), [])

    def test_A8_without_a_cut_the_add_is_refused(self):
        self.plan(2, 14)
        briefs.MotionGraphicsBriefRpcTests.open(self)
        self.link()
        self.assertEqual(self.refused(self.add, at=1.0), graphics_scenes.NO_CUT)

    def test_A8_a_stale_plan_refuses_the_add(self):
        self.plan(2, script='# Hook\nAnother script.')
        ScenesCase.ready(self)
        self.link()
        self.assertEqual(self.refused(self.add, at=41.0), graphics_scenes.NO_PLAN)


class NeighbourTests(OperationCase):
    def test_N1_an_add_inside_an_earlier_scenes_hold_shortens_it_and_queues_its_refit(self):
        self.ready(2, 14)
        outcome = self.add(at=7.0)
        self.assertIn(f'These scenes change length and are refitted in that build: {CHARLIE} shorter (5.7 s → 2.0 s).',
                      outcome.text)
        self.assertEqual(self.file()['refit'], ['Hook/SceneCharlieComesNext'])
        self.assertIn('Refitted: Hook__SceneCharlieComesNext', outcome.card['details'])

    def test_N2_a_hand_edited_neighbour_that_gets_shorter_needs_the_users_yes(self):
        self.ready(2, 14)
        with patch.object(type(self.server), '_hand_edited_scenes', lambda server: {CHARLIE}):
            reason = self.refused(self.add, at=7.0)
            self.assertEqual(reason, f'Adding this scene shortens {CHARLIE} from 5.7 s to 2.0 s, and its clip on the '
                                     'timeline was edited by hand. The next Generate would cut that clip or drop it. Ask '
                                     'the user; call again with confirm true only after they agree. Nothing was added.')
            self.add(at=7.0, confirm=True)
        self.assertEqual(self.file()['refit'], ['Hook/SceneCharlieComesNext'])

    def test_N3_a_scene_that_grows_through_the_hold_rule_is_refitted_though_its_brief_row_is_the_same(self):
        self.ready(2, 14)
        trial = self.root / 'trial'
        before = self.scenes(trial / 'before')[14]
        outcome = self.add(at=35.0)
        self.assertEqual(self.scenes(trial / 'after')[14], before)
        self.assertIn('Demo__SceneOscarComesNext longer (5.7 s → 6.0 s)', outcome.text)
        self.assertEqual(self.file()['refit'], ['Demo/SceneOscarComesNext'])

    def test_N4_a_hand_edited_neighbour_that_gets_longer_is_not_asked_about(self):
        self.ready(2, 3, 14)
        with patch.object(type(self.server), '_hand_edited_scenes', lambda server: {CHARLIE}):
            outcome = self.delete('Hook__SceneDeltaComesNext')
        self.assertIn(f'{CHARLIE} longer', outcome.text)
        self.assertEqual(self.file()['refit'], ['Hook/SceneCharlieComesNext'])

    def test_N5_a_timing_failure_or_an_old_timing_script_refuses(self):
        self.ready(2, 14)
        with patch.dict(os.environ, {'FAKE_FAIL': 'timing'}):
            self.assertEqual(self.refused(self.add, at=41.0),
                             'The timing check failed: voiceover not found after token 7: version one brings rules')
        self.c.write('motion-graphics/scripts/scene-timing.py', 'print("old")\n')
        self.assertEqual(self.refused(self.add, at=41.0), TIMING_OLD)

    def test_N6_only_the_first_scene_of_a_section_sends_every_scene_back_to_draft(self):
        self.ready(2, 14)
        self.assertIn('It is the first scene of section “Wrap”, so every scene goes back to Draft and Render All renders '
                      'all of them again.', self.add(at=81.0).text)


class DeleteTests(OperationCase):
    def test_D1_a_planned_scene_and_its_continuation_are_hidden_and_the_card_numbers_it(self):
        self.ready(2, 14, planned(15, scene_span_id=14), 26)
        outcome = self.delete('Demo__SceneOscarComesNext')
        self.assertEqual(self.file()['passages'], [deleted(14), deleted(15)])
        self.assertNotIn(14, self.scenes())
        self.assertIn('hand-edited ones included', outcome.text)
        self.assertIn('There is no exact Undo', outcome.text)
        self.assertIn('2 scenes are left.', outcome.text)
        self.assertEqual(outcome.card, {'summary': 'Scene deleted: Demo__SceneOscarComesNext', 'details': [
            'Leaves the Graphics track when Generate runs · 2 scenes left', 'No Undo: ask to add it again; it is built from scratch.']})
        self.server._session.graphics_linked = str(self.c.folder)
        self.server._session.graphics_state = {'scenes': [{'id': 'Demo__SceneAlphaGoesNext', 'file': '003__Demo__SceneAlphaGoesNext.mov'}]}
        self.assertEqual(self.delete('Demo__SceneAlphaGoesNext').card['summary'], 'Scene deleted: 003 Demo__SceneAlphaGoesNext')

    def test_D2_deleting_a_chat_made_scene_brings_the_brief_back(self):
        self.ready(2, 14)
        before = self.brief(self.root / 'before')[1]
        self.add(at=41.0)
        self.delete('Demo__SceneUniformComesNext')
        self.assertFalse(self.chat.exists())
        self.assertEqual(self.brief(self.root / 'after')[1], before)

    def test_D3_the_last_scene_is_never_deleted(self):
        self.ready(2)
        self.assertEqual(self.refused(self.delete, CHARLIE), graphics_scenes.LAST)
        self.assertEqual(self.timings(), [])

    def test_D4_an_unknown_id_lists_the_ids(self):
        self.ready(2, 14)
        self.assertEqual(self.refused(self.delete, 'Hook__SceneNope'),
                         f'Unknown scene Hook__SceneNope. Scene ids: {CHARLIE}, Demo__SceneOscarComesNext.')

    def test_D5_a_deleted_scene_leaves_the_refit_list(self):
        self.ready(2, 14)
        self.add(at=35.0)
        self.assertEqual(self.file()['refit'], ['Demo/SceneOscarComesNext'])
        self.delete('Demo__SceneOscarComesNext')
        self.assertEqual(self.file()['refit'], [])

    def test_D6_a_running_fix_or_a_held_checkout_refuses_the_delete(self):
        self.ready(2, 14)
        with patch.object(graphics_jobs, 'live', return_value='A graphics job is running. Wait for it to finish.'):
            self.assertEqual(self.refused(self.delete, CHARLIE), 'A graphics job is running. Wait for it to finish.')
        lock = CheckoutLock(self.c.lock_file, 'build', 'r1').acquire()
        try:
            self.assertEqual(self.refused(self.delete, CHARLIE), BUSY['build'])
        finally:
            lock.release()


if __name__ == '__main__':
    unittest.main()
