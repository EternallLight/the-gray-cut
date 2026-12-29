import json
import os
import shutil
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from graycut.graphics_adapter import (BUSY, Active, Busy, CheckoutLock, Problem, Refused, Scene, SceneFacts, SceneList,
                                      take_lock)
from graycut.graphics_preview import DevServer
from graycut.graphics_render import RemotionAdapter
from graycut.graphics_state import label
from graycut.render import SourceChangedError
from graycut.server import RpcError
from fake_graphics_adapter import Adapter as FakeAdapter
from graphics_fixture import CURRENT_VIDEO, DEMO, HOOK, SLUG, Checkout, current_video, index, scene as source
from test_graphics_publish import fresh_server, listing
from test_graphics_record import export, scene, shown
from test_graphics_render import Helper, listing as tree
from test_graphics_state import listed as state_row
from test_motion_graphics import aligned_server, render

FIXTURE = Path(__file__).resolve().parent / 'fake_graphics_adapter.py'


class FakeAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.pool = Path(cls.temp.name)
        for key, frames, color in (('gap', 20, 'black'), ('a', 30, 'red'), ('a2', 30, 'blue')):
            scene(cls.pool, f'{key}.mov', frames, color)
        render(cls.pool, 'mp4.mp4', 30, alpha=False)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='graphics-adapter-test-')).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.repo = self.root / 'repo'
        self.folder = self.repo / 'videos/demo-video'
        self.folder.mkdir(parents=True)
        (self.folder / 'visual-plan.md').write_text('plan')
        self.srt = self.folder / 'words.srt'
        self.srt.write_text('words')
        self.log = self.root / 'project/render.log'
        self.published = self.repo / 'out/demo-video-timeline'
        self.staging = self.repo / 'out/demo-video-timeline.staging'
        self.env = {**os.environ, 'GRAYCUT_GRAPHICS_ADAPTER': str(FIXTURE)}
        self.configure()

    def configure(self, segments=(('001__gap.mov', 'gap'), ('002__zz__q7.mov', 'a'), ('003__zz__r2.mp4', 'mp4')), **more):
        pool = {key: str(self.pool / (key + ('.mp4' if key == 'mp4' else '.mov'))) for key in ('gap', 'a', 'a2', 'mp4')}
        (self.repo / 'fake-engine.json').write_text(json.dumps(
            {'active': 'demo-video', 'segments': [[name, pool[key]] for name, key in segments], 'fail': False,
             'manifest_extra': None, **more}))

    def helper(self, *args, **env):
        return Helper(self, '--video-folder', str(self.folder), *args, **env)

    def real(self, **env):
        return self.helper('--srt', str(self.srt), '--log', str(self.log), **env)

    def ids(self, server):
        names = {a.id: a.filename.split('__')[-1].split('.')[0] for a in server._last.assets.values()}
        return {names[c.asset_id]: c.asset_id for c in server._last.overlays}

    def publish(self, server):
        helper = self.real()
        staged = helper.until('staged')
        result = server.m_motion_graphics_import({'folder': staged['published'], 'staged': staged['staged']})
        helper.send('done')
        self.assertEqual(helper.end(), (0, {'event': 'done'}))
        return helper.events, result['motion_graphics']

    def round_trip(self, server):
        events, placed = self.publish(server)
        self.assertEqual(events, [
            {'event': 'step', 'step': 'render'},
            {'event': 'plan', 'to_render': 2, 'reused': 0, 'segments': 3},
            {'event': 'segment', 'rendered': 1, 'number': 1, 'file': '001__gap.mov'},
            {'event': 'segment', 'rendered': 2, 'number': 2, 'file': '002__zz__q7.mov'},
            {'event': 'segment', 'rendered': 3, 'number': 3, 'file': '003__zz__r2.mp4'},
            {'event': 'staged', 'staged': str(self.staging), 'published': str(self.published),
             'to_render': 2, 'reused': 0, 'segments': 3},
            {'event': 'done'}])
        self.assertEqual((placed['status'], placed['placed'], placed['gaps']), ('placed', 2, 1))
        self.assertEqual(sorted(p.name for p in self.published.iterdir() if not p.name.startswith('.')),
                         ['001__gap.mov', '002__zz__q7.mov', '003__zz__r2.mp4'])
        self.assertFalse(self.staging.exists())

    def test_a_fake_render_is_published_imported_and_replayed(self):
        with aligned_server() as server:
            self.round_trip(server)
            clips = [('q7', 0, 25), ('r2', 25, 15)]
            self.assertEqual([c[:3] for c in shown(server)], clips)
            server._move_history(-1)
            self.assertEqual(shown(server), [])
            server._move_history(1)
            self.assertEqual([c[:3] for c in shown(server)], clips)
            self.assertEqual([c[:3] for c in shown(fresh_server(server))], clips)
            self.assertTrue(export(server))

    def test_a_renumbered_render_keeps_each_scene_s_identity(self):
        with aligned_server() as server:
            self.round_trip(server)
            before = self.ids(server)
            self.configure([('001__zz__r2.mp4', 'mp4'), ('002__zz__q7.mov', 'a2')])
            self.publish(server)
            self.assertEqual(self.ids(server), before)
            self.assertEqual(sorted(p.name for p in self.published.iterdir() if not p.name.startswith('.')),
                             ['001__zz__r2.mp4', '002__zz__q7.mov'])
            self.assertTrue(export(server))

    def test_another_or_no_active_video_is_refused_and_changes_nothing(self):
        cases = {'other-video': 'The Fake project is set up for “other-video”, but this project is linked to “demo-video”.',
                 '': 'The Fake project has no current video.'}
        for active, message in cases.items():
            with self.subTest(active):
                self.configure(active=active)
                before = tree(self.repo)
                for start in (lambda: self.helper('--preflight'), self.real):
                    helper = start()
                    self.assertEqual(helper.end(), (2, {'event': 'error', 'kind': 'refused', 'message': message}))
                    self.assertEqual(len(helper.events), 1)
                after = tree(self.repo)
                for listed in (before, after):
                    listed.pop('out/.fake-render.lock', None)
                    listed.pop('out', None)
                self.assertEqual(after, before)
                self.assertFalse(self.staging.exists())
                self.assertFalse((self.repo / 'out/.fake-render.holder').exists())

    def test_a_failed_fake_render_changes_nothing_published(self):
        with aligned_server() as server:
            self.round_trip(server)
            before = listing(self.published)
            self.configure(fail=True)
            code, last = self.real().end()
            self.assertEqual((code, last['kind'], last['step'], last['message']),
                             (1, 'failed', 'render', 'The fake render failed.'))
            self.assertEqual(listing(self.published), before)
            self.assertFalse(self.staging.exists())

    def test_a_staged_set_that_breaks_the_contract_is_a_failure(self):
        cases = {'hole': {'segments': [('001__gap.mov', 'gap'), ('003__zz__q7.mov', 'a')]},
                 'unstaged file in the manifest': {'manifest_extra': {'file': '004__zz__x.mov', 'size': 1}}}
        for case, config in cases.items():
            with self.subTest(case):
                self.configure(**config)
                helper = self.real()
                code, last = helper.end()
                self.assertEqual((code, last['step'], last['message']),
                                 (1, 'render', 'The render ended without the complete set of files.'))
                self.assertNotIn('staged', [event['event'] for event in helper.events])
                self.assertFalse(self.staging.exists())

    def link(self, server):
        (Path(server._session.project) / 'project.json').write_text(json.dumps({'videoFolder': str(self.folder)}))

    def test_placed_lists_scene_ids_of_graphics_clips_from_the_published_folder(self):
        self.published.mkdir(parents=True)
        render(self.published, '003__Hook__SceneB__hint.mp4', 30, alpha=False)
        elsewhere = self.root / 'elsewhere'
        elsewhere.mkdir()
        scene(elsewhere, '001__Demo__SceneC.mov', 30)
        media = [{'path': str(self.published / '003__Hook__SceneB__hint.mp4'), 'role': 'motion_graphics'},
                 {'path': str(elsewhere / '001__Demo__SceneC.mov'), 'role': 'motion_graphics'}]
        with aligned_server(media) as server, patch.dict(os.environ, {'GRAYCUT_GRAPHICS_ADAPTER': str(FIXTURE)}):
            with self.assertRaisesRegex(RpcError, 'This project is not linked to a video folder.'):
                server.m_graphics_placed({})
            self.link(server)
            self.assertEqual(len(server._last.overlays), 2)
            self.assertEqual(server.m_graphics_placed({}), {'placed': ['Hook__SceneB']})
            self.configure([('001__gap.mov', 'gap'), ('002__Hook__SceneA.mov', 'a'), ('003__Hook__SceneB__hint.mp4', 'mp4')])
            self.publish(server)
            self.assertEqual(server.m_graphics_placed({}), {'placed': ['Hook__SceneA', 'Hook__SceneB']})

    def test_placed_counts_graphics_clips_only_the_timeline_tracks_hold(self):
        self.published.mkdir(parents=True)
        render(self.published, '001__Hook__SceneA.mp4', 30, alpha=False)
        render(self.published, '002__Hook__SceneB.mp4', 30, alpha=False)
        media = [{'path': str(self.published / name), 'role': 'motion_graphics'}
                 for name in ('001__Hook__SceneA.mp4', '002__Hook__SceneB.mp4')]
        with aligned_server(media) as server, patch.dict(os.environ, {'GRAYCUT_GRAPHICS_ADAPTER': str(FIXTURE)}):
            self.link(server)
            first, second = sorted(server._last.overlays, key=lambda c: server._last.assets[c.asset_id].path)
            edit = lambda **op: server.m_edits_apply({'kind': 'timeline_edit', **op})
            edit(action='place', asset_id=first.asset_id, track_id='v3', start_frame=200)
            edit(action='delete', clip_id='overlay:' + first.clip_id)
            edit(action='unlink', clip_id='overlay:' + second.clip_id)
            edit(action='delete', clip_id='overlay:' + second.clip_id)
            self.assertEqual(server._last.overlays, [])
            self.assertEqual(server.m_graphics_placed({}), {'placed': ['Hook__SceneA', 'Hook__SceneB']})

    def test_placed_counts_a_scene_file_the_unedited_timeline_plays_as_an_intro(self):
        self.published.mkdir(parents=True)
        scene(self.published, '001__Hook__SceneIntro.mov', 30)
        with aligned_server([{'path': str(self.published / '001__Hook__SceneIntro.mov'), 'role': 'intro'}]) as server, \
                patch.dict(os.environ, {'GRAYCUT_GRAPHICS_ADAPTER': str(FIXTURE)}):
            self.link(server)
            self.assertIsNone(server._last.layout)
            self.assertEqual(server.m_graphics_placed({}), {'placed': ['Hook__SceneIntro']})

    def test_an_import_refuses_a_staged_set_that_folded_a_scene_placed_since_the_render_started(self):
        with aligned_server() as server:
            self.round_trip(server)
            before = listing(self.published)
            self.configure(folded=['zz__q7'])
            helper = self.real()
            staged = helper.until('staged')
            with self.assertRaises(RpcError) as raised:
                server.m_motion_graphics_import({'folder': staged['published'], 'staged': staged['staged']})
            self.assertEqual(raised.exception.message, 'zz__q7 was placed after this render started; the staged '
                                                       'graphics were discarded. Render again.')
            self.assertFalse(self.staging.exists())
            self.assertEqual(listing(self.published), before)
            helper.send('discard')
            self.assertEqual(helper.end(), (0, {'event': 'discarded'}))
            self.configure(folded=['zz__x9'])
            self.assertEqual(self.publish(server)[1]['status'], 'placed')

    def test_a_replaced_published_file_tells_the_importer_that_other_projects_must_import_again(self):
        note = 'Other projects that use this graphics folder must import it again before they export.'
        with aligned_server() as first, aligned_server() as second:
            self.round_trip(first)
            second.m_motion_graphics_import({'folder': str(self.published)})
            self.assertTrue(export(second))
            self.assertNotIn('note', self.publish(first)[1])
            self.configure([('001__gap.mov', 'gap'), ('002__zz__q7.mov', 'a2'), ('003__zz__r2.mp4', 'mp4')])
            self.assertEqual(self.publish(first)[1]['note'], note)
            with self.assertRaisesRegex(SourceChangedError, '002__zz__q7.mov'):
                export(second)
            self.assertNotIn('note', second.m_motion_graphics_import({'folder': str(self.published)})['motion_graphics'])
            self.assertTrue(export(second))

    def test_the_preview_refuses_to_start_during_a_build_and_starts_after_it(self):
        adapter = FakeAdapter(self.folder)
        dev = DevServer(adapter, lambda method, params: None, lambda: None)
        self.addCleanup(dev.stop)
        with CheckoutLock(adapter.lock_file, 'build', 'b1'):
            with self.assertRaises(Refused) as refused:
                dev.start()
            self.assertEqual(str(refused.exception), BUSY['build'])
            self.assertIsNone(dev.proc)
        self.assertRegex(dev.start()['url'], r'^http://127\.0\.0\.1:\d+/$')
        self.assertIsNone(dev.proc.poll())

    def test_an_adapter_that_cannot_be_loaded_ends_with_an_error_event(self):
        before = tree(self.repo)
        code, last = self.real(GRAYCUT_GRAPHICS_ADAPTER=str(self.root / 'missing.py')).end()
        self.assertEqual((code, last['event'], last['kind']), (1, 'error', 'failed'))
        self.assertTrue(last['message'].startswith('The graphics render stopped: '))
        self.assertEqual(tree(self.repo), before)


