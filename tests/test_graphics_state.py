import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from graycut import graphics_state
from graycut.graphics_adapter import BUSY, Active, CheckoutLock, PreviewSpec
from graycut.graphics_preview import DevServer, started
from graycut.graphics_adapter import WriteSet
from graycut.graphics_records import TIMING_PATHS, Transaction, job_dir, reconcile, records_dir, sha
from graycut.server import RpcError, Server
from graphics_fixture import SLUG, Checkout
from test_graphics_render import Helper, alive
from test_motion_graphics import aligned_server

FAKE_ADAPTER = Path(__file__).resolve().parent / 'fake_graphics_adapter.py'
PREVIEW = Path(__file__).resolve().parent / 'fixtures' / 'fake-preview'
OTHER = 'The Remotion project is set up for “other-video”, but this project is linked to “demo-video”.'


def listed(id, media, source='present', blocked=None):
    section, name = id.split('__')
    return {'id': id, 'section': section, 'name': name, 'start': 0, 'end': 59, 'source': source, 'media': media,
            'blocked': blocked, 'label': None, 'file': None, 'overlay': False, 'hint': False, 'usesWebGL': False,
            'preview': f'scene={id}'}


def notes(server, method):
    return [message['params'] for message in map(json.loads, server._out.getvalue().splitlines())
            if message.get('method') == method]


def until(test, find, timeout=30):
    deadline = time.monotonic() + timeout
    while not (found := find()):
        if time.monotonic() > deadline:
            test.fail(f'timed out waiting for {find}')
        time.sleep(0.05)
    return found


def link(server, folder):
    (Path(server._session.project) / 'project.json').write_text(json.dumps({'videoFolder': str(folder)}))


