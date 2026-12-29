import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from graycut import graphics_records
from graycut.graphics_adapter import Busy, CheckoutLock, Refused, WriteSet, read_holder, take_lock, wait_for
from graycut.graphics_records import (TIMING_PATHS, UNFINISHED, Conflict, Transaction, create_exclusive, discard,
                                      job_dir, prune, reconcile, records_dir, swap, timing_dir)

SLUG = 'demo-video'
HOOK = 'motion-graphics/src/videos/current-video/compositions/Hook/'
A, B, C = HOOK + 'SceneA.tsx', HOOK + 'SceneB.tsx', HOOK + 'SceneC.tsx'
ICON = 'motion-graphics/public/icons/new.png'
LOG = '.claude/skills/video-style-guide/references/feedback-log.md'
WORDS, TIMING = TIMING_PATHS
WRITE_SET = WriteSet(folders=[HOOK], add_only=['motion-graphics/public/icons/'], merge={LOG: 'feedback-log'})


class Crash(BaseException):
    pass


def digest(data):
    return None if data is None else hashlib.sha256(data).hexdigest()


def crash_on(call):
    real, calls = swap, []

    def fake(a, b):
        calls.append(a)
        if len(calls) == call:
            raise Crash()
        real(a, b)
    return fake


def save_before_swap(data, target):
    real, done = swap, []

    def fake(a, b):
        if not done and Path(b) == target:
            done.append(b)
            Path(b).write_bytes(data)
        real(a, b)
    return fake


def tree(folder):
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(Path(folder).rglob('*')) if p.is_file()}


class RecordsCase(unittest.TestCase):
    def where(self):
        return None

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(dir=self.where()))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.repo = self.base / 'yt'
        self.project = Path(tempfile.mkdtemp()) / 'Demo.thegraycut'
        self.project.mkdir()
        self.addCleanup(shutil.rmtree, self.project.parent, True)
        for rel, data in {A: b'a base', B: b'b base', LOG: b'## FB-1 \xe2\x80\x94 first\n',
                          WORDS: b'words base', TIMING: b'timing base', 'motion-graphics/public/icons/a.png': b'png'}.items():
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / rel).write_bytes(data)

    def job(self, job_id='j1', slug=SLUG, started_at='2026-11-19T10:00:00', **more):
        folder = job_dir(self.repo, job_id)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'job.json').write_text(json.dumps({
            'job_id': job_id, 'slug': slug, 'project': str(self.project), 'sections': ['Hook'],
            'started_at': started_at, 'protected': False, **more}))
        return folder

    def apply(self, changes, job_id='j1', slug=SLUG):
        folder = self.job(job_id, slug)
        paths = []
        for rel, after, phase in changes:
            if after is not None:
                (folder / 'after' / rel).parent.mkdir(parents=True, exist_ok=True)
                (folder / 'after' / rel).write_bytes(after)
            before = (self.repo / rel).read_bytes() if (self.repo / rel).exists() else None
            paths.append({'path': rel, 'phase': phase, 'before_sha': digest(before), 'after_sha': digest(after)})
        txn = Transaction(self.repo, 'apply', job_id, slug, WRITE_SET, paths)
        txn.begin()
        return txn

    def timing(self, run_id='r1', slug=SLUG):
        folder = timing_dir(self.repo, run_id)
        paths = []
        for rel, data in ((WORDS, b'words run'), (TIMING, b'timing run')):
            (folder / 'run' / rel).parent.mkdir(parents=True, exist_ok=True)
            (folder / 'run' / rel).write_bytes(data)
            paths.append({'path': rel, 'before_sha': digest((self.repo / rel).read_bytes()), 'after_sha': digest(data)})
        txn = Transaction(self.repo, 'timing', run_id, slug, None, paths)
        txn.begin()
        return txn

    def journal(self, job_id='j1', where=None):
        return json.loads(((where or job_dir(self.repo, job_id)) / 'journal.json').read_text())

    def reconcile(self, slug=SLUG, locked=True):
        return reconcile(self.repo, slug, lambda slug, sections: WRITE_SET, locked=locked)

    def pending(self):
        return records_dir(self.repo) / 'pending.json'

    def scene_files(self):
        return sorted(p.name for p in (self.repo / HOOK).iterdir())

    def check_rollback_after_a_crash(self):
        txn = self.apply([(A, b'a after', 3), (B, b'b after', 3)])
        before = tree(self.repo)
        with patch.object(graphics_records, 'swap', crash_on(2)), self.assertRaises(Crash):
            for entry in txn.paths:
                txn.move(entry)
        self.assertEqual((self.repo / A).read_bytes(), b'a after')
        found = self.reconcile()
        self.assertIsNone(found.refused)
        self.assertEqual([(d['id'], d['state']) for d in found.done], [('j1', 'rolled_back')])
        self.assertEqual(tree(self.repo), before)
        self.assertEqual(self.scene_files(), ['SceneA.tsx', 'SceneB.tsx'])
        self.assertFalse(self.pending().exists())
        self.assertEqual(self.journal()['state'], 'rolled_back')
        self.assertEqual(self.reconcile().done, [])

    def check_finish_after_commit(self):
        txn = self.apply([(A, b'a after', 3), (C, b'c new', 3)])
        for entry in txn.paths:
            txn.move(entry)
        entry = '\n## FB-2 \xe2\x80\x94 amber title\n'
        txn.commit({LOG: [entry]})
        found = self.reconcile()
        self.assertEqual([(d['id'], d['state']) for d in found.done], [('j1', 'finished')])
        self.assertEqual(((self.repo / A).read_bytes(), (self.repo / C).read_bytes()), (b'a after', b'c new'))
        self.assertEqual((self.repo / LOG).read_text(), '## FB-1 — first\n' + entry)
        self.assertEqual(job_dir(self.repo, 'j1').joinpath('before', A).read_bytes(), b'a base')
        index = json.loads((records_dir(self.repo) / 'index.json').read_text())
        self.assertEqual([(a['job_id'], a['slug']) for a in index['applied']], [('j1', SLUG)])
        self.assertFalse(self.pending().exists())
        self.assertEqual(self.journal()['state'], 'finished')
        self.assertEqual(self.scene_files(), ['SceneA.tsx', 'SceneB.tsx', 'SceneC.tsx'])