class RemotionCheckTests(unittest.TestCase):
    def test_the_remotion_adapter_reports_this_other_or_none(self):
        root = Path(tempfile.mkdtemp(prefix='graphics-adapter-test-')).resolve()
        self.addCleanup(shutil.rmtree, root, True)
        folder = root / 'repo/videos/demo-video'
        folder.mkdir(parents=True)
        timing = root / 'repo/motion-graphics/src/videos/current-video/timing.ts'
        timing.parent.mkdir(parents=True)
        for text, active in (('export const VIDEO_SLUG = "demo-video";\n', Active('this', 'demo-video')),
                             ("export const VIDEO_SLUG = 'other-video';\n", Active('other', 'other-video')),
                             ('export const VIDEO_SLUG = "";\n', Active('none', None)),
                             (None, Active('none', None))):
            with self.subTest(text):
                timing.unlink(missing_ok=True)
                if text is not None:
                    timing.write_text(text)
                self.assertEqual(RemotionAdapter(folder).check(), active)
        elsewhere = root / 'elsewhere/demo-video'
        elsewhere.mkdir(parents=True)
        with self.assertRaisesRegex(Refused, 'not in a videos folder next to a motion-graphics folder'):
            RemotionAdapter(elsewhere)


class RemotionListingTests(unittest.TestCase):
    def setUp(self):
        self.c = Checkout(self)
        environment = patch.dict(os.environ, {'PATH': self.c.env['PATH'], 'FAKE_CALLS': str(self.c.calls)})
        environment.start()
        self.addCleanup(environment.stop)
        self.adapter = RemotionAdapter(self.c.folder)

    def test_scenes_reads_the_listing_and_maps_a_hint_file_to_its_scene(self):
        listed = {'id': 'Hook__SceneB', 'section': 'Hook', 'name': 'SceneB', 'start': 60, 'end': 179,
                  'source': 'present', 'media': 'stale', 'blocked': None, 'label': 'Hook__SceneB__hint',
                  'file': '003__Hook__SceneB__hint.mp4', 'overlay': False, 'hint': True, 'usesWebGL': True,
                  'preview': 'scene=Hook__SceneB'}
        missing = {**listed, 'id': 'Demo__SceneC', 'section': 'Demo', 'name': 'SceneC', 'start': 180, 'end': 239,
                   'source': 'missing', 'media': 'none', 'blocked': 'SceneC was built for another sentence',
                   'label': None, 'file': None, 'hint': False, 'usesWebGL': False, 'preview': 'scene=Demo__SceneC'}
        self.c.state([listed, missing], [{'kind': 'not-in-plan', 'message': 'Not in the plan: SceneD.', 'blocking': True}])
        cache = self.c.project / 'cache'
        self.assertEqual(self.adapter.scenes(self.c.brief, cache), SceneList(SLUG, SLUG, [
            Problem('not-in-plan', 'Not in the plan: SceneD.', True)], [
            Scene('Hook__SceneB', 'Hook', 'SceneB', 1.0, 3.0, 'present', 'stale', None, '003__Hook__SceneB__hint.mp4',
                  False, True, True, 'scene=Hook__SceneB'),
            Scene('Demo__SceneC', 'Demo', 'SceneC', 3.0, 4.0, 'missing', 'none', 'SceneC was built for another sentence',
                  None, False, False, False, 'scene=Demo__SceneC')]))
        self.assertEqual(self.c.ran()[-1], {'tool': 'list-state', 'cwd': str(self.c.mg), 'args': [
            str(self.c.mg / 'scripts/list-state.ts'), '--slug', SLUG, '--plan', str(self.c.brief), '--cache', str(cache), '--drafts']})

    def test_a_listing_that_crashes_is_one_blocking_problem(self):
        with patch.dict(os.environ, {'FAKE_FAIL': 'list-state'}):
            self.assertEqual(self.adapter.scenes(self.c.brief, self.c.project / 'cache'),
                             SceneList(SLUG, None, [Problem('listing', 'TypeError: the listing broke', True)], []))

    def test_tree_facts_reads_each_scene_and_validate_names_what_changed(self):
        base = self.adapter.tree_facts(self.c.repo)
        self.assertEqual(base.slug, SLUG)
        self.assertEqual(base.scenes, {
            'Demo__SceneC': SceneFacts(f'{DEMO}/SceneC.tsx', False, True, True),
            'Hook__SceneA': SceneFacts(f'{HOOK}/SceneA.tsx', False, False, True),
            'Hook__SceneB': SceneFacts(f'{HOOK}/SceneB.tsx', False, False, True)})
        check = lambda overrides, target='Hook__SceneB': self.adapter.validate(
            base, self.adapter.tree_facts(self.c.repo, overrides), target)
        self.assertEqual(check({f'{HOOK}/SceneB.tsx': source('SceneB', '<Text>amber</Text>').encode()}), [])
        self.assertEqual(check({f'{HOOK}/index.tsx': index('SceneB').encode()}),
                         ['Hook__SceneA no longer resolves to a component.'])
        self.assertEqual(check({f'{HOOK}/SceneB.tsx': source('SceneB', '<CaptureImage src="x.png" />').encode(),
                                f'{HOOK}/SceneA.tsx': source('SceneA', '<OverlayPlate />').encode()}),
                         ['Hook__SceneA adds or removes a capture or overlay component; propose it instead.',
                          'Hook__SceneB adds or removes a capture or overlay component; propose it instead.'])
        self.assertEqual(check({f'{HOOK}/SceneD.tsx': source('SceneD').encode(), f'{DEMO}/SceneC.tsx': None}), [
            'Demo__SceneC was deleted or renamed; scenes may not be deleted or renamed.',
            'Hook__SceneD is a new scene file; scenes may not be added.'])
        self.assertEqual(check({'motion-graphics/src/videos/current-video/timing.ts': b'export const VIDEO_SLUG = "x";'}),
                         [f'The active video changed from {SLUG} to x.'])
        self.c.write(f'{DEMO}/index.tsx', index())
        unbuilt = self.adapter.tree_facts(self.c.repo)
        self.assertFalse(unbuilt.scenes['Demo__SceneC'].resolves)
        self.assertEqual(self.adapter.validate(unbuilt, self.adapter.tree_facts(self.c.repo), 'Hook__SceneB'), [])
        self.assertEqual(self.adapter.validate(unbuilt, self.adapter.tree_facts(self.c.repo), 'Demo__SceneC'),
                         ['Demo__SceneC does not resolve to a component.'])

    def resolved(self, overrides=None):
        return {id: facts.resolves for id, facts in self.adapter.tree_facts(self.c.repo, overrides).scenes.items()}

    def test_a_scene_resolves_when_its_index_and_current_video_register_it(self):
        everything = {'Demo__SceneC': True, 'Hook__SceneA': True, 'Hook__SceneB': True}
        self.assertEqual(self.resolved(), everything)
        for text in (current_video('Hook', 'Demo', quote='"'), current_video('Hook', 'Demo', quote="'", suffix='/index')):
            with self.subTest(text=text):
                self.assertEqual(self.resolved({CURRENT_VIDEO: text.encode()}), everything)
                self.c.write(CURRENT_VIDEO, text)
                self.assertEqual(self.resolved(), everything)

    def test_a_scene_does_not_resolve_when_current_video_does_not_register_its_section(self):
        whole = current_video('Hook', 'Demo')
        unregistered = {'Demo__SceneC': False, 'Hook__SceneA': True, 'Hook__SceneB': True}
        for text in (whole.replace('import { SCENES as ScenesDemo } from "./compositions/Demo";\n', ''),
                     whole.replace('  Demo: ScenesDemo,\n', ''),
                     whole.replace('  Demo: ScenesDemo,', '  Demo: ScenesHook,')):
            with self.subTest(text=text):
                self.assertNotEqual(text, whole)
                self.assertEqual(self.resolved({CURRENT_VIDEO: text.encode()}), unregistered)
                self.c.write(CURRENT_VIDEO, text)
                self.assertEqual(self.resolved(), unregistered)
        self.c.write(CURRENT_VIDEO, whole)
        self.assertEqual(self.resolved({CURRENT_VIDEO: None}), dict.fromkeys(unregistered, False))
        (self.c.repo / CURRENT_VIDEO).unlink()
        self.assertEqual(self.resolved(), dict.fromkeys(unregistered, False))

    def test_a_listed_scene_that_does_not_resolve_reads_not_built(self):
        self.c.write(CURRENT_VIDEO, current_video('Hook'))
        self.c.state([state_row('Hook__SceneA', 'none'), state_row('Hook__SceneB', 'fresh'),
                      state_row('Demo__SceneC', 'none'), state_row('Hook__SceneD', 'none')])
        self.assertEqual([(s.id, s.source, s.media, label(asdict(s)))
                          for s in self.adapter.scenes(self.c.brief, self.c.project / 'cache').scenes], [
            ('Hook__SceneA', 'present', 'none', 'Missing'),
            ('Hook__SceneB', 'present', 'fresh', 'Rendered'),
            ('Demo__SceneC', 'missing', 'none', 'Not built'),
            ('Hook__SceneD', 'missing', 'none', 'Not built')])


