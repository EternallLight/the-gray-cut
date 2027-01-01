import fcntl
import hashlib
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
from pathlib import Path
from unittest.mock import patch

from graphics_fixture import Checkout
from graycut.graphics_adapter import Refused
from graycut.graphics_render import TIMING_OLD, RemotionAdapter

SLUG = 'demo-video'
SHARED = 'motion-graphics/src/videos/current-video/compositions/_shared'
COMPOSITIONS = 'motion-graphics/src/videos/current-video/compositions'
CURRENT_TIMING = 'motion-graphics/src/videos/current-video/timing.ts'
WORDS, TIMING = SHARED + '/words.json', SHARED + '/scene-timing.json'
LOCK = 'motion-graphics/out/.graycut-render.lock'
HOLDER = 'motion-graphics/out/.graycut-render.holder'
DRAFTS_NEED_BRIEF = 'Drafts need a video that uses the motion-graphics brief.'
DRAFTS_NEED_UPDATE = 'The render script in this repository cannot render drafts yet. Update the video repo first.'
NAMES = ['001__gap.mov', '002__Hook__SceneA.mov', '003__Hook__SceneB.mp4']

RECORD = '''import json, os, sys
def record(tool, **more):
    with open(os.environ['FAKE_CALLS'], 'a') as calls:
        calls.write(json.dumps({'tool': tool, 'args': sys.argv[1:], 'cwd': os.getcwd(), **more}) + '\\n')
'''

FAKE_TIMING = RECORD + '''
from pathlib import Path
record('timing')
if os.environ.get('FAKE_FAIL') == 'timing':
    raise SystemExit('voiceover not found after token 7: version one brings rules')
shared = Path(__file__).resolve().parents[1] / 'src/videos/current-video/compositions/_shared'
(shared / 'scene-timing.json').write_text(Path(sys.argv[3]).read_text())
print('Hook         0:00.060  2 scenes')
'''

PLAN_AWARE = FAKE_TIMING + "known = ['--plan', '--complete']\n"

FAKE_NPM = '#!' + sys.executable + '\n' + RECORD + '''
record('npm')
print('> demo@1.0.0 ' + sys.argv[2])
if os.environ.get('FAKE_FAIL') == sys.argv[2]:
    print('  x Hook/SceneA: cue past the end [duration 12]', file=sys.stderr)
    sys.exit(1)
print('clean')
'''

FAKE_TSX = '#!' + sys.executable + '\n' + RECORD + '''
import signal, subprocess, time
from pathlib import Path
names = ''' + repr(NAMES) + '''
def put(name, text):
    if os.environ.get('FAKE_VIDEOS'):
        subprocess.run(['/bin/cp', str(Path(os.environ['FAKE_VIDEOS']) / name), str(out / name)], check=True)
    else:
        (out / name).write_text(text)
mode = os.environ.get('FAKE_RENDER', 'good')
tmp = os.environ['TMPDIR']
record('render', tmp=tmp, tmp_is_a_folder=os.path.isdir(tmp))
out = Path(sys.argv[sys.argv.index('--out') + 1])
if out.exists() and any(out.iterdir()):
    sys.exit('Error: [render-timeline] --out folder is not empty: ' + str(out))
out.mkdir(parents=True, exist_ok=True)
print('2 to render, 1 reused, 3 segments', flush=True)
put(names[0], 'gap')
print('3 segments (2 scenes + 1 gaps), 300 frames. Bundling…', flush=True)
put(names[1], 'new scene a')
print('  ✓ [2/3] frames 4-99 → ' + names[1], flush=True)
if mode == 'fail':
    sys.exit('SymbolicateableError: planned failure')
if mode == 'noisy':
    print('SymbolicateableError: planned failure')
    for number in range(60):
        print('line', number)
    sys.exit(1)
if mode in ('hang', 'stubborn'):
    if mode == 'stubborn':
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = subprocess.Popen(['/bin/sleep', '600'])
    browser = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)', '--user-data-dir=' + tmp + '/profile'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    Path(os.environ['FAKE_PIDS'] + '.part').write_text(json.dumps([os.getpid(), child.pid, browser.pid]))
    os.rename(os.environ['FAKE_PIDS'] + '.part', os.environ['FAKE_PIDS'])
    print('rendering', flush=True)
    time.sleep(600)
if mode != 'short':
    put(names[2], 'scene b')
    print('  ✓ [3/3] frames 100-299 → ' + names[2], flush=True)
if mode != 'no-manifest':
    (out / '.timeline-manifest.json').write_text(json.dumps({'version': 1, 'slug': 'demo-video', 'segments': [
        {'file': name, 'size': (out / name).stat().st_size} for name in names if (out / name).exists()]}))
print('Done. 2 clips → ' + str(out))
'''


def videos(test):
    folder = Path(tempfile.mkdtemp(prefix='graphics-render-videos-'))
    test.addCleanup(shutil.rmtree, folder, True)
    for name, seconds in zip(NAMES, (0.5, 1, 2)):
        subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i', f'testsrc=s=16x16:r=30:d={seconds}',
                        '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(folder / name)], check=True)
    return {'FAKE_VIDEOS': str(folder), 'PATH': f"{test.env['PATH']}:{os.path.dirname(shutil.which('ffprobe'))}"}


def listing(folder):
    return {str(path.relative_to(folder)): hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else 'folder'
            for path in sorted(Path(folder).rglob('*'))}


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class Helper:
    def __init__(self, test, *args, **env):
        self.test = test
        self.errors = open(test.root / 'stderr.txt', 'w')
        self.proc = subprocess.Popen(
            [sys.executable, '-m', 'graycut.cli', 'graphics-render', *args], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=self.errors, text=True, encoding='utf-8',
            env={**test.env, **env})
        self.watchdog = threading.Timer(60, self.proc.kill)
        self.watchdog.start()
        self.events = []
        test.addCleanup(self.close)

    def until(self, event):
        for line in self.proc.stdout:
            self.events.append(json.loads(line))
            if self.events[-1]['event'] == event:
                return self.events[-1]
        raise AssertionError(f'no {event} event: {self.events} {self.proc.wait()}')

    def send(self, command):
        self.proc.stdin.write(command + '\n')
        self.proc.stdin.flush()

    def end(self):
        self.events += [json.loads(line) for line in self.proc.stdout]
        code = self.proc.wait()
        self.errors.flush()
        self.test.assertEqual(Path(self.errors.name).read_text(), '')
        return code, self.events[-1] if self.events else None

    def close(self):
        self.watchdog.cancel()
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        for stream in (self.proc.stdin, self.proc.stdout, self.errors):
            stream.close()


