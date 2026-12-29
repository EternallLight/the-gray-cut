import hashlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

from graycut import ingest
from graycut.broll_media import Bin, MediaEntry, decode_entry, derive_bin, load_initial_media, seed_media, visible_media, write_bin
from graycut.broll_sections import intro_operation
from graycut.broll_timeline import OverlayClip
from graycut.edits import EditContext, EditHistory, HistoryError, recover_history, recovery_options, replay_edits, replay_media
from graycut.models import Asset, EditSegment
from graycut.script_norm import normalize_script
from graycut.server import INVALID_PARAMS, RpcError, Server, serialize_timeline
from graycut.store import atomic_write
from test_focusee import CENTRE, make_recording, press


class MediaBinTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / 'project'
        self.take = self.root / '1.mp4'
        self.take.write_bytes(b'take')
        self.script = self.root / 'script.md'
        self.script.write_text('# Hook\nFirst sentence. Second sentence.\n# Demo\nThird sentence.')
        self.server = Server(io.StringIO())
        self.probe = patch('graycut.broll_media.ingest.external_asset', side_effect=self.asset)
        self.probe.start()
        self.addCleanup(self.probe.stop)
        self.builder = patch('graycut.server.build_segments', side_effect=self.build)
        self.builder.start()
        self.addCleanup(self.builder.stop)

    def asset(self, path, timebase=30):
        return Asset(ingest.external_id(Path(path).resolve()), str(Path(path).resolve()), Path(path).name, 4,
                     '30/1', '30/1', timebase, 32, 32, 48000, 1, 'a' * 64, is_external=True)

    def build(self, *args, **kwargs):
        spans, tokens = normalize_script(self.script.read_text())
        asset = Asset('1', str(self.take), '1.mp4', 20, '30/1', '30/1', 30, 32, 32, 48000, 1, 'a' * 64)
        base = [EditSegment(asset.id, span.span_id, i*2, (i+1)*2, 0, 0, 1, seg_id=str(span.span_id))
                for i, span in enumerate(spans)]
        st = SimpleNamespace(assets=[asset], by_id={asset.id: asset}, spoken_by_asset={asset.id: []},
                             corrected={asset.id: []}, regions_by_asset={}, tokens=tokens,
                             script_sha='sha', spans=spans, attempts=[])
        return st, base, {s.span_id: s for s in spans}, {}, {}

    def open(self, media=None):
        self.server = Server(io.StringIO())
        payload = {'project': str(self.project), 'inputs': [str(self.take)], 'script': str(self.script)}
        if media is not None:
            payload['media'] = media
        self.server.m_project_open(payload)
        self.server._align()

    def file(self, name, folder=None):
        path = (folder or self.root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'media')
        return path

    def entry(self, name, role='screencast', folder=None):
        asset = self.asset(self.file(name, folder))
        return decode_entry(asdict(MediaEntry(asset.id, role, asset)))

    def add(self, name, role=None, folder=None):
        payload = {'paths': [str(self.file(name, folder))]}
        if role is not None:
            payload['role'] = role
        return self.server.m_media_add(payload)

    def place(self, entry, clip_id='overlay', start=30):
        clip = asdict(OverlayClip(clip_id, entry.asset.id, 0, 2, start, 60, 1))
        return self.server.m_edits_apply({'kind': 'overlay_place', 'clip': clip})

    def visible(self):
        return [m['id'] for m in self.server.m_media_list({})['media']]

    def row(self, media_id):
        item = next(m for m in self.server.m_media_list({})['media'] if m['id'] == media_id)
        return item['asset']['duration_s'], item['readiness']

    def rerecord(self, entry):
        path = Path(entry.asset.path)
        path.write_bytes(b'new recording')
        fresh = replace(self.asset(path), duration_s=1, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        return patch('graycut.broll_media.ingest.external_asset', return_value=fresh)

    def old_project(self, media, ops, cursor=None):
        self.project.mkdir(parents=True, exist_ok=True)
        if not (self.project / 'media.json').exists():
            seed_media(str(self.project), media)
        ops = [{**op, 'id': index} for index, op in enumerate(ops, 1)]
        cursor = len(ops) if cursor is None else cursor
        history = EditHistory(ops, cursor, len(ops) + 1, len(ops) + 2)
        atomic_write(self.project / 'edits.json', {'schema_version': 1, **asdict(history)})

    def make_old(self):
        (self.project / 'bin.json').unlink()
        data = json.loads((self.project / 'edits.json').read_text())
        (self.project / 'edits.json').write_text(json.dumps({**data, 'schema_version': 1}))

    def snapshot(self):
        return {path.relative_to(self.project): path.read_bytes()
                for path in [self.project / 'edits.json', self.project / 'media.json',
                             *(self.project / 'history').glob('revision-*.json')]}

    def version(self, path='edits.json'):
        return json.loads((self.project / path).read_text())['schema_version']

    @staticmethod
    def add_op(*entries):
        return {'kind': 'media_add', 'entries': [asdict(entry) for entry in entries]}

    @staticmethod
    def remove_op(entry):
        return {'kind': 'media_remove', 'media_id': entry.id}

    @staticmethod
    def place_op(entry, clip_id, start=30):
        return {'kind': 'overlay_place', 'separate_layers': True,
                'clip': asdict(OverlayClip(clip_id, entry.asset.id, 0, 2, start, 60, 1))}

    def intro_op(self, entry, op_id):
        self.open()
        server = self.server
        op = intro_operation(entry, server._effective_sections(), server._last.segments, op_id,
                             server._broll_words(), 30)
        shutil.rmtree(self.project)
        return {key: value for key, value in op.items() if key != 'id'}

    def test_old_history_derives_entries_and_hidden_ids(self):
        intro, a, b, c, d = (self.entry('intro.mp4', 'intro'), *(self.entry(f'{n}.mp4') for n in 'abcd'))
        self.old_project([intro, a], [self.add_op(b), self.add_op(c), self.remove_op(a), self.add_op(d)], cursor=3)
        self.open()
        self.assertEqual(self.visible(), [intro.id, b.id, c.id])
        self.server.m_media_hide({'media_id': c.id})
        saved = json.loads((self.project / 'bin.json').read_text())
        self.assertEqual([item['id'] for item in saved['entries']], [intro.id, a.id, b.id, c.id, d.id])
        self.assertEqual(saved['hidden'], sorted([a.id, c.id, d.id]))

    def test_opening_an_old_project_writes_nothing(self):
        a, b = self.entry('a.mp4'), self.entry('b.mp4')
        self.old_project([a], [self.add_op(b), self.place_op(b, 'one'), self.remove_op(a)])
        (self.project / 'history').mkdir()
        atomic_write(self.project / 'history' / 'revision-1.json', {'schema_version': 1, **asdict(EditHistory([], 0, 1, 1))})
        before = self.snapshot()
        self.open()
        self.server.m_media_list({})
        self.server.m_timeline_get({})
        self.server.m_shutdown({})
        self.assertFalse((self.project / 'bin.json').exists())
        self.assertEqual(self.snapshot(), before)

    def test_the_first_edit_of_any_kind_stamps_the_bin_and_the_history(self):
        a, b = self.entry('a.mp4'), self.entry('b.mp4')
        edits = {'mark': lambda: self.server.m_edits_apply({'kind': 'mark', 'span_id': 0, 'mark': 'needs-review'}),
                 'undo': lambda: self.server._move_history(-1),
                 'hide': lambda: self.server.m_media_hide({'media_id': b.id}),
                 'add': lambda: self.add('c.mp4')}
        for name, edit in edits.items():
            with self.subTest(edit=name):
                shutil.rmtree(self.project, ignore_errors=True)
                self.old_project([a], [self.add_op(b)])
                self.open()
                before = json.loads((self.project / 'edits.json').read_text())
                edit()
                self.assertTrue((self.project / 'bin.json').exists())
                self.assertEqual(self.version(), 2)
                after = json.loads((self.project / 'edits.json').read_text())
                if name in ('mark', 'undo'):
                    self.assertEqual(self.version(f"history/revision-{before['revision']}.json"), 2)
                else:
                    self.assertEqual({k: after[k] for k in ('revision', 'cursor', 'ops')},
                                     {k: before[k] for k in ('revision', 'cursor', 'ops')})
                    self.assertFalse((self.project / 'history').exists())

    def test_a_stamped_history_without_its_bin_is_refused(self):
        self.old_project([self.entry('a.mp4')], [])
        self.open()
        self.server.m_edits_apply({'kind': 'mark', 'span_id': 0, 'mark': 'needs-review'})
        (self.project / 'bin.json').unlink()
        edits = (self.project / 'edits.json').read_bytes()
        with self.assertRaisesRegex(HistoryError, 'The media bin is missing'):
            self.open()
        self.assertEqual((self.project / 'edits.json').read_bytes(), edits)

    def test_a_bad_bin_is_refused_and_preserved(self):
        a = self.entry('a.mp4')
        self.old_project([a], [])
        (self.project / 'bin.json').write_text(json.dumps(
            {'schema_version': 1, 'entries': [asdict(a)], 'hidden': ['someone-else']}))
        content = (self.project / 'bin.json').read_text()
        with self.assertRaisesRegex(HistoryError, 'Cannot load bin.json; the file was preserved'):
            self.open()
        self.assertEqual((self.project / 'bin.json').read_text(), content)

    def test_old_steps_that_replaced_the_intro_keep_one_intro(self):
        one, two = self.entry('intro-one.mp4', 'intro'), self.entry('intro-two.mp4', 'intro')
        first, second = self.intro_op(one, 1), self.intro_op(two, 3)
        self.old_project([one], [first, self.remove_op(one), {**second, **self.add_op(two)}])
        self.open()
        self.assertEqual(self.visible(), [two.id])
        segments = self.server.m_timeline_get({})['segments']
        self.assertIn(two.asset.id, [s['asset_id'] for s in segments])
        self.assertNotIn(one.asset.id, [s['asset_id'] for s in segments])

    def test_rule_two_checks_visible_files_only(self):
        self.open()
        hidden = self.entry('x.mp4', folder=self.root / 'a')
        self.add('x.mp4', folder=self.root / 'a')
        self.server.m_media_hide({'media_id': hidden.id})
        self.add('x.mp4', folder=self.root / 'b')
        self.assertEqual(self.visible(), [self.entry('x.mp4', folder=self.root / 'b').id])
        with self.assertRaisesRegex(RpcError, 'Duplicate filename x.mp4'):
            self.add('x.mp4', folder=self.root / 'c')
        old_intro = self.entry('one-intro.mp4', 'intro')
        self.add('one-intro.mp4', 'intro')
        self.server.m_media_hide({'media_id': old_intro.id})
        self.add('two-intro.mp4', 'intro')
        with self.assertRaisesRegex(RpcError, 'The Intro bin holds one file'):
            self.add('one-intro.mp4', 'intro')

    def test_an_old_remove_step_under_the_whole_bin_keeps_the_file(self):
        screen = self.entry('s.mp4')
        history = EditHistory([{**self.add_op(screen), 'id': 1}, {**self.place_op(screen, 'one'), 'id': 2},
                               {**self.remove_op(screen), 'id': 3}], 3, 4, 3)
        state = replay_media(history, {screen.id: screen}, whole_bin=True)
        self.assertEqual(state.overlays, [])
        self.assertIn(screen.id, state.media)
        self.assertIn(screen.asset.id, state.assets)
        self.assertEqual([entry['status'] for entry in state.log], ['applied'] * 3)

    def assert_rules_agree(self):
        initial = load_initial_media(str(self.project))
        media_bin = derive_bin(str(self.project))
        last, history = self.server._last, self.server._session.history
        old = replay_edits(last.base, history.active, replace(last.ctx, initial_media=initial, whole_bin=False))
        new = replay_edits(last.base, history.active, replace(last.ctx, initial_media=media_bin.entries, whole_bin=True))
        wire = lambda state, media: serialize_timeline(state.segments, state.assets, overlays=state.overlays,
                                                       layout=state.layout, media=media.values())
        self.assertEqual(wire(new, visible_media(new.media, media_bin)), wire(old, old.media))
        self.assertEqual(visible_media(new.media, media_bin), old.media)

    def test_old_rules_and_the_whole_bin_agree_on_old_histories(self):
        one, two = self.entry('intro-one.mp4', 'intro'), self.entry('intro-two.mp4', 'intro')
        x_a, x_b = self.entry('x.mp4', folder=self.root / 'a'), self.entry('x.mp4', folder=self.root / 'b')
        screen = self.entry('s.mp4')
        cases = {
            'replaced intro': lambda: ([one], [self.intro_op(one, 1), self.remove_op(one),
                                               {**self.intro_op(two, 3), **self.add_op(two)}]),
            'name reused': lambda: ([], [self.add_op(x_a), self.place_op(x_a, 'one'), self.remove_op(x_a),
                                         self.add_op(x_b), self.place_op(x_b, 'two', 120)]),
            'readded': lambda: ([], [self.add_op(screen), self.place_op(screen, 'one'), self.remove_op(screen),
                                     self.add_op(screen), self.place_op(screen, 'two', 120)]),
        }
        for name, case in cases.items():
            with self.subTest(case=name):
                shutil.rmtree(self.project, ignore_errors=True)
                self.old_project(*case())
                self.open()
                self.assert_rules_agree()

    def test_old_rules_and_the_whole_bin_agree_on_reimported_graphics(self):
        from test_motion_graphics import render
        self.probe.stop()
        folder = self.root / 'render'
        folder.mkdir()
        for name in ('001__Hook__SceneH1.mov', '002__Hook__SceneH2.mov'):
            render(folder, name, 30, alpha=True)
        self.open()
        self.server.m_motion_graphics_import({'folder': str(folder)})
        render(folder, '002__Hook__SceneH2.mov', 40, alpha=True)
        self.server.m_motion_graphics_import({'folder': str(folder)})
        self.make_old()
        self.open()
        self.assert_rules_agree()
        self.probe.start()

    def test_recovery_keeps_the_version_the_project_has(self):
        for stamped in (True, False):
            with self.subTest(stamped=stamped):
                shutil.rmtree(self.project, ignore_errors=True)
                self.old_project([], [])
                self.open()
                self.server.m_edits_apply({'kind': 'mark', 'span_id': 0, 'mark': 'needs-review'})
                self.server.m_edits_apply({'kind': 'mark', 'span_id': 1, 'mark': 'needs-review'})
                if not stamped:
                    self.make_old()
                    for path in (self.project / 'history').glob('revision-*.json'):
                        path.write_text(json.dumps({**json.loads(path.read_text()), 'schema_version': 1}))
                self.assertTrue(recovery_options(str(self.project)))
                recover_history(str(self.project), recovery_options(str(self.project))[0]['revision'])
                self.assertEqual(self.version(), 2 if stamped else 1)
                self.assertEqual((self.project / 'bin.json').exists(), stamped)

    def test_recovery_refuses_a_stamped_history_without_its_bin(self):
        self.old_project([], [])
        self.open()
        self.server.m_edits_apply({'kind': 'mark', 'span_id': 0, 'mark': 'needs-review'})
        self.server.m_edits_apply({'kind': 'mark', 'span_id': 1, 'mark': 'needs-review'})
        (self.project / 'bin.json').unlink()
        edits = (self.project / 'edits.json').read_bytes()
        with self.assertRaisesRegex(HistoryError, 'The media bin is missing'):
            recover_history(str(self.project), recovery_options(str(self.project))[0]['revision'])
        self.assertEqual((self.project / 'edits.json').read_bytes(), edits)

    def test_hiding_a_file_known_only_to_the_history_keeps_the_project_openable(self):
        screen = self.entry('s.mp4')
        self.old_project([], [self.add_op(screen)])
        (self.project / 'bin.json').write_text(json.dumps({'schema_version': 1, 'entries': [], 'hidden': []}))
        self.open()
        self.server.m_media_hide({'media_id': screen.id})
        self.open()
        self.assertEqual(self.visible(), [])

    def test_adding_back_a_hidden_intro_that_still_plays_does_not_place_it_twice(self):
        one = self.entry('intro-one.mp4', 'intro')
        self.open([{'path': one.asset.path, 'role': 'intro'}])
        placed = lambda: [s['asset_id'] for s in self.server.m_timeline_get({})['segments']].count(one.asset.id)
        before = placed()
        self.server.m_media_hide({'media_id': one.id})
        self.add('intro-one.mp4', 'intro')
        self.assertEqual(self.visible(), [one.id])
        self.assertEqual(placed(), before)

    def test_a_hidden_switched_off_screencast_is_still_kept_from_the_model(self):
        from graycut import chat
        self.open()
        off = self.entry('off.mp4')
        self.add('off.mp4')
        self.place(off)
        self.server.m_media_enable({'media_id': off.id, 'enabled': False})
        self.server.m_media_hide({'media_id': off.id})
        server = self.server
        with self.assertRaisesRegex(ValueError, 'switched off for the AI'):
            chat._check_look_visibility(server, server._session, server._track_layout(server._last), [1.5])


    def test_a_screencast_says_how_many_focusee_clicks_it_has_or_why_none(self):
        def screen(path, timebase=30):
            return replace(self.asset(path), duration_s=20, width=3840, height=2160,
                           sha256=hashlib.sha256(Path(path).name.encode()).hexdigest())

        def notes(**params):
            return {Path(m['asset']['path']).stem: m['clicks_note'] for m in self.server.m_media_list(params)['media']}

        self.open()
        make_recording(self.root / 'five.focusee', [press(i, *CENTRE) for i in range(5)])
        make_recording(self.root / 'intro.focusee')
        make_recording(self.root / 'FocuSee' / 'stored.focusee', seconds=21)
        with patch('graycut.broll_media.ingest.external_asset', side_effect=screen):
            for name in ('five.mp4', 'plain.mp4', 'stored.mp4', 'intro.mp4'):
                result = self.add(name)
        self.assertEqual(result['media'][0]['clicks_note'], '5 clicks found')
        self.assertEqual(notes(), {'five': '5 clicks found', 'plain': None, 'stored': None, 'intro': None})
        reason = 'No clicks: the recording is 21.00 s long but the video is 20.00 s'
        self.assertEqual(notes(focusee_folder=str(self.root / 'FocuSee')),
                         {'five': '5 clicks found', 'plain': None, 'stored': reason, 'intro': None})
        self.assertEqual(notes()['stored'], reason)
        self.assertEqual(notes(focusee_folder='')['stored'], None)
        five = next(m['id'] for m in result['media'] if m['asset']['filename'] == 'five.mp4')
        off = self.server.m_media_enable({'media_id': five, 'enabled': False})['media']
        self.assertEqual([m['clicks_note'] for m in off if m['id'] == five], [None])

    def test_a_replaced_intro_leaves_the_old_clip_and_places_the_new_one(self):
        one = self.entry('intro-one.mp4', 'intro')
        self.open([{'path': one.asset.path, 'role': 'intro'}])
        self.server.m_media_hide({'media_id': one.id})
        two = self.entry('intro-two.mp4', 'intro')
        self.add('intro-two.mp4', 'intro')
        last_step = self.server._session.history.ops[-1]
        self.assertEqual((last_step['kind'], last_step['media_id']), ('intro_place', two.id))
        for reopen in (False, True):
            if reopen:
                self.open()
            self.assertEqual(self.visible(), [two.id])
            placed = [s['asset_id'] for s in self.server.m_timeline_get({})['segments']]
            self.assertIn(one.asset.id, placed)
            self.assertIn(two.asset.id, placed)

    def test_the_projects_own_takes_are_refused_as_media(self):
        self.open()
        link = self.root / 'link.mp4'
        link.symlink_to(self.take)
        with self.assertRaisesRegex(RpcError, r'talking-head takes.*: link\.mp4'):
            self.server.m_media_add({'paths': [str(self.file('s.mp4')), str(link)]})
        self.assertEqual(self.visible(), [])
        shutil.rmtree(self.project)
        with self.assertRaisesRegex(HistoryError, r'talking-head takes.*: 1\.mp4'):
            self.open([{'path': str(self.take), 'role': 'screencast'}])
        self.assertFalse((self.project / 'media.json').exists())

    def test_a_path_with_a_null_character_is_refused_cleanly(self):
        self.open()
        with self.assertRaises(RpcError) as caught:
            self.server.m_media_add({'paths': ['bad\x00name.mp4']})
        self.assertEqual(caught.exception.code, INVALID_PARAMS)

    def test_a_bin_that_already_holds_a_take_still_opens(self):
        self.open()
        take = self.entry('1.mp4')
        write_bin(self.project, Bin({take.id: take}, frozenset()))
        self.open()
        self.assertEqual(self.visible(), [take.id])

    def test_a_hidden_file_added_again_comes_back_and_can_be_placed(self):
        self.open()
        screen = self.entry('s.mp4')
        self.add('s.mp4')
        self.server.m_media_hide({'media_id': screen.id})
        self.assertEqual(self.visible(), [])
        self.add('s.mp4')
        self.assertEqual(self.visible(), [screen.id])
        self.assertEqual(self.server._session.history.ops, [])
        self.place(screen)
        self.open()
        self.assertEqual([c['asset_id'] for c in self.server.m_timeline_get({})['overlays']], [screen.asset.id])

    def test_a_rerecorded_unused_file_added_again_loads_the_new_recording(self):
        self.open()
        for name, hide in (('shown.mp4', False), ('hidden.mp4', True)):
            with self.subTest(hide=hide):
                screen = self.entry(name)
                self.add(name)
                if hide:
                    self.server.m_media_hide({'media_id': screen.id})
                with self.rerecord(screen):
                    self.server.m_media_add({'paths': [screen.asset.path]})
                self.assertEqual(self.row(screen.id), (1, 'pending'))
                self.open()
                self.assertEqual(self.row(screen.id), (1, 'pending'))

    def test_a_rerecorded_file_the_cut_uses_is_refused_and_kept(self):
        self.open()
        screen = self.entry('s.mp4')
        self.add('s.mp4')
        self.place(screen)
        before = (self.project / 'bin.json').read_bytes()
        with self.rerecord(screen), self.assertRaisesRegex(
                RpcError, r'^s\.mp4 changed on disk but the cut still uses the old recording\. Put the old file back'):
            self.server.m_media_add({'paths': [screen.asset.path]})
        self.assertEqual((self.project / 'bin.json').read_bytes(), before)
        self.assertEqual(self.row(screen.id)[0], 4)

    def test_an_undone_old_add_can_still_be_placed(self):
        screen = self.entry('s.mp4')
        self.old_project([], [self.add_op(screen)])
        self.open()
        self.server._move_history(-1)
        self.assertEqual(self.visible(), [screen.id])
        self.assertEqual(self.place(screen)['log'][-1]['status'], 'applied')
        self.open()
        self.assertEqual([c['asset_id'] for c in self.server.m_timeline_get({})['overlays']], [screen.asset.id])
        self.assertEqual(self.version(), 2)

    def test_clips_of_a_hidden_file_keep_playing(self):
        self.open()
        screen = self.entry('s.mp4')
        self.add('s.mp4')
        self.place(screen)
        before = self.server.m_timeline_get({})
        self.server.m_media_hide({'media_id': screen.id})
        after = self.server.m_timeline_get({})
        self.assertEqual((after['overlays'], after['track_layout']), (before['overlays'], before['track_layout']))
        self.assertEqual(self.visible(), [])
        self.server._move_history(-1)
        self.assertEqual(self.server.m_timeline_get({}).get('overlays', []), [])
        self.server._move_history(1)
        self.open()
        self.assertEqual(self.server.m_timeline_get({}), after)

    def test_a_hidden_file_is_offered_nowhere(self):
        import contextlib
        from graycut import chat
        from graycut.broll_run import BrollRun, plan_project
        from graycut.cancel import CancelToken
        self.open()
        hidden, shown, off = self.entry('hidden.mp4'), self.entry('shown.mp4'), self.entry('off.mp4')
        for name in ('hidden.mp4', 'shown.mp4', 'off.mp4'):
            self.add(name)
        self.place(hidden)
        self.server.m_media_enable({'media_id': off.id, 'enabled': False})
        self.server.m_media_hide({'media_id': hidden.id})
        self.assertEqual(self.visible(), [shown.id, off.id])

        def ready(project, entry, *args, **kwargs):
            return {'media_id': entry.id, 'readiness': 'ready', 'error': None, 'progress': 1, 'phase': 'complete',
                    'cache_key': entry.id, 'words': [{'text': 'Hi.', 'asset_id': entry.asset.id, 'start': 0,
                                                      'end': 1, 'confidence': 1}], 'regions': []}

        server, last, session = self.server, self.server._last, self.server._session
        with patch('graycut.broll_run.screencast_status', side_effect=ready):
            self.assertEqual([f['asset_id'] for f in server.m_broll_new_files({})['files']], [shown.asset.id])
            sections = server._effective_sections()
            run = BrollRun(session.project, sections, server._broll_slots(sections), last.media, last.overlays,
                           session.history, '', CancelToken(), lambda event: None, sequence=(1920, 1080),
                           hidden=session.bin.hidden)
            self.assertEqual(set(run._sources()), {shown.asset.id})
            (self.project / 'project.json').write_text(json.dumps({'script': str(self.script)}))
            printed = io.StringIO()
            with contextlib.redirect_stdout(printed):
                plan_project(str(self.project), 'fake', 'fake', dry_run=True)
            self.assertIn('shown.mp4: ready', printed.getvalue())
            self.assertNotIn('hidden.mp4', printed.getvalue())
        with patch('graycut.footage_map.estimate', return_value={}) as estimated:
            server.m_footage_estimate({})
        self.assertEqual([entry.id for entry in estimated.call_args.args[1]], [shown.id, off.id])
        with patch('graycut.footage_map.map_footage', return_value={}) as mapped:
            server._map_footage({'media_ids': [hidden.id]})
        self.assertEqual(mapped.call_args.args[1], [])
        for method, params in (('m_footage_read', {'media_id': hidden.id}),
                               ('m_media_enable', {'media_id': hidden.id, 'enabled': True})):
            with self.subTest(method=method), self.assertRaises(RpcError):
                getattr(server, method)(params)
        with patch('graycut.broll_media.prepare_screencast') as prepare:
            self.assertEqual(server._prepare_media({'media_ids': [hidden.id]}), {'media': []})
        prepare.assert_not_called()
        turn = SimpleNamespace(server=server, session=session)
        rows = '\n'.join(chat._media(turn, last, {})())
        self.assertIn('shown.mp4', rows)
        self.assertNotIn('hidden.mp4', rows)
        with self.assertRaisesRegex(ValueError, chat.UNKNOWN_FILE):
            chat._do_place(None, {'asset_id': hidden.asset.id}, turn, last)
        with self.assertRaisesRegex(ValueError, chat.UNKNOWN_FILE):
            chat._choice(last, server._track_layout(last), {'label': 'This one', 'asset_id': hidden.asset.id, 'seconds': 1})

if __name__ == '__main__':
    unittest.main()
