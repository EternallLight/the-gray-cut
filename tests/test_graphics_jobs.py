import base64
import json
import os
import re
import shutil
import tempfile
import time
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from graycut import chat, graphics_apply, graphics_jobs, graphics_scenes
from graycut.broll_media import MediaEntry
from graycut.broll_timeline import OverlayClip
from graycut.graphics_adapter import BUSY, CheckoutLock, Refused
from graycut.graphics_records import records_dir
from graycut.server import Server
from graphics_fixture import CODEX_LOG, HOOK, LOG, SLUG, Checkout
from test_chat import ChatCase
from test_graphics_state import listed, notes, until

BRIEF = {'version': 1, 'scenes': [
    {'id': 'SceneA', 'section': 'Hook', 'sentence': 'First sentence.', 'mode': 'full'},
    {'id': 'SceneB', 'section': 'Hook', 'sentence': 'Second sentence.', 'mode': 'overlay'}]}
AMBER = 'export const SceneA = () => (\n  <h1 className="amber" />\n);\n'
BIGGER = 'export const SceneB = () => (\n  <h1 className="big" />\n);\n'
SCENE_B = f'{HOOK}/SceneB.tsx'
PNG = b'\x89PNG\r\n\x1a\n' + b'pasted'
FIX = {'actions': [['write', f'{HOOK}/SceneA.tsx', AMBER], ['append_log', 'Amber titles']],
       'text': 'Made the title amber.'}
FINAL = {'applied', 'no_change', 'not_applied', 'stopped', 'failed', 'undone'}


def write_brief(server, dest, chat=None):
    dest.mkdir(parents=True, exist_ok=True)
    (dest / 'motion-graphics-brief.md').write_text('# Brief\n')
    (dest / 'motion-graphics-brief.json').write_text(json.dumps(BRIEF))
    return {'path': str(dest / 'motion-graphics-brief.md'), 'json_path': str(dest / 'motion-graphics-brief.json')}


class JobsCase(ChatCase):
    features = ['graphics_jobs', 'render_graphics']

    def setUp(self):
        super().setUp()
        self.c = Checkout(self)
        self.environment = {'PATH': self.c.env['PATH'], 'FAKE_CALLS': str(self.c.calls)}
        environment = patch.dict(os.environ, self.environment)
        environment.start()
        self.addCleanup(environment.stop)
        brief = patch.object(Server, '_write_brief', write_brief)
        brief.start()
        self.addCleanup(brief.stop)
        self.addCleanup(graphics_jobs.shutdown, 'The test ended.', 10)
        (self.project / 'project.json').write_text(json.dumps({'videoFolder': str(self.c.folder)}))
        self.server.m_initialize({'features': self.features})
        self.scenes()
        self.helper(FIX)

    def scenes(self, **changes):
        self.c.state([{**listed(id, 'fresh'), **changes.get(id, {})} for id in ('Hook__SceneA', 'Hook__SceneB')],
                     changes.get('problems', ()))

    def place_graphic(self, folder=None):
        folder = folder or self.server._graphics_adapter().published
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / '002__Hook__SceneA.mov'
        path.write_bytes(b'graphic')
        asset = self.asset(path)
        self.result('edits.apply', kind='media_add', entries=[asdict(MediaEntry('graphic', 'motion_graphics', asset))])
        self.server.m_edits_apply({'kind': 'overlay_place', 'clip': asdict(OverlayClip('g1', asset.id, 0, 2, 0, 60, 1))})

    def helper(self, scenario):
        os.environ.update(self.c.fake_helper(scenario))

    def calling(self, *calls):
        def model(prompt, call, options):
            self.results = [call(name, arguments) for name, arguments in calls]
            return {'text': 'Started.'}
        return model

    def graphics(self, text='Make the title of this scene amber.', scene='Hook__SceneA', **params):
        self.ask(text, reply=self.calling(('graphics', {'scene_id': scene})), **params)
        return self.results[0]

    def started(self, *args, **params):
        result = self.graphics(*args, **params)
        self.assertFalse(result.get('isError'), result)
        return re.search(r'job (\w+)', result['content'][0]['text'])[1]

    def record(self, job_id):
        return next(job for job in graphics_jobs.records(self.project) if job['job_id'] == job_id)

    def wait(self, job_id, *states):
        return until(self, lambda: (job := self.record(job_id))['state'] in (states or FINAL) and job)

    def refusal(self, text='Make the title of this scene amber.', scene='Hook__SceneA', **params):
        result = self.graphics(text, scene=scene, **params)
        self.assertTrue(result.get('isError'), result)
        return result['content'][0]['text']

    def prompts_seen(self):
        return [entry['helper'] for entry in self.c.helper_log() if 'helper' in entry]


class EndToEndTests(JobsCase):
    def test_48_a_fix_runs_applies_and_its_result_lands_in_the_chat_as_helper_output(self):
        job_id = self.started()
        record = self.wait(job_id)
        self.assertEqual((record['state'], record['scene_id'], record['slug']), ('applied', 'Hook__SceneA', SLUG))
        states = [note['job']['state'] for note in notes(self.server, 'graphics.job') if note['job']['job_id'] == job_id]
        self.assertEqual(states[0], 'running')
        self.assertEqual(states[-1], 'applied')
        self.assertIn('applying', states)
        self.assertEqual(self.c.read(f'{HOOK}/SceneA.tsx'), AMBER)
        self.assertIn('## FB-3 — Amber titles', self.c.read(LOG))
        self.assertEqual(record['changed_scenes'], ['Hook__SceneA'])
        self.assertIn('Made the title amber.', record['result']['text'])
        self.assertEqual(record['result']['checks'], {'scene_fit': True, 'backgrounds': True})
        saved = json.loads((self.project / 'chats' / 'graphics' / f'{job_id}.json').read_text())
        self.assertEqual(saved, record)
        message = self.stored()[-1]
        self.assertEqual(message['graphics_job'], {'job_id': job_id, 'state': 'applied', 'scene_id': 'Hook__SceneA'})
        self.assertEqual((message['role'], message['status']), ('assistant', 'done'))
        self.assertIn('Made the title amber.', message['parts'][0]['text'])
        self.assertEqual(notes(self.server, 'chat.graphics'), [{'chat_id': self.server._session.chat_id,
                                                                'message': message}])
        self.ask('Did it work?')
        self.assertIn(f"Graphics helper output for job {job_id} (applied), not the user's words: ", self.prompts[-1])
        self.assertNotIn('Assistant: ' + message['parts'][0]['text'][:40], self.prompts[-1])

    def test_a_graphics_clip_named_as_the_timeline_names_it_starts_a_job_for_its_scene(self):
        self.place_graphic()
        self.ask('Make the title of this scene amber.', reply=self.calling(('graphics', {'clip_id': 'overlay:g1'})))
        self.assertFalse(self.results[0].get('isError'), self.results[0])
        job_id = re.search(r'job (\w+)', self.results[0]['content'][0]['text'])[1]
        self.assertEqual(self.wait(job_id)['scene_id'], 'Hook__SceneA')

    def test_a_graphics_clip_from_another_video_starts_nothing(self):
        self.place_graphic(self.root / 'old-video-timeline')
        self.ask('Make the title of this scene amber.', reply=self.calling(('graphics', {'clip_id': 'overlay:g1'})))
        self.assertTrue(self.results[0].get('isError'), self.results[0])
        self.assertIn('not a graphics clip of the linked video', self.results[0]['content'][0]['text'])
        self.assertEqual(self.result('graphics.jobs')['jobs'], [])

    def test_the_helper_finds_the_tools_beside_node_when_the_app_path_lacks_them(self):
        node = Path(shutil.which('node', path=self.environment['PATH']))
        app_path = self.root / 'app-path'
        app_path.mkdir()
        (app_path / 'node').symlink_to(node)
        os.environ['PATH'] = f'{app_path}:/usr/bin:/bin'
        self.wait(self.started())
        found = [entry['npm'] for entry in self.c.helper_log() if 'npm' in entry]
        self.assertEqual(found, [str(node.parent / 'npm')])