class GraphicsRenderTests(unittest.TestCase):
    def setUp(self):
        self.build()

    def build(self):
        self.root = Path(tempfile.mkdtemp(prefix='graphics-render-test-')).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.repo = self.root / 'repo'
        self.remotion = self.repo / 'motion-graphics'
        self.folder = self.repo / 'videos' / SLUG
        self.published = self.remotion / 'out' / f'{SLUG}-timeline'
        self.staging = self.remotion / 'out' / f'{SLUG}-timeline.staging'
        self.srt = self.root / 'project/cache/graphics/words.srt'
        self.log = self.root / 'project/cache/graphics/render.log'
        self.calls = self.root / 'calls.txt'
        self.pids = self.root / 'pids.json'
        for path, text in {
                self.folder / 'visual-plan.md': 'plan',
                self.remotion / 'src/videos/current-video/timing.ts': f'export const VIDEO_SLUG = "{SLUG}";\n',
                self.repo / SHARED / 'scene-timing.json': 'old timing',
                self.remotion / 'scripts/render-timeline.ts': 'const staged = flag("--out");\n',
                self.remotion / 'scripts/scene-timing.py': FAKE_TIMING,
                self.remotion / 'node_modules/.bin/tsx': FAKE_TSX,
                self.root / 'bin/npm': FAKE_NPM,
                self.root / 'bin/node': '#!/bin/sh\n',
                self.srt: 'new words'}.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            path.chmod(0o755)
        self.env = {**os.environ, 'SHELL': '/usr/bin/false', 'PATH': f"{self.root / 'bin'}:/usr/bin:/bin", 'FAKE_CALLS': str(self.calls),
                    'FAKE_PIDS': str(self.pids)}
        self.env.pop('GRAYCUT_GRAPHICS_SCALE', None)

    def helper(self, *args, **env):
        return Helper(self, '--video-folder', str(self.folder), *args, **env)

    def real(self, *args, **env):
        return self.helper('--srt', str(self.srt), '--log', str(self.log), *args, **env)

    def new_flow(self, timing=PLAN_AWARE):
        (self.folder / 'visual-plan.md').unlink()
        (self.remotion / 'scripts/scene-timing.py').write_text(timing)
        self.plan = self.root / 'project/motion-graphics-brief.json'
        self.plan.write_text('{"version": 1}')

    def ran(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def publish_an_earlier_render(self):
        self.published.mkdir(parents=True)
        for name, text in {NAMES[0]: 'gap', NAMES[1]: 'old scene a', 'logo.mov': 'kept by hand',
                           '.timeline-manifest.json': '{"version": 1}'}.items():
            (self.published / name).write_text(text)
        return listing(self.published)

    def wait_gone(self, pids):
        deadline = time.time() + 5
        while time.time() < deadline and any(alive(pid) for pid in pids):
            time.sleep(0.05)
        self.assertEqual([pid for pid in pids if alive(pid)], [])

    def hanging(self, mode='hang'):
        helper = self.real(FAKE_RENDER=mode)
        helper.until('segment')
        deadline = time.time() + 10
        while not self.pids.exists() and time.time() < deadline:
            time.sleep(0.05)
        pids = json.loads(self.pids.read_text())
        self.assertTrue(all(alive(pid) for pid in pids))
        return helper, pids

    def test_a_good_run_runs_the_four_commands_stages_the_whole_set_and_waits_for_done(self):
        before = self.publish_an_earlier_render()
        helper = self.real()
        staged = helper.until('staged')
        self.assertEqual(helper.events, [
            {'event': 'step', 'step': 'timing'}, {'event': 'step', 'step': 'scene-fit'},
            {'event': 'step', 'step': 'backgrounds'}, {'event': 'step', 'step': 'render'},
            {'event': 'plan', 'to_render': 2, 'reused': 1, 'segments': 3},
            {'event': 'segment', 'rendered': 1, 'number': 2, 'file': NAMES[1]},
            {'event': 'segment', 'rendered': 2, 'number': 3, 'file': NAMES[2]},
            {'event': 'staged', 'staged': str(self.staging), 'published': str(self.published),
             'to_render': 2, 'reused': 1, 'segments': 3}])
        self.assertEqual(staged['staged'], f'{self.published}.staging')
        timing, fit, backgrounds, render = self.ran()
        self.assertEqual(timing['args'], [SLUG, '--srt', str(self.srt)])
        self.assertEqual((fit['tool'], fit['args'], fit['cwd']), ('npm', ['run', 'check:scene-fit'], str(self.remotion)))
        self.assertEqual(backgrounds['args'], ['run', 'check:backgrounds'])
        self.assertEqual((render['args'], render['cwd']), (
            ['scripts/render-timeline.ts', '--out', str(self.staging), '--reuse', str(self.published)], str(self.remotion)))
        self.assertTrue(render['tmp_is_a_folder'])
        self.assertFalse(Path(render['tmp']).exists())
        self.assertEqual((self.repo / SHARED / 'scene-timing.json').read_text(), 'new words')
        self.assertIsNone(helper.proc.poll())
        self.assertEqual(sorted(path.name for path in self.staging.iterdir()), ['.timeline-manifest.json', *NAMES])
        self.assertEqual(listing(self.published), before)
        helper.send('done')
        self.assertEqual(helper.end(), (0, {'event': 'done'}))
        self.assertTrue(self.staging.is_dir())
        log = self.log.read_text()
        for text in ('scene-timing.py', 'Hook         0:00.060  2 scenes', 'run check:scene-fit', '> demo@1.0.0 check:backgrounds',
                     '2 to render, 1 reused, 3 segments', f'Done. 2 clips → {self.staging}'):
            self.assertIn(text, log)

    def test_discard_deletes_the_staged_files(self):
        helper = self.real()
        helper.until('staged')
        helper.send('discard')
        self.assertEqual(helper.end(), (0, {'event': 'discarded'}))
        self.assertFalse(self.staging.exists())

    def test_a_slug_mismatch_is_refused_with_both_names_and_changes_nothing(self):
        (self.remotion / 'src/videos/current-video/timing.ts').write_text('export const VIDEO_SLUG = "other-video";\n')
        message = 'The Remotion project is set up for “other-video”, but this project is linked to “demo-video”.'
        before = listing(self.repo)
        self.assertEqual(self.helper('--preflight').end(), (2, {'event': 'error', 'kind': 'refused', 'message': message}))
        self.assertEqual(listing(self.repo), before)
        self.assertEqual(self.real().end(), (2, {'event': 'error', 'kind': 'refused', 'message': message}))
        after = listing(self.repo)
        self.assertEqual(after.pop(LOCK), hashlib.sha256(b'').hexdigest())
        self.assertEqual(after.pop('motion-graphics/out'), 'folder')
        self.assertEqual(after, before)
        self.assertEqual(self.ran(), [])
        self.assertFalse(self.log.exists())
        (self.remotion / 'src/videos/current-video/timing.ts').write_text('export const VIDEO_SLUG = "";\n')
        self.assertEqual(self.helper('--preflight').end()[1]['message'], 'The Remotion project has no current video.')

    def test_every_other_refusal_names_its_reason_and_changes_nothing(self):
        elsewhere = lambda: self.root / 'elsewhere' / SLUG
        real = lambda: ['--video-folder', str(self.folder), '--srt', str(self.srt), '--log', str(self.log)]
        preflight = lambda: ['--video-folder', str(self.folder), '--preflight']
        cases = {
            'not linked': (lambda: None, [lambda: ['--preflight']], 'not linked to a video folder'),
            'folder missing': (lambda: None, [lambda: ['--preflight', '--video-folder', str(self.repo / 'videos/gone')]],
                               'was not found'),
            'not a video folder of a repository': (lambda: elsewhere().mkdir(parents=True),
                                                    [lambda: ['--preflight', '--video-folder', str(elsewhere())]],
                                                    'not in a videos folder next to a motion-graphics folder'),
            'no brief': (lambda: self.new_flow(), [preflight, real],
                         'This video has no motion-graphics brief yet. Plan coverage first.'),
            'a brief only in the folder': (
                lambda: (self.new_flow(), (self.folder / 'motion-graphics-brief.json').write_text('{"version": 1}')),
                [preflight, real], 'This video has no motion-graphics brief yet. Plan coverage first.'),
            'a brief that is not there': (
                lambda: self.new_flow(), [lambda: [*preflight(), '--plan', str(self.root / 'gone.json')],
                                          lambda: [*real(), '--plan', str(self.root / 'gone.json')]],
                'This video has no motion-graphics brief yet. Plan coverage first.'),
            'old timing script': (
                lambda: self.new_flow(FAKE_TIMING), [lambda: [*preflight(), '--plan', str(self.plan)],
                                                     lambda: [*real(), '--plan', str(self.plan)]],
                "The timing script in this repository cannot read The Gray Cut's brief yet. "
                'Update the repository first.'),
            'old render script': (lambda: (self.remotion / 'scripts/render-timeline.ts').write_text('const arg = process.argv[2];\n'),
                                  [preflight, real], 'cannot render into a staging folder yet'),
            'no node': (lambda: (self.root / 'bin/node').unlink(), [preflight, real], 'node was not found'),
            'no npm': (lambda: (self.root / 'bin/npm').unlink(), [preflight, real], 'npm was not found'),
            'no node_modules': (lambda: shutil.rmtree(self.remotion / 'node_modules'), [preflight, real],
                                'has no node_modules folder'),
            'unfinished publish': (lambda: Path(f'{self.published}.previous').mkdir(parents=True), [preflight, real],
                                   'did not finish. Open the project in The Gray Cut first.'),
            'no words': (lambda: self.srt.unlink(), [real], 'words.srt was not found'),
            'a draft on the old plan': (lambda: None, [lambda: [*preflight(), '--draft'], lambda: [*real(), '--draft']],
                                        DRAFTS_NEED_BRIEF),
        }
        for name, (damage, runs, message) in cases.items():
            with self.subTest(name):
                self.build()
                damage()
                before = listing(self.repo)
                for args in runs:
                    helper = Helper(self, *args())
                    code, last = helper.end()
                    self.assertEqual((code, last['kind']), (2, 'refused'), last)
                    self.assertIn(message, last['message'])
                    self.assertEqual(helper.events, [last])
                after = listing(self.repo)
                after.pop(LOCK, None)
                if 'motion-graphics/out' not in before:
                    after.pop('motion-graphics/out', None)
                self.assertEqual(after, before)
                self.assertEqual(self.ran(), [])
                self.assertFalse(self.log.exists())

    def test_a_log_that_is_another_file_is_refused_and_changes_nothing(self):
        before = self.publish_an_earlier_render()
        (self.root / 'linked.log').symlink_to(self.published / NAMES[0])
        os.link(self.srt, self.root / 'hard.log')
        self.log.write_text('words')
        (self.root / 'words-link.srt').symlink_to(self.log)
        for srt, log in ((self.srt, self.published / NAMES[0]), (self.srt, self.srt), (self.srt, self.root / 'linked.log'),
                         (self.srt, self.root / 'hard.log'), (self.root / 'words-link.srt', self.log)):
            with self.subTest(log.name):
                code, last = self.helper('--srt', str(srt), '--log', str(log)).end()
                self.assertEqual((code, last['kind']), (2, 'refused'))
                self.assertIn('must be a .log file of its own', last['message'])
        self.assertEqual(listing(self.published), before)
        self.assertEqual((self.srt.read_text(), self.log.read_text()), ('new words', 'words'))
        self.assertEqual(self.ran(), [])

    def test_a_folder_without_visual_plan_is_timed_from_the_brief_it_was_given(self):
        self.new_flow()
        (self.folder / 'motion-graphics-brief.json').write_text('an older copy the owner kept')
        self.assertEqual(self.helper('--preflight', '--plan', str(self.plan)).end(), (0, {'event': 'ok'}))
        helper = self.real('--plan', str(self.plan))
        helper.until('staged')
        self.assertEqual(self.ran()[0]['args'], [SLUG, '--srt', str(self.srt), '--plan', str(self.plan), '--complete'])
        self.assertEqual([call['tool'] for call in self.ran()], ['timing', 'npm', 'npm', 'render'])
        self.assertEqual(self.plan.read_text(), '{"version": 1}')

    def test_a_folder_with_visual_plan_is_timed_as_before_with_or_without_a_brief(self):
        (self.remotion / 'scripts/scene-timing.py').write_text(PLAN_AWARE)
        plan = self.root / 'project/motion-graphics-brief.json'
        plan.write_text('{"version": 1}')
        for more in ([], ['--plan', str(plan)], ['--plan', str(self.root / 'gone.json')]):
            with self.subTest(more):
                self.calls.unlink(missing_ok=True)
                self.assertEqual(self.helper('--preflight', *more).end(), (0, {'event': 'ok'}))
                helper = self.real(*more)
                helper.until('staged')
                helper.send('discard')
                helper.end()
                self.assertEqual(self.ran()[0]['args'], [SLUG, '--srt', str(self.srt)])

    def test_the_log_may_not_be_the_brief(self):
        self.new_flow()
        brief = self.root / 'project/brief.log'
        brief.write_text('{"version": 1}')
        code, last = self.helper('--srt', str(self.srt), '--plan', str(brief), '--log', str(brief)).end()
        self.assertEqual((code, last['kind']), (2, 'refused'))
        self.assertIn('must be a .log file of its own', last['message'])
        self.assertEqual((brief.read_text(), self.ran()), ('{"version": 1}', []))

    def test_a_staging_link_is_removed_and_nothing_is_written_through_it(self):
        self.publish_an_earlier_render()
        (self.published / 'inner').mkdir()
        before = listing(self.published)
        self.staging.symlink_to(self.published / 'inner')
        helper = self.real()
        helper.until('staged')
        self.assertFalse(self.staging.is_symlink())
        self.assertEqual(sorted(path.name for path in self.staging.iterdir()), ['.timeline-manifest.json', *NAMES])
        self.assertEqual(listing(self.published), before)
        helper.send('discard')
        self.assertEqual(helper.end(), (0, {'event': 'discarded'}))

    def test_npm_is_found_next_to_the_real_node(self):
        real = self.root / 'versions/node/bin'
        real.mkdir(parents=True)
        (self.root / 'bin/node').rename(real / 'node')
        (self.root / 'bin/npm').rename(real / 'npm')
        (self.root / 'bin/node').symlink_to(real / 'node')
        self.assertEqual(self.helper('--preflight').end(), (0, {'event': 'ok'}))
        helper = self.real()
        helper.until('staged')
        self.assertEqual([call['tool'] for call in self.ran()], ['timing', 'npm', 'npm', 'render'])

    def test_preflight_writes_nothing(self):
        before = listing(self.root)
        helper = self.helper('--preflight')
        self.assertEqual(helper.end(), (0, {'event': 'ok'}))
        self.assertEqual(helper.events, [{'event': 'ok'}])
        after = listing(self.root)
        after.pop('stderr.txt')
        self.assertEqual(after, before)

    def test_preflight_lets_go_of_the_lock_before_it_exits(self):
        from graycut.graphics_adapter import take_lock
        (self.remotion / 'out').mkdir()
        (self.repo / LOCK).touch()
        take_lock(self.repo / LOCK, hold=False)
        take_lock(self.repo / LOCK, hold=True, run='x' * 32)

    def holder(self):
        found = json.loads((self.repo / HOLDER).read_text())
        self.assertEqual(sorted(found), ['kind', 'run'])
        self.assertEqual(found['kind'], 'render')
        self.assertRegex(found['run'], '^[0-9a-f]{32}$')
        return found['run']

    def test_the_lock_holder_says_render_while_a_run_holds_the_lock(self):
        helper, pids = self.hanging()
        self.holder()
        written = (self.repo / HOLDER).read_bytes()
        with open(self.repo / LOCK) as lock, self.assertRaises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(self.real().end()[1]['message'],
                         'Another graphics render is already running for this Remotion project.')
        self.assertEqual((self.repo / HOLDER).read_bytes(), written)
        helper.proc.send_signal(signal.SIGTERM)
        self.assertEqual(helper.end()[0], 130)
        self.assertFalse((self.repo / HOLDER).exists())

    def test_the_holder_is_gone_after_every_ending(self):
        for ending in ('done', 'discard', 'closed'):
            with self.subTest(ending):
                helper = self.real()
                helper.until('staged')
                self.holder()
                if ending == 'closed':
                    helper.proc.stdin.close()
                else:
                    helper.send(ending)
                self.assertEqual(helper.end()[0], 0)
                self.assertFalse((self.repo / HOLDER).exists())
        self.assertEqual(self.real(FAKE_FAIL='check:scene-fit').end()[0], 1)
        self.assertFalse((self.repo / HOLDER).exists())
        (self.remotion / 'src/videos/current-video/timing.ts').write_text('export const VIDEO_SLUG = "other-video";\n')
        self.assertEqual(self.real().end()[0], 2)
        self.assertFalse((self.repo / HOLDER).exists())

    def test_a_holder_that_cannot_be_removed_still_ends_with_the_final_event(self):
        helper, pids = self.hanging()
        out = self.remotion / 'out'
        out.chmod(0o555)
        self.addCleanup(out.chmod, 0o755)
        helper.proc.send_signal(signal.SIGTERM)
        code, last = helper.end()
        self.assertEqual((code, last['kind']), (130, 'cancelled'))
        self.wait_gone(pids)

    def test_each_run_has_its_own_id_and_replaces_a_left_over_holder(self):
        (self.repo / HOLDER).parent.mkdir()
        (self.repo / HOLDER).write_text('{"kind": "render", "run": "old"}')
        ids = []
        for _ in range(2):
            self.pids.unlink(missing_ok=True)
            helper, pids = self.hanging()
            ids.append(self.holder())
            helper.proc.send_signal(signal.SIGTERM)
            self.assertEqual(helper.end()[0], 130)
            self.wait_gone(pids)
        self.assertNotEqual(ids[0], ids[1])

    def test_an_unexpected_error_still_ends_with_an_error_event(self):
        (self.remotion / 'src/videos/current-video/timing.ts').write_bytes(b'export const VIDEO_SLUG = "\xff";\n')
        code, final = self.helper('--preflight').end()
        self.assertEqual((code, final['event'], final['kind']), (1, 'error', 'failed'))
        self.assertTrue(final['message'].startswith('The graphics render stopped: '))

    def test_only_one_helper_at_a_time_for_a_remotion_project(self):
        busy = {'event': 'error', 'kind': 'refused',
                'message': 'Another graphics render is already running for this Remotion project.'}
        first, pids = self.hanging()
        during = listing(self.repo)
        self.assertEqual(self.real().end(), (2, busy))
        self.assertEqual(self.helper('--preflight').end(), (2, busy))
        self.assertEqual(listing(self.repo), during)
        first.proc.send_signal(signal.SIGTERM)
        self.assertEqual(first.end()[0], 130)
        self.assertEqual(self.helper('--preflight').end(), (0, {'event': 'ok'}))
        waiting = self.real()
        waiting.until('staged')
        staged = listing(self.staging)
        self.assertEqual(self.real().end(), (2, busy))
        self.assertEqual(self.helper('--preflight').end(), (2, busy))
        self.assertEqual(listing(self.staging), staged)
        waiting.send('done')
        self.assertEqual(waiting.end()[0], 0)
        self.assertEqual(self.helper('--preflight').end(), (0, {'event': 'ok'}))

    def test_a_failed_step_reports_its_output_and_keeps_the_new_timing(self):
        cases = {'timing': ('timing', 'The scene timing failed.', 'voiceover not found after token 7: version one brings rules', 1, 'old timing'),
                 'check:scene-fit': ('scene-fit', 'The scene check failed.', '  x Hook/SceneA: cue past the end [duration 12]', 2, 'new words'),
                 'check:backgrounds': ('backgrounds', 'The background check failed.', '  x Hook/SceneA: cue past the end [duration 12]', 3, 'new words')}
        for fail, (step, message, line, commands, timing) in cases.items():
            with self.subTest(step):
                self.build()
                before = self.publish_an_earlier_render()
                code, last = self.real(FAKE_FAIL=fail).end()
                self.assertEqual((code, last['event'], last['kind'], last['step'], last['message']),
                                 (1, 'error', 'failed', step, message))
                self.assertIn(line, last['tail'])
                self.assertIn(line, last['detail'])
                self.assertEqual(len(self.ran()), commands)
                self.assertEqual((self.repo / SHARED / 'scene-timing.json').read_text(), timing)
                self.assertFalse(self.staging.exists())
                self.assertEqual(listing(self.published), before)
                self.assertIn(line, self.log.read_text())

    def test_a_render_that_fails_after_a_segment_leaves_the_published_folder_byte_identical(self):
        before = self.publish_an_earlier_render()
        helper = self.real(FAKE_RENDER='fail')
        self.assertEqual(helper.until('segment')['file'], NAMES[1])
        code, last = helper.end()
        self.assertEqual((code, last['kind'], last['step'], last['message']), (1, 'failed', 'render', 'The render failed.'))
        self.assertEqual(last['detail'], ['SymbolicateableError: planned failure'])
        self.assertEqual(last['tail'][-1], 'SymbolicateableError: planned failure')
        self.assertEqual(listing(self.published), before)
        self.assertFalse(self.staging.exists())
        self.assertFalse(Path(self.ran()[-1]['tmp']).exists())

    def test_a_render_that_ends_without_the_whole_set_is_a_failure(self):
        for mode in ('short', 'no-manifest'):
            with self.subTest(mode):
                code, last = self.real(FAKE_RENDER=mode).end()
                self.assertEqual((code, last['step'], last['message']),
                                 (1, 'render', 'The render ended without the complete set of files.'))
                self.assertFalse(self.staging.exists())

    def test_an_error_carries_its_first_error_lines_and_the_last_forty_lines(self):
        code, last = self.real(FAKE_RENDER='noisy').end()
        self.assertEqual((code, last['tail']), (1, [f'line {number}' for number in range(20, 60)]))
        self.assertEqual(last['detail'], ['SymbolicateableError: planned failure'])
        code, last = self.real(FAKE_RENDER='short').end()
        self.assertEqual(last['detail'], ['3 segments (2 scenes + 1 gaps), 300 frames. Bundling…',
                                          f'  ✓ [2/3] frames 4-99 → {NAMES[1]}', f'Done. 2 clips → {self.staging}'])

    def test_a_script_that_cannot_start_is_a_failed_step(self):
        (self.remotion / 'node_modules/.bin/tsx').unlink()
        code, last = self.real().end()
        self.assertEqual((code, last['kind'], last['step']), (1, 'failed', 'render'))
        self.assertIn('No such file or directory', last['detail'][0])
        self.assertFalse(self.staging.exists())

    def test_cancel_stops_every_process_and_deletes_staging(self):
        before = self.publish_an_earlier_render()
        helper, pids = self.hanging()
        self.assertTrue(self.staging.is_dir())
        helper.proc.send_signal(signal.SIGTERM)
        self.assertEqual(helper.end(), (130, {'event': 'error', 'kind': 'cancelled',
                                              'message': 'The graphics render was cancelled.'}))
        self.wait_gone(pids)
        self.assertFalse(self.staging.exists())
        self.assertFalse(Path(self.ran()[-1]['tmp']).exists())
        self.assertEqual(listing(self.published), before)

    def test_a_script_that_ignores_the_signal_is_killed(self):
        helper, pids = self.hanging('stubborn')
        helper.proc.send_signal(signal.SIGTERM)
        self.assertEqual(helper.end()[0], 130)
        self.wait_gone(pids)
        self.assertFalse(self.staging.exists())

    def test_closing_standard_input_mid_render_stops_like_cancel(self):
        helper, pids = self.hanging()
        helper.proc.stdin.close()
        self.assertEqual(helper.end()[0], 130)
        self.assertEqual(helper.events[-1]['kind'], 'cancelled')
        self.wait_gone(pids)
        self.assertFalse(self.staging.exists())

    def test_after_staged_only_discard_deletes_and_the_next_run_starts_clean(self):
        helper = self.real()
        helper.until('staged')
        helper.proc.stdin.close()
        self.assertEqual(helper.end(), (0, {'event': 'closed'}))
        self.assertTrue((self.staging / NAMES[2]).is_file())
        (self.staging / 'leftover.txt').write_text('from the run before')
        helper = self.real()
        helper.until('staged')
        self.assertEqual(sorted(path.name for path in self.staging.iterdir()), ['.timeline-manifest.json', *NAMES])
        helper.proc.send_signal(signal.SIGTERM)
        self.assertEqual(helper.end()[0], 130)
        self.assertTrue((self.staging / NAMES[2]).is_file())

    def test_render_all_reuses_nothing_and_the_scale_variable_is_passed_on(self):
        helper = self.real('--all', GRAYCUT_GRAPHICS_SCALE='0.1')
        helper.until('staged')
        self.assertEqual(self.ran()[-1]['args'], ['scripts/render-timeline.ts', '--out', str(self.staging), '--scale', '0.1'])

    def project(self):
        project = self.root / 'project'
        (project / 'project.json').write_text('{}')
        return project

    def test_publish_puts_the_render_in_the_published_folder_without_waiting(self):
        project = self.project()
        source = videos(self)
        helper = self.real('--publish', str(project), **source)
        helper.proc.stdin.close()
        self.assertEqual(helper.end(), (0, {'event': 'done', 'published': str(self.published)}))
        self.assertIn('staged', [event['event'] for event in helper.events])
        self.assertEqual(sorted(path.name for path in self.published.iterdir()),
                         ['.graycut-publish', '.timeline-manifest.json', *NAMES])
        self.assertEqual((self.published / NAMES[1]).read_bytes(), (Path(source['FAKE_VIDEOS']) / NAMES[1]).read_bytes())
        self.assertFalse(self.staging.exists())
        self.assertFalse(Path(f'{self.published}.previous').exists())
        scenes = json.loads((project / 'graphics.json').read_text())['folders'][str(self.published)]['scenes']
        self.assertEqual({name: (scene['asset']['path'], round(scene['asset']['duration_s'], 1))
                          for name, scene in scenes.items()},
                         {'Hook__SceneA': (str(self.published / NAMES[1]), 1.0),
                          'Hook__SceneB': (str(self.published / NAMES[2]), 2.0)})
        self.assertFalse((project / 'graphics.pending.json').exists())

    def test_publish_replaces_an_earlier_render(self):
        project = self.project()
        self.publish_an_earlier_render()
        source = videos(self)
        helper = self.real('--publish', str(project), **source)
        helper.proc.stdin.close()
        self.assertEqual(helper.end(), (0, {'event': 'done', 'published': str(self.published)}))
        self.assertEqual(sorted(path.name for path in self.published.iterdir()),
                         ['.graycut-publish', '.timeline-manifest.json', *NAMES, 'logo.mov'])
        self.assertEqual([(self.published / name).read_bytes() for name in NAMES],
                         [(Path(source['FAKE_VIDEOS']) / name).read_bytes() for name in NAMES])
        self.assertEqual((self.published / 'logo.mov').read_text(), 'kept by hand')
        self.assertFalse(self.staging.exists())
        self.assertFalse(Path(f'{self.published}.previous').exists())

    def test_publish_to_a_folder_without_project_json_is_refused_and_changes_nothing(self):
        before = self.publish_an_earlier_render()
        for target in (self.root / 'project', self.root / 'gone', self.srt):
            for args in (['--preflight'], ['--srt', str(self.srt), '--log', str(self.log)]):
                with self.subTest(target=target.name, preflight=args == ['--preflight']):
                    repo = listing(self.repo)
                    code, last = self.helper(*args, '--publish', str(target)).end()
                    self.assertEqual((code, last['kind']), (2, 'refused'))
                    self.assertIn(str(target), last['message'])
                    self.assertEqual(listing(self.repo), repo)
        self.assertEqual(listing(self.published), before)
        self.assertEqual(self.ran(), [])
        self.assertFalse(self.log.exists())
        self.assertFalse((self.root / 'project/graphics.json').exists())

    def test_a_failed_render_with_publish_leaves_the_published_folder_byte_identical(self):
        project = self.project()
        before = self.publish_an_earlier_render()
        helper = self.real('--publish', str(project), FAKE_RENDER='fail')
        helper.proc.stdin.close()
        code, last = helper.end()
        self.assertEqual((code, last['kind'], last['step']), (1, 'failed', 'render'))
        self.assertEqual(listing(self.published), before)
        self.assertFalse(self.staging.exists())
        self.assertFalse((project / 'graphics.json').exists())

    def test_a_publish_that_cannot_happen_fails_and_removes_the_staging_folder(self):
        project = self.project()
        self.publish_an_earlier_render()
        (self.published / '.graycut-previous').write_text('in the way')
        before = listing(self.published)
        helper = self.real('--publish', str(project), **videos(self))
        helper.proc.stdin.close()
        code, last = helper.end()
        self.assertEqual((code, last['event'], last['kind']), (1, 'error', 'failed'))
        self.assertIn('.graycut-previous is in the way', last['message'])
        self.assertEqual(listing(self.published), before)
        self.assertFalse(self.staging.exists())
        self.assertFalse((project / 'graphics.json').exists())

    def test_render_one_needs_an_updated_repository(self):
        code, last = self.real('--only', 'Hook__SceneB', '--placed', 'Hook__SceneA').end()
        self.assertEqual((code, last), (2, {'event': 'error', 'kind': 'refused',
                                            'message': 'Render one needs an updated YouTube repo.'}))
        self.assertEqual(self.ran(), [])


class FrozenRenderTests(unittest.TestCase):
    def setUp(self):
        from graphics_fixture import Checkout
        self.c = Checkout(self)
        self.root, self.env = self.c.base, self.c.env

    def render(self, *args, **env):
        return Helper(self, '--video-folder', str(self.c.folder), '--srt', str(self.c.srt), '--log', str(self.c.log),
                      '--plan', str(self.c.brief), *args, **env)

    def live(self):
        return self.c.read(WORDS), self.c.read(TIMING)

    def runs_left(self):
        return sorted(p.name for p in (self.c.records / 'timing').glob('*'))

    def test_a_frozen_render_times_and_renders_the_clone_and_copies_its_timing_at_done(self):
        before = self.live()
        helper = self.render()
        helper.until('staged')
        clone = str(self.c.clone)
        freeze, timing, fit, backgrounds, render = self.c.ran()
        self.assertEqual((freeze['tool'], freeze['args']),
                         ('frozen-copy', [str(self.c.mg / 'scripts/frozen-copy.ts'), str(self.c.mg), clone]))
        self.assertEqual((timing['tool'], timing['args']),
                         ('timing', [SLUG, '--srt', str(self.c.srt), '--plan', str(self.c.brief), '--complete',
                                     '--out-root', clone]))
        self.assertEqual([(call['tool'], call['args'][1], call['cwd']) for call in (fit, backgrounds)],
                         [('npm', 'check:scene-fit', clone), ('npm', 'check:backgrounds', clone)])
        self.assertEqual((render['tool'], render['cwd'], render['args']),
                         ('render-timeline', clone, [f'{clone}/scripts/render-timeline.ts', '--frozen', '--out',
                                                     str(self.c.staging), '--reuse', str(self.c.published)]))
        self.assertEqual(render['timing'], '{"timed from": "new words"}\n')
        self.assertEqual(self.live(), before)
        helper.send('done')
        self.assertEqual(helper.end(), (0, {'event': 'done', 'note': 'live timing updated'}))
        self.assertEqual(self.live(), ((self.c.clone / 'src/videos/current-video/compositions/_shared/words.json').read_text(),
                                       '{"timed from": "new words"}\n'))
        self.assertEqual(self.runs_left(), [])
        self.assertFalse((self.c.records / 'pending.json').exists())

    def test_publish_copies_the_frozen_timing_like_done(self):
        project = self.root / 'project'
        project.mkdir(exist_ok=True)
        (project / 'project.json').write_text('{}')
        helper = self.render('--publish', str(project), **videos(self))
        helper.proc.stdin.close()
        self.assertEqual(helper.end(), (0, {'event': 'done', 'published': str(self.c.published),
                                            'note': 'live timing updated'}))
        self.assertEqual(self.live(), ((self.c.clone / 'src/videos/current-video/compositions/_shared/words.json').read_text(),
                                       '{"timed from": "new words"}\n'))
        self.assertEqual(self.runs_left(), [])
        self.assertTrue(self.c.published.is_dir())
        self.assertFalse(self.c.staging.exists())

    def test_a_draft_run_passes_the_flag_and_publishes(self):
        project = self.root / 'project'
        project.mkdir(exist_ok=True)
        (project / 'project.json').write_text('{}')
        helper = self.render('--draft', '--publish', str(project), **videos(self))
        helper.proc.stdin.close()
        self.assertEqual(helper.end(), (0, {'event': 'done', 'published': str(self.c.published),
                                            'note': 'live timing updated'}))
        self.assertTrue(self.c.published.is_dir())
        self.assertFalse(self.c.staging.exists())
        render = [call for call in self.c.ran() if call['tool'] == 'render-timeline'][-1]
        self.assertEqual(render['args'], [f'{self.c.clone}/scripts/render-timeline.ts', '--frozen', '--out', str(self.c.staging),
                                          '--reuse', str(self.c.published), '--draft'])

    def test_draft_with_all_is_an_argument_error_and_nothing_runs(self):
        done = subprocess.run([sys.executable, '-m', 'graycut.cli', 'graphics-render', '--video-folder', str(self.c.folder),
                               '--srt', str(self.c.srt), '--plan', str(self.c.brief), '--draft', '--all'],
                              env=self.env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(done.returncode, 2)
        self.assertIn('--draft cannot be used with --all', done.stderr)
        self.assertEqual(self.c.ran(), [])

    def test_an_older_render_script_refuses_a_draft_and_changes_nothing(self):
        self.c.write('motion-graphics/scripts/render-timeline.ts', 'const frozen = toggle("--frozen");\nconst staged = flag("--out");\n')
        self.c.published.mkdir(parents=True)
        (self.c.published / NAMES[0]).write_text('gap')
        before = (listing(self.c.published), self.live())
        for args in (('--preflight', '--draft'), ('--draft',)):
            with self.subTest(args):
                self.assertEqual(self.render(*args).end(),
                                 (2, {'event': 'error', 'kind': 'refused', 'message': DRAFTS_NEED_UPDATE}))
        self.assertEqual(self.c.ran(), [])
        self.assertFalse(self.c.log.exists())
        self.assertEqual((listing(self.c.published), self.live()), before)
        helper = self.render()
        helper.until('staged')
        self.assertNotIn('--draft', self.c.ran()[-1]['args'])
        helper.send('discard')
        self.assertEqual(helper.end(), (0, {'event': 'discarded'}))

    def test_a_creator_edit_while_waiting_for_place_keeps_the_creator_s_timing(self):
        helper = self.render()
        helper.until('staged')
        self.c.write(TIMING, 'edited by the creator\n')
        helper.send('done')
        self.assertEqual(helper.end(), (0, {'event': 'done', 'note': f'live timing not updated: {TIMING} changed'}))
        self.assertEqual(self.live(), ('old words\n', 'edited by the creator\n'))
        self.assertEqual(self.runs_left(), [])

    def test_a_timing_file_missing_from_the_clone_leaves_live_timing_in_place(self):
        helper = self.render()
        helper.until('staged')
        (self.c.clone / 'src/videos/current-video/compositions/_shared/words.json').unlink()
        helper.send('done')
        self.assertEqual(helper.end(), (0, {'event': 'done',
                                            'note': f'live timing not updated: the frozen copy has no {WORDS}'}))
        self.assertEqual(self.live(), ('old words\n', 'old timing\n'))
        self.assertEqual(self.runs_left(), [])
        self.assertFalse((self.c.records / 'pending.json').exists())

    def test_switching_the_active_video_while_staged_writes_no_timing(self):
        helper = self.render()
        helper.until('staged')
        self.c.write(CURRENT_TIMING, 'export const VIDEO_SLUG = "other-video";\n')
        helper.send('done')
        self.assertEqual(helper.end(), (0, {'event': 'done',
                                            'note': 'live timing not updated: the active video is now other-video'}))
        self.assertEqual(self.live(), ('old words\n', 'old timing\n'))
        self.assertEqual(self.runs_left(), [])

    def test_discard_and_a_failed_render_leave_live_timing_and_no_run_folder(self):
        helper = self.render()
        helper.until('staged')
        self.assertEqual(len(self.runs_left()), 1)
        helper.send('discard')
        self.assertEqual(helper.end(), (0, {'event': 'discarded'}))
        self.assertEqual(self.live(), ('old words\n', 'old timing\n'))
        self.assertEqual(self.runs_left(), [])
        code, last = self.render(FAKE_FAIL='check:backgrounds').end()
        self.assertEqual((code, last['step']), (1, 'backgrounds'))
        self.assertEqual(self.live(), ('old words\n', 'old timing\n'))
        self.assertEqual(self.runs_left(), [])

    def test_render_one_passes_its_target_and_placed_ids_and_surfaces_a_refusal_word_for_word(self):
        helper = self.render('--only', 'Hook__SceneB', '--placed', 'Hook__SceneA,Demo__SceneC', '--all')
        helper.until('staged')
        self.assertEqual(self.c.ran()[-1]['args'][1:], [
            '--frozen', '--out', str(self.c.staging), '--reuse', str(self.c.published),
            '--only', 'Hook__SceneB', '--placed', 'Hook__SceneA,Demo__SceneC'])
        helper.send('discard')
        helper.end()
        for refusal in ('Hook__SceneB would shorten 003__Hook__SceneB.mp4, which other projects may trim; use Render all, '
                        'and re-import in other projects that share the folder',
                        'Hook__SceneA would move from 002__Hook__SceneA.mov to 003__Hook__SceneA.mov; use Render all'):
            with self.subTest(refusal):
                helper = self.render('--only', 'Hook__SceneB', '--placed', '', FAKE_REFUSE=refusal)
                self.assertEqual(helper.end(), (2, {'event': 'error', 'kind': 'refused', 'message': refusal}))
                self.assertEqual(self.c.ran()[-1]['args'][-2:], ['--placed', ''])
                self.assertEqual(self.runs_left(), [])

    def test_a_video_with_the_old_plan_renders_from_the_checkout_as_before(self):
        self.c.write(f'videos/{SLUG}/visual-plan.md', '# Plan\n')
        helper = self.render()
        helper.until('staged')
        self.assertEqual([(call['tool'], call['cwd']) for call in self.c.ran()],
                         [('timing', str(self.c.mg)), ('npm', str(self.c.mg)), ('npm', str(self.c.mg)),
                          ('render-timeline', str(self.c.mg))])
        self.assertEqual(self.c.ran()[0]['args'], [SLUG, '--srt', str(self.c.srt)])
        self.assertEqual(self.c.ran()[-1]['args'], ['scripts/render-timeline.ts', '--out', str(self.c.staging),
                                                    '--reuse', str(self.c.published)])
        helper.send('done')
        self.assertEqual(helper.end(), (0, {'event': 'done'}))

    def test_a_left_over_clone_that_is_not_a_frozen_copy_does_not_block_the_render(self):
        (self.c.clone / 'src').mkdir(parents=True)
        (self.c.clone / 'src/half-deleted.tsx').write_text('left over')
        helper = self.render()
        helper.until('staged')
        self.assertEqual((self.c.clone / '.frozen-copy').read_text(), 'frozen')
        self.assertFalse((self.c.clone / 'src/half-deleted.tsx').exists())
        helper.send('discard')
        helper.end()

    def test_a_render_waits_behind_a_job_but_refuses_behind_an_undo(self):
        from graycut.graphics_adapter import CheckoutLock
        with CheckoutLock(self.c.lock_file, 'undo', 'u1'):
            self.assertEqual(self.render().end(), (2, {'event': 'error', 'kind': 'refused',
                                                       'message': 'A graphics Undo is running.'}))
        job = CheckoutLock(self.c.lock_file, 'job', 'j1').acquire()
        helper = self.render()
        self.assertEqual(helper.until('step'), {'event': 'step', 'step': 'waiting'})
        time.sleep(1.5)
        self.assertEqual(self.c.ran(), [])
        job.release()
        helper.until('staged')
        self.assertEqual([e for e in helper.events if e == {'event': 'step', 'step': 'waiting'}], [helper.events[0]])
        helper.send('discard')
        helper.end()
        waiting = self.c.records / 'apply-waiting.json'
        waiting.write_text(json.dumps({'pid': os.getpid(), 'job_id': 'j2', 'since': 'now'}))
        helper = self.render()
        self.assertEqual(helper.until('step'), {'event': 'step', 'step': 'waiting'})
        time.sleep(1.5)
        self.assertEqual(len(self.c.ran()), 5)
        waiting.unlink()
        helper.until('staged')
        helper.send('discard')
        helper.end()
        dead = subprocess.Popen(['/usr/bin/true'])
        dead.wait()
        waiting.write_text(json.dumps({'pid': dead.pid, 'job_id': 'j3', 'since': 'now'}))
        helper = self.render()
        self.assertEqual(helper.until('step'), {'event': 'step', 'step': 'freeze'})

    def unfinished(self, slug):
        from graycut.graphics_adapter import WriteSet
        from graycut.graphics_records import Transaction, job_dir, sha
        scene = f'{COMPOSITIONS}/Hook/SceneA.tsx'
        old = self.c.read(scene)
        folder = job_dir(self.c.repo, 'job1')
        (folder / 'after' / scene).parent.mkdir(parents=True)
        (folder / 'after' / scene).write_text('the job\'s scene')
        (folder / 'job.json').write_text(json.dumps({'job_id': 'job1', 'slug': slug, 'sections': ['Hook'],
                                                     'project': '/projects/first'}))
        txn = Transaction(self.c.repo, 'apply', 'job1', slug, WriteSet([f'{COMPOSITIONS}/Hook/'], [], {}),
                          [{'path': scene, 'before_sha': sha(self.c.repo / scene), 'after_sha': sha(folder / 'after' / scene)}])
        txn.begin()
        txn.move(txn.paths[0])
        self.assertEqual(self.c.read(scene), 'the job\'s scene')
        return scene, old

    def test_an_unfinished_apply_is_rolled_back_before_the_render_starts(self):
        scene, old = self.unfinished(SLUG)
        helper = self.render()
        self.assertEqual(helper.until('step'), {'event': 'step', 'step': 'freeze'})
        self.assertEqual(self.c.read(scene), old)
        self.assertFalse((self.c.records / 'pending.json').exists())
        self.assertEqual(json.loads((self.c.records / 'jobs/job1/journal.json').read_text())['state'], 'rolled_back')
        helper.until('staged')
        helper.send('discard')
        helper.end()

    def test_an_unfinished_apply_for_another_video_refuses_the_render(self):
        scene, _ = self.unfinished('other-video')
        code, last = self.render().end()
        self.assertEqual((code, last['kind']), (2, 'refused'))
        self.assertIn('belongs to the video other-video in the project /projects/first', last['message'])
        self.assertEqual(self.c.read(scene), 'the job\'s scene')
        self.assertEqual(self.c.ran(), [])


class TimedTests(unittest.TestCase):
    def setUp(self):
        self.c = Checkout(self)
        environment = patch.dict(os.environ, {'PATH': self.c.env['PATH'], 'FAKE_CALLS': str(self.c.calls)})
        environment.start()
        self.addCleanup(environment.stop)
        self.brief = self.c.project / 'trial.json'
        self.brief.write_text(json.dumps({'scenes': [{'section': 'Hook', 'id': 'SceneA', 'at': [0, 1]}],
                                          'words': [[0.5, 0.9, 'One'], [1.0, 1.4, 'two.'], [3.0, 3.5, 'Three.']]}))

    def test_timed_returns_the_timing_the_script_prints(self):
        self.assertEqual(RemotionAdapter(self.c.folder).timed(self.brief),
                         {'Hook': [{'id': 'SceneA', 'in': '0:00.500', 'out': '0:01.750'}]})
        self.assertEqual(self.c.ran()[-1]['args'], [SLUG, '--plan', str(self.brief), '--print'])

    def test_timed_refuses_a_failing_script_and_one_without_print(self):
        with patch.dict(os.environ, {'FAKE_FAIL': 'timing'}), self.assertRaises(Refused) as refused:
            RemotionAdapter(self.c.folder).timed(self.brief)
        self.assertEqual(str(refused.exception), 'The timing check failed: voiceover not found after token 7: version one brings rules')
        self.c.write('motion-graphics/scripts/scene-timing.py', 'print("old")\n')
        with self.assertRaises(Refused) as refused:
            RemotionAdapter(self.c.folder).timed(self.brief)
        self.assertEqual(str(refused.exception), TIMING_OLD)


if __name__ == '__main__':
    unittest.main()