class CheckoutLockTests(unittest.TestCase):
    def test_a_holder_that_cannot_be_written_leaves_the_lock_free(self):
        with tempfile.TemporaryDirectory() as folder:
            lock_file = Path(folder) / 'graphics.lock'
            with patch('graycut.graphics_adapter.atomic_write', side_effect=OSError('disk full')), \
                    self.assertRaises(OSError):
                CheckoutLock(lock_file, 'job', 'j1').acquire()
            CheckoutLock(lock_file, 'job', 'j2').acquire().release()

    def test_a_render_that_cannot_take_the_lock_keeps_no_file_open(self):
        with tempfile.TemporaryDirectory() as folder:
            lock_file = Path(folder) / 'graphics.lock'
            before = len(os.listdir('/dev/fd'))
            with CheckoutLock(lock_file, 'job', 'j1'):
                for _ in range(5):
                    with self.assertRaises(Busy):
                        take_lock(lock_file, hold=True, run='r1')
            with patch('graycut.graphics_adapter.atomic_write', side_effect=OSError('disk full')), \
                    self.assertRaises(OSError):
                take_lock(lock_file, hold=True, run='r2')
            self.assertEqual(len(os.listdir('/dev/fd')), before)
            CheckoutLock(lock_file, 'job', 'j2').acquire().release()

if __name__ == '__main__':
    unittest.main()