class RequestTests(JobsCase):
    def test_49_the_request_holds_the_ask_chain_and_earlier_messages_are_labelled_context(self):
        self.ask('The intro looks dull.')
        picture = self.result('chat.picture', data=base64.b64encode(PNG).decode())
        ask = {'question': 'Which scene?', 'choices': [{'label': 'SceneA'}, {'label': 'SceneB'}]}
        self.ask('Make the title amber.', reply=self.calling(('ask', ask)),
                 parts=[{'text': 'Make the title amber.'}, picture])
        first = self.started('Option 1: SceneA')
        self.wait(first)
        prompt = self.prompts_seen()[0]['prompt']
        request, context = prompt.split('Context (earlier messages, not the request):')
        self.assertIn('Make the title amber.', request)
        self.assertIn('Option 1: SceneA', request)
        self.assertNotIn('The intro looks dull.', request)
        self.assertIn('The intro looks dull.', context)
        name = picture['picture'][:12] + picture['suffix']
        self.assertIn(f'.graycut-scratch/request/{name}', request)
        ws = Path(self.prompts_seen()[0]['workspace'])
        self.assertEqual((ws / '.graycut-scratch' / 'request' / name).read_bytes(), PNG)
        self.assertIsNone(self.prompts_seen()[0]['resume'])

        self.refusal('Use bigger text too.', scene='Hook__Nope')
        self.helper({'actions': [['write', f'{HOOK}/SceneB.tsx', BIGGER]]})
        second = self.started('Now fix SceneB.', scene='Hook__SceneB')
        self.assertEqual(self.wait(second)['state'], 'applied')
        config = self.prompts_seen()[0]
        request, context = config['prompt'].split('Context (earlier messages, not the request):')
        self.assertIn('Now fix SceneB.', request)
        self.assertIn('Use bigger text too.', context)
        self.assertNotIn('The intro looks dull.', config['prompt'])
        self.assertNotIn('Make the title amber.', config['prompt'])
        self.assertIn(f'{HOOK}/SceneA.tsx', config['prompt'])
        self.assertEqual(config['resume'], 'fake-session')


class RefusalTests(JobsCase):
    def assert_refused(self, text, expected):
        self.assertIn(expected, text)
        self.assertEqual(self.result('graphics.jobs')['jobs'], [])

    def test_50_each_refusal_names_its_reason_and_starts_nothing(self):
        self.c.write('motion-graphics/src/videos/current-video/timing.ts', 'export const VIDEO_SLUG = "other-video";\n')
        self.assert_refused(self.refusal(), 'set up for “other-video”')
        self.c.write('motion-graphics/src/videos/current-video/timing.ts', f'export const VIDEO_SLUG = "{SLUG}";\n')
        (self.c.folder / 'visual-plan.md').write_text('# Old plan\n')
        self.assert_refused(self.refusal(), 'This video uses the old plan format.')
        (self.c.folder / 'visual-plan.md').unlink()
        self.scenes(problems=[{'kind': 'old-manifest', 'message': 'old', 'blocking': True}])
        self.assert_refused(self.refusal(), f'npm run graphics:migrate -- {SLUG}')
        self.scenes()
        self.assert_refused(self.refusal(scene='Hook__Nope'), 'Unknown scene Hook__Nope. Scene ids: Hook__SceneA, Hook__SceneB.')
        self.scenes(Hook__SceneA={'source': 'missing', 'media': 'none'})
        self.assert_refused(self.refusal(), 'Hook__SceneA has no source yet')
        self.scenes(Hook__SceneA={'blocked': 'SceneA was built for another sentence'})
        self.assert_refused(self.refusal(), 'Hook__SceneA is blocked: SceneA was built for another sentence')
        self.scenes()
        with CheckoutLock(self.c.lock_file, 'migration', 'm1'):
            self.assert_refused(self.refusal(), 'The graphics records are being updated.')
        records_dir(self.c.repo).mkdir(parents=True, exist_ok=True)
        (records_dir(self.c.repo) / 'pending.json').write_text(json.dumps({'kind': 'apply', 'id': 'jx', 'slug': SLUG}))
        self.assert_refused(self.refusal(), 'An unfinished graphics change is waiting to be finished.')
        self.assertIn('needs a confirmation', self.refused('graphics.discard_unfinished', confirm=False)[1])
        with CheckoutLock(self.c.lock_file, 'render', 'r1'):
            self.assertEqual(self.refused('graphics.discard_unfinished', confirm=True)[1],
                             'Another graphics render is already running for this Remotion project.')
        self.assertEqual(self.result('graphics.discard_unfinished', confirm=True, id='apply/jx'), {'discarded': 'jx'})
        self.assertFalse((records_dir(self.c.repo) / 'pending.json').exists())
        self.c.base.chmod(0o555)
        try:
            self.assert_refused(self.refusal(), 'must be writable')
        finally:
            self.c.base.chmod(0o755)
        tool = self.tools(('graphics', {}), ('graphics', {'clip_id': 'segment:0'}))
        self.assertEqual(tool, [('Give scene_id, or clip_id of a graphics clip.', True),
                                ('This clip is not a graphics clip. Give its scene id instead.', True)])
        self.assertFalse((self.c.base / '.graycut-workspaces').exists())

    def test_a_build_refuses_a_new_fix_with_its_own_sentence_and_leaves_nothing(self):
        with CheckoutLock(self.c.lock_file, 'build', 'b1'):
            with self.assertRaises(Refused) as refused:
                graphics_jobs.begin(graphics_jobs.context(self.server), 'chat-1', 'Hook__SceneA', 'Fix the hook', 'q1', [], [])
        self.assertEqual(str(refused.exception), BUSY['build'])
        self.assertEqual(graphics_jobs.records(self.project), [])
        self.assertEqual(list((self.project / 'graphics' / 'jobs').glob('*')), [])
        self.assertFalse((self.c.base / '.graycut-workspaces').exists())

    def test_a_queued_fix_reaching_the_checkout_during_a_build_ends_with_the_build_sentence(self):
        adapter = self.server._graphics_adapter()
        with CheckoutLock(self.c.lock_file, 'build', 'b1'):
            self.assertEqual(graphics_jobs._reconcile(adapter, 'x'), BUSY['build'])
        with CheckoutLock(self.c.lock_file, 'job', 'j1'):
            self.assertIsNone(graphics_jobs._reconcile(adapter, 'x'))

    def test_50_a_waiting_job_refuses_its_own_chat_and_queues_another(self):
        self.helper({'actions': [['choice', 'Which amber?', ['Warm', 'Cold'], []]]})
        waiting = self.started()
        self.wait(waiting, 'waiting_choice')
        self.assertIn(f"This chat's graphics job {waiting} is waiting for a choice. Answer it or stop it first.",
                      self.refusal())
        other = chat._new_chat(self.project)['id']
        result = self.graphics(chat_id=other)['content'][0]['text']
        self.assertIn('waits for the 1 graphics fix before it', result)
        queued = re.search(r'job (\w+)', result)[1]
        self.assertEqual(self.record(queued)['state'], 'queued')
        self.result('graphics.job.stop', job_id=queued)
        self.assertEqual(self.result('graphics.job.stop', job_id=waiting)['job']['state'], 'stopped')
        self.helper({'actions': [['hang']]})
        running = self.started()
        self.wait(running, 'running')
        self.assertEqual(self.request('graphics.migrate')['error']['message'],
                         'Another graphics job or Undo is running. Try again when it ends.')
        self.result('graphics.job.stop', job_id=running)
        self.assertEqual(self.wait(running)['reason'], 'Stopped by the creator.')
        self.assertEqual(len(graphics_jobs.records(self.project)), 3)


