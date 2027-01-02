import array
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent / 'src'))

from graycut import convert  # noqa: E402
from graycut.cancel import CancelToken, Cancelled  # noqa: E402

NUMBERED = "color=black:s=128x72:r={rate}:d=2,format=yuv420p,geq=lum='16+12*mod(N,17)':cb=128:cr=128"
TONE = "sine=440:r=48000:d=2,volume=0:enable='lt(t,1)'"


def ffmpeg(*args):
    subprocess.run(['ffmpeg', '-y', '-v', 'error', '-nostdin', *map(str, args)], check=True, stderr=subprocess.DEVNULL)


def streams(path, kind=None):
    data = json.loads(subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-of', 'json', str(path)],
                                     check=True, capture_output=True, text=True).stdout)
    return [s for s in data['streams'] if kind in (None, s['codec_type'])]


def times(path):
    out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'frame=best_effort_timestamp_time', '-of', 'csv=p=0', str(path)],
                         check=True, capture_output=True, text=True).stdout
    return [float(line.strip(',')) for line in out.split()]


def pictures(path):
    raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path), '-map', '0:v:0', '-fps_mode', 'passthrough', '-vf', 'format=yuv420p,crop=2:2:64:36',
                          '-f', 'rawvideo', '-'], check=True, capture_output=True).stdout
    return list(raw[::6])


