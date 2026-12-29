import json
import os
import threading
import time
import unittest
from copy import deepcopy
from dataclasses import replace
from unittest.mock import patch

import test_camera_server as cam
import test_shorts_build as base
from test_shorts_server import VALID, idea
from test_waveform_async import Wire

from graycut import shorts
from graycut.ai_provider import ProviderError
from graycut.broll_run import result_path
from graycut.edits import load_history, save_history
from graycut.pipeline import AUTOSCRIPT_MD
from graycut.sequences import MAIN
from graycut.server import BUILDING_SHORTS, BUSY, INVALID_EDIT, INVALID_PARAMS

TRACK_EDIT = {'kind': 'timeline_edit', 'action': 'track_settings', 'track_id': 'a1', 'muted': True}


class BackgroundFillTests(base.BuildFixture):
    status, screencasts = base.ShortFillTests.status, base.ShortFillTests.screencasts
    placing, shooting = cam.CameraServerTests.placing, cam.CameraServerTests.shooting

    def external(self, path, timebase=30):
        return replace(base.BuildFixture.external(self, path, timebase), duration_s=40, width=3840, height=2160)

    def setUp(self):
        super().setUp()
        self.verdicts, self.camera_calls, self.steps, self.replies = [], 0, [], {}
        for target, fake in (('graycut.broll_run.screencast_status', self.status),
                             ('graycut.broll_run.inspect_frames', cam.frames),
                             ('graycut.camera.inspect_frames', cam.frames)):
            self.enterContext(patch(target, side_effect=fake))
        self.enterContext(patch.dict(os.environ, {'GRAYCUT_TRASH_DIR': str(self.root / 'trash')}))
        self.provider([[*VALID, idea((2, 3), title='Third')]])
        self.find()
        self.ids = self.screencasts()
        self.shorts = [self.create(k)['sequence']['id'] for k in range(3)]
        self.wire = self.server._out = Wire()
        self.fill_fake = self.placing
        self.camera_fake = self.shooting([(0, cam.WIDE), (3, cam.CLOSE)])
        self.enterContext(patch('graycut.broll_run.run_provider', side_effect=lambda *a, **k: self.fill_fake(*a, **k)))
        self.enterContext(patch('graycut.camera.run_provider', side_effect=lambda *a, **k: self.camera_fake(*a, **k)))

    def send(self, rid, method, sequence=None, **params):
        if sequence is not None:
            params['sequence'] = sequence
        self.server._dispatch({'id': rid, 'method': method, 'params': params})

    def start(self, rid, sid, **over):
        self.send(rid, 'shorts.fill', sequence=sid, **{'provider': 'fake', 'model': 'fake', **over})

    def reply(self, rid, timeout=20):
        while rid not in self.replies:
            message = self.wire.responses.get(timeout=timeout)
            if 'id' in message:
                self.replies[message['id']] = message
            elif message.get('method') == 'shorts.fill.step':
                self.steps.append(message['params'])
        return self.replies[rid]

    def result(self, rid, timeout=20):
        message = self.reply(rid, timeout)
        self.assertIn('result', message, message)
        return message['result']

    def error(self, rid):
        message = self.reply(rid)
        self.assertIn('error', message, message)
        return message['error']['code'], message['error']['message']

    def built_for(self, sid):
        return next(i['built'] for i in self.ideas_file()['ideas'] if (i['built'] or {}).get('sequence') == sid)

    def kinds(self, sid):
        history = load_history(self.project, sid)
        return [op['kind'] for op in history.ops[:history.cursor]]

    def held(self):
        entered, release = threading.Event(), threading.Event()

        def fill(*args, **kwargs):
            entered.set()
            while not release.wait(0.01):
                kwargs['cancel'].check()
            return self.placing(*args, **kwargs)

        self.fill_fake = fill
        return entered, release

    def polling(self, count):
        started = threading.Semaphore(0)

        def wait(*args, **kwargs):
            started.release()
            while True:
                kwargs['cancel'].check()
                time.sleep(0.01)

        def all_started():
            for _ in range(count):
                self.assertTrue(started.acquire(timeout=10))

        return wait, all_started

    def project_files(self):
        return {name: (self.project / name).read_bytes() if (self.project / name).exists() else None
                for name in ('edits.json', 'timeline.json', AUTOSCRIPT_MD, 'sequences.json')}

    def build_three(self):
        barrier = threading.Barrier(3, timeout=10)

        def fill(*args, **kwargs):
            barrier.wait()
            return self.placing(*args, **kwargs)

        self.fill_fake = fill
        for n, sid in enumerate(self.shorts, 1):
            self.start(n, sid)
        return {sid: self.result(n) for n, sid in enumerate(self.shorts, 1)}

    def test_three_shorts_fill_at_the_same_time(self):
        replies = self.build_three()
        for sid, reply in replies.items():
            self.assertEqual(reply['sequence'], sid)
            self.assertEqual(reply['built']['fill']['status'], 'placed', reply)
            self.assertEqual(reply['built']['camera']['status'], 'framed', reply)
            self.assertEqual(reply['built'], self.built_for(sid))
        self.assertEqual(sorted((s['sequence'], s['step']) for s in self.steps),
                         sorted((sid, 'framing') for sid in self.shorts))
        self.assertEqual(self.server._builds, {})

    def test_each_short_gets_only_its_own_content(self):
        before = self.project_files()
        main = self.main_files()
        self.build_three()
        runs = set()
        for sid in self.shorts:
            self.assertEqual(self.kinds(sid), ['sequence_start', 'broll_replace', 'timeline_edit'])
            fill_run = load_history(self.project, sid).ops[1]['run_id']
            captures = [json.loads(p.read_text()) for p in result_path(self.project, 'x', sid).parent.parent.glob('*/capture.json')]
            [camera] = [c for c in captures if c.get('mode') == 'camera']
            self.assertEqual(camera['fill_run_id'], fill_run)
            runs.add(fill_run)
        self.assertEqual(len(runs), 3)
        after = self.project_files()
        for name in ('edits.json', 'timeline.json', AUTOSCRIPT_MD):
            self.assertEqual(after[name], before[name], name)
        self.assertEqual(self.main_files(), main)

    def test_the_parent_session_is_untouched(self):
        self.edit('track_settings', track_id='a1', muted=True)
        other = self.other()
        entered, release = self.held()
        self.start(1, self.shorts[0])
        self.assertTrue(entered.wait(10))
        self.assertEqual(self.server._sequence(), MAIN)
        self.send(2, 'edits.apply', sequence=MAIN, op={**TRACK_EDIT, 'track_id': 'v1'})
        self.result(2)
        revision = self.server._session.history.revision
        self.send(3, 'edits.undo', sequence=MAIN)
        self.result(3)
        self.assertEqual(self.server._session.history.revision, revision + 1)
        main = self.server._session.history
        self.send(4, 'sequences.open', id=other)
        self.result(4)
        release.set()
        self.assertEqual(self.result(1)['built']['fill']['status'], 'placed')
        self.assertEqual(self.server._session.sequence, other)
        self.assertEqual(self.server._session.history, load_history(self.project, other))
        self.server.m_sequences_open({'id': MAIN})
        history = self.server._session.history
        self.assertEqual((history.revision, history.cursor, history.ops), (main.revision, main.cursor, main.ops))
        self.assertNotIn('broll_replace', [op['kind'] for op in main.ops])

    def test_background_commit_leaves_the_active_undo_history(self):
        self.edit('track_settings', track_id='a1', muted=True)
        self.edit('track_settings', track_id='v1', muted=True)
        before, cursor = self.server.m_edits_list({}), self.server._session.history.cursor
        self.start(1, self.shorts[0])
        self.assertEqual(self.result(1)['built']['camera']['status'], 'framed')
        self.assertEqual(self.server.m_edits_list({}), before)
        ops = self.server._session.history.ops
        self.send(2, 'edits.undo', sequence=MAIN)
        self.result(2)
        self.send(3, 'edits.undo', sequence=MAIN)
        self.result(3)
        history = load_history(self.project)
        self.assertEqual(history.ops, ops)
        self.assertEqual(history.cursor, cursor - 2)

    def test_one_short_failing_leaves_the_others_running(self):
        lock, calls = threading.Lock(), []

        def fill(*args, **kwargs):
            with lock:
                calls.append(1)
                failing = len(calls) == 2
            if failing:
                raise ProviderError('usage limit', 'usage_limit')
            return self.placing(*args, **kwargs)

        self.fill_fake = fill
        for n, sid in enumerate(self.shorts, 1):
            self.start(n, sid)
        built = [self.result(n)['built'] for n in (1, 2, 3)]
        failed = [b for b in built if b['fill']['status'] == 'failed']
        self.assertEqual(len(failed), 1)
        self.assertIn('usage limit', failed[0]['fill']['error'])
        self.assertNotIn('camera', failed[0])
        self.assertEqual(self.kinds(failed[0]['sequence']), ['sequence_start'])
        for good in (b for b in built if b is not failed[0]):
            self.assertEqual((good['fill']['status'], good['camera']['status']), ('placed', 'framed'))

    def test_a_retry_failing_before_the_fill_records_its_own_reason(self):
        shorts.record_fill(self.project, self.shorts[0], {'status': 'failed', 'clips': 0, 'cost': {}, 'error': 'old reason'})
        with patch('graycut.server.Server._whole_sequence', side_effect=ValueError('new reason')):
            self.start(1, self.shorts[0])
            fill = self.result(1)['built']['fill']
        self.assertEqual((fill['status'], fill['error']), ('failed', 'new reason'))

    def test_stop_cancels_every_running_short(self):
        self.fill_fake, all_started = self.polling(3)
        self.camera_fake = cam.forbidden
        histories = {sid: load_history(self.project, sid) for sid in self.shorts}
        for n, sid in enumerate(self.shorts, 1):
            self.start(n, sid)
        all_started()
        self.send(9, 'shorts.fill.cancel')
        self.assertEqual(self.result(9), {'cancelled': 3})
        for n, sid in enumerate(self.shorts, 1):
            built = self.result(n, timeout=5)['built']
            self.assertEqual(built['fill']['status'], 'cancelled')
            self.assertNotIn('camera', built)
            self.assertEqual(load_history(self.project, sid), histories[sid])
        self.assertEqual(self.server._builds, {})

    def test_stop_during_the_camera_keeps_the_fill(self):
        self.camera_fake, all_started = self.polling(1)
        sid = self.shorts[0]
        self.start(1, sid)
        all_started()
        self.send(2, 'shorts.fill.cancel')
        self.assertEqual(self.result(2), {'cancelled': 1})
        built = self.result(1, timeout=5)['built']
        self.assertEqual(self.steps, [{'sequence': sid, 'step': 'framing'}])
        self.assertEqual((built['fill']['status'], built['camera']['status']), ('placed', 'cancelled'))
        self.assertEqual(self.kinds(sid), ['sequence_start', 'broll_replace'])

    def test_a_short_changed_during_the_camera_is_not_keyed(self):
        sid = self.shorts[0]

        def sneak():
            history = load_history(self.project, sid)
            save_history(self.project, history.append(dict(TRACK_EDIT)), history.revision, sid)

        self.camera_fake = self.shooting([(0, cam.WIDE), (3, cam.CLOSE)], before=sneak)
        self.start(1, sid)
        self.assertEqual(self.result(1)['built']['camera']['status'], 'stale')
        history = load_history(self.project, sid)
        self.assertEqual(history.ops[history.cursor - 1]['action'], 'track_settings')
        self.assertEqual(self.kinds(sid), ['sequence_start', 'broll_replace', 'timeline_edit'])

    def test_a_building_short_cannot_be_opened_deleted_or_duplicated(self):
        sid = self.shorts[0]
        entered, release = self.held()
        self.start(1, sid)
        self.assertTrue(entered.wait(10))
        files, main = self.project_files()['sequences.json'], self.main_files()
        for rid, method in ((2, 'sequences.open'), (3, 'sequences.delete'), (4, 'sequences.duplicate')):
            self.send(rid, method, id=sid)
            code, message = self.error(rid)
            self.assertEqual(code, BUSY)
            self.assertIn('is still being built', message)
        self.assertEqual(self.project_files()['sequences.json'], files)
        self.assertEqual(self.main_files(), main)
        release.set()
        self.result(1)
        self.server.m_sequences_open({'id': sid})
        self.assertEqual(len([c for c in self.server._last.overlays if c.run_id]), 1)

    def test_a_deleted_short_is_not_built(self):
        sid = self.shorts[0]
        self.server.m_sequences_delete({'id': sid})
        self.start(1, sid)
        self.assertEqual(self.error(1), (INVALID_PARAMS, 'Build fills only a short made by Build.'))
        self.assertEqual(self.server._builds, {})

    def test_paid_jobs_and_project_changes_wait_for_the_build(self):
        entered, release = self.held()
        self.start(1, self.shorts[0])
        self.assertTrue(entered.wait(10))
        sent = ((2, 'broll.run', MAIN, {'section_ids': ['section:0'], 'provider': 'fake', 'model': 'fake'}),
                (3, 'ai.run', MAIN, {}), (4, 'shorts.find', MAIN, {}), (5, 'align', MAIN, {}),
                (6, 'footage.map', None, {}), (7, 'chat.send', MAIN, {'text': 'hi'}),
                (8, 'project.open', None, {'project': str(self.project)}), (9, 'initialize', None, {}),
                (12, 'chat.compact', MAIN, {}), (13, 'ai.check', None, {}))
        for rid, method, sequence, params in sent:
            self.send(rid, method, sequence=sequence, **params)
            self.assertEqual(self.error(rid), (BUSY, BUILDING_SHORTS), method)
        self.send(10, 'edits.apply', sequence=MAIN, op=dict(TRACK_EDIT))
        self.result(10)
        release.set()
        self.result(1)
        self.fill_fake = base.no_match([])
        self.send(11, 'broll.run', sequence=MAIN, section_ids=['section:0'], provider='fake', model='fake')
        self.assertNotEqual(self.reply(11).get('error', {}).get('code'), BUSY)

    def test_limits_and_own_sequence_refusals(self):
        sid = self.shorts[0]
        self.server._builds.update({'a': None, 'b': None, 'c': None})
        self.start(1, sid)
        self.assertEqual(self.error(1), (BUSY, 'Three shorts are already being built.'))
        self.server._builds.clear()
        self.server._builds[sid] = None
        self.start(2, sid)
        self.assertEqual(self.error(2), (BUSY, 'This short is already being built.'))
        self.server._builds.clear()
        self.start(3, MAIN)
        self.assertEqual(self.error(3), (INVALID_PARAMS, 'Build fills only a short made by Build.'))
        self.server._timeline_job = 'the AI edit'
        self.start(4, sid)
        self.assertEqual(self.error(4), (BUSY, 'The AI edit is running. Wait for it to finish.'))
        self.server._timeline_job = None
        self.start(5, sid, model='')
        self.assertEqual(self.error(5)[0], INVALID_PARAMS)
        self.server.m_sequences_open({'id': sid})
        self.start(6, sid)
        self.assertEqual(self.error(6), (INVALID_EDIT, 'Close this short before building it.'))
        self.assertEqual(self.server._builds, {})

    def test_closing_cancels_the_build(self):
        self.fill_fake, all_started = self.polling(1)
        self.start(1, self.shorts[0])
        all_started()
        self.server.m_shutdown({})
        self.assertEqual(self.result(1, timeout=5)['built']['fill']['status'], 'cancelled')

    def test_stdin_close_cancels_all_workers(self):
        self.fill_fake, all_started = self.polling(3)
        for rid, sid in enumerate(self.shorts, 1):
            self.start(rid, sid)
        all_started()
        self.assertEqual(self.server.run([]), 0)
        for rid in range(1, 4):
            self.assertEqual(self.result(rid)['built']['fill']['status'], 'cancelled')

    def test_fill_refuses_media_hidden_while_it_runs(self):
        sid = self.shorts[0]
        entered, release = self.held()
        self.addCleanup(release.set)
        self.start(1, sid)
        self.assertTrue(entered.wait(10))
        self.send(2, 'media.hide', MAIN, media_id=self.ids['tango'])
        self.result(2)
        release.set()
        fill = self.result(1)['built']['fill']
        self.assertEqual(fill['status'], 'failed')
        self.assertIn('removed from the media bin', fill['error'])
        self.assertEqual(self.kinds(sid), ['sequence_start'])

    def test_hiding_an_unused_ready_screencast_does_not_discard_a_short(self):
        sid, unused = self.shorts[0], self.ids['oscar']
        self.server.m_media_enable({'media_id': unused, 'enabled': True})
        entered, release = self.held()
        self.addCleanup(release.set)
        held_fill = self.fill_fake

        def fill(name, prompt, *args, **kwargs):
            self.assertIn(unused, prompt)
            return held_fill(name, prompt, *args, **kwargs)

        self.fill_fake = fill
        self.start(1, sid)
        self.assertTrue(entered.wait(10))
        self.send(2, 'media.hide', MAIN, media_id=unused)
        self.result(2)
        release.set()
        built = self.result(1)['built']
        self.assertEqual((built['fill']['status'], built['camera']['status']), ('placed', 'framed'))
        self.assertEqual(load_history(self.project, sid).ops[1]['clips'][0]['asset_id'], self.ids['tango'])

    def test_running_short_keeps_its_settings_while_the_project_changes(self):
        sid = self.shorts[0]
        entered, release = self.held()
        self.addCleanup(release.set)
        self.start(1, sid)
        self.assertTrue(entered.wait(10))
        self.send(2, 'broll.settings.save', notes='For the next run', selected_section_ids=[])
        self.result(2)
        self.send(3, 'media.enable', media_id=self.ids['oscar'], enabled=True)
        self.result(3)
        self.send(4, 'media.hide', MAIN, media_id=self.ids['oscar'])
        self.result(4)
        release.set()
        self.assertEqual(self.result(1)['built']['fill']['status'], 'placed')
        self.assertEqual(load_history(self.project, sid).ops[1]['clips'][0]['asset_id'], self.ids['tango'])
        self.assertEqual(self.server.m_broll_settings_get({})['notes'], 'For the next run')

    def test_screencast_becoming_ready_does_not_discard_a_short(self):
        sid, preparing = self.shorts[0], self.ids['oscar']
        self.server.m_media_enable({'media_id': preparing, 'enabled': True})
        ready = threading.Event()
        entered, release = self.held()
        self.addCleanup(release.set)

        def status(project, entry, *args):
            if entry.id == preparing and not ready.is_set():
                return {'readiness': 'pending'}
            return self.status(project, entry, *args)

        def prepare(*args):
            ready.set()
            return {}

        with patch('graycut.broll_run.screencast_status', side_effect=status), \
                patch('graycut.broll_media.prepare_screencast', side_effect=prepare):
            self.start(1, sid)
            self.assertTrue(entered.wait(10))
            self.send(2, 'media.prepare', media_ids=[preparing])
            self.result(2)
            self.assertTrue(ready.is_set())
            release.set()
            self.assertEqual(self.result(1)['built']['fill']['status'], 'placed')
        self.assertEqual(load_history(self.project, sid).ops[1]['clips'][0]['asset_id'], self.ids['tango'])

    def test_replacing_main_section_script_does_not_discard_a_short(self):
        sid = self.shorts[0]
        entered, release = self.held()
        self.addCleanup(release.set)
        self.start(1, sid)
        self.assertTrue(entered.wait(10))
        updated = self.root / 'updated.md'
        updated.write_text('# Updated section\n\nNew narration for the wide video.\n')
        self.send(2, 'script.replace', MAIN, path=str(updated))
        self.result(2)
        release.set()
        built = self.result(1)['built']
        self.assertEqual((built['fill']['status'], built['camera']['status']), ('placed', 'framed'))

    def test_shorts_can_be_queued_during_media_preparation(self):
        entered, release = threading.Event(), threading.Event()
        previous = self.shorts[2]
        idea_id = next(idea['id'] for idea in self.ideas_file()['ideas'] if idea['built']['sequence'] == previous)
        self.server.m_sequences_delete({'id': previous})

        def prepare(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(10))
            return {}

        self.addCleanup(release.set)
        with patch('graycut.broll_media.prepare_screencast', side_effect=prepare):
            self.send(1, 'media.prepare', media_ids=[self.ids['tango']])
            self.assertTrue(entered.wait(10))
            self.send(2, 'shorts.create', idea_id=idea_id)
            sid = self.result(2)['sequence']['id']
            self.start(3, sid)
            self.assertEqual(self.result(3)['built']['fill']['status'], 'placed')
            release.set()
            self.result(1)

    def test_ideas_file_keeps_every_record(self):
        data = shorts.load_ideas(self.project)
        data['ideas'] = [{**deepcopy(data['ideas'][0]), 'id': f'idea{k}',
                          'built': {'sequence': f'{k:012x}', 'at': shorts.now(), 'fill': None}} for k in range(8)]
        shorts.save_ideas(self.project, data)
        real, barrier = shorts.save_ideas, threading.Barrier(8, timeout=10)

        def slow(*args):
            time.sleep(0.02)
            real(*args)

        def record(k):
            barrier.wait()
            shorts.record_fill(self.project, f'{k:012x}', {'status': 'placed', 'clips': 1, 'cost': {}, 'error': None})

        with patch('graycut.shorts.save_ideas', side_effect=slow):
            threads = [threading.Thread(target=record, args=(k,)) for k in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
        self.assertTrue(all(i['built']['fill'] for i in shorts.load_ideas(self.project)['ideas']))

    def test_a_worker_writes_no_project_file_when_it_opens(self):
        self.assertFalse(self.server._session.history.source_generation)
        paths = [self.project / 'timeline.json', self.project / AUTOSCRIPT_MD]
        stamps = [(p.read_bytes(), p.stat().st_mtime_ns) if p.exists() else None for p in paths]
        derived = self.server._source.st.derived_script
        child = self.server._short_worker(self.shorts[0])
        time.sleep(0.01)
        child._open_sequence(child._source, time.perf_counter(), shared=False)
        self.assertEqual([(p.read_bytes(), p.stat().st_mtime_ns) if p.exists() else None for p in paths], stamps)
        self.assertIs(self.server._source.st.derived_script, derived)
        self.assertEqual(child._sequence(), self.shorts[0])
        self.assertIsNot(child._source, self.server._source)
        self.assertIsNot(child._session.bin, self.server._session.bin)


if __name__ == '__main__':
    unittest.main()