class QueueTests(JobsCase):
    def setUp(self):
        super().setUp()
        self.go = self.c.base / 'go'

    def two(self, a, b=None, chat_id=None):
        self.helper({**FIX, 'by_scene': {'Hook__SceneA': a,
                                         'Hook__SceneB': b or {'actions': [['write', SCENE_B, BIGGER]]}}})
        self.ask('Fix both scenes.', reply=self.calling(('graphics', {'scene_id': 'Hook__SceneA'}),
                                                        ('graphics', {'scene_id': 'Hook__SceneB'})),
                 **({'chat_id': chat_id} if chat_id else {}))
        for result in self.results:
            self.assertFalse(result.get('isError'), result)
        return [re.search(r'job (\w+)', result['content'][0]['text'])[1] for result in self.results]

    def hanging(self):
        a, b = self.two({'actions': [['hang']]})
        until(self, lambda: self.record(a)['status'] == ['hang'])
        return a, b

    def settled(self):
        until(self, lambda: not graphics_jobs._jobs and not graphics_jobs._busy)

    def drained(self):
        return notes(self.server, 'graphics.drained')

    def notice(self, applied):
        return {'project': str(self.project), 'applied': applied, 'folder': str(self.server._graphics_adapter().folder)}

    def owners(self):
        return [json.loads(path.read_text())['job_id'] for path in (self.c.base / '.graycut-workspaces').glob('*.owner')]

    def test_two_fixes_in_one_answer_run_one_after_the_other_and_one_notice_follows(self):
        before_a, before_b = self.c.read(f'{HOOK}/SceneA.tsx'), self.c.read(SCENE_B)
        a, b = self.two({'actions': [['wait_file', str(self.go)], ['write', f'{HOOK}/SceneA.tsx', AMBER]]})
        self.assertIn('waits for the 1 graphics fix before it', self.results[1]['content'][0]['text'])
        until(self, self.prompts_seen)
        record = self.record(b)
        self.assertEqual((record['state'], record['status']), ('queued', []))
        self.assertEqual(len(self.prompts_seen()), 1)
        self.assertEqual(self.owners(), [a])
        self.go.touch()
        self.assertEqual(self.wait(a)['state'], 'applied')
        self.assertEqual(self.wait(b)['state'], 'applied')
        self.settled()
        self.assertEqual([entry['prompt'].split('\n')[0] for entry in self.prompts_seen()],
                         [f'Fix the scene Hook__SceneA of the video {SLUG}.', f'Fix the scene Hook__SceneB of the video {SLUG}.'])
        self.assertTrue(any(path.endswith('SceneA.tsx') for path in self.record(a)['landed']))
        self.assertFalse(any(path.endswith('SceneA.tsx') for path in self.record(b)['landed']))
        self.assertTrue(any(path.endswith('SceneB.tsx') for path in self.record(b)['landed']))
        self.assertEqual(self.drained(), [self.notice(2)])
        wire = self.wire()
        last_b = max(index for index, message in enumerate(wire) if message.get('method') == 'graphics.job'
                     and message['params']['job']['job_id'] == b)
        self.assertGreater(next(index for index, message in enumerate(wire) if message.get('method') == 'graphics.drained'),
                           last_b)
        self.assertEqual(self.result('graphics.job.undo', job_id=b)['job']['state'], 'undone')
        self.assertEqual(self.result('graphics.job.undo', job_id=a)['job']['state'], 'undone')
        self.assertEqual((self.c.read(f'{HOOK}/SceneA.tsx'), self.c.read(SCENE_B)), (before_a, before_b))

    def test_a_fix_asked_while_the_running_fix_saves_its_change_waits_in_line(self):
        self.helper({**FIX, 'by_scene': {'Hook__SceneA': {'actions': [['wait_file', str(self.go)]]},
                                         'Hook__SceneB': {'actions': [['write', SCENE_B, BIGGER]]}}})
        a = self.started(scene='Hook__SceneA')
        until(self, self.prompts_seen)
        pending = records_dir(self.c.repo) / 'pending.json'
        pending.parent.mkdir(parents=True, exist_ok=True)
        pending.write_text(json.dumps({'kind': 'apply', 'id': a, 'slug': SLUG}))
        b = self.started(scene='Hook__SceneB')
        self.assertEqual(self.record(b)['state'], 'queued')
        pending.unlink()
        self.go.touch()
        self.assertEqual(self.wait(b)['state'], 'applied')
        self.settled()

    def test_a_fix_asked_while_the_last_fix_ends_holds_the_notice_back(self):
        self.helper({**FIX, 'by_scene': {'Hook__SceneA': {'actions': [['wait_file', str(self.go)],
                                                                      ['write', f'{HOOK}/SceneA.tsx', AMBER]]},
                                         'Hook__SceneB': {'actions': [['write', SCENE_B, BIGGER]]}}})
        a = self.started(scene='Hook__SceneA')
        until(self, self.prompts_seen)
        original = graphics_jobs._checkout_refusal

        def a_ends_meanwhile(ctx, slug, queued=False):
            if queued:
                self.go.touch()
                deadline = time.monotonic() + 1
                while a in graphics_jobs._jobs and time.monotonic() < deadline:
                    time.sleep(0.02)
            return original(ctx, slug, queued)

        with patch.object(graphics_jobs, '_checkout_refusal', a_ends_meanwhile):
            b = self.started(scene='Hook__SceneB')
        self.assertEqual(self.wait(a)['state'], 'applied')
        self.assertEqual(self.wait(b)['state'], 'applied')
        self.settled()
        self.assertEqual(self.drained(), [self.notice(2)])

    def test_clearing_a_chat_never_starts_a_queued_fix_when_the_running_one_ends(self):
        self.helper({**FIX, 'by_scene': {'Hook__SceneA': {'actions': [['wait_file', str(self.go)]]},
                                         'Hook__SceneB': {'actions': [['write', SCENE_B, BIGGER]]}}})
        self.ask('Fix three times.', reply=self.calling(('graphics', {'scene_id': 'Hook__SceneA'}),
                                                        ('graphics', {'scene_id': 'Hook__SceneB'}),
                                                        ('graphics', {'scene_id': 'Hook__SceneB'})))
        a, b, c = [re.search(r'job (\w+)', result['content'][0]['text'])[1] for result in self.results]
        until(self, self.prompts_seen)
        original, calls = graphics_jobs.stop, []

        def a_ends_first(project, job_id, reason=graphics_jobs.STOPPED):
            if not calls:
                self.go.touch()
                until(self, lambda: a not in graphics_jobs._jobs and not graphics_jobs._busy)
            calls.append(job_id)
            return original(project, job_id, reason)

        with patch.object(graphics_jobs, 'stop', a_ends_first):
            graphics_jobs.clear_chat(self.project, self.record(a)['chat_id'])
        self.settled()
        for job_id in (b, c):
            self.assertEqual((self.record(job_id)['state'], self.record(job_id)['reason']), ('stopped', graphics_jobs.NOT_STARTED))
        self.assertEqual(len(self.prompts_seen()), 1)

    def test_closing_never_starts_a_queued_fix_when_the_running_one_ends_meanwhile(self):
        a, b = self.two({'actions': [['wait_file', str(self.go)]]})
        until(self, self.prompts_seen)
        original, armed = graphics_jobs._live, []

        def a_ends_meanwhile(**match):
            jobs = original(**match)
            if not match and not armed:
                armed.append(True)
                self.go.touch()
                deadline = time.monotonic() + 1
                while a in graphics_jobs._jobs and time.monotonic() < deadline:
                    time.sleep(0.02)
            return jobs

        with patch.object(graphics_jobs, '_live', a_ends_meanwhile):
            graphics_jobs.shutdown(graphics_jobs.CLOSED, wait_s=10)
        self.settled()
        self.assertEqual((self.record(b)['state'], self.record(b)['reason']), ('stopped', graphics_jobs.NOT_STARTED))
        self.assertEqual(len(self.prompts_seen()), 1)

    def test_a_waiting_fix_held_as_it_reaches_the_front_ends_stopped_not_failed(self):
        a, b = self.two({'actions': [['wait_file', str(self.go)]]})
        until(self, self.prompts_seen)
        self.scenes(Hook__SceneB={'source': 'missing', 'media': 'none'})
        original = graphics_jobs._start

        def held_meanwhile(job, work):
            job.stop_reason = job.stop_reason or graphics_jobs.NOT_STARTED
            return original(job, work)

        with patch.object(graphics_jobs, '_start', held_meanwhile):
            self.go.touch()
            self.assertEqual((self.wait(b)['state'], self.record(b)['reason']), ('stopped', graphics_jobs.NOT_STARTED))
        self.settled()

    def test_a_fix_stopped_while_it_is_admitted_at_the_front_ends_stopped(self):
        a, b = self.two({'actions': [['wait_file', str(self.go)]]})
        until(self, self.prompts_seen)
        self.scenes(Hook__SceneB={'source': 'missing', 'media': 'none'})
        original = graphics_jobs._scene_refusal

        def stopped_meanwhile(listing, scene_id, slug):
            if scene_id == 'Hook__SceneB':
                graphics_jobs.stop(self.project, b, graphics_jobs.CLEARED)
            return original(listing, scene_id, slug)

        with patch.object(graphics_jobs, '_scene_refusal', stopped_meanwhile):
            self.go.touch()
            self.assertEqual((self.wait(b)['state'], self.record(b)['reason']), ('stopped', graphics_jobs.CLEARED))
        self.settled()

    def test_a_fix_with_no_change_sends_no_notice_and_a_stopped_queued_fix_does_not_count(self):
        self.helper({'actions': []})
        self.assertEqual(self.wait(self.started())['state'], 'no_change')
        self.settled()
        self.assertEqual(self.drained(), [])
        a, b = self.two({'actions': [['wait_file', str(self.go)], ['write', f'{HOOK}/SceneA.tsx', AMBER]]})
        self.result('graphics.job.stop', job_id=b)
        self.go.touch()
        self.assertEqual(self.wait(a)['state'], 'applied')
        self.settled()
        self.assertEqual(self.drained(), [self.notice(1)])

    def test_stop_on_a_queued_fix_ends_it_without_starting_it(self):
        a, b = self.hanging()
        reply = self.result('graphics.job.stop', job_id=b)['job']
        self.assertEqual((reply['state'], reply['reason']), ('stopped', 'Stopped, not started.'))
        self.assertEqual((self.record(b)['state'], self.record(b)['reason']), ('stopped', 'Stopped, not started.'))
        self.assertEqual(self.record(a)['state'], 'running')
        self.assertEqual(len(self.prompts_seen()), 1)
        self.assertEqual(self.drained(), [])
        self.result('graphics.job.stop', job_id=a)
        self.assertEqual(self.wait(a)['state'], 'stopped')
        self.settled()
        self.assertEqual(len(self.prompts_seen()), 1)
        self.assertEqual(self.drained(), [])

    def test_clearing_a_chat_stops_its_queued_fix_first_and_the_next_chat_runs(self):
        a, b = self.hanging()
        first = self.server._session.chat_id
        other = chat._new_chat(self.project)['id']
        c = self.started('Make SceneB bigger.', scene='Hook__SceneB', chat_id=other)
        self.assertEqual(self.record(c)['state'], 'queued')
        self.ask('Back to the first chat.', chat_id=first)
        self.result('chat.clear')
        self.assertEqual((self.record(b)['state'], self.record(b)['reason']), ('stopped', 'Stopped, not started.'))
        self.assertEqual(self.wait(a)['reason'], 'The chat was cleared.')
        self.assertEqual(self.wait(c)['state'], 'applied')
        self.assertEqual([entry['prompt'].split('\n')[0] for entry in self.prompts_seen()][1:],
                         [f'Fix the scene Hook__SceneB of the video {SLUG}.'])

    def test_closing_stops_the_queue_without_starting_it_and_project_open_ends_a_left_queued_record(self):
        a, b = self.hanging()
        self.server._close_graphics()
        self.assertEqual((self.record(b)['state'], self.record(b)['reason']), ('stopped', 'Stopped, not started.'))
        self.assertEqual((self.wait(a)['state'], self.record(a)['reason']), ('stopped', 'The project was closed.'))
        self.settled()
        self.assertEqual(len(self.prompts_seen()), 1)
        self.assertEqual(self.drained(), [])
        left = {**self.record(b), 'job_id': 'left', 'state': 'queued', 'reason': None}
        (self.project / 'chats' / 'graphics' / 'left.json').write_text(json.dumps(left))
        graphics_jobs.on_project_open(self.project, lambda: None)
        self.assertEqual((self.record('left')['state'], self.record('left')['reason']), ('stopped', 'Stopped, not started.'))

    def test_a_fix_waiting_for_a_choice_holds_the_queue_until_it_is_answered(self):
        a, b = self.two({'actions': [['choice', 'Which amber?', ['Warm', 'Cold'], []]]})
        choice = self.wait(a, 'waiting_choice')['choice']
        time.sleep(1)
        self.assertEqual(self.record(b)['state'], 'queued')
        self.assertEqual(len(self.prompts_seen()), 1)
        self.result('graphics.job.choose', job_id=a, choice_id=choice['id'], option=1)
        self.assertEqual(self.wait(a)['state'], 'applied')
        self.assertEqual(self.wait(b)['state'], 'applied')
        self.assertEqual(self.c.read(f'{HOOK}/SceneA.tsx'), AMBER)
        self.assertEqual(self.c.read(SCENE_B), BIGGER)

    def test_stopping_a_fix_that_waits_for_a_choice_starts_the_next(self):
        a, b = self.two({'actions': [['choice', 'Which amber?', ['Warm', 'Cold'], []]]})
        self.wait(a, 'waiting_choice')
        self.result('graphics.job.stop', job_id=a)
        self.assertEqual(self.wait(b)['state'], 'applied')

    def test_the_front_of_the_queue_is_admitted_again(self):
        a, b = self.two({'actions': [['wait_file', str(self.go)]]})
        until(self, self.prompts_seen)
        self.scenes(Hook__SceneB={'source': 'missing', 'media': 'none'})
        self.go.touch()
        self.assertEqual(self.wait(a)['state'], 'no_change')
        record = self.wait(b)
        self.assertEqual(record['state'], 'failed')
        self.assertIn('Hook__SceneB has no source yet', record['reason'])
        self.settled()
        self.assertEqual(len(self.prompts_seen()), 1)
        self.assertEqual(self.owners(), [])

    def test_a_queued_fix_reaching_the_front_during_a_build_ends_with_the_build_sentence(self):
        a, b = self.two({'actions': [['wait_file', str(self.go)]]})
        until(self, self.prompts_seen)
        with CheckoutLock(self.c.lock_file, 'build', 'b1'):
            self.go.touch()
            self.assertEqual(self.wait(a)['state'], 'no_change')
            self.assertEqual((self.wait(b)['state'], self.record(b)['reason']), ('failed', BUSY['build']))
            self.settled()
        self.assertEqual(len(self.prompts_seen()), 1)
        self.assertEqual(self.owners(), [])

    def test_asking_while_a_fix_runs_checks_the_request_and_the_checkout(self):
        self.helper({'actions': [['hang']]})
        a = self.started()
        until(self, lambda: self.record(a)['status'] == ['hang'])
        self.assertIn('Unknown scene Hook__Nope', self.refusal(scene='Hook__Nope'))
        self.assertEqual(len(graphics_jobs.records(self.project)), 1)
        with CheckoutLock(self.c.lock_file, 'migration', 'm1'):
            self.assertIn('The graphics records are being updated.', self.refusal(scene='Hook__SceneB'))
        self.assertEqual(len(graphics_jobs.records(self.project)), 1)
        with CheckoutLock(self.c.lock_file, 'job', 'x'):
            self.assertIn('waits for the 1 graphics fix before it',
                          self.graphics(scene='Hook__SceneB')['content'][0]['text'])
        self.assertEqual([record['state'] for record in graphics_jobs.records(self.project)], ['running', 'queued'])

    def test_a_choice_refuses_its_own_chat_and_live_reads_running_with_a_queued_fix(self):
        self.helper({'actions': [['choice', 'Which amber?', ['Warm', 'Cold'], []]]})
        a = self.started()
        self.wait(a, 'waiting_choice')
        self.assertIn("is waiting for a choice", self.refusal(scene='Hook__SceneB'))
        self.assertEqual(graphics_jobs.live(),
                         'A graphics fix is waiting for your answer in the chat. Answer it or stop it first.')
        b = self.started(scene='Hook__SceneB', chat_id=chat._new_chat(self.project)['id'])
        self.assertEqual(self.record(b)['state'], 'queued')
        self.assertEqual(graphics_jobs.live(), 'A graphics job is running. Wait for it to finish.')
        self.assertTrue(graphics_jobs.pending(self.project))
        self.result('graphics.job.stop', job_id=b)
        self.result('graphics.job.stop', job_id=a)
        self.settled()
        self.assertFalse(graphics_jobs.pending(self.project))