def sound_start(path):
    raw = subprocess.run(['ffmpeg', '-v', 'error', '-copyts', '-i', str(path), '-map', '0:a:0', '-af', 'aresample=48000:first_pts=0', '-ac', '1',
                          '-f', 's16le', '-'], check=True, capture_output=True).stdout
    return next(i for i, value in enumerate(array.array('h', raw)) if abs(value) > 600) / 48000


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class ConvertTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def make(self, name, *encode, rate='30', sound=('-c:a', 'aac'), late=0):
        path = self.root / name
        tone = ['-f', 'lavfi', '-i', TONE, '-map', '0:v', '-map', '1:a', *sound] if sound else []
        ffmpeg('-itsoffset', late, '-f', 'lavfi', '-i', NUMBERED.format(rate=rate), *tone, *encode, path)
        return path

    def copy(self, path, **options):
        before, seen = sha(path), set(path.parent.iterdir())
        made = convert.run(str(path), CancelToken(), **options)
        self.assertEqual(sha(path), before)
        target = Path(made['path'])
        self.assertEqual(set(path.parent.iterdir()) - seen, {target} if made['made'] and target not in seen else set())
        return target

    def speed(self, path):
        return convert.plan([str(path)], CancelToken())['files'][0]['speed']

    def assert_whole(self, source, copy, rate):
        shown, step = times(copy), 1 / Fraction(rate)
        for index, time in enumerate(shown):
            self.assertAlmostEqual(time - shown[0], float(index * step), delta=0.0002)
        before, after = pictures(source), pictures(copy)
        self.assertEqual(len(before), len(after))
        self.assertEqual(len(set(before[:17])), 17)
        self.assertLess(max(abs(a - b) for a, b in zip(before, after)), 5)
        if not streams(source, 'audio'):
            return
        gap = (sound_start(copy) - times(copy)[0]) - (sound_start(source) - times(source)[0])
        self.assertLess(abs(gap), 0.002, f'sound moved by {gap} s')

    def test_fast_copy_shows_every_picture_once_with_its_sound(self):
        x264 = ['-c:v', 'libx264', '-qp', '0', '-bf', '2']
        for rate in ('30', '60', '30000/1001'):
            for late in (0, 0.0167, 0.5):
                for sound in (('-c:a', 'aac'), ('-c:a', 'libopus')):
                    with self.subTest(rate=rate, late=late, sound=sound[1]):
                        source = self.make(f"{rate.replace('/', '-')} {late} {sound[1]}.mkv", *x264, rate=rate, sound=sound, late=late)
                        self.assertEqual(self.speed(source), 'fast')
                        self.assert_whole(source, self.copy(source), rate)

    def test_hevc_copy_has_the_tag_that_the_mac_reads(self):
        for name, pixels in (('8.mkv', 'yuv420p'), ('10.mkv', 'yuv420p10le')):
            with self.subTest(pixels):
                source = self.make(name, '-c:v', 'libx265', '-x265-params', 'log-level=error:lossless=1', '-pix_fmt', pixels)
                self.assertEqual(self.speed(source), 'fast')
                copy = self.copy(source)
                video = streams(copy, 'video')[0]
                self.assertEqual((video['codec_tag_string'], video['pix_fmt']), ('hvc1', pixels))
                self.assert_whole(source, copy, '30')

    def test_slow_copy_keeps_pictures_rate_and_sound(self):
        vp9 = ['-c:v', 'libvpx-vp9', '-lossless', '1']
        for name, encode, rate in (('a.webm', vp9, '25'), ('b.webm', vp9, '60'), ('c.avi', ['-c:v', 'mjpeg', '-q:v', '1'], '30000/1001'),
                                   ('d.avi', ['-c:v', 'libx264', '-qp', '0', '-bf', '0'], '30'),
                                   ('e.mp4', ['-c:v', 'libsvtav1', '-crf', '5'], '30'), ('f.gif', ['-pix_fmt', 'gray'], '10')):
            with self.subTest(name):
                sound = {'.webm': 'libopus', '.avi': 'pcm_s16le', '.mp4': 'aac'}.get(name[1:])
                source = self.make(name, *encode, rate=rate, sound=sound and ('-c:a', sound))
                self.assertEqual(self.speed(source), 'slow')
                copy = self.copy(source)
                self.assertEqual(streams(copy, 'video')[0]['codec_tag_string'], 'ap4h' if name == 'f.gif' else 'hvc1')
                self.assert_whole(source, copy, rate)

    def test_slow_copy_of_ten_bit_video_keeps_ten_bits_and_hdr_marks(self):
        source = self.root / 'hdr.webm'
        ffmpeg('-f', 'lavfi', '-i', 'testsrc2=s=128x72:r=30:d=1', '-vf',
               'format=yuv420p10le,setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc', '-c:v', 'libvpx-vp9', source)
        video = streams(self.copy(source), 'video')[0]
        self.assertEqual([video[key] for key in ('pix_fmt', 'color_space', 'color_transfer', 'color_primaries')],
                         ['yuv420p10le', 'bt2020nc', 'smpte2084', 'bt2020'])

    def test_see_through_video_stays_see_through(self):
        half = "color=blue:s=128x72:r=10:d=1,format=rgba,geq=r=0:g=0:b=255:a='if(lt(X,64),255,0)'"
        makers = {'vp9.webm': ['-vf', 'format=yuva420p', '-c:v', 'libvpx-vp9'], 'vp8.webm': ['-vf', 'format=yuva420p', '-c:v', 'libvpx', '-auto-alt-ref', '0'],
                  'animation.mov': ['-c:v', 'qtrle', '-pix_fmt', 'argb'],
                  'sticker.gif': ['-vf', 'split[a][b];[a]palettegen=reserve_transparent=1[p];[b][p]paletteuse']}
        for name, encode in makers.items():
            with self.subTest(name):
                source = self.root / name
                ffmpeg('-f', 'lavfi', '-i', half, *encode, source)
                copy = self.copy(source)
                raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(copy), '-frames:v', '1', '-vf', 'format=rgba', '-f', 'rawvideo', '-'],
                                     check=True, capture_output=True).stdout
                self.assertEqual((raw[36 * 128 * 4 + 16 * 4 + 3], raw[36 * 128 * 4 + 112 * 4 + 3]), (255, 0))

    def test_rgb_picture_keeps_its_colors_on_a_mac(self):
        source = self.root / 'red.mkv'
        ffmpeg('-f', 'lavfi', '-i', 'color=0xC03020:s=128x72:r=10:d=1', '-c:v', 'ffv1', '-pix_fmt', 'bgr0', source)
        copy = self.copy(source)
        self.assertEqual(streams(copy, 'video')[0]['color_space'], 'bt709')
        raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(copy), '-frames:v', '1', '-vf', 'scale=1:1:in_color_matrix=bt709,format=rgb24', '-f', 'rawvideo', '-'],
                             check=True, capture_output=True).stdout
        for got, wanted in zip(raw, (0xC0, 0x30, 0x20)):
            self.assertAlmostEqual(got, wanted, delta=6)

    def test_browser_recording_without_a_length(self):
        source = self.root / 'browser.webm'
        with source.open('wb') as out:
            subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i', NUMBERED.format(rate=30), '-c:v', 'libvpx-vp9', '-lossless', '1',
                            '-f', 'webm', '-live', '1', '-'], check=True, stdout=out)
        self.assertNotIn('duration', convert._probe_data(source)['format'])
        fractions = []
        copy = self.copy(source, progress=fractions.append)
        for index, seen in enumerate(pictures(copy)):
            self.assertAlmostEqual(seen, 16 + 12 * (index % 17), delta=4)
        self.assertEqual(len(pictures(copy)), 60)
        self.assertTrue(all(0 <= fraction <= 1 for fraction in fractions))

    def test_all_sound_tracks_stay(self):
        source = self.root / 'two.mkv'
        ffmpeg('-f', 'lavfi', '-i', NUMBERED.format(rate=30), '-f', 'lavfi', '-i', 'sine=300:d=2', '-f', 'lavfi', '-i', 'sine=3000:d=2',
               '-map', '0', '-map', '1', '-map', '2', '-c:v', 'libx264', '-c:a:0', 'aac', '-c:a:1', 'libopus', source)
        copy = self.copy(source)
        self.assertEqual([s['codec_name'] for s in streams(copy, 'audio')], ['aac', 'pcm_s16le'])
        for track, pitch in enumerate((300, 3000)):
            raw = subprocess.run(['ffmpeg', '-v', 'error', '-ss', '0.5', '-t', '1', '-i', str(copy), '-map', f'0:a:{track}', '-ac', '1', '-ar', '48000',
                                  '-f', 's16le', '-'], check=True, capture_output=True).stdout
            wave = array.array('h', raw)
            self.assertAlmostEqual(sum(a < 0 <= b for a, b in zip(wave, wave[1:])) / (len(wave) / 48000), pitch, delta=pitch * 0.02)

    def test_recording_whose_clock_starts_late(self):
        for name, encode, sound in (('fast.mkv', ['-c:v', 'libx264', '-qp', '0'], 'aac'),
                                    ('slow.webm', ['-c:v', 'libvpx-vp9', '-lossless', '1'], 'libopus')):
            with self.subTest(name):
                late = self.root / name
                ffmpeg('-itsoffset', 100, '-i', self.make(f'early {name}', *encode, sound=('-c:a', sound)), '-c', 'copy', '-copyts', late)
                copy = self.copy(late)
                self.assertLess(times(copy)[0], 0.05)
                self.assert_whole(late, copy, '30')

    def changing(self, seconds):
        source, parts = self.root / 'changing.mkv', []
        for rate, length in ((30, seconds), (50, 1)):
            parts.append(self.root / f'{rate}.mkv')
            ffmpeg('-f', 'lavfi', '-i', f'testsrc2=s=128x72:r={rate}:d={length}', '-c:v', 'libx264', '-preset', 'ultrafast', parts[-1])
        listing = self.root / 'parts.txt'
        listing.write_text(''.join(f"file '{part}'\n" for part in parts))
        ffmpeg('-f', 'concat', '-safe', '0', '-i', listing, '-c', 'copy', source)
        return source

    def test_changing_rate_is_made_again_at_a_steady_one(self):
        for seconds, speed in ((1, 'slow'), (62, 'fast')):
            with self.subTest(seconds):
                source = self.changing(seconds)
                self.assertEqual(self.speed(source), speed)
                copy = self.copy(source)
                self.assertEqual(streams(copy, 'video')[0]['codec_name'], 'hevc')
                shown = times(copy)
                gaps = {round(b - a, 3) for a, b in zip(shown, shown[1:])}
                self.assertLessEqual(len(gaps), 2, gaps)
                self.assertAlmostEqual(shown[-1], seconds + 1, delta=0.1)

    def test_names(self):
        source = self.make('talk.mkv', '-c:v', 'libx264')
        first = self.copy(source)
        self.assertEqual(first.name, 'talk.mov')
        made, changed = sha(first), first.stat().st_mtime_ns
        self.assertEqual(convert.run(str(source), CancelToken()), {'path': str(first), 'made': False})
        self.assertEqual((sha(first), first.stat().st_mtime_ns), (made, changed))
        other = self.make('talk.webm', '-c:v', 'libvpx-vp9', sound=('-c:a', 'libopus'))
        self.assertEqual(self.copy(other).name, 'talk 2.mov')
        self.assertEqual(sha(first), made)
        number = self.make('1.mkv', '-c:v', 'libx264')
        self.assertEqual(self.copy(number).name, '1.mov')
        same = self.make('clip.mov', '-c:v', 'libvpx-vp9', '-f', 'mp4')
        self.assertEqual(self.copy(same).name, 'clip 2.mov')

    def test_a_file_that_appears_meanwhile_is_not_replaced(self):
        source = self.make('talk.mkv', '-c:v', 'libx264')
        real = convert._encode

        def encode(*args):
            (self.root / 'talk.mov').write_text('mine')
            return real(*args)
        with patch.object(convert, '_encode', encode):
            made = convert.run(str(source), CancelToken())
        self.assertEqual(Path(made['path']).name, 'talk 2.mov')
        self.assertEqual((self.root / 'talk.mov').read_text(), 'mine')

    def test_a_fast_copy_can_be_made_again_slowly(self):
        source = self.make('talk.mkv', '-c:v', 'libx264')
        fast = self.copy(source)
        slow = convert.run(str(source), CancelToken(), slow=True)
        self.assertEqual(slow, {'path': str(fast), 'made': True})
        self.assertEqual(streams(fast, 'video')[0]['codec_name'], 'hevc')
        self.assertFalse(convert.run(str(source), CancelToken())['made'])

    def refused(self, source, message, **options):
        before, files = sha(source), set(source.parent.iterdir())
        with self.assertRaises(convert.ConvertError) as caught:
            convert.run(str(source), CancelToken(), **options)
        self.assertRegex(str(caught.exception), message)
        self.assertEqual((sha(source), set(source.parent.iterdir())), (before, files))

    def test_broken_files(self):
        whole = self.make('whole.mp4', '-c:v', 'libx264')
        webm = self.make('whole.webm', '-c:v', 'libvpx-vp9', sound=('-c:a', 'libopus'))
        for name, data in (('half.mp4', whole.read_bytes()[:whole.stat().st_size // 2]), ('empty.mkv', b''), ('text.mkv', b'hello ' * 100),
                           ('half.webm', webm.read_bytes()[:webm.stat().st_size // 3])):
            with self.subTest(name):
                broken = self.root / name
                broken.write_bytes(data)
                self.refused(broken, '^This file is damaged or not finished.$')
        sound = self.root / 'sound.mkv'
        ffmpeg('-f', 'lavfi', '-i', 'sine=440:d=1', sound)
        self.refused(sound, '^This file has no picture.$')

    def test_folder_that_cannot_be_written_to(self):
        folder = self.root / 'locked'
        folder.mkdir()
        source = self.make('locked/talk.mkv', '-c:v', 'libx264')
        folder.chmod(0o555)
        self.addCleanup(folder.chmod, 0o755)
        entry = convert.plan([str(source)], CancelToken())['files'][0]
        self.assertEqual((entry['speed'], entry['problem']), ('refused', 'You cannot save in this folder.'))
        self.refused(source, '^You cannot save in this folder.$')

    def test_full_disk(self):
        image, disk = self.root / 'tiny.dmg', self.root / 'disk'
        subprocess.run(['hdiutil', 'create', '-size', '3m', '-fs', 'HFS+', '-volname', 'tiny', str(image)], check=True, capture_output=True)
        subprocess.run(['hdiutil', 'attach', '-nobrowse', '-mountpoint', str(disk), str(image)], check=True, capture_output=True)
        self.addCleanup(subprocess.run, ['hdiutil', 'detach', '-force', str(disk)], check=True, capture_output=True)
        source = disk / 'talk.mkv'
        ffmpeg('-f', 'lavfi', '-i', 'testsrc2=s=640x360:r=30:d=2', '-c:v', 'libx264', '-crf', '40', source)
        message = '^Not enough space. You need about [0-9]+ MB.$'
        plan = convert.plan([str(source)], CancelToken())
        self.assertRegex(plan['problem'], message)
        self.refused(source, message)
        with patch.object(convert, 'SPARE', 0), patch.object(convert, 'HEVC_BITS', 0), patch.object(convert.shutil, 'disk_usage', return_value=type('Room', (), {'free': 3_000_000})), \
                patch.object(convert, '_command', wraps=convert._command) as command:
            real = command._mock_wraps
            command.side_effect = lambda *args: [part.replace('hevc_videotoolbox', 'rawvideo').replace('hvc1', 'raw ') for part in real(*args)]
            self.refused(source, message, slow=True)
            command.assert_called_once()

    def test_plan_adds_up_the_space(self):
        files = [str(self.make(name, '-c:v', 'libx264')) for name in ('a.mkv', 'b.mkv')]
        total = sum(entry['needed'] for entry in convert.plan(files, CancelToken())['files'])
        for free, problem in ((total + convert.SPARE, None), (total + convert.SPARE - 1, 'Not enough space. You need about 100 MB.')):
            with patch.object(convert.shutil, 'disk_usage', return_value=type('Room', (), {'free': free})):
                self.assertEqual(convert.plan(files, CancelToken())['problem'], problem)
        self.assertEqual(convert._no_space(3_200_000_000), 'Not enough space. You need about 4 GB.')
        self.copy(Path(files[0]))
        self.assertEqual(convert.plan(files[:1], CancelToken())['files'][0]['needed'], 0)

    def test_stop_leaves_nothing(self):
        source = self.root / 'long.webm'
        ffmpeg('-f', 'lavfi', '-i', 'testsrc2=s=1280x720:r=30:d=20', '-c:v', 'libx264', '-preset', 'ultrafast', '-f', 'matroska', source)
        before, cancel, seen = sha(source), CancelToken(), []

        def progress(fraction):
            seen.append(sorted(path.name for path in self.root.iterdir()))
            if fraction > 0:
                cancel.cancel()
        with self.assertRaises(Cancelled):
            convert.run(str(source), cancel, progress, slow=True)
        self.assertTrue(any(name.startswith('.convert-') for name in seen[-1]))
        self.assertEqual([path.name for path in self.root.iterdir()], ['long.webm'])
        self.assertEqual(sha(source), before)


class ServerTests(unittest.TestCase):
    def test_calls_need_no_project_and_stop(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'talk.mkv'
            ffmpeg('-f', 'lavfi', '-i', 'testsrc2=s=1280x720:r=30:d=20', '-c:v', 'libx264', '-preset', 'ultrafast', source)
            server = subprocess.Popen([sys.executable, '-c', 'from graycut.server import serve; serve()'], text=True,
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            watchdog = threading.Timer(60, server.kill)
            watchdog.start()
            self.addCleanup(watchdog.cancel)

            def call(rid, method, **params):
                server.stdin.write(json.dumps({'id': rid, 'method': method, 'params': params}) + '\n')
                server.stdin.flush()

            def until(wanted):
                for line in server.stdout:
                    if wanted(message := json.loads(line)):
                        return message

            call(1, 'convert.plan', paths=[str(source)])
            self.assertEqual(until(lambda m: m.get('id') == 1)['result']['files'][0]['speed'], 'fast')
            call(2, 'convert.run', path=str(source), slow=True)
            moving = until(lambda m: m.get('method') == 'convert.progress' and m['params']['fraction'] > 0)
            self.assertEqual(moving['params']['path'], str(source))
            call(3, 'cancel')
            self.assertEqual(until(lambda m: m.get('id') == 2)['error']['message'], 'cancelled')
            self.assertEqual(os.listdir(folder), ['talk.mkv'])
            call(4, 'convert.run', path=str(source), slow=True)
            until(lambda m: m.get('method') == 'convert.progress' and m['params']['fraction'] > 0)
            server.terminate()
            server.communicate(timeout=20)
            self.assertEqual(os.listdir(folder), ['talk.mkv'])


if __name__ == '__main__':
    unittest.main()
