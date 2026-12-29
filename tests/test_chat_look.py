import base64
import subprocess
import threading
import time
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from graycut import chat
from graycut.broll_media import MediaEntry
from graycut.server import INVALID_PARAMS
from test_chat_edit import EditFixture


class ChatLookTests(EditFixture):
    def setUp(self):
        super().setUp()
        self.results = []

    def requests(self):
        return [event for event in self.events() if event['type'] == 'request']

    def red_jpeg(self):
        return subprocess.check_output(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=red:s=64x36',
                                        '-frames:v', '1', '-f', 'mjpeg', 'pipe:1'])

    def respond(self, event, data):
        path = Path(event['path'])
        path.write_bytes(data)
        return {'path': str(path)}

    def app(self, make_reply):
        stopped = threading.Event()
        errors = []
        seen = {event['id'] for event in self.requests()}

        def run():
            while not stopped.wait(.01):
                try:
                    for event in self.requests():
                        if event['id'] in seen:
                            continue
                        seen.add(event['id'])
                        self.assertEqual(self.result('chat.reply', id=event['id'], **make_reply(event)),
                                         {'accepted': True})
                except Exception as exc:
                    errors.append(exc)
                    return

        thread = threading.Thread(target=run, daemon=True)
        thread.start()

        def close():
            stopped.set()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            if errors:
                raise errors[0]

        self.addCleanup(close)

    def start(self, *calls, **params):
        self.results.clear()

        def model(prompt, call, options):
            for name, arguments in calls:
                self.results.append(call(name, arguments))
            return {'text': 'Done.'}

        self.model = model
        return self.send(**params)['turn_id']

    def look(self, *inputs, **params):
        turn = self.start(*(('look', arguments) for arguments in inputs), **params)
        self.finish()
        self.assertEqual(self.events(turn)[-1]['message']['status'], 'done')
        return self.results

    def wait_for_request(self):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if self.requests():
                return self.requests()[-1]
            if not self.server._chat_worker.is_alive():
                break
            time.sleep(.01)
        self.fail(f'No still request. Tool results: {self.results}')

    def pictures(self, result):
        self.assertFalse(result.get('isError'), result)
        return [base64.b64decode(item['data'], validate=True) for item in result['content'] if item['type'] == 'image']

    def assert_error(self, result, words):
        self.assertTrue(result.get('isError'), result)
        self.assertEqual([item['type'] for item in result['content']], ['text'])
        self.assertIn(words, result['content'][0]['text'])

    def screen(self, at=300):
        path = self.root / 'screen.mp4'
        path.write_bytes(b'screen')
        asset = self.asset(path)
        media_id = 'screen-in-bin'
        self.result('edits.apply', kind='media_add', entries=[asdict(MediaEntry(media_id, 'screencast', asset))])
        self.place(asset='screen', at=at, length=60)
        return media_id

    def test_returns_the_jpeg_and_cleans_it_up(self):
        data = self.red_jpeg()
        self.app(lambda request: self.respond(request, data))
        crop = [.5, 0, .5, .5]
        one, cropped = self.look({'times': [1]}, {'times': [2], 'crop': crop})
        for result in (one, cropped):
            self.assertEqual(self.pictures(result), [data])
            self.assertIn('[[picture @', result['content'][0]['text'])
        first, second = self.requests()
        self.assertEqual((first['kind'], first['time_s'], first['revision'], first['width']),
                         ('still', 1, self.revision(), 512))
        self.assertNotIn('crop', first)
        self.assertEqual((second['crop'], second['width']), (crop, 1280))
        for event in (first, second):
            path = Path(event['path'])
            self.assertEqual(path.parent, self.project / 'cache' / 'frames')
            self.assertFalse(path.exists())

    def test_accepts_four_times_and_refuses_bad_arguments(self):
        data = self.red_jpeg()
        self.app(lambda request: self.respond(request, data))
        good, *bad = self.look(*({'times': times} for times in
                                 ([1, 3, 2, 4], [1]*5, [], [True], [-1], [1e10], [float('nan')])),
                               {'times': [1], 'crop': [.5, 0, .6, .5]})
        self.assertEqual(self.pictures(good), [data]*4)
        self.assertEqual([request['time_s'] for request in self.requests()], [1, 3, 2, 4])
        for result in bad[:-1]:
            self.assert_error(result, 'times is a list of 1 to 4')
        self.assert_error(bad[-1], 'crop is')

    def test_timeout_leaves_engine_responsive_and_refunds_stills(self):
        with patch.object(chat, 'STILL_WAIT_S', 1):
            self.start(('look', {'times': [1]}))
            turn = self.server._chat
            request = self.wait_for_request()
            for method in ('chat.list', 'timeline.get'):
                start = time.monotonic()
                self.result(method)
                self.assertLess(time.monotonic() - start, .5)
            self.finish()
        self.assert_error(self.results[0], chat.NO_STILL)
        self.assertEqual(turn.stills, 0)
        self.assertEqual(self.result('chat.reply', id=request['id'], error='late'), {'accepted': False})

    def test_stop_ends_wait(self):
        turn = self.start(('look', {'times': [1]}))
        self.wait_for_request()
        time.sleep(.3)
        start = time.monotonic()
        self.assertEqual(self.result('chat.cancel'), {'cancelled': True})
        self.finish()
        self.assertLess(time.monotonic() - start, 2)
        self.assertEqual(self.events(turn)[-1]['message']['status'], 'cancelled')

    def test_reply_shape_and_unknown_ids(self):
        self.assertEqual(self.result('chat.reply', id='late', path='/no'), {'accepted': False})
        for args in ({'path': '/no'}, {'id': 'x'}, {'id': True, 'error': 'x'},
                     {'id': 'x', 'path': False}, {'id': 'x', 'path': '/no', 'error': 'no'}):
            self.assertEqual(self.refused('chat.reply', **args),
                             (INVALID_PARAMS, 'chat.reply takes id and either path or error'))

    def test_replies_are_matched_by_id(self):
        data = self.red_jpeg()

        def make_reply(event):
            self.assertEqual(self.result('chat.reply', id='someone-else', error='wrong turn'), {'accepted': False})
            return self.respond(event, data)

        self.app(make_reply)
        found, = self.look({'times': [1]})
        self.assertEqual(self.pictures(found), [data])

    def test_app_errors_and_wrong_paths_refund_the_whole_call(self):
        data = self.red_jpeg()

        def make_reply(event):
            if event['time_s'] == 1:
                return self.respond(event, data)
            if event['time_s'] == 2:
                return {'error': 'boom'}
            return {'path': str(self.root / 'other.jpg')}

        self.app(make_reply)
        self.start(('look', {'times': [1, 2]}), ('look', {'times': [1, 3]}))
        turn = self.server._chat
        self.finish()
        self.assert_error(self.results[0], chat.STILL_FAILED.format(error='boom'))
        self.assert_error(self.results[1], chat.STILL_FAILED.format(error='no picture'))
        self.assertEqual(turn.stills, 0)
        self.assertTrue(all(not Path(event['path']).exists() for event in self.requests()))

    def test_look_after_edit_uses_the_new_revision(self):
        self.add('long.mp4')
        clip = self.place()
        old = self.revision()
        data = self.red_jpeg()
        self.app(lambda request: self.respond(request, data))
        self.start(('timeline', {}), ('edit', {'summary': 'Move the clip.',
                                              'steps': [dict(do='move', clip_ids=[clip], to=230)]}),
                   ('look', {'times': [231]}))
        self.finish()
        self.assertFalse(self.results[1].get('isError'), self.results[1])
        request, = self.requests()
        self.assertEqual((request['revision'], self.revision()), (old+1, old+1))

    def test_switch_off_checks_media_ids_and_track_visibility(self):
        media_id = self.screen()
        self.result('media.enable', media_id=media_id, enabled=False)
        data = self.red_jpeg()
        self.app(lambda request: self.respond(request, data))
        denied, boundary, outside = self.look({'times': [1, 11]}, {'times': [10-1/30]}, {'times': [2]})
        self.assert_error(denied, 'screen.mp4, a screencast that is switched off')
        self.assert_error(boundary, 'screen.mp4, a screencast that is switched off')
        self.assertEqual(self.pictures(outside), [data])
        self.assertEqual([event['time_s'] for event in self.requests()], [2])
        self.assertEqual([event['summary'] for event in self.events() if event['type'] == 'tool'],
                         ['the timeline at 2.0'])
        self.assertEqual([tool['summary'] for tool in self.events()[-1]['message']['tools']],
                         ['the timeline at 2.0'])
        self.hand('track_settings', track_id='v2', visible=False)
        visible, = self.look({'times': [11]})
        self.assertEqual(self.pictures(visible), [data])

    def test_a_printed_clip_start_looks_at_the_top_clip_that_starts_there(self):
        self.add('long.mp4')
        self.place(at=5900, length=101)
        self.place(at=6001, length=601)
        data = self.red_jpeg()
        self.app(lambda request: self.respond(request, data))
        self.start(('timeline', {}), ('look', {'times': [200.0]}))
        self.finish()
        self.assertEqual(self.pictures(self.results[1]), [data])
        self.assertEqual([request['time_s'] for request in self.requests()], [6001 / 30])

    def test_a_printed_start_of_switched_off_footage_stays_blocked(self):
        self.result('media.enable', media_id=self.screen(at=6001), enabled=False)
        self.app(lambda request: self.respond(request, self.red_jpeg()))
        self.start(('timeline', {}), ('look', {'times': [200.0]}))
        self.finish()
        self.assert_error(self.results[1], 'screen.mp4, a screencast that is switched off')
        self.assertEqual(self.requests(), [])

    def test_switching_off_while_any_frame_renders_withholds_all_pictures(self):
        media_id = self.screen()
        data = self.red_jpeg()

        def make_reply(event):
            if event['time_s'] in (3, 11):
                self.result('media.enable', media_id=media_id, enabled=False)
            return self.respond(event, data)

        self.app(make_reply)
        for times in ([11], [10.5, 3]):
            self.result('media.enable', media_id=media_id, enabled=True)
            denied, = self.look({'times': times})
            self.assert_error(denied, 'screen.mp4, a screencast that is switched off')
        self.assertEqual(len(self.requests()), 3)
        self.assertTrue(all(not Path(event['path']).exists() for event in self.requests()))

    def test_a_hand_edit_during_the_render_withholds_the_picture(self):
        data = self.red_jpeg()

        def make_reply(event):
            self.hand('track_settings', track_id='v2', visible=False)
            return self.respond(event, data)

        self.app(make_reply)
        denied, = self.look({'times': [1]})
        self.assert_error(denied, chat.LOOK_MOVED)

    def test_text_only_codex_model_never_asks_for_a_picture(self):
        with patch.object(chat, 'takes_pictures', return_value=False):
            denied, = self.look({'times': [1]}, provider='codex', model='text-only')
        self.assert_error(denied, chat.NO_PICTURE_MODEL)
        self.assertEqual(self.requests(), [])

    def test_frames_and_look_share_the_still_limit(self):
        self.add('long.mp4')
        data = self.red_jpeg()
        self.app(lambda request: self.respond(request, data))
        block = {'type': 'image', 'data': base64.b64encode(data).decode(), 'mimeType': 'image/jpeg'}
        with patch.object(chat, 'inspect_frames', return_value={'content': [block]}):
            self.start(*(('frames', {'asset_id': 'long', 'start': 0, 'end': 10, 'count': count})
                         for count in (6, 6, 6, 4)),
                       ('look', {'times': [1, 2, 3]}), ('look', {'times': [1, 2]}), ('look', {'times': [1]}))
            self.finish()
        *frames, too_many, two, exhausted = self.results
        self.assertEqual(sum(len(self.pictures(result)) for result in frames), 22)
        self.assert_error(too_many, chat.STILLS_LEFT.format(left=2))
        self.assertEqual(self.pictures(two), [data]*2)
        self.assert_error(exhausted, chat.STILLS_USED)


if __name__ == '__main__':
    unittest.main()