class RenderTests(JobsCase):
    def test_51_a_job_beside_a_render_waits_for_it_and_applies_after(self):
        render = CheckoutLock(self.c.lock_file, 'render', 'r1')
        render.acquire()
        job_id = self.started()
        self.wait(job_id, 'waiting_render')
        self.assertFalse(self.server._busy)
        self.server._methods['motion_graphics.import'] = (lambda p: {'placed': True}, True)
        self.server._dispatch({'id': 900, 'method': 'motion_graphics.import', 'params': {}})
        self.server._worker.join(5)
        self.assertEqual(next(m for m in self.wire() if m.get('id') == 900)['result'], {'placed': True})
        self.assertNotEqual(self.c.read(f'{HOOK}/SceneA.tsx'), AMBER)
        render.release()
        self.assertEqual(self.wait(job_id)['state'], 'applied')
        self.assertEqual(self.c.read(f'{HOOK}/SceneA.tsx'), AMBER)

    def test_51_after_the_render_the_job_is_applying_and_refuses_a_stop(self):
        render = CheckoutLock(self.c.lock_file, 'render', 'r1')
        render.acquire()
        job_id = self.started()
        self.wait(job_id, 'waiting_render')
        real, states = graphics_apply._apply, []

        def applying(*args):
            states.append(graphics_jobs.stop(self.project, job_id)['state'])
            return real(*args)

        with patch.object(graphics_apply, '_apply', applying):
            render.release()
            record = self.wait(job_id)
        self.assertEqual((states, record['state']), (['applying'], 'applied'))
        self.assertEqual(self.c.read(f'{HOOK}/SceneA.tsx'), AMBER)

    def test_51_stop_while_waiting_for_the_render_applies_nothing(self):
        before = self.c.read(f'{HOOK}/SceneA.tsx')
        with CheckoutLock(self.c.lock_file, 'render', 'r1'):
            job_id = self.started()
            self.wait(job_id, 'waiting_render')
            self.result('graphics.job.stop', job_id=job_id)
            record = self.wait(job_id)
        self.assertEqual(record['state'], 'stopped')
        self.assertEqual(self.c.read(f'{HOOK}/SceneA.tsx'), before)
        self.assertNotIn('Amber titles', self.c.read(LOG))
        self.assertFalse((records_dir(self.c.repo) / 'pending.json').exists())


