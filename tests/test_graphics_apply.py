import json
import os
import subprocess
import sys
import threading
import time
import unittest
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from graycut import graphics_apply as ga
from graycut import graphics_records
from graycut import graphics_workspace as gw
from graycut.graphics_adapter import CheckoutLock, Refused
from graycut.graphics_records import job_dir, reconcile, records_dir
from graycut.graphics_render import RemotionAdapter
from graphics_fixture import (CODEX_LOG, COMPOSITIONS, DEMO, GRAYCAT_CATALOG, HOOK, ICON_CATALOG, LOG, PROVENANCE, SLUG,
                              Checkout, feedback_log)

BRIEF = {'version': 1, 'scenes': [
    {'id': 'SceneA', 'section': 'Hook', 'sentence': 'First sentence.', 'mode': 'full'},
    {'id': 'SceneB', 'section': 'Hook', 'sentence': 'Second sentence.', 'mode': 'overlay'}]}
ICON = 'motion-graphics/public/icons/b.png'
TITLE = f'{HOOK}/Title.tsx'
LOGS = (LOG, CODEX_LOG)
FIXED_A = 'import { Title } from "./Title";\n\nexport const SceneA = () => (\n  <Title />\n);\n'
TERMINAL = '''import json, os, sys, time
from pathlib import Path
catalog, ready, go = map(Path, sys.argv[1:4])
data = json.loads(catalog.read_text())
ready.write_text('read')
deadline = time.monotonic() + 20
while not go.exists() and time.monotonic() < deadline:
    time.sleep(0.02)
data['terminal.png'] = 'A terminal logo.'
temp = catalog.with_name('.' + catalog.name + '.tmp-terminal')
temp.write_text(json.dumps(data, indent=2) + '\\n')
os.replace(temp, catalog)
'''


class Crash(BaseException):
    pass


def crash_when(test):
    real = graphics_records.swap

    def fake(a, b):
        if test(Path(b)):
            raise Crash()
        real(a, b)
    return fake


def tree(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(Path(folder).rglob('*')) if p.is_file()}


def entries(text, number):
    return text.count(f'## FB-{number} ')