class StateTests(unittest.TestCase):
    def setUp(self):
        self.c = Checkout(self)
        self.root, self.env = self.c.base, self.c.env
        environment = patch.dict(os.environ, {'PATH': self.c.env['PATH'], 'FAKE_CALLS': str(self.c.calls)})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop('GRAYCUT_GRAPHICS_ADAPTER', None)

    def open(self, takes=False):
        server = self.enterContext(aligned_server(takes=takes))
        link(server, self.c.folder)
        return server

    def listings(self):
        return [call for call in self.c.ran() if call['tool'] == 'list-state']

    def settled(self, server, count):
        until(self, lambda: len(notes(server, 'graphics.state')) >= count and not server._graphics_state.running)
        return notes(server, 'graphics.state')[count - 1]

    def apply(self, job_id, scene_id):
        folder = job_dir(self.c.repo, job_id)
        folder.mkdir(parents=True)
        (folder / 'job.json').write_text(json.dumps({'job_id': job_id, 'slug': SLUG, 'scene_id': scene_id}))
        index = records_dir(self.c.repo) / 'index.json'
        applied = json.loads(index.read_text())['applied'] if index.exists() else []
        index.write_text(json.dumps({'version': 1, 'applied': applied + [{'job_id': job_id, 'slug': SLUG, 'at': 'now'}]}))

    def test_state_writes_its_own_brief_labels_each_scene_and_is_skipped_while_the_import_runs(self):
        server = self.open()
        self.c.state([listed('Hook__SceneA', 'fresh'), listed('Hook__SceneB', 'stale'), listed('Demo__SceneC', 'none'),
                      listed('Demo__SceneD', 'none', 'missing'), listed('Demo__SceneE', 'stale', 'missing'),
                      listed('Demo__SceneF', 'fresh', blocked='SceneF was built for another sentence')])
        self.apply('job1', 'Hook__SceneB')
        self.apply('job2', 'Hook__SceneA')
        self.assertEqual(server.m_graphics_state({}), {'state': None, 'refreshing': True, 'linked': str(self.c.folder), 'ticket': 1})
        state = self.settled(server, 1)['state']
        self.assertEqual({scene['id']: scene['label'] for scene in state['scenes']}, {
            'Hook__SceneA': 'Rendered', 'Hook__SceneB': 'Changed', 'Demo__SceneC': 'Missing',
            'Demo__SceneD': 'Not built', 'Demo__SceneE': 'Source missing', 'Demo__SceneF': 'Blocked'})
        self.assertEqual(state['jobs'], {'Hook__SceneB': 'job1'})
        self.assertEqual(state['published'], str(self.c.published))
        self.assertEqual((state['slug'], state['active'], state['problems']), (SLUG, SLUG, []))
        project, folder = Path(server._session.project), Path(server._session.project) / 'graphics' / 'state'
        call = self.listings()[0]
        brief = Path(call['args'][call['args'].index('--plan') + 1])
        self.assertEqual((brief.parent.parent, brief.name), (folder, 'motion-graphics-brief.json'))
        self.assertEqual(sorted(os.listdir(brief.parent)), ['motion-graphics-brief.json', 'motion-graphics-brief.md'])
        self.assertEqual(call['args'][call['args'].index('--cache') + 1], str(project / 'cache'))
        self.assertEqual(sorted(path.name for path in project.iterdir() if path.name.startswith('motion-graphics')), [])
        self.assertEqual(sorted(path.name for path in self.c.folder.iterdir()), ['script.md'])
        self.assertFalse(self.c.published.exists())
        for _ in range(2):
            latest = graphics_state.refresh(server)
        self.assertEqual(len(list(folder.iterdir())), 2)
        self.assertFalse(brief.parent.exists())
        self.assertEqual(server.m_graphics_state({})['state'], latest['state'])
        self.settled(server, 4)
        calls = len(self.listings())
        server._timeline_job = 'the graphics import'
        self.assertEqual(graphics_state.refresh(server), {'state': latest['state'], 'skipped': 'the graphics import',
                                                          'linked': str(self.c.folder)})
        server._timeline_job = None
        with CheckoutLock(self.c.lock_file, 'job', 'j1'):
            self.assertEqual(graphics_state.refresh(server)['skipped'],
                             'A graphics fix is being applied. The render waits for it.')
        self.assertEqual(len(self.listings()), calls)
        self.assertEqual(notes(server, 'graphics.state')[-1]['skipped'],
                         'A graphics fix is being applied. The render waits for it.')
        with CheckoutLock(self.c.lock_file, 'render', 'r1'):
            self.assertNotIn('skipped', graphics_state.refresh(server))
        self.assertEqual(len(self.listings()), calls + 1)

    def test_a_refresh_during_a_build_is_skipped_with_the_build_sentence_and_keeps_the_list(self):
        server = self.open()
        self.c.state([listed('Hook__SceneA', 'fresh')])
        cached = graphics_state.refresh(server)['state']
        calls = len(self.listings())
        with CheckoutLock(self.c.lock_file, 'build', 'b1'):
            self.assertEqual(graphics_state.refresh(server),
                             {'state': cached, 'skipped': BUSY['build'], 'linked': str(self.c.folder)})
        self.assertEqual(len(self.listings()), calls)
        self.assertEqual(server.m_graphics_state({})['state'], cached)

    def test_a_picked_look_is_written_and_shown_even_when_the_list_is_skipped(self):
        server, src = self.open(), self.c.repo / 'motion-graphics/src'
        self.assertNotIn('looks', graphics_state.refresh(server)['state'])
        with self.assertRaisesRegex(RpcError, 'The look “night” was not found'):
            server.m_graphics_look({'name': 'night'})
        (src / 'looks').mkdir(parents=True)
        for name in ('night', "a friend's"):
            (src / f'looks/{name}.ts').write_text('export const look = {};\n')
        (src / 'look.ts').write_text('export { look } from "./looks/night";\n')
        looks = ["a friend's", 'night']
        state = graphics_state.refresh(server)['state']
        self.assertEqual((state['looks'], state['look']), (looks, 'night'))
        server._timeline_job = 'the graphics import'
        self.assertEqual(server.m_graphics_look({'name': looks[0]}), {'look': looks[0]})
        self.assertEqual((src / 'look.ts').read_text(), 'export { look } from "./looks/a friend\'s";\n')
        self.assertEqual(server.m_graphics_state({})['state']['look'], looks[0])
        skipped = graphics_state.refresh(server)
        self.assertEqual((skipped['skipped'], skipped['state']['look']), ('the graphics import', looks[0]))
        until(self, lambda: not server._graphics_state.running)

    def test_the_list_asks_for_drafts_at_full_size_and_labels_them(self):
        server = self.open()
        self.c.state([listed('Hook__SceneA', 'draft'), listed('Hook__SceneB', 'fresh'), listed('Demo__SceneC', 'draft', 'missing')])
        self.apply('job1', 'Hook__SceneA')
        with patch.dict(os.environ, {'GRAYCUT_GRAPHICS_SCALE': '0.1'}):
            state = graphics_state.refresh(server)['state']
        self.assertEqual({scene['id']: scene['label'] for scene in state['scenes']},
                         {'Hook__SceneA': 'Draft', 'Hook__SceneB': 'Rendered', 'Demo__SceneC': 'Source missing'})
        self.assertEqual(state['jobs'], {})
        args = self.listings()[-1]['args']
        self.assertIn('--drafts', args)
        self.assertNotIn('--draft', args)
        self.assertEqual(args[-2:], ['--scale', '0.1'])

    def test_the_list_copies_the_brief_fields_onto_each_scene_it_planned(self):
        server = self.open()
        self.c.state([listed('Hook__SceneA', 'fresh'), listed('Hook__SceneB', 'stale'), listed('Demo__SceneC', 'none')])
        planned = [{'id': 'SceneA', 'section': 'Hook', 'section_title': 'The hook', 'span': 3, 'mode': 'overlay',
                    'under': 'captions', 'idea': 'A cat waves.', 'sentence': 'First.'},
                   {'id': 'SceneB', 'section': 'Hook', 'section_title': 'The hook', 'span': 4, 'mode': 'full',
                    'idea': 'A dog.', 'sentence': 'Second.'}]

        def write_brief(server, dest):
            dest.mkdir(parents=True, exist_ok=True)
            (dest / 'motion-graphics-brief.md').write_text('# Brief\n')
            (dest / 'motion-graphics-brief.json').write_text(json.dumps({'version': 1, 'scenes': planned}))
            return {'path': str(dest / 'motion-graphics-brief.md'), 'json_path': str(dest / 'motion-graphics-brief.json')}

        with patch.object(Server, '_write_brief', write_brief):
            scenes = {scene['id']: scene for scene in graphics_state.refresh(server)['state']['scenes']}
        keys = ('section_title', 'sentence', 'idea', 'mode', 'under', 'span')
        self.assertEqual({key: scenes['Hook__SceneA'][key] for key in keys},
                         {'section_title': 'The hook', 'sentence': 'First.', 'idea': 'A cat waves.', 'mode': 'overlay',
                          'under': 'captions', 'span': 3})
        self.assertEqual({key: scenes['Hook__SceneB'][key] for key in keys},
                         {'section_title': 'The hook', 'sentence': 'Second.', 'idea': 'A dog.', 'mode': 'full',
                          'under': None, 'span': 4})
        self.assertFalse(set(keys) & scenes['Demo__SceneC'].keys())

    def pending(self, kind='apply', slug='other-video', path='motion-graphics/public/icons/x.png', journal=True):
        if not journal:
            records_dir(self.c.repo).mkdir(parents=True, exist_ok=True)
            (records_dir(self.c.repo) / 'pending.json').write_text(json.dumps({'kind': kind, 'id': 'jx', 'slug': slug}))
            return
        txn = Transaction(self.c.repo, kind, 'jx', slug, WriteSet([], [], {}), [])
        txn.journal['paths'].append({'path': path, 'phase': 3, 'op': 'replace', 'before_sha': None, 'after_sha': None,
                                     'temp': txn._temp(path, 0)})
        txn.begin()
        (txn.folder / 'job.json').write_text(json.dumps({'project': 'P', 'sections': []}))

    def unfinished(self, server):
        return [p for p in graphics_state.refresh(server)['state']['problems'] if p['kind'] == 'unfinished']

    def test_an_unfinished_change_another_video_owns_is_a_problem_next_to_the_scenes(self):
        server = self.open()
        self.c.state([listed('Hook__SceneA', 'fresh')])
        self.pending()
        [problem] = self.unfinished(server)
        self.assertIn('other-video', problem['message'])
        self.assertIn(' P.', problem['message'])
        self.assertTrue(problem['blocking'])
        self.assertEqual([s['id'] for s in graphics_state.refresh(server)['state']['scenes']], ['Hook__SceneA'])
        self.assertTrue((records_dir(self.c.repo) / 'pending.json').exists())

    def test_an_unfinished_change_shows_next_to_the_other_video_problem(self):
        server = self.open()
        self.c.state([listed('Hook__SceneA', 'fresh')])
        self.pending(slug=SLUG)
        self.c.write('motion-graphics/src/videos/current-video/timing.ts', 'export const VIDEO_SLUG = "other-video";\n')
        kinds = [p['kind'] for p in graphics_state.refresh(server)['state']['problems']]
        self.assertEqual(kinds, ['other-video', 'unfinished'])

    def test_a_change_reconcile_would_finish_itself_is_no_problem(self):
        server = self.open()
        self.c.state([listed('Hook__SceneA', 'fresh')])
        self.pending(slug=SLUG)
        self.assertEqual(self.unfinished(server), [])
        (records_dir(self.c.repo) / 'pending.json').unlink()
        shutil.rmtree(records_dir(self.c.repo) / 'jobs')
        self.pending(kind='timing', slug='other-video', path=TIMING_PATHS[0])
        self.assertEqual(self.unfinished(server), [])

    def test_a_timing_change_without_its_journal_can_be_discarded(self):
        server = self.open()
        self.c.state([listed('Hook__SceneA', 'fresh')])
        self.pending(kind='timing', slug=SLUG, journal=False)
        [problem] = self.unfinished(server)
        self.assertEqual(problem['id'], 'timing/jx')
        self.assertEqual(server.m_graphics_discard_unfinished({'confirm': True, 'id': 'timing/jx'}), {'discarded': 'jx'})
        self.assertEqual(self.unfinished(server), [])

    def test_a_timing_change_whose_new_files_are_gone_rolls_back(self):
        self.open()
        words = self.c.repo / TIMING_PATHS[0]
        before = sha(words)
        Transaction(self.c.repo, 'timing', 'jx', SLUG, None, [{'path': TIMING_PATHS[0], 'before_sha': before, 'after_sha': 'f' * 64}]).begin()
        [done] = reconcile(self.c.repo, SLUG, None, locked=True).done
        self.assertEqual(done['note'], 'live timing not updated: its new files are missing')
        self.assertEqual((sha(words), (records_dir(self.c.repo) / 'pending.json').exists()), (before, False))

    def test_a_timing_change_that_cannot_reach_its_files_keeps_its_records(self):
        self.open()
        words = self.c.repo / TIMING_PATHS[0]
        txn = Transaction(self.c.repo, 'timing', 'jx', SLUG, None, [{'path': TIMING_PATHS[0], 'before_sha': sha(words), 'after_sha': 'f' * 64}])
        (txn.source / TIMING_PATHS[0]).parent.mkdir(parents=True)
        (txn.source / TIMING_PATHS[0]).write_text('new')
        txn.begin()
        with patch.object(Transaction, 'move', side_effect=FileNotFoundError('moved aside')), self.assertRaises(FileNotFoundError):
            reconcile(self.c.repo, SLUG, None, locked=True)
        self.assertTrue((records_dir(self.c.repo) / 'pending.json').exists() and txn.file.exists())

    def test_an_unfinished_change_outside_its_files_or_without_a_journal_is_a_problem(self):
        server = self.open()
        self.c.state([listed('Hook__SceneA', 'fresh')])
        self.pending(slug=SLUG, path='motion-graphics/package.json')
        [problem] = self.unfinished(server)
        self.assertIn('outside the files it may write', problem['message'])
        (records_dir(self.c.repo) / 'pending.json').unlink()
        shutil.rmtree(records_dir(self.c.repo) / 'jobs')
        self.pending(slug=SLUG, journal=False)
        [problem] = self.unfinished(server)
        self.assertIn('belongs to the video', problem['message'])

    def test_a_discarded_change_is_no_longer_a_problem(self):
        server = self.open()
        self.c.state([listed('Hook__SceneA', 'fresh')])
        self.pending()
        [problem] = self.unfinished(server)
        self.assertEqual(server.m_graphics_discard_unfinished({'confirm': True, 'id': problem['id']}), {'discarded': 'jx'})
        self.assertEqual(self.unfinished(server), [])

    def test_a_discard_names_the_change_the_list_showed(self):
        server = self.open()
        self.c.state([listed('Hook__SceneA', 'fresh')])
        self.pending()
        [problem] = self.unfinished(server)
        self.assertTrue(problem['id'].startswith('apply/jx/'))
        for other in [{'id': 'apply/jx'}, {'id': 'apply/jy'}, {'id': 'undo/jx'}, {}, {'id': 7}]:
            with self.assertRaises(RpcError) as raised:
                server.m_graphics_discard_unfinished({'confirm': True, **other})
            self.assertIn('no longer the one', raised.exception.message)
        self.assertTrue((records_dir(self.c.repo) / 'pending.json').exists())
        self.assertEqual(server.m_graphics_discard_unfinished({'confirm': True, 'id': problem['id']}), {'discarded': 'jx'})

    def test_a_retried_change_is_not_the_one_an_older_list_showed(self):
        server = self.open()
        self.c.state([listed('Hook__SceneA', 'fresh')])
        self.pending()
        [shown] = self.unfinished(server)
        (records_dir(self.c.repo) / 'pending.json').unlink()
        shutil.rmtree(records_dir(self.c.repo) / 'jobs')
        self.pending()
        with self.assertRaises(RpcError) as raised:
            server.m_graphics_discard_unfinished({'confirm': True, 'id': shown['id']})
        self.assertIn('no longer the one', raised.exception.message)
        self.assertTrue((records_dir(self.c.repo) / 'pending.json').exists())

    def test_another_sequence_keeps_the_first_sequence_list_and_a_failed_refresh_still_answers(self):
        server = self.open()
        self.c.state([listed('Hook__SceneA', 'fresh')])
        main = graphics_state.refresh(server)['state']
        copy = server.m_sequences_duplicate({'id': 'main'})['sequence']['id']
        server.m_sequences_open({'id': copy})
        until(self, lambda: not server._graphics_state.running)
        calls = len(self.listings())
        self.assertEqual(graphics_state.refresh(server), {'state': main, 'linked': str(self.c.folder),
                                                          'skipped': 'Motion graphics belong to the first sequence.'})
        self.assertEqual(len(self.listings()), calls)
        with patch.object(graphics_state, 'refresh', side_effect=RuntimeError('boom')):
            ticket = server.m_graphics_state({})['ticket']
            until(self, lambda: not server._graphics_state.running)
        note = notes(server, 'graphics.state')[-1]
        self.assertEqual((note['ticket'], note['state'], note['linked']), (ticket, main, str(self.c.folder)))
        self.assertIn('skipped', note)

    def test_a_relink_never_hands_out_the_list_of_the_old_folder(self):
        server = self.open()
        self.c.state([listed('Hook__SceneA', 'fresh')])
        self.assertEqual(len(graphics_state.refresh(server)['state']['scenes']), 1)
        link(server, self.root / 'elsewhere')
        self.assertIsNone(server.m_graphics_state({})['state'])
        self.settled(server, 2)
        link(server, self.c.folder)
        sent = len(notes(server, 'graphics.state'))
        real = graphics_state._list

        def relinked_meanwhile(*args):
            state = real(*args)
            link(server, self.root / 'elsewhere')
            return state

        with patch.object(graphics_state, '_list', side_effect=relinked_meanwhile):
            graphics_state.refresh(server)
        until(self, lambda: not server._graphics_state.running)
        self.assertEqual([note['state']['scenes'] for note in notes(server, 'graphics.state')[sent:]], [[]])
        self.assertEqual(server.m_graphics_state({})['state']['scenes'], [])

    def test_one_refresh_lists_the_folder_it_read_and_says_which(self):
        server = self.open()
        self.c.state([listed('Hook__SceneA', 'fresh')])
        reads = [str(self.c.folder), str(self.root / 'elsewhere'), str(self.c.folder)]
        with patch.object(server, '_linked_folder', side_effect=lambda: reads.pop(0) if len(reads) > 1 else reads[0]):
            graphics_state.refresh(server)
            until(self, lambda: not server._graphics_state.running)
        self.assertEqual([s['id'] for s in server._session.graphics_state['scenes']], ['Hook__SceneA'])
        self.assertEqual({note['linked'] for note in notes(server, 'graphics.state')}, {str(self.c.folder)})

    def test_a_refresh_asked_during_another_answers_with_its_own_later_ticket(self):
        server = self.open()
        self.c.state([listed('Hook__SceneA', 'fresh')])
        running, release, real = threading.Event(), threading.Event(), graphics_state.refresh

        def slow(server, ticket):
            running.set()
            release.wait(10)
            return real(server, ticket)
        with patch.object(graphics_state, 'refresh', slow):
            first = server.m_graphics_state({})['ticket']
            self.assertTrue(running.wait(10))
            second = server.m_graphics_state({})['ticket']
            release.set()
            until(self, lambda: not server._graphics_state.running)
        self.assertGreater(second, first)
        self.assertEqual([note['ticket'] for note in notes(server, 'graphics.state')][-2:], [first, second])

    def test_another_video_an_old_plan_or_an_unwritable_brief_is_the_only_problem(self):
        server = self.open()
        self.c.state([listed('Hook__SceneA', 'fresh')])
        timing = 'motion-graphics/src/videos/current-video/timing.ts'
        live = self.c.read(timing)
        self.c.write(timing, 'export const VIDEO_SLUG = "other-video";\n')
        self.assertEqual(graphics_state.refresh(server)['state'], {
            'slug': SLUG, 'active': 'other-video', 'problems': [{'kind': 'other-video', 'message': OTHER, 'blocking': True}],
            'scenes': [], 'jobs': {}})
        self.c.write(timing, live)
        self.c.write(f'videos/{SLUG}/visual-plan.md', 'old plan')
        self.assertEqual(graphics_state.refresh(server)['state']['problems'], [
            {'kind': 'old-plan-format', 'message': 'This video uses the old plan format', 'blocking': True}])
        self.assertEqual(self.listings(), [])
        self.assertFalse((Path(server._session.project) / 'graphics').exists())
        changed = self.open(takes=True)
        (self.c.folder / 'visual-plan.md').unlink()
        self.assertEqual(graphics_state.refresh(changed)['state'], {
            'slug': SLUG, 'active': SLUG, 'scenes': [], 'jobs': {}, 'problems': [{
                'kind': 'brief', 'blocking': True,
                'message': 'The script changed since the cut was built. Open the project again, then write the brief.'}]})
        self.assertEqual(self.listings(), [])

    def test_the_migration_holds_the_lock_as_migration_refuses_a_render_and_refreshes_the_state(self):
        server = self.open()
        self.c.state([listed('Hook__SceneA', 'fresh')])
        release = self.c.base / 'release'
        os.environ['FAKE_WAIT'] = str(release)
        self.assertEqual(server.m_graphics_migrate({}), {'started': True})
        call = until(self, lambda: [c for c in self.c.ran() if c['tool'] == 'migrate-manifest'])[0]
        brief = Path(server._session.project) / 'graphics' / 'migration' / 'motion-graphics-brief.json'
        self.assertEqual((call['args'], call['cwd'], call['holder']['kind']), (
            [str(self.c.mg / 'scripts/migrate-manifest.ts'), SLUG, '--plan', str(brief), '--caller-holds-lock'],
            str(self.c.mg), 'migration'))
        self.assertTrue(brief.is_file())
        render = Helper(self, '--video-folder', str(self.c.folder), '--srt', str(self.c.srt), '--log', str(self.c.log),
                        '--plan', str(self.c.brief))
        self.assertEqual(render.end(), (2, {'event': 'error', 'kind': 'refused',
                                            'message': 'The graphics records are being updated.'}))
        server._dispatch({'id': 7, 'method': 'graphics.migrate'})
        self.assertEqual([m['error']['message'] for m in map(json.loads, server._out.getvalue().splitlines())
                          if m.get('id') == 7], ['The graphics records are being updated.'])
        self.assertEqual(notes(server, 'graphics.state'), [])
        release.touch()
        done = until(self, lambda: notes(server, 'graphics.operation'))
        self.assertEqual(done, [{'operation': 'migration', 'ok': True, 'message': '0 of 0 scenes re-stamped; stale: none'}])
        self.assertIn({'operation': 'migration', 'line': '0 of 0 scenes re-stamped; stale: none'},
                      notes(server, 'graphics.progress'))
        state = self.settled(server, 1)
        self.assertEqual([scene['id'] for scene in state['state']['scenes']], ['Hook__SceneA'])
        self.assertFalse((self.c.mg / 'out/.graycut-render.holder').exists())
        os.environ['FAKE_REFUSE'] = 'The published set changed while it was migrated; run it again'
        server.m_graphics_migrate({})
        until(self, lambda: len(notes(server, 'graphics.operation')) == 2)
        self.assertEqual(notes(server, 'graphics.operation')[1], {
            'operation': 'migration', 'ok': False, 'message': 'The published set changed while it was migrated; run it again'})

    def test_initialize_keeps_the_features_the_app_supports(self):
        server = Server(io.StringIO())
        server.m_initialize({'features': ['graphics_jobs', 3, 'render_graphics']})
        self.assertEqual(server._features, {'graphics_jobs', 'render_graphics'})
        server.m_initialize({})
        self.assertEqual(server._features, set())


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='graphics-preview-test-')).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.repo = self.root / 'repo'
        self.folder = self.repo / 'videos' / SLUG
        self.folder.mkdir(parents=True)
        (self.repo / 'fake-engine.json').write_text(json.dumps({'active': SLUG, 'segments': []}))
        self.record = records_dir(self.repo) / 'preview.json'
        environment = patch.dict(os.environ, {'GRAYCUT_GRAPHICS_ADAPTER': str(FAKE_ADAPTER)})
        environment.start()
        self.addCleanup(environment.stop)

    def spawn(self, *command, **options):
        proc = subprocess.Popen(command, start_new_session=True, stdout=subprocess.PIPE, text=True, **options)
        self.addCleanup(lambda: proc.poll() is None and os.killpg(proc.pid, signal.SIGKILL))
        return proc

    def page(self, url):
        with urllib.request.urlopen(url, timeout=10) as reply:
            return reply.read().decode()

    def ready(self, server, count):
        return until(self, lambda: len(found := [n for n in notes(server, 'graphics.preview') if 'url' in n]) >= count
                     and found)[count - 1]

    def test_the_start_time_parses_under_a_non_english_locale(self):
        from graycut.graphics_workspace import _epoch
        with patch.dict(os.environ, {'LC_ALL': 'de_DE.UTF-8'}):
            self.assertIsNotNone(_epoch(started(os.getpid())))

    def test_the_dev_server_serves_the_page_restarts_once_and_is_stopped_with_the_project(self):
        server = self.enterContext(aligned_server(takes=False))
        link(server, self.folder)
        reply = server.m_graphics_preview_start({})
        self.assertRegex(reply['url'], r'^http://127\.0\.0\.1:\d+/$')
        self.assertEqual((reply['hosts'], self.ready(server, 1)), ([], reply))
        self.assertIn('graycutPreview', self.page(reply['url']))
        self.assertEqual(server.m_graphics_preview_start({}), reply)
        first = json.loads(self.record.read_text())
        self.assertEqual((first['port'], first['started']), (int(reply['url'].split(':')[2][:-1]), started(first['pid'])))
        os.killpg(first['pgid'], signal.SIGKILL)
        again = self.ready(server, 2)
        self.assertIn('graycutPreview', self.page(again['url']))
        second = json.loads(self.record.read_text())
        self.assertNotEqual(second['pid'], first['pid'])
        os.killpg(second['pgid'], signal.SIGKILL)
        stopped = until(self, lambda: [n for n in notes(server, 'graphics.preview') if n.get('stopped')])
        self.assertEqual(len(stopped), 1)
        self.assertTrue(stopped[0]['reason'])
        self.assertFalse(self.record.exists())

        shell = self.spawn('/bin/sh', '-c', f'{sys.executable} -m http.server --bind 127.0.0.1 0 >/dev/null 2>&1 & echo $!',
                           cwd=PREVIEW)
        left = int(shell.stdout.readline())
        shell.wait()
        self.addCleanup(lambda: alive(left) and os.kill(left, signal.SIGKILL))
        self.record.write_text(json.dumps({'pid': left, 'pgid': shell.pid, 'started': started(left), 'port': 1}))
        third = server.m_graphics_preview_start({})
        until(self, lambda: not alive(left))
        self.assertEqual(json.loads(self.record.read_text())['port'], int(third['url'].split(':')[2][:-1]))
        server._close_graphics()
        self.assertFalse(self.record.exists())

        unrelated = self.spawn('/bin/sleep', '60')
        self.record.write_text(json.dumps({'pid': unrelated.pid, 'pgid': unrelated.pid,
                                           'started': 'Mon Jan  1 00:00:00 2001', 'port': 1}))
        server.m_graphics_preview_start({})
        time.sleep(0.5)
        self.assertIsNone(unrelated.poll())
        running = json.loads(self.record.read_text())
        self.assertTrue(alive(running['pid']))
        server.m_project_open({'project': str(self.root / 'other-project'), 'inputs': [], 'script': server._session.script})
        until(self, lambda: not alive(running['pid']))
        self.assertFalse(self.record.exists())

    def test_preview_stop_ends_the_dev_server_without_a_restart_and_start_spawns_a_new_one(self):
        server = self.enterContext(aligned_server(takes=False))
        link(server, self.folder)

        def stop():
            server._dispatch({'id': 'stop', 'method': 'graphics.preview.stop', 'params': {}})
            return [message for message in map(json.loads, server._out.getvalue().splitlines())
                    if message.get('id') == 'stop'][-1]['result']

        server.m_graphics_preview_start({})
        self.ready(server, 1)
        pid = json.loads(self.record.read_text())['pid']
        self.assertEqual(stop(), {'stopped': True})
        self.assertIsNone(server._preview)
        until(self, lambda: not alive(pid))
        self.assertFalse(self.record.exists())
        time.sleep(1)
        self.assertEqual(len(notes(server, 'graphics.preview')), 1)
        self.assertEqual(stop(), {'stopped': False})
        server.m_graphics_preview_start({})
        self.ready(server, 2)
        again = json.loads(self.record.read_text())['pid']
        self.assertNotEqual(again, pid)
        self.assertTrue(alive(again))
        server._close_graphics()

    def test_a_dev_server_that_dies_during_a_build_is_not_restarted(self):
        server = self.enterContext(aligned_server(takes=False))
        link(server, self.folder)
        server.m_graphics_preview_start({})
        self.ready(server, 1)
        pid = json.loads(self.record.read_text())['pid']
        with CheckoutLock(self.repo / 'out' / '.fake-render.lock', 'build', 'b1'):
            os.killpg(pid, signal.SIGKILL)
            stopped = until(self, lambda: [n for n in notes(server, 'graphics.preview') if n.get('stopped')])
        self.assertEqual(stopped[0]['reason'], BUSY['build'])
        self.assertEqual(len([n for n in notes(server, 'graphics.preview') if 'url' in n]), 1)
        self.assertFalse(self.record.exists())

    def test_the_run_loop_ending_stops_the_dev_server(self):
        server = self.enterContext(aligned_server(takes=False))
        link(server, self.folder)
        server.m_graphics_preview_start({})
        pid = json.loads(self.record.read_text())['pid']
        server.run(io.StringIO(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'shutdown'}) + '\n'))
        until(self, lambda: not alive(pid))
        self.assertFalse(self.record.exists())

    def test_a_closed_pipe_during_job_shutdown_still_stops_the_dev_server(self):
        server = self.enterContext(aligned_server(takes=False))
        link(server, self.folder)
        server.m_graphics_preview_start({})
        pid = json.loads(self.record.read_text())['pid']
        with patch('graycut.server.graphics_jobs.shutdown', side_effect=BrokenPipeError):
            with self.assertRaises(BrokenPipeError):
                server._close_graphics()
        until(self, lambda: not alive(pid))
        self.assertFalse(self.record.exists())

    def test_a_repeated_terminate_signal_still_stops_the_dev_server(self):
        stubborn = ('import signal, socket, sys, time\n'
                    'signal.signal(signal.SIGINT, signal.SIG_IGN)\n'
                    'listener = socket.socket()\n'
                    'listener.bind(("127.0.0.1", int(sys.argv[1])))\n'
                    'listener.listen()\n'
                    'time.sleep(60)\n')
        adapter = self.root / 'stubborn_adapter.py'
        adapter.write_text('import sys\n'
                           'from fake_graphics_adapter import Adapter as Fake\n'
                           'from graycut.graphics_adapter import PreviewSpec\n'
                           'class Adapter(Fake):\n'
                           '    def preview_spec(self):\n'
                           f'        return PreviewSpec(lambda port: [sys.executable, "-c", {stubborn!r}, str(port)], self.repo, [], None)\n')
        project = self.root / 'project.thegraycut'
        project.mkdir()
        (project / 'project.json').write_text(json.dumps({'videoFolder': str(self.folder)}))
        engine = subprocess.Popen([sys.executable, '-m', 'graycut.cli', 'serve'], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                  env={**os.environ, 'GRAYCUT_GRAPHICS_ADAPTER': str(adapter),
                                       'PYTHONPATH': str(FAKE_ADAPTER.parent)})
        self.addCleanup(lambda: engine.poll() is None and engine.kill())
        for number, (method, params) in enumerate([('project.open', {'project': str(project), 'inputs': []}),
                                                   ('graphics.preview.start', {})]):
            engine.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': number, 'method': method, 'params': params}) + '\n')
            engine.stdin.flush()
        while 'url' not in json.loads(engine.stdout.readline()).get('params', {}):
            pass
        pid = json.loads(self.record.read_text())['pid']
        self.addCleanup(lambda: alive(pid) and os.killpg(pid, signal.SIGKILL))
        engine.send_signal(signal.SIGTERM)
        time.sleep(1)
        engine.send_signal(signal.SIGTERM)
        until(self, lambda: not alive(pid), timeout=20)

    def test_the_dev_server_refuses_without_its_tooling_or_for_another_video(self):
        server = self.enterContext(aligned_server(takes=False))
        link(server, self.folder)
        refusals = {'other-video': 'The Fake project is set up for “other-video”, but this project is linked to “demo-video”.',
                    SLUG: 'The preview page\'s tooling is not installed. Run npm ci in graphics-preview.'}
        for active, message in refusals.items():
            with self.subTest(active):
                (self.repo / 'fake-engine.json').write_text(json.dumps(
                    {'active': active, 'segments': [], 'preview_missing': refusals[SLUG]}))
                with self.assertRaises(RpcError) as raised:
                    server.m_graphics_preview_start({})
                self.assertEqual(raised.exception.message, message)
                self.assertFalse(self.record.exists())

    def test_source_change_reports_refresh_once_after_two_quiet_seconds(self):
        script = ('import socket, sys, time\n'
                  'listener = socket.socket()\n'
                  'listener.bind(("127.0.0.1", int(sys.argv[1])))\n'
                  'listener.listen()\n'
                  'for line in ["hmr update /src/A.tsx", "ready in 3 ms", "hmr update /src/B.tsx", "page reload timing.ts"]:\n'
                  '    print("12:00:00 [vite] " + line, flush=True)\n'
                  '    time.sleep(0.3)\n'
                  'time.sleep(60)\n')
        adapter = SimpleNamespace(repo=self.repo, name='Fake', folder=self.folder, lock_file=self.root / 'render.lock',
                                  check=lambda: Active('this', SLUG),
                                  preview_spec=lambda: PreviewSpec(lambda port: [sys.executable, '-c', script, str(port)],
                                                                   self.root, [], None))
        changes, sent = [], []
        dev = DevServer(adapter, lambda method, params: sent.append(params), lambda: changes.append(time.monotonic()))
        self.addCleanup(dev.stop)
        dev.start()
        until(self, lambda: sent)
        time.sleep(1.5)
        self.assertEqual(changes, [])
        until(self, lambda: changes)
        time.sleep(2.5)
        self.assertEqual(len(changes), 1)

    def test_a_stopped_dev_server_reports_its_error_line_or_a_plain_reason(self):
        cases = {'The preview server stopped.': ['VITE v6.3.5  ready in 300 ms', '➜  Local:   http://127.0.0.1:52620/'],
                 'Error: Cannot find module "vite"': ['> dev', 'Error: Cannot find module "vite"', '    at Module._load',
                                                       'Node.js v22.12.0']}
        for reason, lines in cases.items():
            with self.subTest(reason):
                script = f'for line in {lines!r}: print(line)'
                adapter = SimpleNamespace(repo=self.repo, name='Fake', folder=self.folder, lock_file=self.root / 'render.lock',
                                          check=lambda: Active('this', SLUG),
                                          preview_spec=lambda: PreviewSpec(lambda port: [sys.executable, '-c', script],
                                                                           self.root, [], None))
                sent = []
                dev = DevServer(adapter, lambda method, params: sent.append(params), lambda: None)
                self.addCleanup(dev.stop)
                dev.start()
                self.assertEqual(until(self, lambda: sent), [{'stopped': True, 'reason': reason}])


if __name__ == '__main__':
    unittest.main()