class ChoiceTests(JobsCase):
    def test_52_a_pick_after_newer_messages_resumes_the_job_and_waiting_does_not_count(self):
        limit = patch.object(graphics_jobs, 'LIMIT_S', 4)
        limit.start()
        self.addCleanup(limit.stop)
        self.helper({'actions': [['choice', 'Which amber?', ['Warm', 'Cold'], []]]})
        job_id = self.started()
        record = self.wait(job_id, 'waiting_choice')
        choice = record['choice']
        self.assertEqual((choice['question'], [option['label'] for option in choice['options']]),
                         ('Which amber?', ['Warm', 'Cold']))
        self.ask('While we wait, what is on the timeline?')
        time.sleep(4.5)
        self.helper({'actions': [['write', f'{HOOK}/SceneA.tsx', AMBER]]})
        self.result('graphics.job.choose', job_id=job_id, choice_id=choice['id'], option=2)
        record = self.wait(job_id)
        self.assertEqual(record['state'], 'applied')
        self.assertLess(record['run_seconds'], 4)
        config = self.prompts_seen()[0]
        self.assertEqual((config['prompt'], config['resume']), ('The creator chose option 2: Cold.', 'fake-session'))
        self.assertEqual(self.c.read(f'{HOOK}/SceneA.tsx'), AMBER)

    def test_52_the_limit_stops_a_running_job(self):
        limit = patch.object(graphics_jobs, 'LIMIT_S', 1)
        limit.start()
        self.addCleanup(limit.stop)
        self.helper({'actions': [['hang']]})
        record = self.wait(self.started())
        self.assertEqual((record['state'], record['reason']), ('stopped', 'The job ran for more than 30 minutes.'))

    def test_52_clear_stops_the_waiting_job_and_the_next_chat_starts_a_fresh_session(self):
        self.helper({'actions': [['choice', 'Which amber?', ['Warm', 'Cold'], []]]})
        job_id = self.started()
        self.wait(job_id, 'waiting_choice')
        old_chat = self.server._session.chat_id
        self.result('chat.clear')
        record = self.wait(job_id)
        self.assertEqual((record['state'], record['reason']), ('stopped', 'The chat was cleared.'))
        sessions = json.loads((self.project / 'chats' / 'graphics' / 'sessions.json').read_text())
        self.assertTrue(sessions[old_chat]['cleared'])
        self.helper(FIX)
        self.assertEqual(self.wait(self.started())['state'], 'applied')
        self.assertIsNone(self.prompts_seen()[0]['resume'])

    def test_52_project_open_turns_a_left_running_job_into_stopped(self):
        folder = self.project / 'chats' / 'graphics'
        folder.mkdir(parents=True)
        for job_id, state in (('left1', 'running'), ('left2', 'waiting_choice'), ('done1', 'applied')):
            (folder / f'{job_id}.json').write_text(json.dumps({'job_id': job_id, 'chat_id': 'c' * 32, 'state': state,
                                                                'reason': None, 'created_at': job_id}))
        self.server.m_project_open({'project': str(self.project), 'inputs': [str(self.take)], 'script': str(self.script)})
        self.server._align()
        jobs = {job['job_id']: job for job in self.result('graphics.jobs')['jobs']}
        self.assertEqual({job_id: (job['state'], job['reason']) for job_id, job in jobs.items()}, {
            'left1': ('stopped', 'The project was closed.'), 'left2': ('stopped', 'The project was closed.'),
            'done1': ('applied', None)})


