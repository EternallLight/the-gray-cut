import json
import unittest
from dataclasses import replace
from unittest.mock import patch

import test_shorts_build as base
from test_waveform_async import Wire

from graycut import chat, shorts
from graycut.camera import CAMERA_NOT_TALL, CAMERA_STALE, camera_clips, clip_keys, shot_values, shot_view
from graycut.cancel import Cancelled
from graycut.edits import load_history, save_history
from graycut.screencast_update import screencast_clips
from graycut.sequences import MAIN, load_sequences, save_sequences
from graycut.server import BUSY, INVALID_EDIT, INVALID_PARAMS, RpcError, Server, WRONG_SEQUENCE

SIZE, DISPLAY = (1080, 1920), (3840, 2160)
WIDE, CLOSE = [0.1, 0.4, 0.6, 0.1], [0.05, 0.10, 0.25, 0.15]


def frames(asset, start, end, directory, cancel=None, fps=1, crop=None, boxes=(), cache=None):
    times = [start + i / fps for i in range(min(12, max(1, int((end - start) * fps))))]
    next_start = start + len(times) / fps
    return {'content': [], 'next_start': next_start if next_start < end else None,
            'inspected': [{'asset_id': asset.id, 'time': t, 'crop': crop, 'image_id': f'{asset.id}@{t}'} for t in times]}


def invoker(call):
    return lambda name, args: json.loads(call(name, args)['content'][0]['text'])


def forbidden(*args, **kwargs):
    raise AssertionError('the camera called the provider')


