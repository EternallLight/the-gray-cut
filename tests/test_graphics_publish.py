import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from graycut import ingest
from graycut.edits import HistoryError
from graycut.graphics_publish import check_staged, publish, recover
from graycut.motion_graphics import load_record, read_render_folder
from graycut.server import RpcError, Server
from test_graphics_record import edit, export, scene, shown
from test_motion_graphics import aligned_server, render


class Stop(BaseException):
    pass


def listing(folder):
    return sorted((p.name, hashlib.sha256(p.read_bytes()).hexdigest()) for p in Path(folder).iterdir() if p.is_file())


def fresh_server(server):
    s = server._session
    other = Server(io.StringIO())
    other.m_project_open({'project': s.project, 'inputs': s.inputs, 'script': s.script})
    other._align()
    return other


class FolderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.project, self.published, self.staged = root / 'p', root / 'demo-timeline', root / 'demo-timeline.staging'
        self.project.mkdir()
        self.record = {'schema_version': 1, 'folders': {str(self.published): {'scenes': {}, 'retired': []}}}
        self.fill(self.published, {'001__Hook__A.mov': 'old a', '002__Hook__Old.mp4': 'old', '.timeline-manifest.json': '{}',
                                   '.graycut-publish': 'earlier', 'logo.mov': 'logo'})
        (self.published / 'stills').mkdir()
        (self.published / 'stills' / 'one.png').write_text('png')
        self.fill(self.staged, {'001__gap.mov': 'gap', '002__Hook__A.mov': 'new a'})
        self.manifest(['001__gap.mov', '002__Hook__A.mov'])

    def fill(self, folder, files):
        folder.mkdir(exist_ok=True)
        for name, text in files.items():
            (folder / name).write_text(text)

    def manifest(self, names):
        (self.staged / '.timeline-manifest.json').write_text(json.dumps({'version': 1, 'slug': 'demo', 'segments': [
            {'file': name, 'size': (self.staged / name).stat().st_size} for name in names]}))

    def tree(self, folder):
        return sorted((str(p.relative_to(folder)), p.read_text()) for p in folder.rglob('*') if p.is_file())

    def test_a_staged_set_must_be_exactly_what_its_manifest_lists(self):
        check_staged(self.staged)
        for damage, message in ((lambda: (self.staged / '003__extra.mov').write_text('x'), 'exactly the files'),
                                (lambda: (self.staged / '002__Hook__A.mov').write_text('longer than listed'), 'exactly the files'),
                                (lambda: (self.staged / '002__Hook__A.mov').unlink(), 'exactly the files'),
                                (lambda: (self.staged / '.timeline-manifest.json').unlink(), 'no readable manifest'),
                                (lambda: (self.staged / '.timeline-manifest.json').write_text('{'), 'no readable manifest')):
            with self.subTest(message=message):
                self.setUp()
                damage()
                with self.assertRaisesRegex(ValueError, message):
                    check_staged(self.staged)
        self.setUp()
        (self.staged / '002__Hook__A.mov').rename(self.staged / '003__Hook__A.mov')
        self.manifest(['001__gap.mov', '003__Hook__A.mov'])
        with self.assertRaisesRegex(ValueError, 'numbered from 1 without a hole'):
            check_staged(self.staged)

    def test_publish_leaves_exactly_the_staged_set_and_carries_other_entries_over(self):
        self.fill(self.published / '.git', {'HEAD': 'main'})
        self.fill(self.published, {'001__Hook__A.psd': 'layers', '2026__notes.txt': 'notes'})
        staged_manifest = (self.staged / '.timeline-manifest.json').read_text()
        publish(self.project, self.published, self.staged, self.record)
        self.assertEqual(self.tree(self.published / '.git'), [('HEAD', 'main')])
        self.assertEqual((self.published / '.timeline-manifest.json').read_text(), staged_manifest)
        token = (self.published / '.graycut-publish').read_text()
        self.assertEqual([entry for entry in self.tree(self.published) if not entry[0].startswith('.')],
                         [('001__Hook__A.psd', 'layers'), ('001__gap.mov', 'gap'), ('002__Hook__A.mov', 'new a'),
                          ('2026__notes.txt', 'notes'), ('logo.mov', 'logo'), ('stills/one.png', 'png')])
        self.assertNotEqual(token, 'earlier')
        self.assertEqual(sorted(p.name for p in self.published.parent.iterdir()), ['demo-timeline', 'p'])
        self.assertEqual(sorted(p.name for p in self.project.iterdir()), ['graphics.json'])
        saved = json.loads((self.project / 'graphics.json').read_text())
        self.assertEqual((saved['folders'], saved['publish']['id']), (self.record['folders'], token))
        self.assertEqual(load_record(self.project)['folders'], self.record['folders'])

    def test_recovery_settles_each_half_done_publish_from_the_disk_alone(self):
        previous = Path(str(self.published) + '.previous')
        pending = self.project / 'graphics.pending.json'
        old = {'schema_version': 1, 'folders': {str(self.published): {'scenes': {}, 'retired': ['old']}}}
        before = self.tree(self.published)

        def pend(token='token'):
            (self.project / 'graphics.json').write_text(json.dumps(old))
            pending.write_text(json.dumps({**self.record, 'publish': {'published': str(self.published),
                                                                      'staged': str(self.staged), 'id': token}}))

        with self.subTest('the published folder does not carry the id'):
            pend()
            recover(self.project)
            self.assertEqual((self.tree(self.published), pending.exists(), load_record(self.project)), (before, False, old))
        with self.subTest('the published folder was moved away and the staged one never arrived'):
            pend()
            self.published.rename(previous)
            recover(self.project)
            self.assertEqual((self.tree(self.published), pending.exists(), previous.exists(), load_record(self.project)),
                             (before, False, False, old))
        with self.subTest('the staged folder arrived'):
            pend()
            self.fill(self.published, {'001__Hook__A.psd': 'layers', '2026__notes.txt': 'notes'})
            (self.staged / '.graycut-publish').write_text('token')
            self.published.rename(previous)
            self.staged.rename(self.published)
            (previous / 'logo.mov').rename(self.published / 'logo.mov')
            recover(self.project)
            self.assertEqual([entry for entry in self.tree(self.published) if not entry[0].startswith('.')],
                             [('001__Hook__A.psd', 'layers'), ('001__gap.mov', 'gap'), ('002__Hook__A.mov', 'new a'),
                              ('2026__notes.txt', 'notes'), ('logo.mov', 'logo'), ('stills/one.png', 'png')])
            self.assertEqual((pending.exists(), previous.exists(), load_record(self.project)['folders']),
                             (False, False, self.record['folders']))
        with self.subTest('an old folder with no pending file is left alone, and a publish refuses to start'):
            self.fill(previous, {'001__Hook__A.mov': 'old a'})
            after = self.tree(self.published)
            recover(self.project)
            self.assertEqual(self.tree(previous), [('001__Hook__A.mov', 'old a')])
            self.fill(self.staged, {'001__gap.mov': 'gap'})
            with self.assertRaisesRegex(FileExistsError, 'in the way'):
                publish(self.project, self.published, self.staged, self.record)
            self.assertEqual((self.tree(self.published), self.tree(previous)), (after, [('001__Hook__A.mov', 'old a')]))
            self.assertFalse(pending.exists())

    def test_a_name_both_folders_hold_is_refused_before_anything_moves(self):
        self.fill(self.published / '.git', {'HEAD': 'main'})
        self.fill(self.staged / '.git', {'HEAD': 'other'})
        before, staged = self.tree(self.published), self.tree(self.staged)
        with self.assertRaisesRegex(FileExistsError, 'both hold .git'):
            publish(self.project, self.published, self.staged, self.record)
        self.assertEqual((self.tree(self.published), self.tree(self.staged)), (before, staged))
        self.assertEqual(list(self.project.iterdir()), [])

    def test_a_file_named_like_the_old_folder_id_is_refused_before_anything_moves(self):
        (self.published / '.graycut-previous').write_text('mine')
        before = self.tree(self.published)
        with self.assertRaisesRegex(FileExistsError, 'in the way'):
            publish(self.project, self.published, self.staged, self.record)
        self.assertEqual(self.tree(self.published), before)

    def test_recovery_never_cleans_through_a_linked_old_folder(self):
        elsewhere = Path(self.temp.name).resolve() / 'elsewhere'
        self.fill(elsewhere, {'.graycut-previous': 'earlier', 'keep.txt': 'mine'})
        Path(str(self.published) + '.previous').symlink_to(elsewhere)
        (self.project / 'graphics.json').write_text(json.dumps(self.record))
        recover(self.project)
        self.assertEqual(self.tree(elsewhere), [('.graycut-previous', 'earlier'), ('keep.txt', 'mine')])

    def test_recovery_ignores_a_pending_file_without_an_id(self):
        (self.published / '.graycut-publish').unlink()
        previous = Path(str(self.published) + '.previous')
        self.fill(previous, {'001__Hook__A.mov': 'kept'})
        before = self.tree(self.published)
        (self.project / 'graphics.pending.json').write_text(json.dumps(
            {**self.record, 'publish': {'published': str(self.published), 'staged': str(self.staged), 'id': None}}))
        recover(self.project)
        self.assertEqual((self.tree(self.published), self.tree(previous)), (before, [('001__Hook__A.mov', 'kept')]))
        self.assertFalse((self.project / 'graphics.pending.json').exists())

    def test_recovery_never_moves_files_out_of_a_linked_old_folder(self):
        elsewhere = Path(self.temp.name).resolve() / 'elsewhere'
        self.fill(elsewhere, {'keep.txt': 'mine'})
        Path(str(self.published) + '.previous').symlink_to(elsewhere)
        (self.project / 'graphics.pending.json').write_text(json.dumps(
            {**self.record, 'publish': {'published': str(self.published), 'staged': str(self.staged), 'id': 'earlier'}}))
        recover(self.project)
        self.assertEqual(self.tree(elsewhere), [('keep.txt', 'mine')])
        self.assertFalse((self.published / 'keep.txt').exists())

    def test_an_old_folder_that_could_not_be_deleted_goes_at_the_next_recovery(self):
        previous = Path(str(self.published) + '.previous')
        locked = previous / '001__Hook__A.mov'
        real = Path.unlink

        def unlink(path, *args, **kwargs):
            if path == locked:
                raise PermissionError('locked')
            return real(path, *args, **kwargs)

        with patch.object(Path, 'unlink', unlink):
            publish(self.project, self.published, self.staged, self.record)
            recover(self.project)
        self.assertEqual(sorted(p.name for p in previous.iterdir()), ['.graycut-previous', '001__Hook__A.mov'])
        self.assertEqual(sorted(p.name for p in self.project.iterdir()), ['graphics.json'])
        recover(self.project)
        self.assertFalse(previous.exists())

    def test_recovery_keeps_a_previous_folder_it_did_not_make(self):
        (self.project / 'graphics.json').write_text(json.dumps(self.record))
        previous = Path(str(self.published) + '.previous')
        self.fill(previous, {'mine.mov': 'mine'})
        recover(self.project)
        self.assertEqual(self.tree(previous), [('mine.mov', 'mine')])


class PublishTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.pool = Path(cls.temp.name)
        for key, frames, color in (('a', 30, 'red'), ('a2', 30, 'blue'), ('b', 30, 'green'), ('c', 30, 'white'),
                                   ('short', 10, 'red'), ('gap', 20, 'black')):
            scene(cls.pool, f'{key}.mov', frames, color)
        render(cls.pool, 'mp4.mp4', 30, alpha=False)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def stage(self, published, names, manifest=True):
        staging = Path(str(published) + '.staging')
        staging.mkdir()
        for name, key in names.items():
            subprocess.run(['/bin/cp', '-c', '-p', str(self.pool / (key + ('.mp4' if key == 'mp4' else '.mov'))),
                            str(staging / name)], check=True)
        if manifest:
            (staging / '.timeline-manifest.json').write_text(json.dumps({'version': 1, 'slug': 'demo', 'segments': [
                {'file': name, 'label': name.split('__', 1)[1].rsplit('.', 1)[0], 'frames': 1, 'fingerprint': 'x',
                 'size': (staging / name).stat().st_size, 'mtimeMs': 1.0} for name in names]}))
        return staging

    def publish(self, server, published, names, **kwargs):
        staging = self.stage(published, names, **kwargs)
        return server.m_motion_graphics_import({'folder': str(published), 'staged': str(staging)})

    FIRST = {'001__Hook__A.mov': 'a', '002__Hook__B.mov': 'b'}

    def test_a_first_publish_has_no_published_folder(self):
        with tempfile.TemporaryDirectory() as root, aligned_server() as server:
            published = Path(root) / 'demo-timeline'
            result = self.publish(server, published, self.FIRST)
            self.assertEqual(result['motion_graphics'], {'placed': 2, 'kept': 0, 'overwritten': 0, 'removed': 0, 'gaps': 0, 'status': 'placed'})
            self.assertEqual([name for name, _ in listing(published) if not name.startswith('.')], sorted(self.FIRST))
            self.assertFalse(Path(str(published) + '.staging').exists())
            self.assertEqual(shown(server), [('A', 0, 15, None), ('B', 15, 15, None)])
            self.assertTrue(export(server))

    def test_a_file_the_renderer_copied_is_not_hashed_again(self):
        with tempfile.TemporaryDirectory() as root, aligned_server() as server:
            published = Path(root) / 'demo-timeline'
            self.publish(server, published, self.FIRST)
            staging = self.stage(published, {'001__Plan__C.mov': 'c'})
            for number, name in ((2, '001__Hook__A.mov'), (3, '002__Hook__B.mov')):
                subprocess.run(['/bin/cp', '-c', '-p', str(published / name), str(staging / f'00{number}{name[3:]}')], check=True)
            names = ['001__Plan__C.mov', '002__Hook__A.mov', '003__Hook__B.mov']
            (staging / '.timeline-manifest.json').write_text(json.dumps({'version': 1, 'slug': 'demo', 'segments': [
                {'file': name, 'size': (staging / name).stat().st_size} for name in names]}))
            real, probed = ingest.external_asset, []

            def probe(path, *args, **kwargs):
                probed.append(Path(path).name)
                return real(path, *args, **kwargs)

            with patch('graycut.motion_graphics.ingest.external_asset', side_effect=probe):
                server.m_motion_graphics_import({'folder': str(published), 'staged': str(staging)})
            self.assertEqual(probed, ['001__Plan__C.mov'])
            self.assertEqual([c[:3] for c in shown(server)], [('C', 0, 15), ('A', 15, 15), ('B', 30, 15)])
            self.assertTrue(export(server))

    def test_insert_remove_and_a_new_extension_leave_exactly_the_staged_set(self):
        cases = {'insert': {'001__Plan__C.mov': 'c', '002__Hook__A.mov': 'a', '003__Hook__B.mov': 'b'},
                 'remove': {'001__gap.mov': 'gap', '002__Hook__B.mov': 'b'},
                 'extension': {'001__Hook__A.mp4': 'mp4', '002__Hook__B.mov': 'b'}}
        for case, names in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as root, aligned_server() as server:
                published = Path(root) / 'demo-timeline'
                self.publish(server, published, self.FIRST)
                edit(server, action='track_settings', track_id='v2', name='Screens')
                b = next(c for c in server._last.layout['clips'] if c['kind'] == 'video' and c['start_frame'] == 15)
                edit(server, action='move', clip_id=b['id'], start_frame=200)
                moved = next(c for c in server._last.layout['clips'] if c['id'] == b['id'])
                self.publish(server, published, names)
                self.assertEqual([p.name for p in sorted(published.iterdir()) if not p.name.startswith('.')], sorted(names))
                read_render_folder(published)
                self.assertEqual(next(c for c in server._last.layout['clips'] if c['id'] == b['id']), moved)
                self.assertEqual(Path(server._last.assets[b['asset_id']].path).name,
                                 next(name for name in names if 'Hook__B' in name))
                for step in (0, -1, 1):
                    if step:
                        server._move_history(step)
                    self.assertTrue(export(server))
                self.assertTrue(export(fresh_server(server)))

    def test_a_refused_staged_set_changes_nothing(self):
        def no_manifest(staging):
            (staging / '.timeline-manifest.json').unlink()

        def missing_last(staging):
            (staging / '002__Hook__B.mov').unlink()

        def unreadable(staging):
            size = (staging / '002__Hook__B.mov').stat().st_size
            (staging / '002__Hook__B.mov').write_bytes(b'x' * size)

        def hole(staging):
            (staging / '002__Hook__B.mov').rename(staging / '003__Hook__B.mov')
            manifest = json.loads((staging / '.timeline-manifest.json').read_text())
            manifest['segments'][1]['file'] = '003__Hook__B.mov'
            (staging / '.timeline-manifest.json').write_text(json.dumps(manifest))

        for damage in (no_manifest, missing_last, unreadable, hole):
            with self.subTest(damage=damage.__name__), tempfile.TemporaryDirectory() as root, aligned_server() as server:
                published = Path(root) / 'demo-timeline'
                self.publish(server, published, self.FIRST)
                before, revision = listing(published), server._session.history.revision
                record = (Path(server._session.project) / 'graphics.json').read_bytes()
                staging = self.stage(published, {'001__Hook__A.mov': 'a2', '002__Hook__B.mov': 'b'})
                damage(staging)
                with self.assertRaises(RpcError):
                    server.m_motion_graphics_import({'folder': str(published), 'staged': str(staging)})
                self.assertEqual(listing(published), before)
                self.assertTrue(staging.is_dir())
                self.assertEqual(server._session.history.revision, revision)
                self.assertEqual((Path(server._session.project) / 'graphics.json').read_bytes(), record)
                self.assertFalse((Path(server._session.project) / 'graphics.pending.json').exists())
                self.assertTrue(export(server))

    def test_a_publish_that_stops_after_each_row_ends_in_the_state_the_table_names(self):
        def stop_rename(target):
            real = os.rename

            def rename(src, dst, *args, **kwargs):
                if Path(dst).name == target:
                    raise Stop()
                return real(src, dst, *args, **kwargs)
            return patch('graycut.graphics_publish.os.rename', side_effect=rename)

        def stop_replace():
            real = os.replace

            def replace(src, dst, *args, **kwargs):
                if Path(dst).name == 'graphics.json' and Path(src).name == 'graphics.pending.json':
                    raise Stop()
                return real(src, dst, *args, **kwargs)
            return patch('graycut.graphics_publish.os.replace', side_effect=replace)

        def stop_in_previous(owner, name):
            real = getattr(owner, name)

            def call(path, *args, **kwargs):
                if 'demo-timeline.previous' in str(path) and path.exists():
                    raise Stop()
                return real(path, *args, **kwargs)
            return patch.object(owner, name, call)

        rows = {'3': (lambda: stop_rename('demo-timeline.previous'), False),
                '4': (lambda: stop_rename('demo-timeline'), False),
                '5 before the move': (lambda: stop_rename('logo.mov'), True),
                '6': (stop_replace, True),
                '7': (lambda: stop_in_previous(Path, 'unlink'), True),
                '7 after the id is gone': (lambda: stop_in_previous(Path, 'rmdir'), True),
                'the step': (lambda: patch('graycut.server.save_history', side_effect=Stop()), True)}
        for row, (stop, published_new) in rows.items():
            with self.subTest(row=row), tempfile.TemporaryDirectory() as root, aligned_server() as server:
                published = Path(root) / 'demo-timeline'
                self.publish(server, published, self.FIRST)
                logo = scene(published, 'logo.mov', 30, 'yellow')
                server.m_media_add({'paths': [str(logo)], 'role': 'motion_graphics'})
                logo_id = next(e.asset.id for e in server._last.media.values() if e.asset.filename == 'logo.mov')
                edit(server, action='place', asset_id=logo_id, track_id='v2', start_frame=0)
                before = listing(published)
                project = Path(server._session.project)
                record = (project / 'graphics.json').read_bytes()
                names = {'001__Hook__A.mov': 'a2', '002__Hook__B.mov': 'b'}
                staging = self.stage(published, names)
                with stop(), self.assertRaises(Stop):
                    server.m_motion_graphics_import({'folder': str(published), 'staged': str(staging)})
                reopened = fresh_server(server)
                self.assertFalse((project / 'graphics.pending.json').exists())
                self.assertFalse(Path(str(published) + '.previous').exists())
                if published_new:
                    self.assertEqual([n for n, _ in listing(published) if not n.startswith('.')],
                                     ['001__Hook__A.mov', '002__Hook__B.mov', 'logo.mov'])
                    self.assertEqual(dict(listing(published))['001__Hook__A.mov'],
                                     hashlib.sha256((self.pool / 'a2.mov').read_bytes()).hexdigest())
                    self.assertEqual(dict(listing(published))['logo.mov'], dict(before)['logo.mov'])
                    self.assertNotEqual((project / 'graphics.json').read_bytes(), record)
                    self.assertTrue(reopened._last.behind)
                    self.assertTrue(export(reopened))
                    again = reopened.m_motion_graphics_import({'folder': str(published)})
                    self.assertEqual(again['motion_graphics']['status'], 'placed')
                    self.assertFalse(reopened._last.behind)
                else:
                    self.assertEqual(listing(published), before)
                    self.assertEqual((project / 'graphics.json').read_bytes(), record)
                    self.assertFalse(reopened._last.behind)
                self.assertTrue(export(reopened))

    def test_a_failing_second_rename_restores_the_published_folder(self):
        with tempfile.TemporaryDirectory() as root, aligned_server() as server:
            published = Path(root) / 'demo-timeline'
            self.publish(server, published, self.FIRST)
            before, revision = listing(published), server._session.history.revision
            staging = self.stage(published, {'001__Hook__A.mov': 'a2', '002__Hook__B.mov': 'b'})
            real = os.rename

            def rename(src, dst, *args, **kwargs):
                if Path(dst).name == 'demo-timeline':
                    if Path(src).name == 'demo-timeline.staging':
                        raise OSError('disk says no')
                return real(src, dst, *args, **kwargs)

            with patch('graycut.graphics_publish.os.rename', side_effect=rename), self.assertRaisesRegex(RpcError, 'disk says no'):
                server.m_motion_graphics_import({'folder': str(published), 'staged': str(staging)})
            self.assertEqual(listing(published), before)
            self.assertFalse(Path(str(published) + '.previous').exists())
            self.assertFalse((Path(server._session.project) / 'graphics.pending.json').exists())
            self.assertEqual(server._session.history.revision, revision)
            self.assertTrue(staging.is_dir())
            self.assertTrue(export(server))
            again = server.m_motion_graphics_import({'folder': str(published), 'staged': str(staging)})
            self.assertEqual(again['motion_graphics']['status'], 'placed')

    def test_a_step_that_cannot_be_saved_leaves_the_engine_exportable_at_once(self):
        with tempfile.TemporaryDirectory() as root, aligned_server() as server:
            published = Path(root) / 'demo-timeline'
            self.publish(server, published, self.FIRST)
            staging = self.stage(published, {'001__Hook__A.mov': 'short', '002__Hook__B.mov': 'b'})
            with patch('graycut.server.save_history', side_effect=HistoryError('disk full')):
                result = server.m_motion_graphics_import({'folder': str(published), 'staged': str(staging)})
            self.assertEqual(result['motion_graphics']['status'], 'published_not_placed')
            self.assertTrue(result['timeline']['graphics_behind'])
            self.assertEqual(shown(server)[0][:3], ('A', 0, 5))
            self.assertTrue(export(server))
            again = server.m_motion_graphics_import({'folder': str(published)})
            self.assertEqual(again['motion_graphics']['status'], 'placed')
            self.assertFalse(again['timeline']['graphics_behind'])


    def test_a_staged_folder_that_is_not_next_to_the_render_folder_is_refused(self):
        with tempfile.TemporaryDirectory() as root, aligned_server() as server:
            published = Path(root) / 'demo-timeline'
            self.publish(server, published, self.FIRST)
            before = listing(published)
            elsewhere = self.stage(Path(root) / 'other', {'001__Hook__A.mov': 'a2'})
            with self.assertRaisesRegex(RpcError, 'staged must be'):
                server.m_motion_graphics_import({'folder': str(published), 'staged': str(elsewhere)})
            self.assertEqual(listing(published), before)
            self.assertTrue(elsewhere.is_dir())

    def test_a_record_that_cannot_be_committed_twice_still_counts_as_published(self):
        with tempfile.TemporaryDirectory() as root, aligned_server() as server:
            published = Path(root) / 'demo-timeline'
            self.publish(server, published, self.FIRST)
            project = Path(server._session.project)
            staging = self.stage(published, {'001__Hook__A.mov': 'a2', '002__Hook__B.mov': 'b'})
            real = os.replace

            def replace(src, dst, *args, **kwargs):
                if Path(src).name == 'graphics.pending.json':
                    raise OSError('disk says no')
                return real(src, dst, *args, **kwargs)

            with patch('graycut.graphics_publish.os.replace', side_effect=replace):
                result = server.m_motion_graphics_import({'folder': str(published), 'staged': str(staging)})
            self.assertEqual(result['motion_graphics']['status'], 'placed')
            self.assertTrue((project / 'graphics.pending.json').exists())
            reopened = fresh_server(server)
            self.assertFalse((project / 'graphics.pending.json').exists())
            self.assertFalse(Path(str(published) + '.previous').exists())
            self.assertFalse(reopened._last.behind)
            self.assertTrue(export(reopened))

    def test_a_cancel_before_the_swap_publishes_nothing(self):
        with tempfile.TemporaryDirectory() as root, aligned_server() as server:
            published = Path(root) / 'demo-timeline'
            self.publish(server, published, self.FIRST)
            before, revision = listing(published), server._session.history.revision
            record = (Path(server._session.project) / 'graphics.json').read_bytes()
            staging = self.stage(published, {'001__Hook__A.mov': 'a2', '002__Hook__B.mov': 'b'})
            real = Server._track_layout

            def cancel_then_layout(self_, last):
                self_._cancel.cancel()
                return real(self_, last)

            with patch.object(Server, '_track_layout', cancel_then_layout):
                server._dispatch({'id': 5, 'method': 'motion_graphics.import',
                                  'params': {'folder': str(published), 'staged': str(staging)}})
                server._worker.join(30)
            reply = next(r for r in map(json.loads, server._out.getvalue().splitlines()) if r.get('id') == 5)
            self.assertEqual(reply['error']['message'], 'cancelled')
            self.assertEqual(listing(published), before)
            self.assertTrue(staging.is_dir())
            self.assertEqual(server._session.history.revision, revision)
            self.assertEqual((Path(server._session.project) / 'graphics.json').read_bytes(), record)
            self.assertFalse((Path(server._session.project) / 'graphics.pending.json').exists())
            server._cancel.reset()
            self.assertTrue(export(server))

    def test_a_link_to_the_staging_folder_publishes_the_folder_itself(self):
        with tempfile.TemporaryDirectory() as root, aligned_server() as server:
            published = Path(root).resolve() / 'demo-timeline'
            staging = self.stage(published, self.FIRST)
            link = Path(root) / 'link'
            link.symlink_to(staging)
            server.m_motion_graphics_import({'folder': str(published), 'staged': str(link)})
            self.assertFalse(published.is_symlink())
            self.assertEqual([name for name, _ in listing(published) if not name.startswith('.')], sorted(self.FIRST))
            self.assertFalse(os.path.lexists(staging))

    def test_recovery_on_a_settled_project_changes_no_file(self):
        from graycut.graphics_publish import recover
        with tempfile.TemporaryDirectory() as root, aligned_server() as server:
            published = Path(root) / 'demo-timeline'
            self.publish(server, published, self.FIRST)
            project = Path(server._session.project)
            before = (listing(published), sorted(p.name for p in Path(root).iterdir()), listing(project))
            recover(project)
            self.assertEqual((listing(published), sorted(p.name for p in Path(root).iterdir()), listing(project)), before)

    def test_same_names_and_sizes_with_other_bytes_are_not_taken_for_published(self):
        with tempfile.TemporaryDirectory() as root, aligned_server() as server:
            published = Path(root) / 'demo-timeline'
            self.publish(server, published, self.FIRST)
            before = listing(published)
            record = (Path(server._session.project) / 'graphics.json').read_bytes()
            staging = self.stage(published, self.FIRST)
            data = bytearray((staging / '001__Hook__A.mov').read_bytes())
            data[-1] ^= 1
            (staging / '001__Hook__A.mov').write_bytes(bytes(data))
            real = os.rename

            def rename(src, dst, *args, **kwargs):
                if Path(dst).name == 'demo-timeline.previous':
                    raise Stop()
                return real(src, dst, *args, **kwargs)

            with patch('graycut.graphics_publish.os.rename', side_effect=rename), self.assertRaises(Stop):
                server.m_motion_graphics_import({'folder': str(published), 'staged': str(staging)})
            self.assertTrue((Path(server._session.project) / 'graphics.pending.json').exists())
            reopened = fresh_server(server)
            self.assertEqual(listing(published), before)
            self.assertEqual((Path(server._session.project) / 'graphics.json').read_bytes(), record)
            self.assertFalse((Path(server._session.project) / 'graphics.pending.json').exists())
            self.assertFalse(reopened._last.behind)
            self.assertTrue(export(reopened))

    def test_the_import_runs_as_an_engine_job(self):
        with tempfile.TemporaryDirectory() as root, aligned_server() as server:
            published = Path(root) / 'demo-timeline'
            staging = self.stage(published, self.FIRST)
            server._dispatch({'id': 7, 'method': 'motion_graphics.import',
                              'params': {'folder': str(published), 'staged': str(staging)}})
            server._worker.join(30)
            replies = [json.loads(line) for line in server._out.getvalue().splitlines()]
            reply = next(r for r in replies if r.get('id') == 7)
            self.assertEqual(reply['result']['motion_graphics']['status'], 'placed')
            server._busy = True
            server._dispatch({'id': 8, 'method': 'motion_graphics.import', 'params': {'folder': str(published)}})
            server._dispatch({'id': 9, 'method': 'motion_graphics.recover', 'params': {}})
            server._busy = False
            replies = {r.get('id'): r for r in map(json.loads, server._out.getvalue().splitlines())}
            self.assertIn('running', replies[8]['error']['message'])
            self.assertIn('running', replies[9]['error']['message'])
            server._dispatch({'id': 10, 'method': 'motion_graphics.recover', 'params': {}})
            replies = {r.get('id'): r for r in map(json.loads, server._out.getvalue().splitlines())}
            self.assertEqual(replies[10]['result'], {'ok': True})


if __name__ == '__main__':
    unittest.main()