class ApplyCase(unittest.TestCase):
    def setUp(self):
        self.c = Checkout(self)
        environment = patch.dict(os.environ, {'PATH': self.c.env['PATH'], 'FAKE_CALLS': str(self.c.calls)})
        environment.start()
        self.addCleanup(environment.stop)
        self.adapter = RemotionAdapter(self.c.folder)
        self.spec = self.adapter.workspace_spec()
        self.brief = json.loads(json.dumps(BRIEF))
        self.ctx = gw.JobContext(self.c.project, self.adapter, self.write_brief)

    def write_brief(self, dest):
        dest.mkdir(parents=True, exist_ok=True)
        (dest / 'motion-graphics-brief.md').write_text('# Brief\n')
        (dest / 'motion-graphics-brief.json').write_text(json.dumps(self.brief))
        return {'path': str(dest / 'motion-graphics-brief.md'), 'json_path': str(dest / 'motion-graphics-brief.json')}

    def start(self, job_id='j1', scene='Hook__SceneA'):
        reservation = gw.reserve(self.adapter, SLUG, 'chat-1', job_id, str(self.c.project), 'Fix the hook')
        self.addCleanup(reservation.release)
        ws = reservation.path
        gw.mirror(self.spec, self.c.repo, ws, SLUG)
        base = gw.prepare(self.ctx, ws, job_id)
        job = {'job_id': job_id, 'slug': SLUG, 'chat_id': 'chat-1', 'project': str(self.c.project), 'scene_id': scene,
               'sections': base.sections, 'base_commit': base.commit, 'base_facts': asdict(base.facts),
               'brief_scenes': base.scenes, 'unresolved_at_base': base.unresolved,
               'started_at': datetime.now().isoformat(timespec='seconds'), 'worker': None, 'verifier': None,
               'protected': False}
        job_dir(self.c.repo, job_id).mkdir(parents=True, exist_ok=True)
        (job_dir(self.c.repo, job_id) / 'job.json').write_text(json.dumps(job))
        return SimpleNamespace(ws=ws, base=base, job=job, reservation=reservation)

    def write(self, job, rel, text):
        path = job.ws / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def fix(self, job):
        self.write(job, f'{HOOK}/SceneA.tsx', FIXED_A)
        self.write(job, TITLE, 'export const Title = () => <h1 className="amber" />;\n')
        self.write(job, ICON, 'new logo bytes')
        catalog = json.loads((job.ws / ICON_CATALOG).read_text())
        self.write(job, ICON_CATALOG, json.dumps({**catalog, 'b.png': 'A B logo.'}, indent=2) + '\n')
        provenance = json.loads((job.ws / PROVENANCE).read_text())
        provenance['icons']['icons/b.png'] = {'kind': 'official', 'source': 'https://b.example'}
        self.write(job, PROVENANCE, json.dumps(provenance, indent=2) + '\n')
        for rel in LOGS:
            self.write(job, rel, (job.ws / rel).read_text() + '\n## FB-3 — Amber titles (2026-11-19)\n\nUse amber.\n')

    def changes(self, job):
        return gw.change_set(job.ws, job.base.commit, self.spec, self.spec.write_set(SLUG, job.base.sections),
                             job.base.generated)

    def apply(self, job, **options):
        changes = self.changes(job)
        job.reservation.release()
        return ga.apply(job.job, self.ctx, job.ws, changes, **options)

    def reconcile(self):
        return reconcile(self.c.repo, SLUG, self.spec.write_set, locked=True)

    def applied(self):
        index = records_dir(self.c.repo) / 'index.json'
        return [a['job_id'] for a in json.loads(index.read_text())['applied']] if index.exists() else []

    def state(self, blocked=None):
        self.c.state([{'id': f'Hook__{name}', 'section': 'Hook', 'name': name, 'start': 0, 'end': 59, 'source': 'present',
                       'media': 'fresh', 'blocked': blocked if name == 'SceneA' else None, 'file': None,
                       'overlay': False, 'hint': False, 'usesWebGL': False, 'preview': f'scene=Hook__{name}'}
                      for name in ('SceneA', 'SceneB')])


