import base64
import json
import subprocess
import sys
import threading
import unittest
from dataclasses import replace
from unittest.mock import patch

from graycut import chat
from graycut.broll_run import load_settings, save_settings
from test_chat import ChatCase


class FramesTests(ChatCase):
    def asset(self, path, timebase=30):
        asset = super().asset(path, timebase)
        return replace(asset, width=0, height=0) if asset.id == 'voice' else asset

    def setUp(self):
        super().setUp()
        self.add('long.mp4')

    def frames(self, *inputs, **params):
        results = []

        def model(prompt, call, options):
            for arguments in inputs:
                results.append(call('frames', {'asset_id': 'long', **arguments}))
            return {'text': 'Done.'}

        self.assertEqual(self.ask(reply=model, **params)['status'], 'done')
        return results

    @staticmethod
    def still(asset, start, end, directory, cancel, **options):
        return {'content': [{'type': 'text', 'text': f'Source {asset.id}, {start} seconds'},
                            {'type': 'image', 'mimeType': 'image/jpeg', 'data': 'A' * 240}]}

    def pictures(self, result):
        self.assertFalse(result.get('isError'), result)
        return [item for item in result['content'] if item['type'] == 'image']

    def refuses_frames(self, result, text):
        self.assertTrue(result['isError'])
        self.assertIn(text, result['content'][0]['text'])

    def test_a_real_jpeg_is_returned_and_cached(self):
        path = self.root / 'screen.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=1280x720:r=10',
                        '-t', '4', str(path)], check=True)
        self.server.m_media_add({'paths': [str(path)]})
        result, = self.frames({'asset_id': 'screen', 'time': 2})
        picture, = self.pictures(result)
        self.assertEqual(picture['mimeType'], 'image/jpeg')
        data = base64.b64decode(picture['data'], validate=True)
        width = subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'stream=width',
                                         '-of', 'csv=p=0', '-i', 'pipe:0'], input=data)
        self.assertEqual(int(width), 512)
        cached, = (self.project / 'cache' / 'frames').glob('*.jpg')
        self.assertEqual(cached.read_bytes(), data)
        self.assertIn('screen.mp4', result['content'][0]['text'])
        self.assertIn('[[picture screen', result['content'][0]['text'])
        result, = self.frames({'asset_id': 'screen', 'time': 2, 'crop': [0.5, 0, 0.5, 0.5],
                               'boxes': [[0.6, 0.1, 0.2, 0.1]]})
        cropped, = self.pictures(result)
        data = base64.b64decode(cropped['data'], validate=True)
        width = subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'stream=width',
                                         '-of', 'csv=p=0', '-i', 'pipe:0'], input=data)
        self.assertEqual(int(width), 640)

    def test_stretch_times_and_count_validation(self):
        with patch('graycut.chat.inspect_frames', side_effect=self.still) as inspect:
            three, single, default = self.frames({'start': 10, 'end': 20, 'count': 3},
                                                 {'start': 30, 'end': 60, 'count': 1},
                                                 {'start': 30, 'end': 60})
            self.assertEqual([len(self.pictures(result)) for result in (three, single, default)], [3, 1, 4])
            self.assertEqual([call.args[1:3] for call in inspect.call_args_list],
                             [(t, t) for t in (10, 15, 20, 30, 30, 40, 50, 60)])
            for call in inspect.call_args_list:
                self.assertEqual(call.kwargs['uncropped_width'], 512)
                self.assertEqual(call.kwargs['cache'], self.project / 'cache')
                self.assertNotEqual(call.args[3], str(call.kwargs['cache']))
            inspect.reset_mock()
            too_many, time_count, boolean_count = self.frames(
                {'start': 10, 'end': 20, 'count': 7}, {'time': 2, 'count': 2}, {'start': 10, 'end': 20, 'count': True})
            self.refuses_frames(too_many, 'count is 1 to 6')
            self.refuses_frames(time_count, 'count is 1 with time')
            self.refuses_frames(boolean_count, 'count is 1 to 6')
            inspect.assert_not_called()

    def test_crop_and_boxes(self):
        crop, boxes = [0.5, 0, 0.5, 0.5], [[0.6, 0.1, 0.2, 0.1]]
        with patch('graycut.chat.inspect_frames', side_effect=self.still) as inspect:
            result, = self.frames({'time': 2, 'crop': crop, 'boxes': boxes})
            self.pictures(result)
            self.assertEqual((inspect.call_args.kwargs['crop'], inspect.call_args.kwargs['boxes']), (crop, boxes))
            inspect.reset_mock()
            invalid = ([[0.9, 0, 0.2, 0.1]], [[0, 0, 0, 0.1]], boxes * 5,
                       [['a', 0, 0.1, 0.1]], [[float('nan'), 0, 0.1, 0.1]])
            for result in self.frames(*({'time': 2, 'boxes': value} for value in invalid)):
                self.refuses_frames(result, 'boxes is a list')
            inspect.assert_not_called()

    def test_refusals_never_decode_a_frame(self):
        screen, _, _ = self.add('screen.mp4', 'voice.mp4', 'missing.mp4')
        (self.root / 'missing.mp4').unlink()
        project = str(self.project)
        save_settings(project, {**load_settings(project), 'screencasts_off': [screen.id]})
        cases = [
            ({'asset_id': '/etc/passwd', 'time': 2}, chat.UNKNOWN_FILE),
            ({'asset_id': 'screen', 'time': 2}, chat.SWITCHED_OFF),
            ({'asset_id': 'voice', 'time': 2}, chat.NO_PICTURE),
            ({'asset_id': 'missing', 'time': 2}, chat.FILE_MISSING),
            ({'time': 1201}, 'time is a source second'),
            ({'time': 1, 'start': 0}, 'give time, or start and end'),
            ({'start': 1}, 'give time, or start and end'),
            ({'start': 2, 'end': 2}, 'end must be after start'),
        ]
        with patch('graycut.chat.inspect_frames', side_effect=self.still) as inspect:
            for result, (_, words) in zip(self.frames(*(args for args, _ in cases)), cases, strict=True):
                self.refuses_frames(result, words)
            inspect.assert_not_called()

    def test_activity_distinguishes_refused_frames_from_returned_stills(self):
        screen, = self.add('screen.mp4')
        project = str(self.project)
        save_settings(project, {**load_settings(project), 'screencasts_off': [screen.id]})
        with patch('graycut.chat.inspect_frames', side_effect=self.still):
            refused, returned = self.frames({'asset_id': 'screen', 'time': 10}, {'time': 40})
        self.refuses_frames(refused, chat.SWITCHED_OFF)
        self.assertEqual(len(self.pictures(returned)), 1)
        events = self.events()
        self.assertEqual([event['failed'] for event in events if event['type'] == 'tool'], [True, False])
        tools = events[-1]['message']['tools']
        self.assertEqual([tool['failed'] for tool in tools], [True, False])

    def test_changed_source_cannot_poison_the_frame_cache(self):
        path = self.root / 'long.mp4'

        def replace_source(*args, **options):
            path.write_bytes(b'a replacement with a different size')
            return self.still(*args, **options)

        with patch('graycut.chat.inspect_frames', side_effect=replace_source) as inspect:
            during, before = self.frames({'time': 2}, {'time': 2})
        self.refuses_frames(during, chat.SOURCE_CHANGED)
        self.refuses_frames(before, chat.SOURCE_CHANGED)
        inspect.assert_called_once()

    def test_replaced_asset_id_during_extraction_withholds_the_picture(self):
        self.add('screen.mp4')

        def inspect(*args, **options):
            (self.root / 'screen.mp4').write_bytes(b'a replacement recording')
            return self.still(*args, **options)

        with patch('graycut.chat.inspect_frames', side_effect=inspect):
            result, = self.frames({'asset_id': 'screen', 'time': 2})
        self.refuses_frames(result, chat.SOURCE_CHANGED)

    def test_stop_and_deadline_interrupt_inflight_extraction(self):
        entered = threading.Event()

        def inspect(asset, start, end, directory, cancel, **options):
            entered.set()
            cancel.run([sys.executable, '-c', 'import time; time.sleep(3)'])
            self.fail('The extraction outlasted cancellation')

        def model(prompt, call, options):
            call('frames', {'asset_id': 'long', 'time': 2})
            return {'text': 'Done.'}

        with patch('graycut.chat.inspect_frames', side_effect=inspect):
            self.model = model
            stopped = self.send()
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.result('chat.cancel'), {'cancelled': True})
            finally:
                self.finish()
            self.assertEqual(self.events(stopped['turn_id'])[-1]['message']['status'], 'cancelled')
        entered.clear()
        with (patch.object(chat, 'TIMEOUT_S', 0.5), patch('graycut.chat.inspect_frames', side_effect=inspect)):
            answer = self.ask(reply=model)
        self.assertTrue(entered.is_set())
        self.assertEqual(answer['status'], 'failed')
        self.assertEqual(answer['error']['kind'], 'timeout')

    def test_still_limit_resets_per_answer_and_refuses_whole_calls(self):
        six = {'start': 0, 'end': 10, 'count': 6}
        with patch('graycut.chat.inspect_frames', side_effect=self.still) as inspect:
            for _ in range(2):
                *full, extra = self.frames(*([six] * 4), {'time': 1})
                self.assertEqual([len(self.pictures(result)) for result in full], [6] * 4)
                self.refuses_frames(extra, chat.STILLS_USED)
                self.assertEqual(inspect.call_count, 24)
                inspect.reset_mock()
            *partial, extra, last = self.frames(*([six] * 3), {**six, 'count': 4}, six, {**six, 'count': 2})
            self.assertEqual([len(self.pictures(result)) for result in partial], [6, 6, 6, 4])
            self.refuses_frames(extra, chat.STILLS_LEFT.format(left=2))
            self.assertEqual(len(self.pictures(last)), 2)
            self.assertEqual(inspect.call_count, 24)

    def test_a_failed_extraction_returns_its_stills(self):
        six = {'start': 0, 'end': 10, 'count': 6}
        first = True

        def inspect(*args, **options):
            nonlocal first
            if first:
                first = False
                raise RuntimeError('Could not extract frames: x')
            return self.still(*args, **options)

        with patch('graycut.chat.inspect_frames', side_effect=inspect):
            failed, *full = self.frames(*([six] * 5))
        self.refuses_frames(failed, chat.STILLS_FAILED)
        self.assertEqual([len(self.pictures(result)) for result in full], [6] * 4)

    def test_picture_support_is_checked_once_per_codex_answer(self):
        args = {'time': 2}
        codex = {'provider': 'codex', 'model': 'chosen'}
        with (patch('graycut.chat.takes_pictures', return_value=False) as supports,
              patch('graycut.chat.inspect_frames', side_effect=self.still) as inspect):
            for result in self.frames(args, args, **codex):
                self.refuses_frames(result, chat.NO_PICTURE_MODEL)
            supports.assert_called_once()
            self.assertEqual(supports.call_args.args[:2], ('codex', 'chosen'))
            inspect.assert_not_called()
            supports.return_value = True
            result, = self.frames(args, **codex)
            self.assertEqual(len(self.pictures(result)), 1)
            self.assertEqual(supports.call_count, 2)
            supports.reset_mock()
            result, = self.frames(args)
            self.assertEqual(len(self.pictures(result)), 1)
            supports.assert_not_called()

    def test_a_timeline_edit_can_finish_during_extraction(self):
        self.furnished()
        entered, release, order, results = threading.Event(), threading.Event(), [], []

        def inspect(*args, **options):
            entered.set()
            release.wait(5)
            order.append('look-up')
            return self.still(*args, **options)

        def model(prompt, call, options):
            results.append(call('frames', {'asset_id': 'screen', 'time': 2}))
            return {'text': 'Done.'}

        self.model = model
        with patch('graycut.chat.inspect_frames', side_effect=inspect):
            self.send()
            try:
                self.assertTrue(entered.wait(5))
                self.result('edits.apply', kind='timeline_edit', action='move', clip_id='overlay:overlay', start_frame=90)
                order.append('edit')
            finally:
                release.set()
                self.finish()
        self.assertEqual(order, ['edit', 'look-up'])
        self.assertEqual(len(self.pictures(results[0])), 1)

    def test_switching_off_during_extraction_withholds_the_picture(self):
        screen, = self.add('screen.mp4')

        def inspect(*args, **options):
            self.result('media.enable', media_id=screen.id, enabled=False)
            return self.still(*args, **options)

        with patch('graycut.chat.inspect_frames', side_effect=inspect):
            result, = self.frames({'asset_id': 'screen', 'time': 2})
        self.refuses_frames(result, chat.SWITCHED_OFF)
        self.assertEqual([block['type'] for block in result['content']], ['text'])

    def test_streamed_markers_are_kept_as_text(self):
        tail = 'screen 2.0]]\n[[picture screen 3.0]]\n[[picture @12.0]]'
        words = 'Here.\n[[picture ' + tail

        def model(prompt, call, options):
            for text in ('Here.\n[[picture ', tail):
                options['event']({'type': 'delta', 'text': text})
            return {'text': words}

        answer = self.ask(reply=model)
        deltas = [item['text'] for item in self.events() if item['type'] == 'delta']
        self.assertEqual(''.join(deltas), words)
        self.assertTrue(all(text.count('[[picture') == text.count(']]') for text in deltas))
        self.assertEqual(answer['parts'], [{'text': words}])
        self.assertEqual(self.stored()[-1]['parts'], answer['parts'])
        self.assertEqual(json.loads(self.history.read_text())['schema_version'], chat.VERSION)

    def test_a_long_asset_id_does_not_split_a_streamed_marker(self):
        first = '[[picture ' + 'a' * 220
        tail = ' 2.0]]'

        def model(prompt, call, options):
            for text in (first, tail):
                options['event']({'type': 'delta', 'text': text})
            return {'text': first + tail}

        self.ask(reply=model)
        self.assertEqual([item['text'] for item in self.events() if item['type'] == 'delta'], [first + tail])

    def test_replay_keeps_only_the_tool_summary(self):
        self.add('screen.mp4')
        with patch('graycut.chat.inspect_frames', side_effect=self.still):
            result, = self.frames({'asset_id': 'screen', 'time': 2})
        self.assertEqual(len(self.pictures(result)), 1)
        self.assertEqual(self.stored()[-1]['tools'], [{'name': 'frames', 'summary': 'screen.mp4 at 2.0', 'failed': False}])
        self.ask('And then?')
        self.assertNotIn('data:', self.prompts[-1])
        self.assertNotRegex(self.prompts[-1], r'[A-Za-z0-9+/]{201,}')


if __name__ == '__main__':
    unittest.main()