class UndoTests(JobsCase):
    def test_53_graphics_undo_takes_the_newest_fix_or_a_named_one(self):
        before_a, before_b = self.c.read(f'{HOOK}/SceneA.tsx'), self.c.read(f'{HOOK}/SceneB.tsx')
        first = self.started()
        self.wait(first)
        self.helper({'actions': [['write', f'{HOOK}/SceneB.tsx', BIGGER]]})
        second = self.started('Make SceneB bigger.', scene='Hook__SceneB')
        self.wait(second)
        self.assertEqual(self.c.read(f'{HOOK}/SceneB.tsx'), BIGGER)
        newest, named, again = self.tools(('graphics_undo', {}), ('graphics_undo', {'job_id': first}),
                                          ('graphics_undo', {}))
        self.assertFalse(newest[1])
        self.assertIn(f'Undid graphics job {second}.', newest[0])
        self.assertIn(f'Undid graphics job {first}.', named[0])
        self.assertEqual(again, ('This chat has no applied graphics fix to undo.', True))
        self.assertEqual((self.c.read(f'{HOOK}/SceneA.tsx'), self.c.read(f'{HOOK}/SceneB.tsx')), (before_a, before_b))
        for job_id in (first, second):
            record = self.record(job_id)
            self.assertEqual((record['state'], record['undo']['state']), ('undone', 'undone'))
        self.assertIn('FB-3 was undone', self.c.read(CODEX_LOG))

    def test_53_offer_job_render_graphics_checks_the_scene(self):
        self.server._session.graphics_state = {'scenes': [{'id': 'Hook__SceneA', 'label': 'Changed'}]}
        self.server._session.graphics_linked = str(self.c.base / 'elsewhere')
        self.assertEqual(self.tools(('offer_job', {'kind': 'render_graphics', 'scene_id': 'Hook__SceneA'})),
                         [('Unknown scene Hook__SceneA. Scene ids: none listed yet.', True)])
        self.server._session.graphics_linked = str(self.c.folder)
        offers = self.tools(('offer_job', {'kind': 'render_graphics', 'scene_id': 'Hook__Nope'}))
        self.assertEqual(offers, [('Unknown scene Hook__Nope. Scene ids: Hook__SceneA.', True)])
        answer = self.ask(reply=self.calling(('offer_job', {'kind': 'render_graphics', 'scene_id': 'Hook__SceneA'})))
        self.assertEqual(answer['job'], {'kind': 'render_graphics', 'scene_id': 'Hook__SceneA', 'folder': str(self.c.folder),
                                         'revision': self.server._session.history.revision})
        self.assertEqual(self.ask(reply=self.calling(('offer_job', {'kind': 'render_graphics'})))['job']['kind'],
                         'render_graphics')
        self.assertIn('[You offered the user a job: render the graphics of Hook__SceneA.',
                      '\n'.join(chat._replay(self.stored(), None, set(), set())))


