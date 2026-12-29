import dataclasses
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from graycut import graphics_workspace as gw
from graycut.graphics_adapter import Refused
from graycut.graphics_render import RemotionAdapter
from graphics_fixture import CURRENT, DEMO, HOOK, SHARED, SLUG, WORDS, Checkout

BRIEF = {'version': 1, 'scenes': [
    {'id': 'SceneA', 'section': 'Hook', 'sentence': 'First sentence.', 'mode': 'full'},
    {'id': 'SceneB', 'section': 'Hook', 'sentence': 'Second sentence.', 'mode': 'overlay'}]}
CAPTIONS = f'{CURRENT}/captions.json'


def git(ws, *args):
    return subprocess.run(['git', '-c', 'user.name=Helper', '-c', 'user.email=helper@example.com', '-c',
                           'commit.gpgsign=false', '-C', str(ws), *args], check=True, capture_output=True, text=True).stdout


class WorkspaceCase(unittest.TestCase):
    def setUp(self):
        self.c = Checkout(self)
        environment = patch.dict(os.environ, {'PATH': self.c.env['PATH'], 'FAKE_CALLS': str(self.c.calls)})
        environment.start()
        self.addCleanup(environment.stop)
        self.adapter = RemotionAdapter(self.c.folder)
        self.spec = self.adapter.workspace_spec()
        self.ctx = gw.JobContext(self.c.project, self.adapter, self.write_brief)
        self.write_set = self.spec.write_set(SLUG, ['Hook'])

    def write_brief(self, dest):
        dest.mkdir(parents=True, exist_ok=True)
        (dest / 'motion-graphics-brief.md').write_text('# Brief\n')
        (dest / 'motion-graphics-brief.json').write_text(json.dumps(BRIEF))
        return {'path': str(dest / 'motion-graphics-brief.md'), 'json_path': str(dest / 'motion-graphics-brief.json')}

    def reserve(self, job='j1', chat='chat-1', slug=SLUG, title='Fix the hook'):
        reservation = gw.reserve(self.adapter, slug, chat, job, str(self.c.project), title)
        self.addCleanup(reservation.release)
        return reservation

    def ready(self, job='j1'):
        ws = self.reserve(job).path
        gw.mirror(self.spec, self.c.repo, ws, SLUG)
        return ws, gw.prepare(self.ctx, ws, job)