class CameraServerTests(base.BuildFixture):
    status, screencasts = base.ShortFillTests.status, base.ShortFillTests.screencasts

    def setUp(self):
        super().setUp()
        self.verdicts, self.camera_calls = [], 0
        self.enterContext(patch('graycut.broll_run.screencast_status', side_effect=self.status))
        self.enterContext(patch('graycut.broll_run.inspect_frames', side_effect=frames))
        self.enterContext(patch('graycut.camera.inspect_frames', side_effect=frames))

    def external(self, path, timebase=30):
        return replace(super().external(path, timebase), duration_s=40, width=3840, height=2160)

    def placing(self, name, prompt, tools, call, **kwargs):
        invoke = invoker(call)
        eligible = json.loads(prompt.split('Context:\n')[1])['eligible']
        (a, b), rest = eligible[0], eligible[1:]
        aid = self.ids['tango']
        start = 0
        while start is not None:
            start = invoke('screencast_frames', {'asset_id': aid, 'start': start, 'end': 13.5})['next_start']
        end = a + 270
        reply = invoke('section_draft', {
            'matches': [{'asset_id': aid, 'source_in_s': 0, 'source_out_s': 13.5, 'start_frame': a, 'end_frame': end,
                         'reason': 'Shows the settings', 'waiting': True}],
            'unmatched': [{'start_frame': lo, 'end_frame': hi, 'reason': 'No match'} for lo, hi in [(end, b), *rest]],
            'excluded': []})
        self.assertTrue(reply['valid'], reply)
        return {'total_cost_usd': 0.3}

    def filled(self, **params):
        self.found()
        self.ids = self.screencasts()
        sid = self.create(**params)['sequence']['id']
        self.server.m_sequences_open({'id': sid})
        self.server._cancel.reset()
        with patch('graycut.broll_run.run_provider', side_effect=self.placing):
            reply = self.server._run_broll({'section_ids': [f'sequence:{sid}'], 'provider': 'fake', 'model': 'fake'})
        self.assertEqual(sum(len(r['clips']) for r in reply['broll']['results']), 1)
        return sid, reply

    def params(self, reply, **over):
        return {'fill_run_id': reply['broll']['run_id'], 'revision': reply['broll']['revision'], 'provider': 'fake',
                'model': 'fake', **over}

    def camera(self, reply, fake, **over):
        self.server._cancel.reset()
        with patch('graycut.camera.run_provider', side_effect=fake):
            return self.server._run_camera(self.params(reply, **over))

    def shooting(self, *drafts, before=None, cost=None):
        def run(name, prompt, tools, call, **kwargs):
            self.camera_calls += 1
            invoke = invoker(call)
            context = json.loads(prompt.split('Context:\n')[1])
            for shots in drafts:
                clips = []
                for clip in context['clips']:
                    placed = [{'at': clip['start_s'] + offset, 'rect': rect} for offset, rect in shots]
                    for shot in placed:
                        source = clip['source_in_s'] + (shot['at'] - clip['start_s']) * clip['speed']
                        invoke('screencast_frames', {'asset_id': clip['asset_id'], 'start': source, 'end': source})
                    clips.append({'clip_id': clip['clip_id'], 'shots': placed})
                if before:
                    before()
                self.verdicts.append(invoke('camera_draft', {'clips': clips}))
            return {'total_cost_usd': 0.12} if cost is None else cost
        return run

    def plain(self):
        clips = screencast_clips(self.server._last.layout, self.server._last.overlays, self.server._last.media.values())
        return [c for c in clips if c['run_id']]

    def layout_clip(self, clip_id):
        return next(c for c in self.server.m_timeline_get({})['track_layout']['clips'] if c['id'] == clip_id)

    def history(self, sid):
        history = load_history(self.project, sid)
        return history.ops, history.cursor, history.revision

    def stale(self, reply, fake=forbidden, **over):
        with self.assertRaises(RpcError) as caught:
            self.camera(reply, fake, **over)
        self.assertEqual((caught.exception.code, caught.exception.message), (INVALID_EDIT, CAMERA_STALE))

    def test_camera_keys_the_fill_clips_in_one_step(self):
        sid, reply = self.filled()
        entries = load_sequences(self.project)
        del next(item for item in entries if item['id'] == sid)['shorts_layout']
        save_sequences(self.project, entries)
        [clip] = self.plain()
        cursor = self.server._session.history.cursor
        result = self.camera(reply, self.shooting([(0, WIDE), (3, CLOSE)]))
        self.assertEqual({k: v for k, v in result['camera'].items() if k != 'run_id'},
                         {'status': 'framed', 'clips': 1, 'shots': 2, 'cost': {'usd': 0.12}})
        start = clip['start_frame'] / 30
        views = [(at, shot_values(shot_view(rect, DISPLAY, SIZE), DISPLAY, SIZE)) for at, rect in ((start, WIDE), (start + 3, CLOSE))]
        keyed = self.layout_clip(clip['id'])
        expected = clip_keys(clip, views)
        for setting in ('scale', 'position'):
            for got, want in zip(keyed['keyframes'][setting], expected[setting], strict=True):
                for g, w in zip(got, want, strict=True):
                    self.assertAlmostEqual(g, w, places=6)
        self.assertTrue(next(c for c in self.server._last.layout['clips'] if c['id'] == clip['id'])['hand_edited'])
        self.assertEqual(self.server._session.history.cursor, cursor + 1)
        camera = self.built()['camera']
        self.assertEqual((camera['status'], camera['clips'], camera['shots'], camera['cost'], camera['error']),
                         ('framed', 1, 2, {'usd': 0.12}, None))
        self.assertEqual(self.built()['fill']['cost'], {'usd': 0.3})
        self.server._move_history(-1)
        self.assertFalse(self.layout_clip(clip['id']).get('keyframes'))
        self.server._move_history(-1)
        self.assertEqual(self.plain(), [])

    def test_wide_slice_uses_the_saved_square_in_the_context_and_keys(self):
        _, reply = self.filled(layout='wide_slice')
        [clip] = self.plain()

        def provider(name, prompt, tools, call, **kwargs):
            context = json.loads(prompt.split('Context:\n')[1])
            self.assertEqual(context['frame'], [1080, 1920])
            self.assertEqual(context['screencast_area'], [0, 350, 1080, 1080])
            self.assertEqual(context['attention_point'], [485, 890])
            self.assertEqual(context['keep_clear'], {'face_card': [660, 350, 400, 490], 'captions': [125, 1180, 830, 240]})
            self.assertEqual(context['clips'][0]['default_zoom'], 0.5)
            return self.shooting([(0, [0.6, 0.3, 0.05, 0.05])])(name, prompt, tools, call, **kwargs)

        self.assertEqual(self.camera(reply, provider)['camera']['status'], 'framed')
        keys = self.layout_clip(clip['id'])['keyframes']
        self.assertEqual(keys['scale'], [[clip['source_in_s'], 200]])
        self.assertAlmostEqual(keys['position'][0][1], -425)
        self.assertAlmostEqual(keys['position'][0][2], 378)

    def test_held_camera_after_undo_does_not_run(self):
        sid, reply = self.filled()
        self.server._move_history(-1)
        before = self.history(sid)
        self.stale(reply)
        self.assertEqual(self.history(sid), before)
        self.assertEqual(self.built()['camera']['status'], 'stale')
        self.server._move_history(1)
        self.assertEqual(len(self.plain()), 1)
        self.stale(reply)

    def test_held_camera_after_switch_does_not_run(self):
        first, reply = self.filled()
        second = self.server.m_shorts_create({'idea_id': self.ideas_file()['ideas'][1]['id']})['sequence']['id']
        self.server.m_sequences_open({'id': second})
        before = self.history(first), self.history(second)
        wire = self.server._out = Wire()
        with patch('graycut.camera.run_provider', side_effect=forbidden):
            self.server._dispatch({'id': 7, 'method': 'camera.run', 'params': {**self.params(reply), 'sequence': first}})
        answer = wire.responses.get(timeout=5)
        self.assertEqual(answer['error']['code'], WRONG_SEQUENCE)
        self.assertEqual((self.history(first), self.history(second)), before)
        self.server.m_sequences_open({'id': first})
        last = self.server._session.history.active[-1]
        self.assertEqual((last['kind'], last['run_id']), ('broll_replace', reply['broll']['run_id']))
        self.assertNotIn('camera', self.built())

    def test_any_edit_between_fill_and_camera_refuses(self):
        sid, reply = self.filled()
        self.edit('track_settings', track_id='a1', muted=True)
        self.stale(reply)

    def test_history_change_during_the_camera_drops_the_keys(self):
        sid, reply = self.filled()
        [clip] = self.plain()
        cursor = self.server._session.history.cursor

        def sneak():
            history = load_history(self.project, sid)
            save_history(self.project, history.append({'kind': 'timeline_edit', 'action': 'track_settings',
                                                       'track_id': 'a1', 'muted': True}), history.revision, sid)

        with self.assertRaises(ValueError) as caught:
            self.camera(reply, self.shooting([(0, WIDE), (3, CLOSE)], before=sneak))
        self.assertEqual(str(caught.exception), CAMERA_STALE)
        self.assertEqual(load_history(self.project, sid).cursor, cursor + 1)
        self.assertFalse(any(op.get('action') == 'batch' for op in load_history(self.project, sid).ops))
        self.assertEqual(self.built()['camera']['status'], 'stale')

    def test_cancel_during_the_camera_keeps_the_fill(self):
        sid, reply = self.filled()
        [clip] = self.plain()
        fill = self.built()['fill']
        ops = self.history(sid)
        with self.assertRaises(Cancelled):
            self.camera(reply, self.shooting([(0, WIDE)], before=self.server._cancel.cancel))
        self.assertEqual(self.history(sid), ops)
        self.assertFalse(self.layout_clip(clip['id']).get('keyframes'))
        self.assertEqual(self.built()['fill'], fill)
        camera = self.built()['camera']
        self.assertEqual((camera['status'], camera['error']), ('cancelled', None))

        def broken(*args, **kwargs):
            raise RuntimeError('provider broke')

        with self.assertRaises(RuntimeError):
            self.camera(reply, broken)
        camera = self.built()['camera']
        self.assertEqual(camera['status'], 'failed')
        self.assertIn('provider broke', camera['error'])
        self.assertEqual(self.history(sid), ops)

    def test_only_fill_clips_without_motion_are_framed(self):
        sid, reply = self.filled()
        last = self.server._last
        [plain] = [c for c in last.layout['clips'] if c['id'] == self.plain()[0]['id']]
        run_id = reply['broll']['run_id']
        moved = {**plain, 'id': plain['id'] + 'm', 'motion': {'scale': 1.2, 'offset_x': 0, 'offset_y': 0}}
        keyed = {**plain, 'id': plain['id'] + 'k', 'keyframes': {'scale': [[0, 100]]}}
        layout = {**last.layout, 'clips': [*last.layout['clips'], moved, keyed]}
        ids = {plain['id'], moved['id'], keyed['id']}
        media = last.media.values()
        self.assertEqual([c['id'] for c in camera_clips(layout, last.overlays, media, run_id, ids)], [plain['id']])
        self.assertEqual(camera_clips(layout, last.overlays, media, 'another', ids), [])
        self.assertEqual(camera_clips(layout, last.overlays, media, run_id, set()), [])

    def test_camera_guards(self):
        self.assertEqual(Server._TIMELINE_JOBS['camera.run'], 'the camera')
        self.assertNotIn('camera.run', Server._CHAT_SAFE_JOBS)
        self.assertIn('camera.run', Server._SEQUENCE_BOUND)
        sid, reply = self.filled()
        wire = self.server._out = Wire()
        self.server._busy, self.server._job, self.server._timeline_job = True, 'camera.run', 'the camera'
        with self.assertRaisesRegex(RpcError, 'The chat waits until the camera is done'):
            chat._waiting(self.server)
        for rid, method, params in ((1, 'edits.apply', {'op': {'kind': 'timeline_edit', 'action': 'track_settings',
                                                                'track_id': 'a1', 'muted': True}}),
                                    (2, 'sequences.open', {'id': MAIN})):
            self.server._dispatch({'id': rid, 'method': method, 'params': {**params, 'sequence': sid}})
            self.assertEqual(wire.responses.get(timeout=5)['error']['code'], BUSY)
        self.server._busy, self.server._job, self.server._timeline_job = False, None, None
        self.server.m_sequences_open({'id': MAIN})
        with self.assertRaises(RpcError) as caught:
            self.camera(reply, forbidden)
        self.assertEqual((caught.exception.code, caught.exception.message), (INVALID_PARAMS, CAMERA_NOT_TALL))
        wide = self.server.m_sequences_create({'name': 'Wide', 'shape': 'wide'})['sequence']['id']
        self.server.m_sequences_open({'id': wide})
        with self.assertRaises(RpcError) as caught:
            self.camera(reply, forbidden)
        self.assertEqual(caught.exception.message, CAMERA_NOT_TALL)

    def test_draft_refusal_reaches_the_ai(self):
        sid, reply = self.filled()
        [clip] = self.plain()
        self.camera(reply, self.shooting([(0, WIDE), (1, CLOSE)], [(0, WIDE), (2.5, CLOSE)]))
        self.assertEqual(self.verdicts[0], {'valid': False, 'errors': [
            f'clip {clip["id"]} shot 2: shots must be at least 2 timeline seconds apart; this one is 1.00 s after the last.']})
        self.assertTrue(self.verdicts[1]['valid'])
        start = clip['start_frame'] / 30
        scale = self.layout_clip(clip['id'])['keyframes']['scale']
        self.assertAlmostEqual(scale[-1][0], clip['source_in_s'] + 2.5 * clip['speed'], places=6)
        self.assertAlmostEqual(scale[1][0], clip['source_in_s'] + (start + 2.0 - start) * clip['speed'], places=6)


if __name__ == '__main__':
    unittest.main()