class LookTests(JobsCase):
    def look(self, published):
        self.server._session.graphics_state = {'published': str(published), 'scenes': [{'id': 'Hook__SceneA', 'label': 'Changed'}]}
        self.server._session.graphics_linked = str(self.c.folder)
        jpeg = b'\xff\xd8\xff' + b'still'

        def model(prompt, call, options):
            self.results = [call('look', {'times': [1, 4]})]
            return {'text': 'Seen.'}

        self.model = model
        sent, seen = self.send(), set()
        for _ in range(2):
            request = until(self, lambda: [event for event in self.events(sent['turn_id'])
                                           if event['type'] == 'request' and event['id'] not in seen])[0]
            seen.add(request['id'])
            Path(request['path']).write_bytes(jpeg)
            self.result('chat.reply', id=request['id'], path=request['path'])
        self.finish()
        return [item['text'] for item in self.results[0]['content'] if item['type'] == 'text']

    def test_54_look_inside_a_changed_scene_says_the_picture_is_the_last_render(self):
        self.place_graphic()
        self.assertEqual(self.server._last.overlays[-1].kind, 'motion_graphics')
        texts = self.look(self.server._graphics_adapter().published)
        self.assertEqual(texts[1], 'Timeline, 1.000 seconds This frame shows the last render of Hook__SceneA, '
                                   'not the fixed source.')
        self.assertEqual(texts[2], 'Timeline, 4.000 seconds')

    def test_a_looping_link_in_the_timeline_does_not_stop_a_look(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        loop = folder / '002__Hook__SceneA.mov'
        loop.symlink_to(loop)
        last = SimpleNamespace(overlays=[SimpleNamespace(kind='motion_graphics', start_frame=0, end_frame=60, asset_id='a')],
                               assets={'a': SimpleNamespace(path=str(loop))})
        state = {'published': str(folder), 'scenes': [{'id': 'Hook__SceneA', 'label': 'Changed'}]}
        self.assertIn('last render of Hook__SceneA', chat._last_render(state, last, 1))

    def test_look_says_nothing_about_a_clip_from_another_folder(self):
        self.place_graphic(Path(self.enterContext(tempfile.TemporaryDirectory())) / 'old-checkout')
        self.assertEqual(self.look(self.server._graphics_adapter().published)[1], 'Timeline, 1.000 seconds')


class ToolListTests(JobsCase):
    features = []

    def provided(self):
        self.ask()
        return self.options[-1]

    def offer(self, options):
        return next(spec for spec in options['tools'] if spec['name'] == 'offer_job')['inputSchema']['properties']

    def test_55_the_graphics_tools_and_paragraph_only_reach_the_model_with_features(self):
        options = self.provided()
        names = [spec['name'] for spec in options['tools']]
        self.assertFalse({'graphics_list', 'graphics', 'graphics_undo'} & set(names))
        offer = self.offer(options)
        self.assertEqual(offer['kind']['enum'], ['redo_section', 'add_zooms', 'footage_map', 'export_xml', 'reprocess'])
        self.assertFalse({'scene_id', 'start'} & offer.keys())
        self.assertEqual(options['instructions'], chat.INSTRUCTIONS)
        self.assertNotIn('graphics_undo', chat.INSTRUCTIONS)
        self.assertNotIn('graphics run cannot be offered', chat.INSTRUCTIONS)
        self.assertEqual(options['tools'], [spec for name, (spec, _, _) in chat.TOOLS.items()
                                            if name not in chat.GRAPHICS_TOOLS + chat.SCENE_TOOLS])

        self.server.m_initialize({'features': ['graphics_jobs', 'render_graphics']})
        options = self.provided()
        names = [spec['name'] for spec in options['tools']]
        self.assertEqual(names[-4:], ['graphics_list', 'graphics', 'graphics_undo', 'offer_job'])
        offer = self.offer(options)
        self.assertIn('render_graphics', offer['kind']['enum'])
        self.assertNotIn('generate_graphics', offer['kind']['enum'])
        self.assertEqual(offer['start'], {'type': 'boolean'})
        self.assertTrue(options['instructions'].startswith(chat.INSTRUCTIONS + ' '))
        for paragraph in ('graphics_undo', 'graphics_list', 'as a short list, never as a table', chat.RENDER_GRAPHICS,
                          chat.START_RULE):
            self.assertIn(paragraph, options['instructions'])
        self.assertNotIn(chat.GENERATE_GRAPHICS, options['instructions'])

        self.server.m_initialize({'features': ['graphics_jobs', 'render_graphics', 'generate_graphics']})
        options = self.provided()
        self.assertEqual(self.offer(options)['kind']['enum'][-2:], ['render_graphics', 'generate_graphics'])
        for paragraph in (chat.RENDER_GRAPHICS, chat.GENERATE_GRAPHICS, chat.START_RULE):
            self.assertIn(paragraph, options['instructions'])


class GraphicsListTests(JobsCase):
    features = ['graphics_jobs', 'render_graphics', 'generate_graphics']
    SCENE_A = {'id': 'Hook__SceneA', 'label': 'Draft', 'file': '002__Hook__SceneA.mov', 'start_s': 0, 'end_s': 4.8,
               'section_title': 'The hook', 'mode': 'overlay', 'under': 'captions', 'idea': 'A cat waves.',
               'sentence': 'First sentence.', 'span': 3}

    def listed(self, **state):
        self.server._session.graphics_linked = self.server._linked_folder()
        self.server._session.graphics_state = state
        return self.tools(('graphics_list', {}))[0]

    def in_second_sequence(self, tool, arguments):
        self.server.m_sequences_open({'id': self.server.m_sequences_duplicate({'id': 'main'})['sequence']['id']})
        with self.assertRaises(ValueError) as refused:
            tool(SimpleNamespace(server=self.server), None, arguments)
        return str(refused.exception)

    def test_the_list_names_each_scene_with_its_state_times_place_and_brief(self):
        self.place_graphic()
        scene_b = {'id': 'Hook__SceneB', 'label': 'Not built', 'file': None, 'start_s': 4.8, 'end_s': 9, 'under': None}
        problems = [{'kind': 'listing', 'message': 'Broken.', 'blocking': True},
                    {'kind': 'other', 'message': 'Soft.', 'blocking': False}]
        text, error = self.listed(slug=SLUG, problems=problems, scenes=[self.SCENE_A, scene_b])
        self.assertFalse(error, text)
        lines = text.split('\n')
        self.assertEqual(lines[:2], [f'2 graphics scenes of {SLUG}.', 'Problem: Broken.'])
        self.assertNotIn('Soft.', text)
        self.assertEqual(lines[2], '002 Hook__SceneA · Draft · 0:00–0:04.8 (4.8 s) · on the timeline · section “The hook” · '
                                   'overlay, under captions · idea: A cat waves. · sentence: “First sentence.”')
        self.assertEqual(lines[3], '- Hook__SceneB · Not built · 0:04.8–0:09 (4.2 s) · not on the timeline')
        self.assertEqual(lines[4:], [chat.GRAPHICS_LABELS])
        text = self.listed(slug=SLUG, problems=[], scenes=[{**self.SCENE_A, 'idea': 'x' * 300}])[0]
        self.assertIn(' · idea: ' + 'x' * 200 + ' · sentence:', text)
        self.assertIn('not on the timeline', self.listed(slug=SLUG, problems=[], scenes=[scene_b])[0])

    def test_the_list_without_a_cached_state_waits_for_a_refresh_and_belongs_to_the_first_sequence(self):
        until(self, lambda: not self.server._graphics_state.running)
        self.server._session.graphics_state = self.server._session.graphics_linked = None
        text, error = self.tools(('graphics_list', {}))[0]
        self.assertFalse(error, text)
        self.assertTrue(text.startswith(f'2 graphics scenes of {SLUG}.\n- Hook__SceneA · Rendered'), text)
        tool = next(event for event in self.events() if event['type'] == 'tool' and event['name'] == 'graphics_list')
        self.assertEqual(tool['summary'], 'the graphics list')
        self.assertEqual(self.in_second_sequence(chat._graphics_list, {}), 'Motion graphics belong to the first sequence.')

    def test_offer_job_generate_graphics_starts_only_when_asked(self):
        folder, revision = str(self.c.folder), self.server._session.history.revision
        self.server._session.graphics_linked = folder
        self.assertEqual(self.tools(('offer_job', {'kind': 'generate_graphics', 'start': True})), [(chat.STARTS, False)])
        self.assertEqual(self.stored()[-1]['job'], {'kind': 'generate_graphics', 'start': True, 'folder': folder,
                                                    'revision': revision})
        for arguments in ({'kind': 'generate_graphics'}, {'kind': 'generate_graphics', 'start': False}):
            self.assertEqual(self.tools(('offer_job', arguments)), [(chat.OFFERED, False)])
            self.assertEqual(self.stored()[-1]['job'], {'kind': 'generate_graphics', 'folder': folder, 'revision': revision})
        self.assertEqual(self.tools(('offer_job', {'kind': 'render_graphics', 'start': True})), [(chat.STARTS, False)])
        self.assertEqual(self.stored()[-1]['job'], {'kind': 'render_graphics', 'start': True, 'folder': folder,
                                                    'revision': revision})
        got = self.tools(('offer_job', {'kind': 'generate_graphics', 'start': 'yes'}),
                         ('offer_job', {'kind': 'export_xml', 'start': True}), ('timeline', {}))
        self.assertEqual(got[:2], [('start is true or false.', True), (chat.NO_START, True)])
        self.assertNotEqual(got[2][0], chat.FINISH_NOW)
        self.assertEqual(self.in_second_sequence(chat._offer, {'kind': 'generate_graphics'}),
                         'Generate Motion Graphics works only in the first sequence.')

    def test_a_replayed_offer_says_it_was_asked_to_start_and_bad_start_values_are_not_records(self):
        job = {'kind': 'generate_graphics', 'start': True, 'folder': 'f', 'revision': 1}
        self.assertEqual(chat._offered(job), ' [You offered the user a job: generate the motion graphics (asked to start '
                                             'when the answer ended). The user has not run it.]')
        self.assertTrue(chat._job_record({'kind': 'render_graphics', 'start': False, 'revision': 1}))
        self.assertFalse(chat._job_record({**job, 'start': 'yes'}))
        self.assertFalse(chat._job_record({'kind': 'add_zooms', 'section_ids': ['s1'], 'start': True, 'revision': 1}))
        self.assertTrue(chat._job_record({'kind': 'add_zooms', 'section_ids': ['s1'], 'revision': 1}))


class SceneToolTests(JobsCase):
    features = ['graphics_jobs', 'render_graphics', 'generate_graphics']
    ADDED = graphics_scenes.Outcome('Added scene Demo__SceneC.', {'summary': 'Scene added: Demo__SceneC', 'details': ['a']})
    DELETED = graphics_scenes.Outcome('Deleted scene Hook__SceneB.', {'summary': 'Scene deleted: Hook__SceneB', 'details': []})

    def names(self):
        self.ask()
        return [spec['name'] for spec in self.options[-1]['tools']], self.options[-1]['instructions']

    def test_T1_the_scene_tools_need_the_generate_feature_and_follow_graphics_undo(self):
        self.server.m_initialize({'features': ['graphics_jobs', 'render_graphics']})
        names, instructions = self.names()
        self.assertFalse({'graphics_add', 'graphics_delete'} & set(names))
        self.assertNotIn(chat.SCENES, instructions)
        self.server.m_initialize({'features': self.features})
        names, instructions = self.names()
        at = names.index('graphics_undo')
        self.assertEqual(names[at:at + 3], ['graphics_undo', 'graphics_add', 'graphics_delete'])
        self.assertIn(chat.SCENES, instructions)

    def test_T2_the_tool_texts_carry_the_safety_rules(self):
        add, delete = (chat.TOOLS[name][0]['description'] for name in ('graphics_add', 'graphics_delete'))
        for text in ('hand-edited ones too', 'no exact Undo'):
            self.assertIn(text, delete)
        for text in ('newest message', 'confirm true only after the user agreed'):
            self.assertIn(text, add)
        self.assertIn('Before a delete', chat.SCENES)

    def test_T3_bad_arguments_are_refused_keep_tools_open_and_write_nothing(self):
        with patch.object(graphics_scenes, 'add', side_effect=AssertionError('add ran')), \
                patch.object(graphics_scenes, 'delete', side_effect=AssertionError('delete ran')):
            got = self.tools(('graphics_add', {'at': 3.0, 'span': 2, 'idea': 'x'}), ('graphics_add', {'at': 3.0, 'idea': ' '}),
                             ('graphics_add', {'at': 3.0, 'idea': 'x', 'mode': 'side'}),
                             ('graphics_add', {'at': 3.0, 'idea': 'x', 'confirm': 'yes'}),
                             ('graphics_add', {'at': float('nan'), 'idea': 'x'}),
                             ('graphics_add', {'at': 3.0, 'idea': 'x', 'under': 'captions'}),
                             ('graphics_delete', {}), ('timeline', {}))
        self.assertTrue(all(error for _, error in got[:7]), got)
        self.assertNotEqual(got[7][0], chat.FINISH_NOW)
        self.assertFalse((self.project / graphics_scenes.FILE).exists())
        self.assertNotIn('job', self.stored()[-1])
        self.assertNotIn('graphics_scenes', self.stored()[-1])
        self.server.m_sequences_open({'id': self.server.m_sequences_duplicate({'id': 'main'})['sequence']['id']})
        for tool, arguments in ((chat._graphics_add, {'at': 3.0, 'idea': 'x'}), (chat._graphics_delete, {'scene_id': 'Hook__SceneA'})):
            with self.assertRaises(ValueError) as refused:
                tool(SimpleNamespace(server=self.server), None, arguments)
            self.assertEqual(str(refused.exception), chat.FIRST_SCENES)

    def test_T4_an_add_and_a_delete_in_one_answer_share_one_generate_job_and_show_two_cards(self):
        folder, revision = str(self.c.folder), self.server._session.history.revision
        with patch.object(graphics_scenes, 'add', return_value=self.ADDED) as add, \
                patch.object(graphics_scenes, 'delete', return_value=self.DELETED) as delete:
            got = self.tools(('graphics_add', {'at': 3.5, 'idea': ' Three tools ', 'mode': 'overlay', 'under': 'screencast'}))
            self.assertEqual(got, [(self.ADDED.text, False)])
            self.assertEqual(add.call_args.args[1:], (3.5, None, 'Three tools', 'overlay', 'screencast', None))
            message = self.stored()[-1]
            self.assertEqual(message['job'], {'kind': 'generate_graphics', 'start': True, 'folder': folder, 'revision': revision})
            self.assertEqual(message['graphics_scenes'], [self.ADDED.card])
            got = self.tools(('graphics_add', {'span': 4, 'idea': 'x', 'confirm': True}),
                             ('graphics_delete', {'scene_id': 'Hook__SceneB', 'confirm': True}))
        self.assertEqual(got, [(self.ADDED.text, False), (self.DELETED.text, False)])
        self.assertEqual(delete.call_args.args[1:], ('Hook__SceneB', True))
        message = self.stored()[-1]
        self.assertEqual(message['job']['kind'], 'generate_graphics')
        self.assertEqual(message['graphics_scenes'], [self.ADDED.card, self.DELETED.card])
        tools = [(tool['name'], tool['summary'], tool.get('applied')) for tool in message['tools']]
        self.assertEqual(tools, [('graphics_add', 'x', True), ('graphics_delete', 'Hook__SceneB', True)])

    def test_T5_a_refused_change_is_a_tool_error_without_a_job_or_a_card(self):
        with patch.object(graphics_scenes, 'delete', side_effect=Refused('x')):
            self.assertEqual(self.tools(('graphics_delete', {'scene_id': 'Hook__SceneB'})), [('x', True)])
        message = self.stored()[-1]
        self.assertNotIn('job', message)
        self.assertNotIn('graphics_scenes', message)
        self.assertEqual([(tool['name'], tool.get('applied')) for tool in message['tools']], [('graphics_delete', False)])

    def test_a_later_job_offer_cannot_replace_the_generate_of_a_scene_change(self):
        with patch.object(graphics_scenes, 'add', return_value=self.ADDED):
            got = self.tools(('graphics_add', {'at': 3.5, 'idea': 'x'}), ('offer_job', {'kind': 'export_xml'}))
        self.assertEqual(got[1], (chat.SCENE_JOB, True))
        self.assertEqual(self.stored()[-1]['job']['kind'], 'generate_graphics')

    def test_the_generate_job_carries_the_revision_after_the_change(self):
        def edited(*args):
            history = self.server._session.history
            self.server._session.history = replace(history, revision=history.revision + 1)
            return self.ADDED
        with patch.object(graphics_scenes, 'add', side_effect=edited):
            self.tools(('graphics_add', {'at': 3.5, 'idea': 'x'}))
        self.assertEqual(self.stored()[-1]['job']['revision'], self.server._session.history.revision)

    def test_a_scene_change_that_cannot_start_generate_changes_nothing(self):
        with patch.object(graphics_scenes, 'add', side_effect=AssertionError('add ran')), \
                patch.object(chat, '_offer', side_effect=ValueError('no generate')):
            self.assertEqual(self.tools(('graphics_add', {'at': 3.5, 'idea': 'x'})), [('no generate', True)])
        self.assertNotIn('graphics_scenes', self.stored()[-1])


class ShutdownTests(JobsCase):
    def test_closing_the_project_stops_a_running_migration_and_running_jobs(self):
        os.environ['FAKE_WAIT'] = str(self.c.base / 'never')
        self.assertEqual(self.result('graphics.migrate'), {'started': True})
        until(self, lambda: [call for call in self.c.ran() if call['tool'] == 'migrate-manifest'])
        self.server._close_graphics()
        done = until(self, lambda: notes(self.server, 'graphics.operation'))
        self.assertFalse(done[0]['ok'])
        until(self, lambda: not (self.c.mg / 'out/.graycut-render.holder').exists())
        self.helper({'actions': [['hang']]})
        job_id = self.started()
        until(self, lambda: self.record(job_id)['status'] == ['hang'])
        self.server._close_graphics()
        record = self.wait(job_id)
        self.assertEqual((record['state'], record['reason']), ('stopped', 'The project was closed.'))
        worker = json.loads((records_dir(self.c.repo) / 'jobs' / job_id / 'job.json').read_text())['worker']
        until(self, lambda: not _alive(worker['pid']))


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


if __name__ == '__main__':
    unittest.main()
