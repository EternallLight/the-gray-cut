import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from graycut import render as renderer
from graycut.cancel import Cancelled, CancelToken
from graycut.ingest import external_asset
from graycut.models import EditSegment


def ffmpeg(*args):
    subprocess.run(['ffmpeg', '-y', '-v', 'error', *map(str, args)], check=True)


class Trace(CancelToken):
    def __init__(self, original=False):
        super().__init__()
        self.original = original
        self.decoded = []
        self.commands = []

    def run(self, command, **kwargs):
        command = list(map(str, command))
        if '-filter_complex_script' in command:
            if self.original:
                for option in ('-copyts', '-start_at_zero', '-noaccurate_seek'):
                    while option in command:
                        command.remove(option)
                for option in ('-ss', '-t'):
                    while option in command:
                        index = command.index(option)
                        del command[index:index + 2]
            command[command.index('-v') + 1] = 'verbose'
        for index, value in enumerate(command):
            if value == 'h264_videotoolbox':
                command[index] = 'libx264'
            if value == '-b:v':
                command[index:index + 2] = ['-qp', '0']
        self.commands.append(command)
        with tempfile.TemporaryFile() as log:
            kwargs['stderr'] = log
            super().run(command, **kwargs)
            log.seek(0)
            text = log.read().decode()
        self.decoded.extend(map(int, re.findall(r'\(video\):.*?(\d+) frames decoded', text)))


def decoded(path, video):
    args = ['-map', '0:v:0', '-pix_fmt', 'yuv420p', '-f', 'rawvideo'] if video else [
        '-map', '0:a:0', '-c:a', 'pcm_s16le', '-f', 's16le']
    return subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path), *args, '-'],
                          capture_output=True, check=True).stdout


class RenderSeekTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory(prefix='graycut-seek-')
        cls.root = Path(cls.directory.name)
        cls.source = cls.root / 'fractional.mov'
        ffmpeg('-f', 'lavfi', '-i', 'testsrc2=s=96x64:r=30000/1001:d=35',
               '-f', 'lavfi', '-i', 'aevalsrc=0.3*sin(2*PI*(317*t+11*t*t)):s=48000:d=35',
               '-c:v', 'libx264', '-g', '90', '-c:a', 'pcm_s16le', cls.source)

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def segments(self, ranges):
        return [EditSegment('take', None, lo, hi, 0, 0, 1, kind='external', seg_id=str(i))
                for i, (lo, hi) in enumerate(ranges)]

    def compare(self, source, ranges, has_audio=True, normalized=False):
        segments = self.segments(ranges)
        audio = None
        if normalized:
            asset = external_asset(str(source))
            audio = renderer.normalized_audio(asset, 'external', self.root / 'audio')
        traces = []
        outputs = []
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            root = Path(directory)
            for original in (True, False):
                trace = Trace(original)
                paths = [root / f'{original}-{s.seg_id}.mov' for s in segments]
                renderer._cut_source(str(source), segments, lambda s: paths[int(s.seg_id)],
                                     30, 3, '1000k', (96, 64), True, has_audio, trace,
                                     audio_path=audio)
                outputs.append([(decoded(path, True), decoded(path, False)) for path in paths])
                traces.append(trace)
            for segment, old, new in zip(segments, *outputs):
                self.assertEqual(old[0], new[0], f'video: {source.name} {segment}')
                self.assertEqual(old[1], new[1], f'audio: {source.name} {segment}')
                lo, hi = renderer.snap(segment.source_in_s, segment.source_out_s, 30)
                self.assertEqual(len(new[0]), (hi - lo) * 96 * 64 * 3 // 2)
                self.assertEqual(len(new[1]), (hi - lo) * 1600 * 4)
        return traces

    def test_fractional_nonkeyframe_out_of_order_batches_preserve_content_and_skip_prefix(self):
        ranges = [(20 + i * 0.2, 20.1 + i * 0.2) for i in range(17)]
        ranges[0], ranges[12] = ranges[12], ranges[0]
        old, new = self.compare(self.source, ranges)
        commands = [command for command in new.commands if '-filter_complex_script' in command]
        self.assertEqual(len(commands), 2)
        self.assertLess(sum(new.decoded), sum(old.decoded) / 2)
        for command in commands:
            self.assertGreater(float(command[command.index('-ss') + 1]), 0)

    def test_beginning_end_short_absent_and_normalized_audio(self):
        self.compare(self.source, [(0, 0.1), (0.1, 0.37)])
        self.compare(self.source, [(34.5, 35.1)])
        silent = self.root / 'silent.mov'
        ffmpeg('-i', self.source, '-an', '-c:v', 'copy', silent)
        self.compare(silent, [(20.03, 20.4)], has_audio=False)
        short = self.root / 'short.mov'
        ffmpeg('-i', self.source, '-filter:a', 'atrim=end=1.5', '-c:v', 'copy',
               '-c:a', 'pcm_s16le', short)
        for normalized in (False, True):
            self.compare(short, [(20.03, 20.4)], normalized=normalized)
            self.compare(short, [(1.2, 1.9)], normalized=normalized)
        self.compare(self.source, [(20.03, 20.4)], normalized=True)
        sparse = self.root / 'sparse.mov'
        ffmpeg('-f', 'lavfi', '-i', 'testsrc2=s=96x64:r=1/5:d=35',
               '-c:v', 'libx264', '-g', '3', sparse)
        self.compare(sparse, [(22.03, 22.4)], has_audio=False)

    def test_nonzero_timestamps_rotation_and_resampled_normalized_audio(self):
        offset = self.root / 'offset.mov'
        ffmpeg('-i', self.source, '-c', 'copy', '-output_ts_offset', '4.713', offset)
        self.compare(offset, [(20.03, 20.4)])
        self.compare(offset, [(20.03, 20.4)], normalized=True)
        rotated = self.root / 'rotated.mov'
        ffmpeg('-display_rotation', '90', '-i', self.source, '-c', 'copy', rotated)
        self.compare(rotated, [(20.03, 20.4)])
        aac = self.root / 'aac.mov'
        ffmpeg('-i', self.source, '-c:v', 'copy', '-c:a', 'aac', '-ar', '44100', aac)
        self.compare(aac, [(20.03, 20.4)], normalized=True)

    def test_vfr_uses_actual_conform_and_render_path(self):
        source = self.root / 'vfr.mp4'
        ffmpeg('-f', 'lavfi', '-i', 'testsrc2=s=96x64:r=60:d=25',
               '-f', 'lavfi', '-i', 'sine=f=937:r=48000:d=25',
               '-vf', r'select=lt(mod(n\,5)\,3)', '-fps_mode:v', 'vfr',
               '-c:v', 'libx264', '-g', '90', '-c:a', 'aac', source)
        asset = external_asset(str(source))
        self.assertTrue(asset.is_vfr)
        segments = self.segments([(20.03, 20.4), (23.1, 23.3)])
        for segment in segments:
            segment.asset_id = asset.id
        outputs = []
        for original in (True, False):
            cache = self.root / f'vfr-{original}'
            output = cache / 'out.mp4'
            trace = Trace(original)
            result = renderer.render(segments, {asset.id: asset}, str(output), str(cache),
                                     log=lambda _: None, cancel=trace)
            self.assertEqual(result['vfr_conformed'], [asset.id])
            self.assertEqual(result['frame_delta'], 0)
            self.assertLessEqual(result['av_sync_seconds'], 1 / 30)
            outputs.append((decoded(output, True), decoded(output, False)))
        self.assertEqual(outputs[0], outputs[1])

    def test_unconformed_timestamp_gap_preserves_preceding_frame_through_render(self):
        for duration, last_missing in [(200, 19), (2000, 100)]:
            with self.subTest(duration=duration):
                source = self.root / f'gap-{duration}.mov'
                ffmpeg('-f', 'lavfi', '-i', f'testsrc2=s=96x64:r=1:d={duration}',
                       '-vf', f'select=not(between(n\\,15\\,{last_missing}))', '-fps_mode:v', 'vfr',
                       '-c:v', 'libx264', '-g', '3', source)
                asset = external_asset(str(source))
                self.assertFalse(asset.is_vfr)
                segment = self.segments([(16.03, 16.4)])[0]
                segment.asset_id = asset.id
                outputs = []
                for original in (True, False):
                    cache = self.root / f'gap-{duration}-{original}'
                    output = cache / 'out.mp4'
                    result = renderer.render([segment], {asset.id: asset}, str(output), str(cache),
                                             log=lambda _: None, cancel=Trace(original))
                    self.assertEqual(result['rendered_frames'], 11)
                    self.assertLessEqual(result['av_sync_seconds'], 1 / 30)
                    outputs.append((decoded(output, True), decoded(output, False)))
                self.assertEqual(outputs[0], outputs[1])

    def test_negative_transport_stream_with_mov_extension_uses_original_render_path(self):
        source = self.root / 'transport.mov'
        ffmpeg('-i', self.source, '-c:v', 'copy', '-c:a', 'aac',
               '-output_ts_offset', '-4.713', '-avoid_negative_ts', 'disabled',
               '-muxdelay', '0', '-f', 'mpegts', source)
        asset = external_asset(str(source))
        segment = self.segments([(20.03, 20.4)])[0]
        segment.asset_id = asset.id
        outputs = []
        for original in (True, False):
            cache = self.root / f'transport-{original}'
            output = cache / 'out.mp4'
            trace = Trace(original)
            result = renderer.render([segment], {asset.id: asset}, str(output), str(cache),
                                     log=lambda _: None, cancel=trace)
            self.assertEqual(result['rendered_frames'], 11)
            self.assertTrue(all('-ss' not in command for command in trace.commands))
            outputs.append((decoded(output, True), decoded(output, False)))
        self.assertEqual(outputs[0], outputs[1])

    def test_optional_format_probe_failure_falls_back_but_cancel_propagates(self):
        segment = self.segments([(20.03, 20.4)])[0]
        for error in (subprocess.CalledProcessError(1, ['ffprobe']), Cancelled()):
            with self.subTest(error=type(error)), patch.object(renderer, '_cut_chunk') as cut:
                token = CancelToken()
                with patch.object(token, 'run', side_effect=error):
                    args = (str(self.source), [segment], lambda _: self.root / 'unused.mov',
                            30, 3, '1000k', (96, 64), True, True, token)
                    if isinstance(error, Cancelled):
                        with self.assertRaises(Cancelled):
                            renderer._cut_source(*args)
                        cut.assert_not_called()
                    else:
                        renderer._cut_source(*args)
                        self.assertFalse(cut.call_args.args[-1])


if __name__ == '__main__':
    unittest.main()
