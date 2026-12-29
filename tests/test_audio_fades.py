from dataclasses import replace
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import wave

import numpy as np

from graycut.ingest import ingest
from graycut.models import EditSegment
from graycut.render import audio_fades, normalized_audio, render
from graycut.server import serialize_timeline


class AudioFadeTests(unittest.TestCase):
    @unittest.skipUnless(Path('app/.build/debug/thegraycut').exists(), 'Build the native app to check preview audio')
    def test_native_preview_matches_render_and_preserves_channel_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'stereo.mov'
            subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i', 'color=size=320x240:rate=30:duration=6',
                            '-f', 'lavfi', '-i', "aevalsrc='if(lt(t,4),0.3*sin(2*PI*440*t),0)|if(lt(t,4),-0.3*sin(2*PI*440*t),0.3*sin(2*PI*880*t))':s=48000:d=6",
                            '-c:v', 'libx264', '-c:a', 'pcm_s16le', str(source)], check=True)
            asset = ingest([str(source)], root / 'cache')[0]
            assets = {kind: replace(asset, id=kind, is_external=kind == 'external') for kind in ('source', 'speech', 'external')}
            first = EditSegment('source', None, 0.1, 1, 0, 0, 1, seg_id='a', kind='source', quiet_in_s=0.1)
            second = replace(first, source_in_s=1, source_out_s=1.9, seg_id='b', quiet_in_s=None, quiet_out_s=1.9)
            segments = [first, second,
                        EditSegment('speech', 0, 2, 4, 0, 0, 1, seg_id='c'),
                        EditSegment('external', None, 4, 6, 0, 0, 1, seg_id='d', kind='external')]
            paths = {kind: {kind: normalized_audio(value, kind, root / 'cache')} for kind, value in assets.items()}
            proxy = Path(paths['source']['source'])
            with wave.open(str(proxy), 'rb') as audio:
                samples = np.frombuffer(audio.readframes(48000), dtype='<i2').reshape(-1, 2)
            self.assertGreater(np.std(samples[:, 0]), 5000)
            self.assertLess(np.corrcoef(samples.T)[0, 1], -0.999)
            proxy.write_bytes(proxy.read_bytes()[:100])
            normalized_audio(assets['source'], 'source', root / 'cache')
            self.assertGreater(proxy.stat().st_size, 100000)
            timeline = {**serialize_timeline(segments, assets), 'audio_paths': paths}
            (root / 'timeline.json').write_text(json.dumps(timeline))
            subprocess.run(['app/.build/debug/thegraycut', '--preview-audio', str(root / 'timeline.json'), str(root / 'preview.pcm')], check=True)
            render(segments, assets, str(root / 'render.mp4'), str(root / 'cache'), log=lambda _: None)
            subprocess.run(['ffmpeg', '-y', '-v', 'error', '-i', str(root / 'render.mp4'), '-f', 's16le',
                            '-ac', '2', '-ar', '48000', str(root / 'render.pcm')], check=True)
            preview = np.fromfile(root / 'preview.pcm', dtype='<i2').reshape(-1, 2).astype(float) / 32768
            rendered = np.fromfile(root / 'render.pcm', dtype='<i2').reshape(-1, 2).astype(float) / 32768
            self.assertEqual(len(preview), round(5.8 * 48000))
            self.assertLessEqual(abs(len(rendered) - len(preview)), 2048)
            n = min(len(preview), len(rendered))
            self.assertLess(np.sqrt(np.mean((preview[:n] - rendered[:n]) ** 2)), 0.012)
            self.assertGreater(np.std(preview[24000:48000, 0]), 0.2)
            self.assertLess(np.max(np.abs(preview[round(2.1 * 48000):])), 0.0001)
            self.assertLess(np.std(preview[:2400, 0]), np.std(preview[24000:26400, 0]) / 2)

    def test_continuous_seams_quiet_evidence_and_manual_trims(self):
        first = EditSegment('take', None, 0, 1, 0, 0, 1, kind='source',
                            quiet_in_s=0, quiet_out_s=1)
        second = replace(first, source_in_s=1, source_out_s=2, quiet_in_s=1, quiet_out_s=2)
        self.assertEqual(audio_fades([first, second]), [(3, 0), (0, 3)])
        trimmed = replace(first, source_in_s=0.2)
        self.assertEqual(audio_fades([trimmed]), [(0, 3)])
        self.assertEqual(audio_fades([first], fade_frames=10), [(3, 3)])
        self.assertEqual(audio_fades([first], fade_frames=0), [(0, 0)])
        self.assertEqual(audio_fades([replace(first, quiet_out_s=None)]), [(3, 0)])
        self.assertEqual(audio_fades([replace(first, kind='speech'),
                                     replace(second, kind='speech')]), [(3, 0), (0, 3)])


if __name__ == '__main__':
    unittest.main()