class ApplyTests(ApplyCase):
    def test_34_apply_lands_everything_with_the_next_free_log_number(self):
        job = self.start()
        self.fix(job)
        for rel in LOGS:
            self.c.write(rel, self.c.read(rel) + '\n## FB-3 — Terminal rule (2026-11-19)\n\nFrom the terminal.\n')
        outcome = self.apply(job)
        self.assertEqual((outcome.state, outcome.reason), ('applied', None))
        self.assertEqual(self.c.read(f'{HOOK}/SceneA.tsx'), FIXED_A)
        self.assertEqual(self.c.read(TITLE), (job.ws / TITLE).read_text())
        self.assertEqual(self.c.read(ICON), 'new logo bytes')
        self.assertEqual(json.loads(self.c.read(ICON_CATALOG)), {'a.png': 'An A logo.', 'b.png': 'A B logo.'})
        self.assertEqual(json.loads(self.c.read(PROVENANCE))['icons']['icons/b.png'],
                         {'kind': 'official', 'source': 'https://b.example'})
        self.assertEqual(outcome.keys_added, {ICON_CATALOG: ['b.png'], PROVENANCE: ['icons/b.png']})
        self.assertEqual(outcome.log_numbers, [4])
        for rel in LOGS:
            text = self.c.read(rel)
            self.assertTrue(text.endswith('\n## FB-4 — Amber titles (2026-11-19)\n\nUse amber.\n'), rel)
            self.assertEqual((entries(text, 3), entries(text, 4)), (1, 1))
        self.assertEqual(set(outcome.landed), {ICON, ICON_CATALOG, PROVENANCE, f'{HOOK}/SceneA.tsx', TITLE, *LOGS})
        self.assertEqual(self.applied(), ['j1'])
        self.assertFalse((records_dir(self.c.repo) / 'pending.json').exists())
        self.assertEqual(json.loads((job_dir(self.c.repo, 'j1') / 'journal.json').read_text())['state'], 'finished')
        self.assertEqual(json.loads(self.c.read(GRAYCAT_CATALOG)), {'graycat-a.png': 'A gray cat.'})

    def test_35_a_crash_before_the_scene_files_keeps_the_logo_and_its_key(self):
        job = self.start()
        self.fix(job)
        scene_a = self.c.read(f'{HOOK}/SceneA.tsx')
        with patch.object(graphics_records, 'swap', crash_when(lambda path: path.suffix == '.tsx')), \
                self.assertRaises(Crash):
            self.apply(job)
        [done] = self.reconcile().done
        self.assertEqual(done['state'], 'rolled_back')
        self.assertEqual(set(done['landed']), {ICON, ICON_CATALOG, PROVENANCE})
        self.assertEqual(self.c.read(ICON), 'new logo bytes')
        self.assertEqual(json.loads(self.c.read(ICON_CATALOG))['b.png'], 'A B logo.')
        self.assertEqual(self.c.read(f'{HOOK}/SceneA.tsx'), scene_a)
        self.assertIsNone(self.c.read(TITLE))
        self.assertEqual(self.c.read(LOG), feedback_log(1, 2))
        self.assertEqual(self.applied(), [])

    def test_36_an_edit_in_the_real_checkout_refuses_naming_the_path(self):
        for same_size in (False, True):
            with self.subTest(same_size=same_size):
                job = self.start(f'j-{same_size}')
                self.fix(job)
                real = self.c.repo / HOOK / 'SceneA.tsx'
                stat = real.stat()
                text = real.read_text()
                real.write_text(text.replace('AbsoluteFill', 'AbsoluteFull') if same_size else text + '// edit\n')
                if same_size:
                    os.utime(real, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                edited = tree(self.c.repo / COMPOSITIONS)
                outcome = self.apply(job)
                self.assertEqual(outcome.state, 'not_applied')
                self.assertIn(f'{HOOK}/SceneA.tsx', outcome.reason)
                self.assertEqual(tree(self.c.repo / COMPOSITIONS), edited)
                self.assertIsNone(self.c.read(ICON))
                self.assertEqual(outcome.landed, [])
                real.write_text(text)

    def test_37_a_changed_brief_a_deleted_scene_or_a_removed_sibling_refuses(self):
        index = self.c.read(f'{HOOK}/index.tsx')
        cases = {
            'brief': lambda: self.brief['scenes'][1].update(sentence='A new second sentence.'),
            'deleted': lambda: (self.c.repo / HOOK / 'SceneB.tsx').unlink(),
            'sibling': lambda: self.c.write(f'{HOOK}/index.tsx', index.replace('  SceneB,\n', '')),
            'blocked': lambda: self.state(blocked='Hook__SceneA was built for another sentence'),
        }
        reasons = {'brief': "The brief's scene list changed", 'deleted': 'Hook__SceneB was deleted',
                   'sibling': 'Hook__SceneB no longer resolves', 'blocked': 'built for another sentence'}
        for name, change in cases.items():
            with self.subTest(name):
                job = self.start(f'j-{name}')
                self.fix(job)
                change()
                outcome = self.apply(job)
                self.assertEqual(outcome.state, 'not_applied')
                self.assertIn(reasons[name], outcome.reason)
                self.assertNotEqual(self.c.read(f'{HOOK}/SceneA.tsx'), FIXED_A)
                self.assertIsNone(self.c.read(ICON))
                self.brief = json.loads(json.dumps(BRIEF))
                self.c.write(f'{HOOK}/index.tsx', index)
                self.c.write(f'{HOOK}/SceneB.tsx', 'export const SceneB = () => (\n  <AbsoluteFill />\n);\n')
                (self.c.mg / 'fake-state.json').unlink(missing_ok=True)

    def test_38_the_terminal_catalog_command_and_a_hand_edit_keep_their_keys(self):
        job = self.start()
        self.fix(job)
        catalog = self.c.repo / ICON_CATALOG
        ready, go = self.c.base / 'ready', self.c.base / 'go'
        terminal = subprocess.Popen(['/usr/bin/lockf', '-k', str(self.c.mg / '.graycut-catalog.lock'), sys.executable,
                                     '-c', TERMINAL, str(catalog), str(ready), str(go)])
        self.addCleanup(terminal.wait, 30)
        deadline = time.monotonic() + 20
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        merging = threading.Event()
        real_merge = ga.merge_catalogs

        def merge(*args, **kwargs):
            merging.set()
            return real_merge(*args, **kwargs)

        def release():
            merging.wait(30)
            time.sleep(0.5)
            go.write_text('go')

        threading.Thread(target=release, daemon=True).start()
        with patch.object(ga, 'merge_catalogs', merge):
            outcome = self.apply(job)
        self.assertEqual(terminal.wait(30), 0)
        self.assertEqual(outcome.state, 'applied')
        self.assertEqual(list(json.loads(catalog.read_text()).items()),
                         [('a.png', 'An A logo.'), ('terminal.png', 'A terminal logo.'), ('b.png', 'A B logo.')])

        second = self.start('j2', 'Hook__SceneB')
        self.write(second, ICON_CATALOG, json.dumps({**json.loads(catalog.read_text()), 'c.png': 'A C logo.'},
                                                    indent=2) + '\n')
        real_swap, edits = graphics_records.swap, []

        def hand_edit(a, b):
            if Path(b) == catalog and not edits:
                edits.append(b)
                catalog.write_text(json.dumps({**json.loads(catalog.read_text()), 'hand.png': 'By hand.'}, indent=2) + '\n')
            real_swap(a, b)

        with patch.object(graphics_records, 'swap', hand_edit):
            outcome = self.apply(second)
        self.assertEqual(outcome.state, 'applied')
        merged = json.loads(catalog.read_text())
        self.assertEqual((merged['hand.png'], merged['c.png'], merged['terminal.png']),
                         ('By hand.', 'A C logo.', 'A terminal logo.'))

    def test_38_a_key_the_terminal_added_with_the_same_value_stays_after_undo(self):
        job = self.start()
        self.fix(job)
        self.c.write(ICON, 'new logo bytes')
        self.c.write(ICON_CATALOG, json.dumps({'a.png': 'An A logo.', 'b.png': 'A B logo.'}, indent=2) + '\n')
        (job.ws / ICON).unlink()
        outcome = self.apply(job)
        self.assertEqual(outcome.state, 'applied')
        self.assertNotIn(ICON_CATALOG, outcome.keys_added)
        self.assertEqual(outcome.dropped, [])
        ga.undo('j1', self.adapter)
        self.assertEqual(json.loads(self.c.read(ICON_CATALOG))['b.png'], 'A B logo.')

    def test_38_another_value_for_the_same_key_drops_the_job_entry(self):
        job = self.start()
        self.fix(job)
        self.c.write(ICON_CATALOG, json.dumps({'a.png': 'An A logo.', 'b.png': 'The terminal B.'}, indent=2) + '\n')
        outcome = self.apply(job)
        self.assertEqual(outcome.state, 'applied')
        self.assertEqual(json.loads(self.c.read(ICON_CATALOG))['b.png'], 'The terminal B.')
        self.assertTrue(any('b.png' in line and ICON_CATALOG in line for line in outcome.dropped))

    def test_38_a_catalog_missing_from_the_repo_is_skipped_and_named(self):
        job = self.start()
        self.fix(job)
        (self.c.repo / ICON_CATALOG).unlink()
        outcome = self.apply(job)
        self.assertEqual(outcome.state, 'applied')
        self.assertIn(f"{ICON_CATALOG} is not in the YouTube repo; the job's keys were not added.", outcome.dropped)
        self.assertNotIn(ICON_CATALOG, outcome.keys_added)
        self.assertFalse((self.c.repo / ICON_CATALOG).exists())
        self.assertEqual(self.c.read(f'{HOOK}/SceneA.tsx'), FIXED_A)
        self.assertFalse((records_dir(self.c.repo) / 'pending.json').exists())

    def test_39_a_crash_after_one_log_copy_is_finished_once_in_both(self):
        job = self.start()
        self.fix(job)
        real, calls = graphics_records.append_missing, []

        def crash_second(path, texts):
            calls.append(path)
            if len(calls) == 2:
                raise Crash()
            real(path, texts)

        with patch.object(graphics_records, 'append_missing', crash_second), self.assertRaises(Crash):
            self.apply(job)
        self.assertEqual(sum(entries(self.c.read(rel), 3) for rel in LOGS), 1)
        [done] = self.reconcile().done
        self.assertEqual(done['state'], 'finished')
        self.assertEqual(self.reconcile().done, [])
        for rel in LOGS:
            self.assertEqual(entries(self.c.read(rel), 3), 1, rel)
        self.assertEqual(self.applied(), ['j1'])

    def test_a_read_only_log_is_skipped_and_named_and_the_fix_still_finishes(self):
        job = self.start()
        self.fix(job)
        os.chmod(self.c.repo / LOG, 0o444)
        outcome = self.apply(job)
        self.assertEqual(outcome.state, 'applied')
        self.assertTrue(any(LOG in note for note in outcome.dropped))
        self.assertEqual((entries(self.c.read(LOG), 3), entries(self.c.read(CODEX_LOG), 3)), (0, 1))
        self.assertEqual(json.loads((job_dir(self.c.repo, 'j1') / 'journal.json').read_text())['state'], 'finished')
        self.assertFalse((records_dir(self.c.repo) / 'pending.json').exists())
        self.assertEqual(self.applied(), ['j1'])

    def test_a_new_picture_in_a_folder_the_repo_lacks_lands(self):
        job = self.start()
        self.fix(job)
        picture = f'motion-graphics/public/images/{SLUG}-comments/c.png'
        self.assertFalse((self.c.repo / picture).parent.exists())
        self.write(job, picture, 'comment picture')
        outcome = self.apply(job)
        self.assertEqual((outcome.state, outcome.reason), ('applied', None))
        self.assertEqual(self.c.read(picture), 'comment picture')

    def test_an_error_after_the_moves_puts_the_scene_files_back(self):
        job = self.start()
        self.fix(job)
        scene_a = self.c.read(f'{HOOK}/SceneA.tsx')
        (job.ws / LOG).write_bytes((job.ws / LOG).read_bytes() + b'\n## FB-4 \xff\n')
        outcome = self.apply(job)
        self.assertEqual(outcome.state, 'not_applied')
        self.assertTrue(outcome.reason)
        self.assertEqual(self.c.read(f'{HOOK}/SceneA.tsx'), scene_a)
        self.assertIsNone(self.c.read(TITLE))
        self.assertEqual(self.c.read(LOG), feedback_log(1, 2))
        self.assertFalse((records_dir(self.c.repo) / 'pending.json').exists())
        self.assertEqual(self.applied(), [])

    def test_42_forbidden_changes_end_not_applied_with_nothing_in_the_section_folders(self):
        cases = {
            'outside': (f'{DEMO}/SceneC.tsx', 'export const SceneC = () => null;\n'),
            'gitignore': (f'{HOOK}/.gitignore', '*.png\n'),
            'public': ('motion-graphics/public/icons/a.png', 'rewritten'),
            'overlay': (f'{HOOK}/SceneB.tsx', 'export const SceneB = () => (\n  <OverlayPlate />\n);\n'),
        }
        for name, (rel, text) in cases.items():
            with self.subTest(name):
                before = tree(self.c.repo / COMPOSITIONS)
                job = self.start(f'j-{name}')
                self.fix(job)
                self.write(job, rel, text)
                outcome = self.apply(job)
                self.assertEqual(outcome.state, 'not_applied')
                self.assertIn(rel.rsplit('/', 1)[-1] if name != 'overlay' else 'Hook__SceneB', outcome.reason)
                self.assertEqual(tree(self.c.repo / COMPOSITIONS), before)
                self.assertEqual(self.c.read('motion-graphics/public/icons/a.png'), 'png bytes')
                self.assertFalse((records_dir(self.c.repo) / 'pending.json').exists())

    def test_apply_waits_for_the_render_and_can_be_stopped(self):
        job = self.start()
        self.fix(job)
        render = CheckoutLock(self.c.lock_file, 'render', 'r1').acquire()
        self.addCleanup(lambda: render.fd is not None and render.release())
        waiting = records_dir(self.c.repo) / 'apply-waiting.json'
        seen = []
        outcome = self.apply(job, on_wait=lambda: seen.append(json.loads(waiting.read_text())),
                             stop=lambda: len(seen) > 0)
        self.assertEqual(outcome.state, 'stopped')
        self.assertEqual((seen[0]['job_id'], seen[0]['pid']), ('j1', os.getpid()))
        self.assertFalse(waiting.exists())
        self.assertNotEqual(self.c.read(f'{HOOK}/SceneA.tsx'), FIXED_A)
        threading.Timer(0.3, render.release).start()
        job = self.start('j2')
        self.fix(job)
        self.assertEqual(self.apply(job).state, 'applied')

    def test_a_stop_that_comes_as_the_render_lock_frees_applies_nothing(self):
        job = self.start()
        self.fix(job)
        render = CheckoutLock(self.c.lock_file, 'render', 'r1').acquire()
        threading.Timer(0.3, render.release).start()
        seen = []
        outcome = self.apply(job, on_wait=lambda: seen.append('waiting'), on_acquired=lambda: seen.append('acquired'),
                             stop=lambda: 'acquired' in seen)
        self.assertEqual((outcome.state, seen), ('stopped', ['waiting', 'acquired']))
        self.assertNotEqual(self.c.read(f'{HOOK}/SceneA.tsx'), FIXED_A)
        self.assertFalse((records_dir(self.c.repo) / 'pending.json').exists())


class UndoTests(ApplyCase):
    def applied_fix(self, job_id='j1'):
        job = self.start(job_id)
        self.fix(job)
        self.assertEqual(self.apply(job).state, 'applied')
        return job

    def test_40_undo_restores_scene_files_and_keeps_the_additions(self):
        self.c.write(f'{self.c.published.relative_to(self.c.repo)}/002__Hook__SceneA.mov', 'render')
        published = tree(self.c.published)
        scenes = tree(self.c.repo / HOOK)
        self.applied_fix()
        outcome = ga.undo('j1', self.adapter)
        self.assertEqual(outcome.state, 'undone')
        self.assertEqual(tree(self.c.repo / HOOK), scenes)
        self.assertIsNone(self.c.read(TITLE))
        self.assertEqual(self.c.read(ICON), 'new logo bytes')
        self.assertEqual(json.loads(self.c.read(ICON_CATALOG))['b.png'], 'A B logo.')
        self.assertIn('icons/b.png', json.loads(self.c.read(PROVENANCE))['icons'])
        for rel in LOGS:
            text = self.c.read(rel)
            self.assertIn('## FB-4 — FB-3 was undone (', text)
            self.assertIn('The fix recorded as FB-3 was undone. Do not follow it.', text)
        self.assertEqual(outcome.log_numbers, [4])
        self.assertEqual(tree(self.c.published), published)
        self.assertEqual(self.applied(), [])
        with self.assertRaises(Refused):
            ga.undo('j1', self.adapter)

    def test_40_an_edit_after_the_job_refuses_naming_the_path(self):
        self.applied_fix()
        self.c.write(f'{HOOK}/SceneA.tsx', FIXED_A + '// creator\n')
        with self.assertRaises(Refused) as refused:
            ga.undo('j1', self.adapter)
        self.assertIn(f'{HOOK}/SceneA.tsx', str(refused.exception))
        self.assertEqual(self.c.read(f'{HOOK}/SceneA.tsx'), FIXED_A + '// creator\n')
        self.assertEqual(self.applied(), ['j1'])

    def test_40_a_crash_during_undo_leaves_the_job_applied_and_a_second_undo_succeeds(self):
        self.applied_fix()
        with patch.object(graphics_records, 'swap', crash_when(lambda path: path.name == 'SceneA.tsx')), \
                self.assertRaises(Crash):
            ga.undo('j1', self.adapter)
        self.assertEqual(self.applied(), ['j1'])
        self.assertEqual(ga.undo('j1', self.adapter).state, 'undone')
        self.assertEqual(self.applied(), [])
        self.assertIsNone(self.c.read(TITLE))
        self.assertNotIn('Title', self.c.read(f'{HOOK}/SceneA.tsx'))

    def test_40_a_log_that_is_not_utf8_still_lets_undo_finish(self):
        scenes = tree(self.c.repo / HOOK)
        self.applied_fix()
        (self.c.repo / LOG).write_bytes((self.c.repo / LOG).read_bytes() + b'\n## FB-9 \xff\n')
        outcome = ga.undo('j1', self.adapter)
        self.assertEqual((outcome.state, outcome.log_numbers), ('undone', [10]))
        self.assertEqual(tree(self.c.repo / HOOK), scenes)
        self.assertIn(b'## FB-10 ', (self.c.repo / LOG).read_bytes())
        self.assertEqual(self.applied(), [])

    def test_40_an_error_during_undo_puts_the_fix_back(self):
        self.applied_fix()
        real, calls = graphics_records.swap, []

        def fail_once(a, b):
            calls.append(b)
            if len(calls) == 1:
                raise OSError('disk full')
            real(a, b)
        with patch.object(graphics_records, 'swap', fail_once):
            outcome = ga.undo('j1', self.adapter)
        self.assertEqual(outcome.state, 'applied')
        self.assertIn('disk full', outcome.reason)
        self.assertEqual(self.c.read(f'{HOOK}/SceneA.tsx'), FIXED_A)
        self.assertIsNotNone(self.c.read(TITLE))
        self.assertFalse((records_dir(self.c.repo) / 'pending.json').exists())
        self.assertEqual(self.applied(), ['j1'])

    def test_40_a_later_job_that_imports_a_restored_file_blocks_undo(self):
        self.applied_fix()
        later = self.start('j2', 'Hook__SceneB')
        self.write(later, f'{HOOK}/SceneB.tsx',
                   'import { Title } from "./Title";\n\nexport const SceneB = () => (\n  <Title />\n);\n')
        self.assertEqual(self.apply(later).state, 'applied')
        with self.assertRaises(Refused) as refused:
            ga.undo('j1', self.adapter)
        self.assertIn('j2', str(refused.exception))
        self.assertEqual(self.applied(), ['j1', 'j2'])
        self.assertIsNotNone(self.c.read(TITLE))

    def test_40_a_terminal_edit_importing_a_name_only_the_fix_exports_blocks_undo(self):
        job = self.start()
        self.write(job, f'{HOOK}/SceneA.tsx', 'export const Glow = 1;\n\nexport const SceneA = () => (\n  <AbsoluteFill />\n);\n')
        self.assertEqual(self.apply(job).state, 'applied')
        self.c.write(f'{HOOK}/SceneB.tsx',
                     'import { Glow } from "./SceneA";\n\nexport const SceneB = () => (\n  <AbsoluteFill />\n);\n')
        with self.assertRaises(Refused) as refused:
            ga.undo('j1', self.adapter)
        self.assertIn(f'{HOOK}/SceneB.tsx', str(refused.exception))
        self.assertIn('Glow', str(refused.exception))
        self.assertIn('Glow', self.c.read(f'{HOOK}/SceneA.tsx'))

    def test_41_undo_refuses_while_the_render_holds_the_lock_and_warns_about_a_waiting_job(self):
        self.applied_fix()
        with CheckoutLock(self.c.lock_file, 'render', 'r1'):
            with self.assertRaises(Refused) as refused:
                ga.undo('j1', self.adapter)
        self.assertIn('render', str(refused.exception))
        self.assertEqual(self.c.read(f'{HOOK}/SceneA.tsx'), FIXED_A)
        outcome = ga.undo('j1', self.adapter, waiting='j7')
        self.assertEqual(outcome.state, 'undone')
        self.assertIn('j7 is waiting for a choice', outcome.reason)


class LogEntryTests(unittest.TestCase):
    def test_new_blocks_and_dropped_edits(self):
        base = feedback_log(1, 2)
        final = base.replace('Keep rule 1.', 'Changed rule 1.') + '\n## FB-3 — New (2026-11-19)\n\nNew rule.\n'
        self.assertEqual(ga.log_entries(base, final), (['## FB-3 — New (2026-11-19)\n\nNew rule.'], True))
        self.assertEqual(ga.log_entries(base, base + '\n## FB-3 — New (2026-11-19)\n\nNew rule.\n')[1], False)
        self.assertEqual(ga.log_entries(base, base + '\n## FB-pending — Later\n\nLater.\n'), ([], True))


if __name__ == '__main__':
    unittest.main()