class RecordsTests(RecordsCase):
    def test_01_swap_and_exclusive_create_move_bytes_without_loss(self):
        one, two, three = self.base / 'one', self.base / 'two', self.base / 'three'
        one.write_bytes(b'first')
        two.write_bytes(b'second')
        swap(one, two)
        self.assertEqual((one.read_bytes(), two.read_bytes()), (b'second', b'first'))
        create_exclusive(one, three)
        self.assertEqual((one.exists(), three.read_bytes()), (False, b'second'))
        one.write_bytes(b'again')
        with self.assertRaises(FileExistsError):
            create_exclusive(one, two)
        self.assertEqual((one.read_bytes(), two.read_bytes()), (b'again', b'first'))

    def test_02_a_crash_after_the_first_swap_is_rolled_back(self):
        self.check_rollback_after_a_crash()

    def test_03_a_crash_after_commit_is_finished(self):
        self.check_finish_after_commit()

    def test_04_a_save_before_the_swap_stays_and_every_version_is_kept(self):
        txn = self.apply([(A, b'a after', 3)])
        with patch.object(graphics_records, 'swap', save_before_swap(b'a creator', self.repo / A)), \
                self.assertRaises(Conflict) as raised:
            txn.move(txn.paths[0])
        self.assertIn(A, str(raised.exception))
        self.assertEqual((self.repo / A).read_bytes(), b'a creator')
        self.assertEqual(self.scene_files(), ['SceneA.tsx', 'SceneB.tsx'])
        folder = job_dir(self.repo, 'j1')
        [conflict] = self.journal()['conflicts']
        self.assertEqual(conflict['path'], A)
        self.assertEqual(sorted((folder / v).read_bytes() for v in conflict['versions']), [b'a after', b'a creator'])
        self.assertTrue(all(v.startswith('conflict/') for v in conflict['versions']))
        self.assertTrue(json.loads((folder / 'job.json').read_text())['protected'])

    def test_05_a_save_during_the_rollback_is_kept(self):
        txn = self.apply([(A, b'a after', 3), (B, b'b after', 3)])
        with patch.object(graphics_records, 'swap', crash_on(2)), self.assertRaises(Crash):
            for entry in txn.paths:
                txn.move(entry)
        with patch.object(graphics_records, 'swap', save_before_swap(b'a creator', self.repo / A)):
            found = self.reconcile()
        self.assertEqual((self.repo / A).read_bytes(), b'a creator')
        self.assertEqual((self.repo / B).read_bytes(), b'b base')
        self.assertEqual(self.scene_files(), ['SceneA.tsx', 'SceneB.tsx'])
        [done] = found.done
        self.assertEqual(done['state'], 'rolled_back')
        [conflict] = done['conflicts']
        folder = job_dir(self.repo, 'j1')
        self.assertEqual(conflict['path'], A)
        self.assertIn(b'a creator', [(folder / v).read_bytes() for v in conflict['versions']])
        self.assertEqual((folder / 'before' / A).read_bytes(), b'a base')
        self.assertTrue(json.loads((folder / 'job.json').read_text())['protected'])
        self.assertFalse(self.pending().exists())

    def test_a_crash_while_copying_never_installs_a_partial_file(self):
        def partial(src, dst, mode='xb'):
            Path(dst).write_bytes(b'part')
            raise Crash()
        for n, rel in enumerate((A, C)):
            txn = self.apply([(rel, b'the whole new file', 3)], job_id=f'j{n}')
            before = tree(self.repo)
            with patch.object(graphics_records, '_copy', partial), self.assertRaises(Crash):
                txn.move(txn.paths[0])
            self.assertEqual([d['state'] for d in self.reconcile().done], ['rolled_back'])
            self.assertEqual(tree(self.repo), before)

    def test_a_long_file_name_lands_and_its_leftover_partial_copy_is_cleaned(self):
        rel, copies = HOOK + 'S' * 236 + '.tsx', []

        def partial(src, dst, mode='xb'):
            copies.append(Path(dst))
            Path(dst).write_bytes(b'part')
            raise Crash()
        txn = self.apply([(rel, b'long name', 3)], job_id='a' * 32)
        txn.move(txn.paths[0])
        self.assertEqual((self.repo / rel).read_bytes(), b'long name')
        txn = self.apply([(rel, b'longer name', 3)], job_id='b' * 32)
        with patch.object(graphics_records, '_copy', partial), self.assertRaises(Crash):
            txn.move(txn.paths[0])
        self.assertEqual([d['state'] for d in self.reconcile().done], ['rolled_back'])
        self.assertEqual((self.repo / rel).read_bytes(), b'long name')
        self.assertEqual(copies[0].parent, (self.repo / rel).parent)
        self.assertFalse(copies[0].exists())

    def test_a_file_with_the_longest_allowed_name_is_kept_and_deleted(self):
        rel = HOOK + 'S' * 251 + '.tsx'
        (self.repo / rel).write_bytes(b'longest name')
        graphics_records.keep_copy(self.repo / rel, self.base / 'kept' / rel)
        self.assertEqual((self.base / 'kept' / rel).read_bytes(), b'longest name')
        txn = self.apply([(rel, None, 3)])
        txn.move(txn.paths[0])
        txn.commit()
        txn.finish()
        txn.end()
        self.assertFalse((self.repo / rel).exists())
        self.assertEqual((job_dir(self.repo, 'j1') / 'before' / rel).read_bytes(), b'longest name')
        self.assertEqual(self.journal()['state'], 'finished')

    def test_a_kept_copy_leaves_a_neighbour_named_like_a_temp_file_alone(self):
        kept = self.base / 'kept' / HOOK
        for name, data in (('.graycut-copy', b'repo file'), ('S' * 251 + '.tsx', b'other')):
            (self.repo / HOOK / name).write_bytes(data)
            graphics_records.keep_copy(self.repo / HOOK / name, kept / name)
        self.assertEqual(sorted((p.name, p.read_bytes()) for p in kept.iterdir()),
                         [('.graycut-copy', b'repo file'), ('S' * 251 + '.tsx', b'other')])

    def test_06_another_active_video_touches_nothing_and_discard_keeps_the_job(self):
        txn = self.apply([(A, b'a after', 3)])
        txn.move(txn.paths[0])
        before = tree(self.base)
        found = self.reconcile('other-video')
        self.assertEqual(found.done, [])
        self.assertIn(SLUG, found.refused)
        self.assertIn(str(self.project), found.refused)
        self.assertEqual(tree(self.base), before)
        shown = 'apply/j1/' + json.loads(self.pending().read_text())['attempt']
        with self.assertRaises(Refused):
            discard(self.repo, confirm=False, expected=shown)
        self.assertEqual(tree(self.base), before)
        self.assertEqual(discard(self.repo, confirm=True, expected=shown), 'j1')
        folder = job_dir(self.repo, 'j1')
        self.assertFalse(self.pending().exists())
        self.assertTrue((folder / 'discarded-pending.json').exists())
        self.assertEqual(self.journal()['state'], 'discarded')
        self.assertTrue(json.loads((folder / 'job.json').read_text())['protected'])
        self.assertEqual((self.repo / A).read_bytes(), b'a after')
        self.assertEqual(self.reconcile('other-video').refused, None)

    def test_07_an_unlocked_read_acts_on_nothing(self):
        txn = self.timing()
        txn.move(txn.paths[0])
        before = tree(self.base)
        self.assertEqual((self.reconcile(locked=False).done, self.reconcile(locked=False).refused), ([], None))
        self.assertEqual(tree(self.base), before)
        self.pending().unlink()
        txn = self.apply([(A, b'a after', 3)])
        txn.move(txn.paths[0])
        before = tree(self.base)
        found = self.reconcile(locked=False)
        self.assertEqual((found.done, found.refused), ([], UNFINISHED))
        self.assertEqual(tree(self.base), before)

    def test_08_a_journal_path_outside_the_write_set_is_refused_before_any_move(self):
        shared = 'motion-graphics/src/videos/current-video/compositions/_shared/HookFlow.tsx'
        for rel in (shared, HOOK + '../_shared/HookFlow.tsx', '/etc/hosts'):
            with self.subTest(rel), self.assertRaises(Refused):
                Transaction(self.repo, 'apply', 'j1', SLUG, WRITE_SET,
                            [{'path': rel, 'before_sha': None, 'after_sha': digest(b'x')}])
        with self.assertRaises(Refused):
            Transaction(self.repo, 'timing', 'r1', SLUG, None, [{'path': A, 'before_sha': None, 'after_sha': None}])
        txn = self.apply([(A, b'a after', 3)])
        txn.move(txn.paths[0])
        journal = self.journal()
        journal['paths'].append({**journal['paths'][0], 'path': shared})
        (job_dir(self.repo, 'j1') / 'journal.json').write_text(json.dumps(journal))
        before = tree(self.base)
        found = self.reconcile()
        self.assertIn(shared, found.refused)
        self.assertEqual(found.done, [])
        self.assertEqual(tree(self.base), before)

    def test_09_the_timing_pair_is_finished_or_put_back(self):
        txn = self.timing()
        txn.move(txn.paths[0])
        [done] = self.reconcile().done
        self.assertEqual((done['state'], done['note']), ('finished', 'live timing updated'))
        self.assertEqual(((self.repo / WORDS).read_bytes(), (self.repo / TIMING).read_bytes()), (b'words run', b'timing run'))
        self.assertFalse(timing_dir(self.repo, 'r1').exists())
        self.assertFalse(self.pending().exists())

        (self.repo / WORDS).write_bytes(b'words base')
        (self.repo / TIMING).write_bytes(b'timing base')
        txn = self.timing('r2')
        txn.move(txn.paths[0])
        (self.repo / TIMING).write_bytes(b'timing creator')
        [done] = self.reconcile().done
        self.assertEqual(done['note'], f'live timing not updated: {TIMING} changed')
        self.assertEqual(((self.repo / WORDS).read_bytes(), (self.repo / TIMING).read_bytes()), (b'words base', b'timing creator'))
        self.assertFalse(timing_dir(self.repo, 'r2').exists())

        txn = self.timing('r3')
        txn.move(txn.paths[0])
        [done] = self.reconcile('other-video').done
        self.assertTrue(done['note'].startswith('live timing not updated'))
        self.assertEqual((self.repo / WORDS).read_bytes(), b'words base')
        self.assertFalse(timing_dir(self.repo, 'r3').exists())
        self.assertFalse(self.pending().exists())
        self.assertEqual(sorted(p.name for p in (self.repo / WORDS).parent.iterdir()), ['scene-timing.json', 'words.json'])

    def test_10_pruning_keeps_twenty_per_video_and_every_protected_folder(self):
        for n in range(23):
            self.job(f'a{n:02}', started_at=f'2026-11-19T10:{n:02}:00', protected=n == 0)
        for n in range(2):
            self.job(f'b{n}', slug='other-video', started_at='2026-11-01T00:00:00')
        index = records_dir(self.repo) / 'index.json'
        index.write_text(json.dumps({'version': 1, 'applied': [{'job_id': 'a01', 'slug': SLUG, 'at': 'x'},
                                                               {'job_id': 'a22', 'slug': SLUG, 'at': 'y'}]}))
        (timing_dir(self.repo, 'r9') / 'run').mkdir(parents=True)
        prune(self.repo, SLUG)
        kept = sorted(p.name for p in (records_dir(self.repo) / 'jobs').iterdir())
        self.assertEqual(kept, ['a00', *[f'a{n:02}' for n in range(3, 23)], 'b0', 'b1'])
        self.assertEqual([a['job_id'] for a in json.loads(index.read_text())['applied']], ['a22'])
        self.assertTrue(timing_dir(self.repo, 'r9').exists())

    def test_the_lock_names_its_holder_and_can_be_waited_for(self):
        lock_file = self.base / 'out' / '.graycut-render.lock'
        self.assertEqual(read_holder(lock_file), {'kind': 'render', 'run': None})
        texts = {'render': 'Another graphics render is already running for this Remotion project.',
                 'job': 'A graphics fix is being applied. The render waits for it.',
                 'undo': 'A graphics Undo is running.', 'migration': 'The graphics records are being updated.'}
        for kind, text in texts.items():
            with self.subTest(kind), CheckoutLock(lock_file, kind, 'run-1'):
                holder = json.loads(lock_file.with_suffix('.holder').read_text())
                self.assertEqual((holder['kind'], holder['run'], holder['pid']), (kind, 'run-1', os.getpid()))
                with self.assertRaises(Busy) as raised:
                    take_lock(lock_file, hold=False)
                self.assertEqual((str(raised.exception), raised.exception.holder['kind']), (text, kind))
                with self.assertRaises(Busy):
                    CheckoutLock(lock_file, 'job', 'run-2').acquire()
            self.assertFalse(lock_file.with_suffix('.holder').exists())
        lock_file.with_suffix('.holder').write_text('not json')
        self.assertEqual(read_holder(lock_file)['kind'], 'render')
        held = CheckoutLock(lock_file, 'undo', 'run-1').acquire()
        self.assertFalse(wait_for(CheckoutLock(lock_file, 'job', 'run-2'), poll=0.01, stop=lambda: True))
        threading.Timer(0.2, held.release).start()
        waiting = CheckoutLock(lock_file, 'job', 'run-2')
        started = time.monotonic()
        self.assertTrue(wait_for(waiting, poll=0.01))
        self.assertGreater(time.monotonic() - started, 0.1)
        self.assertEqual(read_holder(lock_file)['kind'], 'job')
        waiting.release()


    def test_a_holder_counts_only_for_the_process_that_wrote_it(self):
        lock_file = self.base / 'out' / '.graycut-render.lock'
        lstart = ['/bin/ps', '-o', 'lstart=', '-p', str(os.getpid())]
        started = subprocess.run(lstart, env={**os.environ, 'TZ': 'UTC', 'LC_ALL': 'C'},
                                 capture_output=True, text=True).stdout.strip()
        with patch.dict(os.environ, {'TZ': 'Asia/Tokyo'}), CheckoutLock(lock_file, 'job', 'run-1'):
            self.assertEqual(json.loads(lock_file.with_suffix('.holder').read_text()),
                             {'kind': 'job', 'run': 'run-1', 'pid': os.getpid(), 'started': started})
            self.assertEqual(read_holder(lock_file)['kind'], 'job')
        gone = subprocess.Popen(['/usr/bin/true'])
        gone.wait()
        for stale in ({'kind': 'job', 'run': 'r', 'pid': os.getpid()},
                      {'kind': 'job', 'run': 'r', 'pid': os.getpid(), 'started': 'Mon Jan  1 00:00:00 2001'},
                      {'kind': 'migration', 'run': 'r', 'pid': gone.pid, 'started': started}):
            with self.subTest(stale):
                lock_file.with_suffix('.holder').write_text(json.dumps(stale))
                self.assertEqual(read_holder(lock_file), {'kind': 'render', 'run': None})
        lock_file.with_suffix('.holder').write_text(json.dumps({'kind': 'job', 'run': 'r'}))
        self.assertEqual(read_holder(lock_file)['kind'], 'job')

class CrossVolumeTests(RecordsCase):
    def where(self):
        return os.environ.get('GRAYCUT_TEST_CHECKOUT_DIR')

    def setUp(self):
        if not self.where():
            print('skipped: set GRAYCUT_TEST_CHECKOUT_DIR to a folder on another volume to run the cross-volume tests')
            self.skipTest('GRAYCUT_TEST_CHECKOUT_DIR is not set')
        super().setUp()
        self.assertNotEqual(os.stat(self.repo).st_dev, os.stat(self.project).st_dev)
        scratch = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, scratch, True)
        patcher = patch.object(tempfile, 'tempdir', str(scratch))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: self.assertEqual(list(scratch.iterdir()), []))

    def test_11_rollback_on_the_checkout_volume(self):
        self.check_rollback_after_a_crash()
        self.assertEqual(os.stat(records_dir(self.repo)).st_dev, os.stat(self.repo).st_dev)

    def test_11_finish_on_the_checkout_volume(self):
        self.check_finish_after_commit()
        self.assertEqual(os.stat(records_dir(self.repo)).st_dev, os.stat(self.repo).st_dev)


if __name__ == '__main__':
    unittest.main()
