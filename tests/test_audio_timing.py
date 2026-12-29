import array
import hashlib
import io
import json
import shutil
import sys
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from graycut import ai_media, asr, broll_media, cli, ingest, render, waveform
from graycut.cancel import CancelToken
from graycut.models import EditSegment
from graycut.server import serialize_timeline


def ffmpeg(*args):
    subprocess.run(['ffmpeg', '-y', '-v', 'error', *map(str, args)], check=True)


def peak(path, start, end):
    with wave.open(str(path)) as audio:
        audio.setpos(round(start * audio.getframerate()))
        samples = array.array('h', audio.readframes(round((end - start) * audio.getframerate())))
    return max(map(abs, samples), default=0)


class SoftwareToken(CancelToken):
    def run(self, command, **kwargs):
        return super().run(['libx264' if value == 'h264_videotoolbox' else value
                            for value in command], **kwargs)


class AudioTimingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='graycut-audio-timing-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / 'delayed.mov'
        ffmpeg('-f', 'lavfi', '-i', "color=red:s=96x64:r=30:d=4,drawbox=c=blue:t=fill:enable='gte(t,2)'",
               '-itsoffset', '1', '-f', 'lavfi', '-i', 'sine=f=440:r=48000:d=3',
               '-c:v', 'libx264', '-c:a', 'pcm_s16le', self.source)

    def assert_delayed(self, path):
        self.assertEqual(peak(path, 0, .5), 0, f'{path} lost leading silence')
        self.assertGreater(peak(path, 1.25, 1.5), 1000, f'{path} lost later tone')

    def test_analysis_preview_waveform_and_render_share_source_zero(self):
        common = self.root / 'common.mov'
        ffmpeg('-i', self.source, '-c', 'copy', '-output_ts_offset', '4.713', common)
        negative = self.root / 'negative.ts'
        ffmpeg('-i', self.source, '-c:v', 'copy', '-c:a', 'aac', '-output_ts_offset', '-4.713',
               '-avoid_negative_ts', 'disabled', '-muxdelay', '0', '-f', 'mpegts', negative)
        for source in (self.source, common, negative):
            with self.subTest(source=source.name):
                cache = self.root / source.stem
                asset = ingest.ingest([str(source)], cache)[0]
                self.assert_delayed(asset.wav_path)
                silent, step = ai_media._energy(asset, 0, .5, CancelToken())
                self.assertEqual(silent.shape, (50, asset.audio_channels))
                self.assertEqual(float(silent.max()), 0)
                self.assertEqual(step, .01)
                later, _ = ai_media._energy(asset, 1.25, 1.5, CancelToken())
                self.assertEqual(later.shape, (25, asset.audio_channels))
                self.assertGreater(float(later.min()), .05)
                crossing, _ = ai_media._energy(asset, .5, 1.5, CancelToken())
                self.assertEqual(float(crossing[:40].max()), 0)
                self.assertGreater(float(crossing[75:].min()), .05)
                for kind in ('source', 'speech', 'external'):
                    self.assert_delayed(render.normalized_audio(asset, kind, cache))
                for target in (asset, ingest.external_asset(str(source))):
                    peaks = waveform.peaks_for_asset(target, cache / target.id)['peaks']
                    self.assertEqual(peaks[:10], [0] * 10)
                    self.assertGreater(min(peaks[25:30]), .5)
                segment = EditSegment(asset.id, None, 0, 2, 0, 0, 1, kind='external')
                output = cache / 'rendered.mp4'
                render.render([segment], {asset.id: asset}, str(output), str(cache),
                              cancel=SoftwareToken(), log=lambda _: None)
                decoded = cache / 'rendered.wav'
                ffmpeg('-i', output, '-vn', '-c:a', 'pcm_s16le', decoded)
                self.assert_delayed(decoded)

    def test_audio_before_video_and_common_offsets_do_not_add_a_false_delay(self):
        source = self.root / 'audio-first.mov'
        ffmpeg('-itsoffset', '1', '-f', 'lavfi', '-i', 'color=red:s=96x64:r=30:d=3',
               '-f', 'lavfi', '-i', 'sine=f=440:r=48000:d=3',
               '-c:v', 'libx264', '-c:a', 'pcm_s16le', source)
        common = self.root / 'audio-first-common.mov'
        ffmpeg('-i', source, '-c', 'copy', '-output_ts_offset', '4.713', common)
        for path in (source, common):
            asset = ingest.ingest([str(path)], self.root / path.stem)[0]
            self.assertEqual(Path(asset.wav_path).name, f'{asset.sha256}.16k.wav')
            self.assertGreater(peak(asset.wav_path, 0, .5), 1000)
            proxy = render.normalized_audio(asset, 'external', self.root / path.stem)
            self.assertGreater(peak(proxy, 0, .5), 1000)
            self.assertEqual(peak(proxy, 3.25, 3.5), 0)
            self.assertGreater(min(waveform.decode_peaks(str(path))[:10]), .5)

    def test_old_audio_and_transcript_caches_are_not_reused(self):
        cache = self.root / 'cache'
        sha = ingest._sha256(self.source)
        legacy = cache / 'audio' / f'{sha}.16k.wav'
        legacy.parent.mkdir(parents=True)
        ffmpeg('-i', self.source, '-vn', '-ac', '1', '-ar', '16000', legacy)
        asset = ingest.ingest([str(self.source)], cache)[0]
        self.assertNotEqual(Path(asset.wav_path), legacy)
        self.assert_delayed(asset.wav_path)
        frames = 240000
        policy = render.audio_filter('external')
        old_key = hashlib.sha256(f'{sha}:{policy}:{frames}:pcm_s16le'.encode()).hexdigest()
        old_preview = cache / 'preview-audio' / f'{old_key}.wav'
        old_preview.parent.mkdir()
        ffmpeg('-i', self.source, '-vn', '-af', f'{policy},apad,atrim=end_sample={frames}',
               '-c:a', 'pcm_s16le', old_preview)
        preview = render.normalized_audio(asset, 'external', cache)
        self.assertNotEqual(Path(preview), old_preview)
        self.assert_delayed(preview)
        segment = EditSegment(asset.id, None, 0, 2, 0, 0, 1, kind='external')
        old_tag = hashlib.sha1(f'96x64:30:48000-stereo-pcm16:12000k:(3, 3):{policy}'.encode()).hexdigest()[:8]
        old_clip = f'seg_{sha[:12]}_0_60_{old_tag}.mov'
        self.assertNotEqual(render._clip_key(asset, segment, 30, 96, 64, '12000k', 3), old_clip)
        old_waveform = cache / 'waveform' / f'{sha[:16]}.json'
        old_waveform.parent.mkdir()
        old_waveform.write_text(json.dumps({'rate': 20, 'peaks': [1] * 80}))
        asset.wav_path = str(legacy)
        self.assertEqual(waveform.peaks_for_asset(asset, cache)['peaks'][:10], [0] * 10)
        old_asr = cache / 'asr' / f'{sha[:16]}.json'
        self.assertNotEqual(asr.asr_cache_path(cache, sha, audio_timing='source-v3'), old_asr)
        self.assertEqual(asr.asr_cache_path(cache, sha), old_asr)
        entry = broll_media.MediaEntry('screen', 'screencast', ingest.external_asset(str(self.source)))
        identity = {'sha256': sha, 'engine': 'local', 'model': asr.TURBO}
        key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        root = self.root / 'cache' / 'screencasts' / key
        root.mkdir(parents=True)
        (root / 'transcript.json').write_text(json.dumps({
            'identity': identity, 'readiness': 'ready', 'words': [], 'regions': []}))
        self.assertEqual(broll_media.screencast_status(str(self.root), entry, 'local', None)['readiness'], 'pending')
        captured = []

        def transcribe(*args, **kwargs):
            captured.append(args[1])
            self.assert_delayed(args[1])
            return [], []

        with patch.object(asr, 'transcribe', side_effect=transcribe):
            result = broll_media.prepare_screencast(str(self.root), entry, 'local', None,
                                                   CancelToken(), lambda _: None)
        self.assertEqual(result['readiness'], 'ready')
        self.assertEqual(len(captured), 1)

    def test_transcription_and_qa_ignore_old_shifted_words(self):
        asset = ingest.ingest([str(self.source)], self.root / 'cache')[0]
        raw = {'segments': [{'words': [{'word': 'later', 'start': 1.25, 'end': 1.5, 'probability': .9}]}]}
        for engine in ('local', 'elevenlabs'):
            path = asr.asr_cache_path(self.root / 'cache', asset.sha256, engine)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({'segments': [], '_regions': []}))
            with patch('graycut.pipeline.build_segments') as build, \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code = cli.main(['qa', '--script', 'unused', '--inputs', str(self.source),
                                 '--mp4', 'unused', '--project', str(self.root), '--engine', engine])
            self.assertEqual(code, 2)
            build.assert_not_called()
        with patch.object(asr, '_raw_transcribe', return_value=raw) as transcribe, \
                patch.object(asr, 'speech_regions', return_value=[[1.25, 1.5]]):
            words, _ = asr.transcribe(asset.id, asset.wav_path, asset.sha256, '', self.root / 'cache')
        self.assertEqual([word.start for word in words], [1.25])
        transcribe.assert_called_once()
        self.assert_delayed(transcribe.call_args.args[0])

    def test_on_time_middle_gap_keeps_existing_samples_and_cached_words(self):
        source = self.root / 'middle-gap.mkv'
        ffmpeg('-f', 'lavfi', '-i', 'color=red:s=96x64:r=30:d=5',
               '-f', 'lavfi', '-i', r'aevalsrc=if(lt(t\,3)\,0.3\,0.1)*sin(2*PI*440*t):s=48000:d=4',
               '-af', r'asetpts=PTS+gte(T\,2)/TB', '-c:v', 'libx264', '-c:a', 'pcm_s16le', source)
        legacy = self.root / 'legacy-gap.wav'
        ffmpeg('-i', source, '-vn', '-ac', '1', '-ar', '16000', '-c:a', 'pcm_s16le', legacy)
        cache = self.root / 'middle-cache'
        asset = ingest.ingest([str(source)], cache)[0]
        self.assertEqual(Path(asset.wav_path).name, f'{asset.sha256}.16k.wav')
        with wave.open(str(legacy)) as old, wave.open(asset.wav_path) as current:
            self.assertEqual(current.getnframes(), 64000)
            self.assertEqual(current.readframes(64000), old.readframes(64000))
        preview = render.normalized_audio(asset, 'external', cache)
        self.assertGreater(peak(preview, 2.25, 2.75), 1000)
        peaks = waveform.decode_peaks(str(source))
        self.assertEqual(len(peaks), 80)
        self.assertGreater(min(peaks[45:55]), .5)
        energy, _ = ai_media._energy(asset, 3.25, 3.75, CancelToken())
        self.assertEqual(energy.shape, (50, 1))
        self.assertGreater(float(energy.min()), .15)
        raw = {'segments': [{'words': [{'word': 'cached', 'start': 2.5, 'end': 2.75, 'probability': .9}]}],
               '_regions': [[0, 4]]}
        path = asr.asr_cache_path(cache, asset.sha256)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(raw))
        saved = path.read_bytes()
        with patch.object(asr, '_raw_transcribe', side_effect=AssertionError('must reuse cached words')), \
                patch.object(asr, 'speech_regions', side_effect=AssertionError('must reuse cached regions')):
            words, _ = asr.transcribe(asset.id, asset.wav_path, asset.sha256, '', cache)
        self.assertEqual([word.start for word in words], [2.5])
        self.assertEqual(path.read_bytes(), saved)

    @unittest.skipUnless(sys.platform == 'darwin' and shutil.which('swift'), 'Native checks require macOS and Swift')
    def test_native_preview_keeps_leading_silence_and_later_tone(self):
        subprocess.run(['swift', 'build', '--package-path', 'app'], check=True)
        common = self.root / 'native-common.mov'
        ffmpeg('-i', self.source, '-c', 'copy', '-output_ts_offset', '4.713', common)
        negative = self.root / 'native-negative.mov'
        ffmpeg('-i', self.source, '-c', 'copy', '-output_ts_offset', '-0.5',
               '-avoid_negative_ts', 'disabled', negative)
        gap = self.root / 'native-video-gap.mov'
        ffmpeg('-itsoffset', '1', '-i', self.source, '-f', 'lavfi', '-i', 'sine=f=440:r=48000:d=3',
               '-map', '0:v:0', '-map', '1:a:0', '-c:v', 'copy', '-c:a', 'pcm_s16le', gap)
        for source in (self.source, common, negative, gap):
            with self.subTest(source=source.name):
                asset = ingest.ingest([str(source)], self.root / 'cache')[0]
                start = 1 if source == gap else 0
                segment = EditSegment(asset.id, None, start, start + 3, 0, 0, 1, kind='external')
                timeline = {**serialize_timeline([segment], {asset.id: asset}), 'audio_paths': {
                    asset.id: {'external': render.normalized_audio(asset, 'external', self.root / 'cache')}}}
                manifest = self.root / f'{source.stem}.json'
                manifest.write_text(json.dumps(timeline))
                subprocess.run(['app/.build/debug/thegraycut', '--source-time-selfcheck', str(manifest)],
                               check=True, timeout=60)


if __name__ == '__main__':
    unittest.main()
