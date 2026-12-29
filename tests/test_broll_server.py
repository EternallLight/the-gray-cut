import io
import json
import random
import shutil
import tempfile
import unittest
from dataclasses import asdict, replace
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from graycut.broll_timeline import OverlayClip
from graycut.broll_media import apply_media_operation, decode_entry, validate_media_operation
from graycut.broll_run import result_path
from graycut.edits import EditContext, HistoryError, ReplayState, replay_edits, save_history
from graycut.models import Asset, EditSegment
from graycut.script_norm import normalize_script
from graycut.server import BUSY, RpcError, Server, serialize_timeline


class BrollServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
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
        return Asset(Path(path).stem, str(Path(path).resolve()), Path(path).name, 4, '30/1', '30/1',
                     timebase, 32, 32, 48000, 1, 'a' * 64, is_external=True)

    def build(self, *args, **kwargs):
        spans, tokens = normalize_script(self.script.read_text())
        asset = replace(self.asset(str(self.take)), is_external=False, duration_s=20)
        base = [EditSegment(asset.id, span.span_id, i*2, (i+1)*2, 0, 0, 1, seg_id=str(span.span_id))
                for i, span in enumerate(spans)]
        st = SimpleNamespace(assets=[asset], by_id={asset.id: asset}, spoken_by_asset={asset.id: []},
                             corrected={asset.id: []}, regions_by_asset={}, tokens=tokens,
                             script_sha='sha', spans=spans, attempts=[])
        return st, base, {s.span_id: s for s in spans}, {}, {}

    def open(self, media=None):
        payload = {'project': str(self.root / 'project'), 'inputs': [str(self.take)], 'script': str(self.script)}
        if media is not None:
            payload['media'] = media
        return self.server.m_project_open(payload)

    def test_new_project_seeds_graphics_separately_from_screencasts(self):
        graphic, screen = self.root / 'graphic.mov', self.root / 'screen.mp4'
        graphic.write_bytes(b'graphic')
        screen.write_bytes(b'screen')
        self.open([{'path': str(graphic), 'role': 'motion_graphics'}, {'path': str(screen), 'role': 'screencast'}])
        self.assertEqual({m['asset']['filename']: m['role'] for m in self.server.m_media_list({})['media']},
                         {'graphic.mov': 'motion_graphics', 'screen.mp4': 'screencast'})

    def live_preview(self, clip=None, replan=False):
        events = []
        self.server._notify = lambda method, event: events.append((method, event))
        revision = self.server._session.history.revision
        before = self.server.m_timeline_get({})
        def execute(run, *args, **kwargs):
            sid = run.sections[0].id
            placed = clip or OverlayClip('preview', 'screen', 0, 1, 0, 30, 1, sid, run.run_id)
            run.progress({'section_id': sid, 'phase': 'validated', 'clips': [asdict(placed)]})
            self.assertEqual(self.server._session.history.revision, revision)
            raise RuntimeError('second worker still running')
        with patch('graycut.broll_run.BrollRun.execute', new=execute):
            with self.assertRaisesRegex((RuntimeError, RpcError), 'second worker'):
                self.server._run_broll({'section_ids': ['section:0'], 'provider': 'fake', 'model': 'fake', 'replan_graphics': replan})
        preview = next(event for method, event in events if 'timeline' in event)
        self.assertEqual(self.server._session.history.revision, revision)
        self.assertEqual(self.server.m_timeline_get({}), before)
        return before, preview

    def test_finished_section_notification_has_a_preview_without_committing_edits(self):
        self.open()
        self.server._align()
        self.add()
        before, event = self.live_preview()
        preview = event['timeline']
        self.assertEqual(preview['overlays'][0]['timeline_start'], {'num': 0, 'den': 30})
        self.assertEqual(preview['overlays'][0]['owner_section_id'], 'section:0')
        self.assertIn('screen', preview['assets'])
        self.assertEqual(preview['track_layout']['tracks'], before['track_layout']['tracks'])
        self.assertTrue(any(c['origin_id'] == 'preview' for c in preview['track_layout']['clips']))

    def test_live_preview_keeps_custom_tracks_and_placed_clips(self):
        from copy import deepcopy
        from graycut.tracks import default_layout
        self.open()
        self.server._align()
        self.add()
        last = self.server._last
        layout = default_layout(last.segments, last.overlays, last.assets)
        layout['baseline'] = deepcopy(layout)
        layout['tracks'][1]['name'] = 'My screens'
        layout['tracks'][2].update(visible=False, locked=True)
        placed = deepcopy(layout['clips'][0])
        placed.update(id='hand', origin_id='hand', origin_kind='placed', start_frame=210,
                      source_in_s=0, source_out_s=1, duration_frames=30, link_id=None)
        layout['clips'].append(placed)
        last.layout = layout
        before, event = self.live_preview()
        preview = event['timeline']
        self.assertEqual(preview['track_layout']['tracks'], before['track_layout']['tracks'])
        self.assertIn(placed['id'], [c['id'] for c in preview['track_layout']['clips']])
        self.assertEqual(next(c for c in preview['track_layout']['clips'] if c['id'] == 'hand'),
                         next(c for c in before['track_layout']['clips'] if c['id'] == 'hand'))

    def test_live_preview_keeps_the_captions(self):
        self.open()
        self.server._align()
        self.add()
        self.server.m_sequences_update({'id': 'main', 'captions': {'on': True, 'style': 'boxed'}})
        before, event = self.live_preview()
        self.assertEqual(event['timeline']['captions'], before['captions'])

    def test_live_preview_keeps_retimed_narration_in_place(self):
        self.open()
        self.server._align()
        self.add()
        self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'speed',
                                  'clip_id': 'segment:1', 'speed': 2.0})
        before, event = self.live_preview()
        self.assertEqual(event['timeline']['segments'], before['segments'])
        self.assertEqual([c for c in event['timeline']['track_layout']['clips'] if c['origin_kind'] == 'segment'],
                         [c for c in before['track_layout']['clips'] if c['origin_kind'] == 'segment'])

    def test_live_preview_with_graphics_replan_keeps_the_track_layout(self):
        self.open()
        self.server._align()
        self.add()
        with patch('graycut.broll_run.plan_project') as plan:
            before, event = self.live_preview(replan=True)
        plan.assert_called_once()
        self.assertEqual(event['timeline']['track_layout']['tracks'], before['track_layout']['tracks'])

    def test_live_preview_uses_the_clips_moved_to_the_cut(self):
        self.open()
        self.server._align()
        self.add()
        self.place(owner_section_id='section:1', run_id='old')
        moves = [dict(clip_id='overlay:overlay', start_frame=90, duration_frames=60,
                      source_in_s=0, source_out_s=2)]
        report = dict(moved=['overlay:overlay'], removed=[], out_of_footage=[], left=[])
        with patch.object(self.server, '_screencast_moves', return_value=(None, [], moves, [], report)):
            _, event = self.live_preview()
        old = next(c for c in event['timeline']['overlays'] if c['clip_id'] == 'overlay')
        self.assertEqual(old['timeline_start'], dict(num=90, den=30))
        placed = next(c for c in event['timeline']['track_layout']['clips'] if c['id'] == 'overlay:overlay')
        self.assertEqual(placed['start_frame'], 90)

    def add(self, name='screen.mp4', role=None):
        path = self.root / name
        path.write_bytes(b'media')
        payload = {'paths': [str(path)]}
        if role is not None:
            payload['role'] = role
        return self.server.m_media_add(payload)

    def place(self, **changes):
        clip = asdict(OverlayClip('overlay', 'screen', 0, 2, 30, 60, 1))
        clip.update(changes)
        return self.server.m_edits_apply({'kind': 'overlay_place', 'clip': clip})

    def test_initial_settings_select_ordinary_sections_and_preserve_saved_empty(self):
        self.script.write_text('# Hook\nFirst sentence.\n# Demo\nSecond sentence.\n# Outro\nThird sentence.')
        self.open()
        self.server._align()
        self.assertEqual(self.server.m_broll_settings_get({}),
                         {'notes': '', 'selected_section_ids': ['section:1']})
        self.server.m_broll_settings_save({'notes': 'Keep notes', 'selected_section_ids': []})
        self.open()
        self.server._align()
        self.assertEqual(self.server.m_broll_settings_get({}),
                         {'notes': 'Keep notes', 'selected_section_ids': []})

    def test_corrupt_settings_preserve_project_operations_and_recoverable_original(self):
        self.open()
        self.server._align()
        self.add()
        self.place()
        path = self.root / 'project' / 'broll.json'
        output = self.root / 'recovered.xml'
        operations = {
            'timeline': lambda: self.server.m_timeline_get({}),
            'edit': lambda: self.server.m_edits_apply({'kind': 'adjust', 'seg_id': '0', 'edge': 'out', 'delta_ms': -33}),
            'export': lambda: self.server.m_export({'out_xml': str(output)}),
            'save': lambda: self.server.m_broll_settings_save({'notes': 'Repaired', 'selected_section_ids': []}),
        }
        for content in ('{"notes":', json.dumps({'notes': '', 'selected_section_ids': [], 'include_talking_head': 'false'})):
            for name, operation in operations.items():
                with self.subTest(content=content, operation=name):
                    path.write_text(content)
                    before = set(path.parent.glob('broll.json.corrupt-*'))
                    operation()
                    quarantined = set(path.parent.glob('broll.json.corrupt-*')) - before
                    self.assertEqual(len(quarantined), 1)
                    self.assertEqual(quarantined.pop().read_text(), content)
                    self.assertTrue(self.server.m_timeline_get({})['include_talking_head'])
                    if name == 'export':
                        self.assertTrue(output.is_file())
                    if name == 'save':
                        self.assertEqual(self.server.m_broll_settings_get({})['notes'], 'Repaired')

    def test_seeded_intro_places_once_after_last_hook_and_stays_deleted(self):
        intro = self.root / 'intro.mp4'
        intro.write_bytes(b'intro')
        seed = [{'path': str(intro), 'role': 'intro'}]
        self.open(seed)
        self.server._align()
        timeline = self.server.m_timeline_get({})
        self.assertEqual([s['asset_id'] for s in timeline['segments']], ['1', '1', 'intro', '1'])
        self.assertEqual(timeline['segments'][-1]['timeline_start'], {'num': 240, 'den': 30})
        self.assertEqual(self.server._session.history.ops[0]['kind'], 'intro_place')
        self.server._align()
        self.assertEqual(len(self.server._session.history.ops), 1)
        intro_id = timeline['segments'][2]['seg_id']
        self.server.m_edits_apply({'kind': 'delete', 'seg_id': intro_id})
        self.open(seed)
        self.server._align()
        self.assertEqual(len(self.server.m_timeline_get({})['segments']), 3)

    def test_cancel_before_intro_publication_keeps_history_and_previous_result(self):
        from graycut.cancel import Cancelled
        intro = self.root / 'intro.mp4'
        intro.write_bytes(b'intro')
        self.open([{'path': str(intro), 'role': 'intro'}])
        before = {path.name: path.read_bytes() for path in (self.root / 'project').iterdir()
                  if path.is_file()}
        history = self.server._session.history
        commit = self.server._cancel.commit

        def cancel_before_commit(action):
            self.server._cancel.cancel()
            return commit(action)

        with patch.object(self.server._cancel, 'commit', side_effect=cancel_before_commit):
            with self.assertRaises(Cancelled):
                self.server._align()
        self.assertIs(self.server._session.history, history)
        self.assertIsNone(self.server._last)
        self.assertEqual({path.name: path.read_bytes() for path in (self.root / 'project').iterdir()
                          if path.is_file()}, before)
        self.server._cancel.reset()
        self.server._align()
        self.assertEqual(len(self.server._session.history.ops), 1)
        self.assertEqual(self.server._session.history.ops[0]['kind'], 'intro_place')

    def test_seeded_intro_stays_undone_after_new_edit_truncates_redo(self):
        intro = self.root / 'intro.mp4'
        intro.write_bytes(b'intro')
        seed = [{'path': str(intro), 'role': 'intro'}]
        self.open(seed)
        self.server._align()
        self.server._move_history(-1)
        self.server.m_edits_apply({'kind': 'delete', 'seg_id': '0'})
        self.server._align()
        self.assertEqual([clip.asset_id for clip in self.server._last.segments], ['1', '1'])
        self.open(seed)
        self.server._align()
        self.assertEqual([clip.asset_id for clip in self.server._last.segments], ['1', '1'])
        self.assertEqual(self.server._session.history.cursor, 1)

    def test_media_add_intro_places_it_in_one_step_and_undo_keeps_the_file(self):
        self.open()
        self.server._align()
        result = self.add('myINTRO.mp4')
        self.assertEqual(len(result['timeline']['segments']), 4)
        self.assertEqual(result['media'][0]['role'], 'intro')
        self.assertEqual(self.server._session.history.cursor, 1)
        self.assertEqual(self.server._session.history.ops[-1]['kind'], 'intro_place')
        self.server._move_history(-1)
        self.assertEqual([m['id'] for m in self.server.m_media_list({})['media']], ['myINTRO'])
        self.assertEqual(len(self.server.m_timeline_get({})['segments']), 3)
        self.server._move_history(1)
        self.assertEqual(len(self.server.m_timeline_get({})['segments']), 4)
        result = self.add('other-intro.mp4', 'intro')
        self.assertEqual([m['role'] for m in result['media']], ['intro', 'screencast'])

    def test_headingless_and_deleted_hook_leave_intro_in_bin(self):
        for headingless in (True, False):
            with self.subTest(headingless=headingless):
                self.server = Server(io.StringIO())
                self.root = self.root / ('plain' if headingless else 'deleted')
                self.root.mkdir()
                if headingless:
                    self.script.write_text('First sentence. Second sentence. Third sentence.')
                else:
                    self.script.write_text('# Hook\nFirst sentence. Second sentence.\n# Demo\nThird sentence.')
                self.open()
                self.server._align()
                if not headingless:
                    self.server.m_edits_apply({'kind': 'delete', 'seg_id': '0'})
                    self.server.m_edits_apply({'kind': 'delete', 'seg_id': '1'})
                before = len(self.server._last.segments)
                self.add('intro.mp4')
                self.assertEqual(len(self.server._last.segments), before)
                self.assertEqual(len(self.server.m_media_list({})['media']), 1)
                if headingless:
                    self.assertEqual(self.server.m_broll_sections({})['sections'], [])

    def test_overlays_survive_v1_edits_intro_removal_empty_v1_and_realign(self):
        self.open()
        self.server._align()
        self.add()
        wire = self.place()['timeline']['overlays']
        self.add('intro.mp4')
        self.server.m_media_hide({'media_id': 'intro'})
        self.assertIn('intro', self.server.m_timeline_get({})['assets'])
        self.server.m_edits_apply({'kind': 'adjust', 'seg_id': '0', 'edge': 'out', 'delta_ms': -500})
        for clip in list(self.server._last.segments):
            self.server.m_edits_apply({'kind': 'delete', 'seg_id': clip.seg_id})
        timeline = self.server.m_timeline_get({})
        self.assertEqual(timeline['segments'], [])
        self.assertEqual(timeline['overlays'], wire)
        self.assertIn('screen', timeline['assets'])
        self.server._align()
        self.assertEqual(self.server.m_timeline_get({})['overlays'], wire)
        self.assertEqual(self.server.m_words_get({})['words'], [])

    def test_new_in_bounds_overwrite_preserves_survivor_beyond_shortened_v1(self):
        self.open()
        self.server._align()
        self.add()
        self.place(source_out_s=4, duration_frames=120)
        self.server.m_edits_apply({'kind': 'delete', 'seg_id': '0'})
        result = self.server.m_edits_apply({'kind': 'overlay_place',
                                          'clip': asdict(OverlayClip('new', 'screen', 0, 1, 60, 30, 1))})
        self.assertEqual([(clip.start_frame, clip.end_frame) for clip in self.server._last.overlays],
                         [(30, 60), (60, 90), (90, 150)])
        self.assertEqual(len(result['timeline']['segments']), 2)

    def test_hiding_screen_keeps_its_overlay_and_is_not_an_undo_step(self):
        self.open()
        self.server._align()
        self.add()
        before = self.place()
        hidden = self.server.m_media_hide({'media_id': 'screen'})
        self.assertEqual(hidden['media'], [])
        self.assertEqual(hidden['timeline'], before['timeline'])
        self.assertEqual(self.server._session.history.cursor, 1)
        undone = self.server._move_history(-1)
        self.assertEqual(undone['media'], [])
        self.assertEqual(undone['timeline'].get('overlays', []), [])

    def test_stale_initial_payload_never_resurrects_removed_media(self):
        path = self.root / 'screen.mp4'
        path.write_bytes(b'media')
        seed = [{'path': str(path), 'role': 'screencast'}]
        self.open(seed)
        self.server._align()
        self.server.m_media_hide({'media_id': 'screen'})
        self.open(seed)
        self.server._align()
        self.assertEqual(self.server.m_media_list({})['media'], [])

    def test_speed_canonicalization_bounds_and_fractional_source_wire(self):
        self.open()
        self.server._align()
        self.add()
        result = self.place(source_out_s=1, speed=1.7)
        clip = self.server._last.overlays[0]
        self.assertEqual(clip.duration_frames, 18)
        self.assertEqual(clip.speed, 30/18)
        self.server.m_edits_apply({'kind': 'overlay_speed', 'clip_id': 'overlay', 'speed': 2.1})
        self.assertEqual(self.server._last.overlays[0].duration_frames, 14)
        self.assertEqual(self.server._session.history.ops[-1]['speed'], 30/14)
        self.server.m_edits_apply({'kind': 'overlay_place', 'clip': asdict(OverlayClip('new', 'screen', 0, 1/30, 33, 1, 1))})
        survivor = self.server._last.overlays[0]
        wire = self.server.m_timeline_get({})['overlays'][0]
        self.assertAlmostEqual(float(Fraction(wire['source_out']['num'], wire['source_out']['den'])), survivor.source_out_s)
        self.assertNotEqual(wire['source_out']['den'], 30)
        with self.assertRaises(RpcError):
            self.place(clip_id='outside', start_frame=179, source_out_s=1, speed=1)
        self.assertEqual(result['timeline']['overlays'][0]['duration'], {'num': 18, 'den': 30})

    def test_clip_settings_reach_the_wire_undo_and_clips_past_the_main_cut(self):
        self.open()
        self.server._align()
        self.add()
        self.place(start_frame=120)
        self.server.m_edits_apply({'kind': 'delete', 'seg_id': self.server._last.segments[-1].seg_id})
        result = self.server.m_edits_apply({'kind': 'overlay_props', 'clip_id': 'overlay',
                                            'talking_head': False, 'opacity': .5})
        settings = lambda wire: (wire['talking_head'], wire['visible'], wire['opacity'])
        self.assertEqual(settings(result['timeline']['overlays'][0]), (False, True, .5))
        self.server._move_history(-1)
        self.assertEqual(settings(self.server.m_timeline_get({})['overlays'][0]), (True, True, 1))
        with self.assertRaises(RpcError):
            self.server.m_edits_apply({'kind': 'overlay_props', 'clip_id': 'overlay', 'opacity': 2})

    EFFECTS = [{'id': 'z1', 'kind': 'zoom', 'in_s': .5, 'out_s': 1.5, 'rect': [.25, .25, .5, .5],
                'enabled': True, 'stays_in': False},
               {'id': 'h1', 'kind': 'highlight', 'in_s': .6, 'out_s': 1.2, 'rect': [.3, .3, .2, .1], 'enabled': True}]

    def generate(self, **changes):
        clip = replace(OverlayClip('overlay', 'screen', 0, 2, 30, 60, 1, 'section', 'run', effects=self.EFFECTS),
                       **changes)
        op = {'kind': 'broll_replace', 'run_id': clip.run_id, 'section_ids': [clip.owner_section_id], 'clips': [asdict(clip)],
              'results': [{'section_id': clip.owner_section_id}]}
        session = self.server._session
        path = result_path(session.project, clip.run_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(op))
        history = session.history.append(op)
        save_history(session.project, history, session.history.revision)
        session.history = history
        self.server._reapply()

    def commit(self, op):
        session = self.server._session
        path = result_path(session.project, op['run_id'])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(op))
        history = session.history.append(op)
        save_history(session.project, history, session.history.revision)
        session.history = history
        self.server._reapply()

    def test_the_edit_log_carries_only_what_undo_warnings_and_coverage_read(self):
        self.open()
        self.server._align()
        self.add()
        result = lambda section, clip: {'section_id': section, 'clips': [{'clip_id': clip, 'start_frame': 0}],
                                        'draft': {'matches': [clip]}, 'warnings': ['Busy footage'],
                                        'unmatched': [{'start_frame': 30, 'end_frame': 60, 'reason': 'No match'}]}
        top = asdict(OverlayClip('top', 'screen', 0, 1, 0, 30, 1, 'section:0', 'fill'))
        nested = asdict(OverlayClip('nested', 'screen', 0, 1, 60, 30, 1, 'section:1', 'update'))
        fill = {'kind': 'broll_replace', 'run_id': 'fill', 'section_ids': ['section:0'], 'clips': [top],
                'results': [result('section:0', 'top')], 'failed': [{'section_id': 'section:9', 'error': 'Timed out'}],
                'elapsed_s': 2.5}
        report = {'moved': [], 'removed': [], 'out_of_footage': [], 'left': []}
        update = {'kind': 'screencast_update', 'run_id': 'update', 'moves': [], 'removals': [], 'effects': [],
                  'results': [], 'failed': [], 'report': report, 'elapsed_s': 1.5,
                  'fill': {'section_ids': ['section:1'], 'clips': [nested], 'results': [result('section:1', 'nested')],
                           'failed': [{'section_id': 'section:8', 'error': 'No footage'}]}}
        self.commit(fill)
        self.commit(update)
        saved = json.loads(json.dumps(self.server._session.history.ops))
        edited = self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'add_track', 'track_kind': 'video'})
        undone = self.server._move_history(-1)
        history = self.server._session.history
        kept = {'id', 'kind', 'status', 'note', 'run_id', 'section_ids', 'results', 'failed', 'elapsed_s',
                'keep_run_id', 'report', 'fill'}
        expected = {'fill': {'kind': 'broll_replace', 'run_id': 'fill', 'section_ids': ['section:0'],
                             'results': fill['results'], 'failed': fill['failed'], 'elapsed_s': 2.5},
                    'update': {'kind': 'screencast_update', 'run_id': 'update', 'results': [], 'failed': [],
                               'report': report, 'elapsed_s': 1.5,
                               'fill': {k: v for k, v in update['fill'].items() if k != 'clips'}}}
        for name, log in [('edit', edited['log'][:-1]), ('undo', undone['log']),
                          ('list', self.server.m_edits_list({})['log'])]:
            with self.subTest(name):
                self.assertEqual([entry['id'] for entry in log], [op['id'] for op in history.ops[:history.cursor]])
                self.assertTrue(all(set(entry) <= kept and entry['status'] == 'applied' for entry in log))
                runs = {entry['run_id']: {k: v for k, v in entry.items() if k not in {'id', 'status', 'note'}}
                        for entry in log if 'run_id' in entry}
                self.assertEqual(runs, expected)
        self.assertEqual(edited['log'][-1]['kind'], 'timeline_edit')
        log = self.server.m_edits_list({})['log']
        for entry in log:
            for value in entry.values():
                if isinstance(value, (list, dict)):
                    value.clear()
        self.assertEqual(self.server._session.history.ops[:history.cursor], saved)
        ops = {op.get('run_id'): op for op in self.server._session.history.ops}
        self.assertEqual((ops['fill']['clips'], ops['update']['fill']['clips']), ([top], [nested]))
        self.assertEqual(self.server._session.history.ops[-1]['kind'], 'timeline_edit')
        self.assertEqual({c.clip_id for c in self.server._last.overlays}, {'top', 'nested'})

    def test_an_edit_with_a_null_fill_does_not_break_the_edit_log(self):
        self.open()
        self.server._align()
        self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'add_track', 'track_kind': 'video', 'fill': None})
        self.assertIn('fill', self.server._session.history.ops[-1])
        edited = self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'add_track', 'track_kind': 'video'})
        log = self.server.m_edits_list({})['log']
        self.assertEqual([entry['kind'] for entry in edited['log']], ['timeline_edit', 'timeline_edit'])
        self.assertEqual(log, edited['log'])
        self.assertTrue(all('fill' not in entry for entry in log))

    def test_effects_survive_speed_and_toggle_on_a_clip_past_the_main_cut(self):
        self.open()
        self.server._align()
        self.add()
        self.generate(start_frame=120)
        self.server.m_edits_apply({'kind': 'overlay_speed', 'clip_id': 'overlay', 'speed': 2})
        self.assertNotIn('effects', self.server._session.history.ops[-1]['clip'])
        self.assertEqual(self.server._last.overlays[0].effects, self.EFFECTS)
        self.server.m_edits_apply({'kind': 'delete', 'seg_id': self.server._last.segments[-1].seg_id})
        self.assertGreater(self.server._last.overlays[0].end_frame, 120)
        result = self.server.m_edits_apply({'kind': 'overlay_effect', 'clip_id': 'overlay', 'effect_id': 'z1',
                                            'enabled': False})
        wire = json.loads(json.dumps(result['timeline']['overlays'][0]))
        self.assertEqual(wire['effects'], [{**self.EFFECTS[0], 'enabled': False}, self.EFFECTS[1]])
        plan = wire['effect_plan']
        self.assertEqual([(z['effect_id'], z['status'], z['amount']) for z in plan['zooms']], [('z1', 'disabled', 2)])
        self.assertEqual([(h['effect_id'], h['status'], h['zoom_id'], h['frame_rect']) for h in plan['highlights']],
                         [('h1', 'shown', None, [9.6, 9.6, 6.4, 3.2])])
        self.assertEqual(plan['conform'], {'scale': 1, 'center_x': 16, 'center_y': 16})
        self.server.m_edits_apply({'kind': 'overlay_effect', 'clip_id': 'overlay', 'effect_id': 'h1', 'remove': True})
        self.assertEqual(self.server._last.overlays[0].effects, [{**self.EFFECTS[0], 'enabled': False}])
        self.server._move_history(-1)
        self.assertEqual(len(self.server._last.overlays[0].effects), 2)
        with self.assertRaises(RpcError):
            self.server.m_edits_apply({'kind': 'overlay_effect', 'clip_id': 'overlay', 'effect_id': 'gone', 'enabled': True})

    def test_redo_replaces_every_piece_a_drop_leaves_of_a_generated_clip(self):
        audible = lambda path, timebase=30: replace(self.asset(path), has_audio=Path(path).stem == 'screen')
        for name in ('quiet', 'screen'):
            for drop, owned in [(45, [(15, 30), (75, 30)]), (0, [(30, 75)]), (90, [(15, 75)])]:
                with self.subTest(source=name, drop=drop), patch('graycut.broll_media.ingest.external_asset', side_effect=audible):
                    self.redo_after_drop(name, drop, owned)

    def redo_after_drop(self, name, drop, owned):
        shutil.rmtree(self.root / 'project', ignore_errors=True)
        self.server = Server(io.StringIO())
        self.open()
        self.server._align()
        self.add(f'{name}.mp4')
        first, second = (s['id'] for s in self.server.m_broll_sections({})['sections'])
        self.generate(clip_id='gen', asset_id=name, source_out_s=3, start_frame=15, duration_frames=90,
                      owner_section_id=first, run_id='first', effects=[])
        self.generate(clip_id='other', asset_id=name, source_out_s=1, start_frame=150, duration_frames=30,
                      owner_section_id=second, run_id='second', effects=[])
        self.place(clip_id='manual', asset_id=name, source_out_s=1, start_frame=120, duration_frames=30)
        self.server.m_edits_apply(dict(kind='timeline_edit', action='move', clip_id='overlay:manual', start_frame=drop))
        dropped = self.server.m_timeline_get({})
        kept = {'overlay:manual', 'overlay:other', 'audio:overlay:manual', 'audio:overlay:other'}
        pieces = [c for c in dropped['track_layout']['clips'] if c['origin_kind'] != 'segment' and c['id'] not in kept]
        owners = {o['clip_id']: o['owner_section_id'] for o in dropped['overlays']}
        self.assertEqual(sorted((c['start_frame'], c['duration_frames'], c['kind']) for c in pieces),
                         sorted((*shape, kind) for shape in owned for kind in ['video', 'audio'][:1 + (name == 'screen')]))
        self.assertEqual({(c['origin_kind'], owners.get(c['origin_id']), c['link_id']) for c in pieces},
                         {('overlay', first, 'overlay:' + c['origin_id']) for c in pieces})
        survivors = [c for c in dropped['track_layout']['clips'] if c['id'] in kept]
        target = next(s for s in self.server.m_broll_sections({})['sections'] if s['id'] == first)
        redo = {'section': target, 'revision': self.server._session.history.revision, 'feedback': 'Show nothing here'}
        def no_match(name, prompt, tools, call, **kwargs):
            eligible = json.loads(prompt.split('Context:\n')[1])['eligible']
            call('section_draft', {'matches': [], 'excluded': [],
                                   'unmatched': [{'start_frame': a, 'end_frame': b, 'reason': 'No match'} for a, b in eligible]})
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=no_match):
            self.server._run_broll({'section_ids': [first], 'provider': 'fake', 'model': 'fake', 'redo': redo})
        redone = self.server.m_timeline_get({})
        self.assertEqual([c for c in redone['track_layout']['clips'] if c['origin_kind'] != 'segment'], survivors)
        self.assertEqual({o['clip_id']: o['owner_section_id'] for o in redone['overlays']}, {'manual': None, 'other': second})
        self.server._move_history(-1)
        self.assertEqual(self.server.m_timeline_get({})['track_layout'], dropped['track_layout'])
        self.server._move_history(1)
        self.open()
        self.server._align()
        self.assertEqual(self.server.m_timeline_get({})['track_layout'], redone['track_layout'])

    def test_accepted_intro_keeps_bin_after_anchor_disappears_but_new_invalid_add_is_atomic(self):
        self.open()
        self.server._align()
        self.add()
        wire = self.place()['timeline']['overlays']
        self.add('intro.mp4')
        accepted = self.server._session.history.ops[-1]
        rejected = apply_media_operation(ReplayState([], [], {}), accepted, EditContext({}, {}, {}))
        self.assertEqual(rejected.media, {})
        original_build = self.build

        def changed_base(*args, **kwargs):
            st, base, spans, stats, forces = original_build(*args, **kwargs)
            return st, base[2:], spans, stats, forces

        self.builder.stop()
        with patch('graycut.server.build_segments', side_effect=changed_base):
            self.server._align()
        self.assertEqual([m['id'] for m in self.server.m_media_list({})['media']], ['screen', 'intro'])
        self.assertEqual(self.server.m_timeline_get({})['overlays'], wire)
        self.assertEqual(self.server._last.edit_log[-1]['status'], 'orphaned')
        self.server._move_history(-1)
        self.assertEqual([m['id'] for m in self.server.m_media_list({})['media']], ['screen', 'intro'])
        self.assertEqual(self.server.m_timeline_get({})['overlays'], wire)

    def test_intro_place_and_grouped_add_reject_huge_integer_metadata(self):
        self.open()
        self.server._align()
        self.add('intro.mp4')
        intro = asdict(self.server._session.bin.entries['intro'])
        grouped = {**self.server._session.history.ops[-1], 'entries': [intro]}
        for field in ('source_in_s', 'source_out_s', 'confidence', 'quiet_in_s'):
            for kind in ('media_add', 'intro_place'):
                with self.subTest(field=field, kind=kind):
                    op = json.loads(json.dumps(grouped))
                    op['kind'] = kind
                    op['media_id'] = intro['id']
                    op['intro_segment'][field] = 10**400
                    with self.assertRaises(ValueError):
                        validate_media_operation(op)
        for field in ('duration_s', 'mtime'):
            with self.subTest(field=field):
                data = json.loads(json.dumps(intro))
                data['asset'][field] = 10**400
                with self.assertRaises(ValueError):
                    decode_entry(data)

    def test_intro_uses_full_unsnapped_source_duration_before_wire_snapping(self):
        self.open()
        self.server._align()
        with patch('graycut.broll_media.ingest.external_asset',
                   side_effect=lambda path, tb: replace(self.asset(path, tb), duration_s=4.02)):
            result = self.add('intro.mp4')
        intro = next(clip for clip in self.server._last.segments if clip.kind == 'external')
        self.assertEqual(intro.source_out_s, 4.02)
        self.assertEqual(result['timeline']['segments'][2]['duration'], {'num': 121, 'den': 30})

    def test_invalid_new_intro_anchor_preserves_history_and_bin(self):
        self.open()
        self.server._align()
        self.add('intro.mp4')
        self.server._move_history(-1)
        history = self.server._session.history
        invalid = dict(history.ops[-1], after_seg_id='missing')
        with self.assertRaises(RpcError):
            self.server.m_edits_apply(invalid)
        self.assertEqual(self.server._session.history, history)
        self.assertEqual([m['id'] for m in self.server.m_media_list({})['media']], ['intro'])

    def add_intro(self):
        with patch('graycut.broll_media.ingest.external_asset',
                   side_effect=lambda path, tb: replace(self.asset(path, tb), duration_s=5)):
            return self.add('intro.mp4')

    def hand_edited_with_overlays(self):
        self.open()
        self.server._align()
        self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'trim', 'clip_id': 'segment:2',
                                  'source_in_s': 4.0, 'source_out_s': 5.5})
        self.add()
        self.place(clip_id='early', start_frame=30, duration_frames=30, source_out_s=1)
        self.place(start_frame=120, duration_frames=30, source_out_s=1)
        self.add('graphic.mov', 'motion_graphics')
        self.place(clip_id='graphic', asset_id='graphic', kind='motion_graphics', track_id='v3',
                   start_frame=130, duration_frames=30, source_out_s=1)
        return self.server.m_timeline_get({})

    def assert_intro_rippled(self, before, ops):
        history = self.server._session.history
        self.assertEqual(len(history.active), ops + 1)
        self.assertEqual(history.active[-1]['kind'], 'intro_place')
        clips = {c['id']: c for c in self.server.m_timeline_get({})['track_layout']['clips']}
        intro = next(c for i, c in clips.items() if i.startswith('segment:intro:'))
        self.assertEqual((intro['track_id'], intro['start_frame'], intro['duration_frames']), ('v1', 120, 150))
        self.assertEqual(clips['audio:' + intro['id']]['start_frame'], 120)
        for clip in before['track_layout']['clips']:
            with self.subTest(clip=clip['id']):
                moved = clips[clip['id']]
                self.assertEqual((moved['track_id'], moved['start_frame']),
                                 (clip['track_id'], clip['start_frame'] + (150 if clip['start_frame'] >= 120 else 0)))
        lanes = {}
        for clip in clips.values():
            lanes.setdefault(clip['track_id'], []).append(clip)
        for lane, items in lanes.items():
            items.sort(key=lambda c: c['start_frame'])
            ends = [c['start_frame'] + c['duration_frames'] for c in items]
            self.assertTrue(all(end <= c['start_frame'] for end, c in zip(ends, items[1:])), lane)
            if lane in ('v1', 'a1'):
                self.assertEqual([c['start_frame'] for c in items[1:]], ends[:-1], lane)

    def test_intro_added_after_a_hand_edit_ripples_every_track_in_one_undo(self):
        before = self.hand_edited_with_overlays()
        ops = len(self.server._session.history.active)
        self.add_intro()
        self.assert_intro_rippled(before, ops)
        self.server._move_history(-1)
        after = self.server.m_timeline_get({})
        self.assertEqual((after['track_layout'], after['overlays']), (before['track_layout'], before['overlays']))
        self.assertEqual([m['id'] for m in self.server.m_media_list({})['media']], ['screen', 'graphic', 'intro'])

    def test_intro_dropped_on_v1_lands_at_the_hook_end_in_one_step(self):
        before = self.hand_edited_with_overlays()
        ops = len(self.server._session.history.active)
        self.add_intro()
        self.server._move_history(-1)
        self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'place', 'asset_id': 'intro',
                                  'track_id': 'v1', 'start_frame': 7})
        self.assert_intro_rippled(before, ops)

    def test_intro_dropped_on_v1_without_a_hook_is_inserted_where_it_was_dropped(self):
        self.script.write_text('First sentence. Second sentence. Third sentence.')
        self.open()
        self.server._align()
        self.add()
        self.place(start_frame=120, duration_frames=30, source_out_s=1)
        self.add_intro()
        self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'place', 'asset_id': 'intro',
                                  'track_id': 'v1', 'start_frame': 60})
        op = self.server._session.history.active[-1]
        self.assertEqual((op['kind'], op['action'], op['mode']), ('timeline_edit', 'place', 'insert'))
        clips = {c['id']: c for c in self.server.m_timeline_get({})['track_layout']['clips']}
        self.assertEqual(clips['overlay:overlay']['start_frame'], 270)
        self.assertEqual(clips['segment:1']['start_frame'], 210)

    def test_intro_without_a_track_layout_moves_the_overlays_after_the_hook(self):
        self.open()
        self.server._align()
        self.add()
        self.place(clip_id='early', start_frame=30, duration_frames=30, source_out_s=1)
        self.place(start_frame=120, duration_frames=60, source_out_s=2)
        self.add('graphic.mov', 'motion_graphics')
        self.place(clip_id='graphic', asset_id='graphic', kind='motion_graphics', start_frame=100,
                   duration_frames=30, source_out_s=1)
        self.assertIsNone(self.server._last.layout)
        self.add_intro()
        op = self.server._session.history.active[-1]
        self.assertEqual(op['kind'], 'intro_place')
        overlays = {c['clip_id']: (c['timeline_start']['num'], c['duration']['num'])
                    for c in self.server.m_timeline_get({})['overlays']}
        self.assertEqual(overlays, {'early': (30, 30), 'overlay': (270, 60), 'graphic': (100, 20),
                                    f"graphic~{op['id']}:insert": (270, 10)})
        legacy = [{k: v for k, v in o.items() if k != 'move_overlays'} for o in self.server._session.history.active]
        replayed = replay_edits(self.server._last.base, legacy, self.server._last.ctx)
        self.assertEqual({c.clip_id: c.start_frame for c in replayed.overlays}, {'early': 30, 'overlay': 120, 'graphic': 100})
        self.server._move_history(-1)
        self.assertEqual(len(self.server.m_timeline_get({})['overlays']), 3)

    def test_intro_add_refuses_a_locked_track_it_would_push_and_keeps_history(self):
        self.hand_edited_with_overlays()
        self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'track_settings', 'track_id': 'v2', 'locked': True})
        history = self.server._session.history
        with self.assertRaisesRegex(RpcError, r'locked.* intro\.mp4 is in Media; drag it onto the talking-head track to place it\.$'):
            self.add_intro()
        self.assertEqual(self.server._session.history, history)
        self.assertIn('intro', [m['id'] for m in self.server.m_media_list({})['media']])

    def test_ai_snapshot_and_source_realign_keep_overlay_state(self):
        self.open()
        self.server._align()
        self.add()
        wire = self.place(owner_section_id='section:1', run_id='run-1')['timeline']['overlays']
        generation = 'b' * 64
        last = self.server._last
        last.ctx.source_generation = generation
        last.ctx.span_by_id = {}
        self.server._session.history = replace(self.server._session.history, source_generation=generation)
        snapshot = {'kind': 'snapshot', 'source_generation': generation,
                    'segments': [asdict(replace(last.base[-1], kind='source', span_id=None))],
                    'corrections': [], 'constraints': []}
        self.server._session.history = self.server._session.history.append(snapshot)
        self.server._reapply()
        self.assertEqual(self.server.m_timeline_get({})['overlays'], wire)
        st, base, _, _, _ = self.build()
        st.spans, st.tokens = [], []
        base = [replace(clip, kind='source', span_id=None) for clip in base]
        with patch('graycut.source.source_state', return_value=(st, base)):
            self.server._align()
        self.assertEqual(self.server.m_timeline_get({})['overlays'], wire)
        self.assertEqual(len(self.server._last.segments), 1)
        self.assertEqual((self.server._last.overlays[0].owner_section_id, self.server._last.overlays[0].run_id),
                         ('section:1', 'run-1'))

    def test_headed_script_source_mode_keeps_sections_without_inventing_hook_timing(self):
        intro = self.root / 'intro.mp4'
        intro.write_bytes(b'intro')
        self.open([{'path': str(intro), 'role': 'intro'}])
        self.server._session.history = replace(self.server._session.history, source_generation='b' * 64)
        st, base, _, _, _ = self.build()
        st.spans, st.tokens = [], []
        base = [replace(clip, kind='source', span_id=None) for clip in base]
        with patch('graycut.source.source_state', return_value=(st, base)):
            self.server._align()
        sections = self.server.m_broll_sections({})['sections']
        self.assertEqual([(section['id'], section['title'], section['span_ids']) for section in sections],
                         [('section:0', 'Hook', [0, 1]), ('section:1', 'Demo', [2])])
        self.assertEqual([section['spoken_ranges'] for section in sections], [[], []])
        self.assertEqual([section['slots'] for section in sections], [[], []])
        self.assertEqual(self.server._last.segments, base)
        self.assertEqual(self.server._last.st.spans, [])
        self.assertEqual(self.server._last.ctx.span_by_id, {})
        self.assertEqual(self.server._session.history.ops, [])
        self.assertEqual([(entry['id'], entry['usage_count'])
                          for entry in self.server.m_media_list({})['media']], [('intro', 0)])

    def test_bin_read_before_alignment_restores_grouped_intro_imports(self):
        self.open()
        self.server._align()
        self.add('intro.mp4')
        self.open()
        self.assertEqual([entry['id'] for entry in self.server.m_media_list({})['media']], ['intro'])

    def test_no_overlay_legacy_wire_and_rpc_busy_guards(self):
        self.open()
        self.server._align()
        legacy = serialize_timeline(self.server._last.segments, self.server._last.assets)
        self.assertNotIn('overlays', legacy)
        self.add()
        wire = json.loads(json.dumps(self.place()['timeline']['overlays'][0]))
        self.assertEqual((wire['effects'], wire['effect_plan']['zooms'], wire['effect_plan']['highlights']), ([], [], []))
        self.assertEqual(legacy, serialize_timeline(self.server._last.segments, self.server._last.assets, overlays=[]))
        for method in ('media.list', 'media.add', 'media.hide', 'broll.sections'):
            self.assertIn(method, self.server._methods)
        self.server._busy = True
        for method in ('media.add', 'media.hide'):
            self.server._dispatch({'id': 1, 'method': method})
            self.assertEqual(json.loads(self.server._out.getvalue().splitlines()[-1])['error']['code'], BUSY)

    def test_each_appended_edit_replays_alone_and_matches_a_full_replay(self):
        def plain(value):
            if hasattr(value, '__dataclass_fields__'):
                return {key: plain(item) for key, item in vars(value).items() if key not in {'checkpoint', 'marks'}}
            if isinstance(value, dict):
                return {key: plain(item) for key, item in value.items()}
            return [plain(item) for item in value] if isinstance(value, (list, tuple)) else value

        self.open()
        self.server._align()
        self.add()
        server, reapply, rng = self.server, self.server._reapply, random.Random(7)

        def checked(state=None, transcript=None):
            if state is not None:
                full = replay_edits(server._last.base, server._session.history.active, server._last.ctx)
                self.assertEqual(plain(state), plain(full))
                self.assertEqual(plain(state.checkpoint), plain(full.checkpoint))
            reapply(state, transcript)

        server._reapply = checked
        applied = 0
        with patch('graycut.server.replay_edits', wraps=replay_edits) as replay:
            for step in range(300):
                layout = server._track_layout(server._last)
                video = [c for c in layout['clips'] if c['kind'] == 'video']
                lanes = [t['id'] for t in layout['tracks'] if t['kind'] == 'video']
                clip = rng.choice(video)
                segment = rng.choice(server._last.segments)
                overlay = rng.choice(server._last.overlays or [None])
                choice = rng.randrange(13)
                op = [
                    dict(kind='timeline_edit', action='move', clip_id=clip['id'], track_id=rng.choice(lanes),
                         start_frame=rng.randrange(400)),
                    dict(kind='overlay_place', clip=asdict(OverlayClip(f'o{step}', 'screen', 0, 2, rng.randrange(150), 60, 1))),
                    dict(kind='overlay_props', clip_id=getattr(overlay, 'clip_id', 'none'), opacity=rng.choice([0.5, 1.0])),
                    dict(kind='overlay_split', clip_id=getattr(overlay, 'clip_id', 'none'),
                         at_frame=getattr(overlay, 'start_frame', 0) + 20),
                    dict(kind='timeline_edit', action='add_track', track_kind=rng.choice(['video', 'audio'])),
                    dict(kind='timeline_edit', action='track_settings', track_id=rng.choice(layout['tracks'])['id'],
                         gain_db=rng.choice([-6, 0])),
                    dict(kind='timeline_edit', action='place', asset_id='screen', track_id=rng.choice(lanes),
                         start_frame=rng.randrange(300)),
                    dict(kind='adjust', seg_id=segment.seg_id, edge=rng.choice(['in', 'out']), delta_ms=rng.choice([-200, 200])),
                    dict(kind='split', seg_id=segment.seg_id, at_s=(segment.source_in_s + segment.source_out_s) / 2),
                    dict(kind='insert', path=str(self.root / 'screen.mp4'), after_seg_id=segment.seg_id),
                    None, -1, 1][choice]
                replay.reset_mock()
                try:
                    if op is None:
                        self.add(f'extra{step}.mp4')
                    elif op in (-1, 1):
                        server._move_history(op)
                    else:
                        server.m_edits_apply(op)
                    applied += op not in (-1, 1)
                except (RpcError, HistoryError):
                    pass
                if op not in (-1, 1, None):
                    self.assertLessEqual(max((len(c.args[1]) for c in replay.call_args_list), default=0), 1)
        self.assertGreater(applied, 100)
        self.assertGreater(server._session.history.cursor, 50)


    def test_flexible_layouts_name_refused_exports_before_any_file_is_written(self):
        self.open()
        self.server._align()
        self.assertEqual(self.server.m_timeline_get({})['export_refusals'], {})
        edited = self.server.m_edits_apply(dict(kind='timeline_edit', action='add_track', track_kind='video'))
        refusals = edited['timeline']['export_refusals']
        self.assertEqual(refusals, self.server.m_timeline_get({})['export_refusals'])
        self.assertEqual(set(refusals), {'otio', 'mp4'})
        otio, mp4 = self.root / 'cut.otio', self.root / 'cut.mp4'
        with self.assertRaises(RpcError) as refused:
            self.server.m_export({'out_otio': str(otio)})
        self.assertEqual(refused.exception.message, refusals['otio'])
        with self.assertRaises(RpcError) as refused:
            self.server._render({'out': str(mp4)})
        self.assertEqual(refused.exception.message, refusals['mp4'])
        self.assertFalse(otio.exists() or mp4.exists())
        self.server._move_history(-1)
        self.assertEqual(self.server.m_timeline_get({})['export_refusals'], {})


if __name__ == '__main__':
    unittest.main()