class MirrorTests(WorkspaceCase):
    def test_first_fill_then_mirror_resets_the_workspace(self):
        for rel in ('motion-graphics/out/old.mov', 'motion-graphics/3d/model.glb', f'videos/{SLUG}/take.mov'):
            self.c.write(rel, 'big')
        ws, base = self.ready()
        link = ws / 'motion-graphics/sound-src'
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), str(self.c.repo / 'motion-graphics/sound-src'))
        self.assertEqual((ws / HOOK / 'SceneA.tsx').read_text(), self.c.read(f'{HOOK}/SceneA.tsx'))
        self.assertTrue((ws / 'motion-graphics/node_modules/.bin/tsx').is_file())
        self.assertTrue((ws / f'videos/{SLUG}/script.md').is_file())
        for rel in ('motion-graphics/out', 'motion-graphics/3d', f'videos/{SLUG}/take.mov', 'deals'):
            self.assertFalse((ws / rel).exists(), rel)

        (ws / HOOK / 'Leftover.tsx').write_text('export const Leftover = 1;\n')
        (ws / HOOK / 'out').mkdir()
        (ws / HOOK / 'out/frame.png').write_text('runtime')
        (ws / 'motion-graphics/.verify').mkdir()
        (ws / 'motion-graphics/.verify/report.json').write_text('{}')
        (ws / '.graycut-scratch/note.txt').write_text('scratch')
        real = self.c.repo / HOOK / 'SceneA.tsx'
        before = real.stat()
        real.write_text(real.read_text().replace('AbsoluteFill', 'AbsoluteFull'))
        os.utime(real, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(real.stat().st_size, before.st_size)

        gw.mirror(self.spec, self.c.repo, ws, SLUG)
        for rel in (f'{HOOK}/Leftover.tsx', f'{HOOK}/out', 'motion-graphics/.verify', '.graycut-scratch/note.txt'):
            self.assertFalse((ws / rel).exists(), rel)
        self.assertIn('AbsoluteFull', (ws / HOOK / 'SceneA.tsx').read_text())
        self.assertTrue(link.is_symlink())
        self.assertTrue((ws / '.graycut-scratch').is_dir())

    def test_a_replaced_link_becomes_a_link_again(self):
        ws, _ = self.ready()
        link = ws / 'motion-graphics/sound-src'
        link.unlink()
        link.mkdir()
        (link / 'click.wav').write_text('helper copy')
        gw.mirror(self.spec, self.c.repo, ws, SLUG)
        self.assertTrue(link.is_symlink())
        self.assertEqual(self.c.read('motion-graphics/sound-src/click.wav'), 'wav bytes')

    def test_a_folder_the_helper_turned_into_a_link_never_lets_the_mirror_write_through_it(self):
        self.c.write('motion-graphics/out/published.mov', 'render')
        outside = self.c.base / 'outside'
        outside.mkdir()
        (outside / 'mine.txt').write_text('keep')
        ws, _ = self.ready()
        shutil.rmtree(ws / 'motion-graphics')
        (ws / 'motion-graphics').symlink_to(self.c.mg)
        shutil.rmtree(ws / '.claude')
        (ws / '.claude').symlink_to(outside)
        gw.mirror(self.spec, self.c.repo, ws, SLUG)
        self.assertEqual(self.c.read('motion-graphics/out/published.mov'), 'render')
        self.assertEqual((outside / 'mine.txt').read_text(), 'keep')
        self.assertFalse((ws / 'motion-graphics').is_symlink())
        self.assertFalse((ws / '.claude').is_symlink())
        self.assertTrue((ws / '.claude/settings.json').is_file())


    def test_a_workspace_folder_reached_through_a_link_never_lets_the_mirror_delete_through_it(self):
        fake = self.c.base / 'fake-checkout'
        (fake / 'motion-graphics/out').mkdir(parents=True)
        (fake / 'motion-graphics/out/real.mov').write_text('real render')
        ws, _ = self.ready()
        shutil.rmtree(ws)
        ws.symlink_to(fake)
        gw.mirror(self.spec, self.c.repo, ws, SLUG)
        self.assertEqual((fake / 'motion-graphics/out/real.mov').read_text(), 'real render')
        self.assertFalse(ws.is_symlink())
        shutil.rmtree(ws)
        moved = self.c.base / 'moved-workspaces'
        ws.parent.rename(moved)
        ws.parent.symlink_to(moved)
        moved.joinpath(ws.name).symlink_to(fake)
        with self.assertRaises(gw.Failed):
            gw.mirror(self.spec, self.c.repo, ws, SLUG)
        self.assertEqual((fake / 'motion-graphics/out/real.mov').read_text(), 'real render')

class PrepareTests(WorkspaceCase):
    def test_brief_reaches_the_workspace_before_the_timing_runs(self):
        probe = self.c.base / 'probe.json'
        spec = dataclasses.replace(self.spec, timing_command=lambda ws, slug, brief: [
            sys.executable, '-c', 'import shutil, sys; shutil.copy(sys.argv[1], sys.argv[2])', str(brief), str(probe)])
        with patch.object(self.adapter, 'workspace_spec', return_value=spec):
            ws, base = self.ready()
        self.assertEqual(json.loads(probe.read_text()), BRIEF)
        self.assertEqual(json.loads((self.c.project / 'graphics/jobs/j1/motion-graphics-brief.json').read_text()), BRIEF)
        self.assertEqual((ws / f'videos/{SLUG}/motion-graphics-brief.md').read_text(), '# Brief\n')

    def test_the_frames_a_brief_borrows_travel_with_it_and_leave_with_it(self):
        def with_ref(dest):
            written = self.write_brief(dest)
            (dest / 'motion-graphics-refs').mkdir()
            (dest / 'motion-graphics-refs/SceneB-1.jpg').write_bytes(b'\xff\xd8jpeg')
            scenes = [*BRIEF['scenes'][:1], {**BRIEF['scenes'][1], 'refs': [
                {'asset_id': 'sc1', 'source_s': 2.5, 'path': 'motion-graphics-refs/SceneB-1.jpg'}]}]
            Path(written['json_path']).write_text(json.dumps({**BRIEF, 'scenes': scenes}))
            return written

        ws, first = self.ready()
        videos = ws / f'videos/{SLUG}'
        (videos / 'motion-graphics-refs').mkdir()
        (videos / 'motion-graphics-refs/Stale-1.jpg').write_bytes(b'old')
        gw.prepare(dataclasses.replace(self.ctx, write_brief=with_ref), ws, 'j2', first.commit)
        path = json.loads((videos / 'motion-graphics-brief.json').read_text())['scenes'][1]['refs'][0]['path']
        self.assertEqual((videos / path).read_bytes(), b'\xff\xd8jpeg')
        self.assertEqual(sorted(p.name for p in (videos / 'motion-graphics-refs').iterdir()), ['SceneB-1.jpg'])
        gw.prepare(self.ctx, ws, 'j3')
        self.assertFalse((videos / 'motion-graphics-refs').exists())

    def test_a_brief_that_is_a_link_in_the_repo_is_replaced_never_written_through(self):
        shared = self.c.base / 'shared-brief.md'
        shared.write_text('shared\n')
        (self.c.folder / 'motion-graphics-brief.md').symlink_to(shared)
        ws, _ = self.ready()
        brief = ws / f'videos/{SLUG}/motion-graphics-brief.md'
        self.assertEqual(shared.read_text(), 'shared\n')
        self.assertFalse(brief.is_symlink())
        self.assertEqual(brief.read_text(), '# Brief\n')

    def test_the_timing_is_written_into_the_workspace_and_recorded_in_the_base(self):
        ws, base = self.ready()
        timing = [call for call in self.c.ran() if call['tool'] == 'timing']
        self.assertEqual(timing[0]['args'], [SLUG, '--plan', str(ws / f'videos/{SLUG}/motion-graphics-brief.json'),
                                             '--out-root', str(ws / 'motion-graphics')])
        self.assertEqual((ws / WORDS).read_text(), '["brief words"]\n')
        self.assertEqual(self.c.read(WORDS), 'old words\n')
        self.assertEqual(base.scenes, [['Hook__SceneA', 'First sentence.', 'full'],
                                       ['Hook__SceneB', 'Second sentence.', 'overlay']])
        self.assertEqual(base.sections, ['Hook'])
        self.assertEqual(base.unresolved, [])
        self.assertEqual(sorted(base.facts.scenes), ['Demo__SceneC', 'Hook__SceneA', 'Hook__SceneB'])
        self.assertEqual(set(base.generated), {WORDS, f'{SHARED}/scene-timing.json'})
        self.assertEqual(git(ws, 'rev-parse', 'HEAD').strip(), base.commit)
        tracked = git(ws, 'ls-files').splitlines()
        self.assertIn(f'{HOOK}/SceneA.tsx', tracked)
        self.assertNotIn(WORDS, tracked)
        self.assertFalse([path for path in tracked if '/node_modules/' in path])

    def test_a_failing_timing_ends_the_job_with_its_last_line_before_any_commit(self):
        with patch.dict(os.environ, {'FAKE_FAIL': 'timing'}), self.assertRaises(gw.Failed) as failed:
            self.ready()
        self.assertEqual(str(failed.exception), 'voiceover not found after token 7: version one brings rules')
        ws = gw.workspace_path(self.c.repo, SLUG)
        self.assertFalse((ws / '.git').exists())

    def test_an_unbuilt_scene_and_the_files_changed_since_the_last_job(self):
        self.c.write(f'{HOOK}/index.tsx', self.c.read(f'{HOOK}/index.tsx').replace('  SceneB,\n', ''))
        ws, first = self.ready()
        self.assertEqual(first.unresolved, ['Hook__SceneB'])
        self.c.write(f'{HOOK}/SceneA.tsx', 'export const SceneA = () => null;\n')
        gw.mirror(self.spec, self.c.repo, ws, SLUG)
        second = gw.prepare(self.ctx, ws, 'j2', first.commit)
        self.assertEqual(second.changed, [f'{HOOK}/SceneA.tsx'])

    def test_a_gitfile_left_by_the_helper_never_commits_into_the_repo_it_points_at(self):
        real = self.c.base / 'real-repo'
        real.mkdir()
        git(real, 'init', '-q')
        git(real, 'commit', '-q', '--allow-empty', '-m', 'real')
        head = git(real, 'rev-parse', 'HEAD')
        ws, first = self.ready()
        moved = self.c.base / 'moved.git'
        (ws / '.git').rename(moved)
        (ws / '.git').write_text(f'gitdir: {moved}\n')
        self.assertEqual(gw.change_set(ws, first.commit, self.spec, self.write_set, first.generated).refused,
                         ["The workspace's base commit is missing."])
        (ws / '.git').write_text(f'gitdir: {real}/.git\n')
        gw.mirror(self.spec, self.c.repo, ws, SLUG)
        second = gw.prepare(self.ctx, ws, 'j2')
        self.assertEqual(git(real, 'rev-parse', 'HEAD'), head)
        self.assertTrue((ws / '.git').is_dir())
        self.assertEqual(git(ws, 'rev-parse', 'HEAD').strip(), second.commit)


    def test_a_commondir_file_left_by_the_helper_never_moves_the_refs_of_the_repo_it_names(self):
        real = self.c.base / 'real-repo'
        real.mkdir()
        git(real, 'init', '-q')
        git(real, 'commit', '-q', '--allow-empty', '-m', 'real')
        refs = git(real, 'for-each-ref')
        ws, _ = self.ready()
        (ws / '.git/commondir').write_text(f'{real}/.git\n')
        gw.mirror(self.spec, self.c.repo, ws, SLUG)
        gw.prepare(self.ctx, ws, 'j2')
        self.assertEqual(git(real, 'for-each-ref'), refs)

class ChangeSetTests(WorkspaceCase):
    def changes(self, ws, base):
        return gw.change_set(ws, base.commit, self.spec, self.write_set, base.generated)

    def test_every_change_appears_whatever_the_helper_did_with_git(self):
        ws, base = self.ready()
        self.assertEqual(self.changes(ws, base), gw.ChangeSet([], [], []))
        (ws / HOOK / 'SceneA.tsx').write_text('export const SceneA = () => <Title />;\n')
        (ws / HOOK / 'SceneB.tsx').unlink()
        (ws / HOOK / 'Title.tsx').write_text('export const Title = () => null;\n')
        git(ws, 'add', '-A')
        git(ws, 'commit', '-qm', 'helper commit')
        (ws / HOOK / 'index.tsx').write_text((ws / HOOK / 'index.tsx').read_text() + '// note\n')
        (ws / HOOK / 'Badge.tsx').write_text('export const Badge = () => null;\n')
        git(ws, 'add', '-A')
        git(ws, 'commit', '-qm', 'second helper commit')
        git(ws, 'reset', '-q', base.commit)
        (ws / CAPTIONS).write_text('{"regenerated": true}\n')
        (ws / '.git/info/exclude').write_text('*.tsx\n')
        self.assertEqual(self.changes(ws, base), gw.ChangeSet([
            gw.Change(f'{HOOK}/Badge.tsx', 'add', '100644'),
            gw.Change(f'{HOOK}/SceneA.tsx', 'modify', '100644'),
            gw.Change(f'{HOOK}/SceneB.tsx', 'delete', '100644'),
            gw.Change(f'{HOOK}/Title.tsx', 'add', '100644'),
            gw.Change(f'{HOOK}/index.tsx', 'modify', '100644')], [CAPTIONS], []))

    def test_a_missing_base_commit_is_refused(self):
        ws, base = self.ready()
        self.assertEqual(gw.change_set(ws, '0' * 40, self.spec, self.write_set, base.generated).refused,
                         ["The workspace's base commit is missing."])

    def test_each_forbidden_change_is_refused_with_its_path(self):
        self.c.write('motion-graphics/public/icons/b.png', 'b bytes')
        self.c.write('motion-graphics/.gitignore', 'out\n')
        ws, base = self.ready()
        (ws / DEMO / 'SceneC.tsx').write_text('export const SceneC = () => null;\n')
        (ws / 'motion-graphics/public/icons/a.png').write_text('changed')
        (ws / 'motion-graphics/public/icons/b.png').unlink()
        (ws / 'motion-graphics/public/icons/new.png').write_text('new icon')
        (ws / 'motion-graphics/.gitignore').write_text('out\nbuild\n')
        (ws / HOOK / '.gitignore').write_text('*.png\n')
        (ws / HOOK / 'vendor/.git').mkdir(parents=True)
        (ws / HOOK / 'vendor/lib.ts').write_text('export {};\n')
        (ws / HOOK / 'out').mkdir()
        (ws / HOOK / 'out/Clip.tsx').write_text('export const Clip = 1;\n')
        (ws / HOOK / 'Link.tsx').symlink_to('/etc/hosts')
        reasons = self.changes(ws, base).refused
        self.assertEqual(sorted(reasons), sorted([
            f'{DEMO}/SceneC.tsx is outside the files a graphics fix may change.',
            'motion-graphics/.gitignore is a .gitignore file; ignore rules may not be changed.',
            f'{HOOK}/.gitignore is a .gitignore file; ignore rules may not be changed.',
            f'{HOOK}/Link.tsx is a symbolic link.',
            f'{HOOK}/out/Clip.tsx is a new file that the repo ignores.',
            f'{HOOK}/vendor/.git is a nested git repository.',
            'motion-graphics/public/icons/a.png already exists and may not be changed or deleted; save a new file instead.',
            'motion-graphics/public/icons/b.png already exists and may not be changed or deleted; save a new file instead.']))

    def test_a_gitlink_is_refused(self):
        ws, base = self.ready()
        nested = ws / HOOK / 'vendor'
        nested.mkdir()
        git(nested, 'init', '-q')
        (nested / 'lib.ts').write_text('export {};\n')
        git(nested, 'add', '-A')
        git(nested, 'commit', '-qm', 'vendor')
        self.assertIn(f'{HOOK}/vendor is a nested git repository.', self.changes(ws, base).refused)

    def test_a_nested_repository_without_a_commit_is_refused(self):
        ws, base = self.ready()
        nested = ws / 'motion-graphics/src/vendor'
        nested.mkdir()
        git(nested, 'init', '-q')
        (nested / 'lib.ts').write_text('export {};\n')
        refused = self.changes(ws, base).refused
        self.assertEqual(len(refused), 1)
        self.assertIn('motion-graphics/src/vendor', refused[0])


class ReserveTests(WorkspaceCase):
    def test_another_chat_is_refused_by_name(self):
        held = self.reserve('j1', 'chat-1', title='Fix the hook')
        with self.assertRaises(Refused) as refused:
            gw.reserve(self.adapter, SLUG, 'chat-2', 'j2', str(self.c.project), 'Other chat')
        self.assertEqual(str(refused.exception),
                         "Another chat's graphics job is using the workspace (chat Fix the hook).")
        held.release()
        self.reserve('j2', 'chat-2', title='Other chat')

    def test_in_use_is_true_only_while_a_workspace_of_the_checkout_is_reserved(self):
        self.assertFalse((self.c.base / '.graycut-workspaces').exists())
        self.assertFalse(gw.in_use(self.c.repo))
        held = self.reserve('j1')
        self.assertTrue(gw.in_use(self.c.repo))
        held.release()
        self.assertFalse(gw.in_use(self.c.repo))
        self.reserve('j2', slug='other-video')
        self.assertTrue(gw.in_use(self.c.repo))

    def test_a_workspace_for_another_slug_is_deleted_only_when_free(self):
        free = self.reserve('j1', slug='old-video')
        free.path.mkdir(parents=True)
        (free.path / 'file.txt').write_text('old')
        free.release()
        held = self.reserve('j2', slug='held-video')
        held.path.mkdir(parents=True)
        self.reserve('j3')
        self.assertFalse(free.path.exists())
        self.assertTrue(held.path.exists())
        self.assertEqual(held.path.parent, self.c.base / '.graycut-workspaces')

    def test_a_workspaces_folder_reached_through_a_link_is_refused_and_deletes_nothing(self):
        parent = gw.workspace_path(self.c.repo, SLUG).parent
        elsewhere = self.c.base / 'elsewhere'
        other = elsewhere / f'{gw.checkout_id(self.c.repo)}-other'
        other.mkdir(parents=True)
        (other / 'keep.txt').write_text('keep')
        parent.symlink_to(elsewhere)
        with self.assertRaises(Refused):
            gw.reserve(self.adapter, SLUG, 'chat-1', 'j1', str(self.c.project), 'Fix the hook')
        self.assertEqual((other / 'keep.txt').read_text(), 'keep')


class LeftoverTests(WorkspaceCase):
    def spawn(self, code, **options):
        proc = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, text=True, **options)
        self.addCleanup(proc.wait)
        return proc

    def gone(self, pid):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.05)
        return False

    def test_the_worker_tree_is_ended_and_strangers_are_listed(self):
        from graycut.graphics_preview import started
        ws = self.reserve().path
        ws.mkdir(parents=True)
        since = datetime.now().replace(microsecond=0).isoformat()
        time.sleep(1.1)
        worker = self.spawn('import subprocess, sys, time\n'
                            'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], '
                            'start_new_session=True)\nprint(child.pid, flush=True)\ntime.sleep(60)',
                            start_new_session=True)
        descendant = int(worker.stdout.readline())
        stranger = self.spawn('import subprocess, sys\n'
                              'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], '
                              f'cwd={str(ws)!r}, start_new_session=True)\nprint(child.pid, flush=True)')
        detached = int(stranger.stdout.readline())
        stranger.wait()
        self.addCleanup(lambda: os.kill(detached, signal.SIGKILL) if not self.gone(detached) else None)
        job = {'started_at': since, 'verifier': None,
               'worker': {'pid': worker.pid, 'pgid': worker.pid, 'started': started(worker.pid)}}
        left = gw.end_leftovers(job, ws)
        self.assertEqual(worker.wait(timeout=10), -signal.SIGTERM)
        self.assertTrue(self.gone(descendant))
        os.kill(detached, 0)
        self.assertEqual([entry['pid'] for entry in left], [detached])

    def test_a_reused_pid_is_not_ended(self):
        ws = self.reserve().path
        ws.mkdir(parents=True)
        other = self.spawn('import time; time.sleep(60)', start_new_session=True)
        self.addCleanup(other.kill)
        job = {'started_at': '2026-01-01T00:00:00', 'verifier': None,
               'worker': {'pid': other.pid, 'pgid': other.pid, 'started': 'Thu Jan  1 00:00:00 2026'}}
        gw.end_leftovers(job, ws)
        self.assertIsNone(other.poll())


if __name__ == '__main__':
    unittest.main()
