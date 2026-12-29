import json
import os
import shutil
import tempfile
import unittest
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from graycut import ingest
from graycut.broll_media import MediaEntry, load_initial_media
from graycut.broll_timeline import OverlayClip, validate_overlays
from graycut.edits import EditContext, HistoryError, load_history, replay_edits, replay_media, save_history
from graycut.models import Asset
from graycut.motion_graphics import (apply_facts, decode_facts, encode_facts, load_facts, numbered_files,
                                     read_render_folder, record_facts, scene_clips, scene_name, update_record)
from graycut.server import RpcError
from graycut.tracks import apply_layout, default_layout, validate_layout
from test_motion_graphics import aligned_server, render


def scene(folder, name, frames, color='red', size='32x32'):
    return render(folder, name, frames, alpha=True,
                  video=f'color=c={color}@0.5:s={size}:r=60,format=rgba')


def renumber(folder, names):
    for old, new in names:
        (Path(folder) / old).rename(Path(folder) / new)


def edit(server, **op):
    return server.m_edits_apply({'kind': 'timeline_edit', **op})


def shown(server):
    names = {a.id: a.filename.split('__')[-1].split('.')[0] for a in server._last.assets.values()}
    return sorted(((names[c.asset_id], c.start_frame, c.duration_frames, c.track_id) for c in server._last.overlays),
                  key=lambda c: c[1])


def video(server, name):
    assets = server._last.assets
    return [c for c in server._last.layout['clips']
            if c['kind'] == 'video' and assets[c['asset_id']].filename.split('__')[-1].split('.')[0] == name]


def export(server):
    out = Path(server._session.project) / 'exports' / 'cut.xml'
    out.parent.mkdir(exist_ok=True)
    out.unlink(missing_ok=True)
    server.m_export({'out_xml': str(out), 'track_export': True})
    return out.exists()


def reopen(server):
    s = server._session
    server.m_project_open({'project': s.project, 'inputs': s.inputs, 'script': s.script})
    server._align()


class RecordTests(unittest.TestCase):
    def asset(self, path, **changes):
        return replace(Asset(ingest.external_id(Path(path)), str(path), Path(path).name, 1.0, '60/1', '60/1', 60, 32, 32,
                             48000, 2, 'a' * 64, mtime=1.0, size=10, is_external=True), **changes)

    def test_a_scene_is_named_by_its_file_name_without_number_and_extension(self):
        self.assertEqual([scene_name(name) for name in ('003__Hook__SceneH1.mov', '9__Plan__P1__hint.mp4', '001__gap.mov',
                                                         'logo.mov', '002__Title.mov')],
                         ['Hook__SceneH1', 'Plan__P1__hint', None, None, None])

    def test_the_record_keeps_one_id_per_scene_and_retires_old_twins(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root).resolve()
            for name in ('001__gap.mov', '002__Hook__A.mov', '003__Hook__B.mov', '004__Plan__C.mov'):
                (folder / name).write_bytes(b'0123456789')
                os.utime(folder / name, (1.0, 1.0))
            files = numbered_files(folder)
            old_a, new_a = self.asset(folder / '001__Hook__A.mov'), self.asset(folder / '002__Hook__A.mov')
            old_b, newer_b = self.asset(folder / '001__Hook__B.mov'), self.asset(folder / '002__Hook__B.mov')
            gone = self.asset(folder / '009__Plan__Gone.mov')
            elsewhere = self.asset(folder.parent / '002__Hook__A.mov')
            known = [MediaEntry(a.id, 'motion_graphics', a) for a in (new_a, old_a, old_b, newer_b, gone, elsewhere)]
            probed = self.asset(folder / '004__Plan__C.mov', sha256='c' * 64)
            with patch('graycut.motion_graphics.ingest.external_asset', return_value=probed) as probe:
                record, by_source = update_record(None, folder, files, known, 30)
            self.assertEqual([call.args[0] for call in probe.call_args_list], [str(folder / '004__Plan__C.mov')])
            scenes = record['folders'][str(folder)]['scenes']
            self.assertEqual({name: scene['asset_id'] for name, scene in scenes.items()},
                             {'Hook__A': new_a.id, 'Hook__B': newer_b.id, 'Plan__C': ingest.external_id(folder / '004__Plan__C.mov'),
                              'Plan__Gone': gone.id})
            self.assertEqual(record['folders'][str(folder)]['retired'], sorted([old_a.id, old_b.id]))
            self.assertIsNone(scenes['Plan__Gone']['asset'])
            self.assertEqual(scenes['Hook__B']['asset']['path'], str(folder / '003__Hook__B.mov'))
            self.assertEqual(by_source[str(folder / '003__Hook__B.mov')], replace(newer_b, path=str(folder / '003__Hook__B.mov'),
                                                                                    filename='003__Hook__B.mov'))
            facts = record_facts(record)
            self.assertEqual({key for key, value in facts.items() if value is None}, {old_a.id, old_b.id, gone.id})
            self.assertEqual(decode_facts(json.loads(json.dumps(encode_facts(facts)))), facts)
            (folder / '003__Hook__B.mov').rename(folder / '002__Hook__B.mp4')
            (folder / '002__Hook__A.mov').unlink()
            with patch('graycut.motion_graphics.ingest.external_asset', side_effect=AssertionError('probed')):
                again, _ = update_record(record, folder, numbered_files(folder), [], 30)
            scenes = again['folders'][str(folder)]['scenes']
            self.assertEqual((scenes['Hook__B']['asset_id'], scenes['Hook__B']['asset']['filename']),
                             (newer_b.id, '002__Hook__B.mp4'))
            self.assertEqual((scenes['Hook__A']['asset_id'], scenes['Hook__A']['asset']), (new_a.id, None))
            self.assertEqual(record['folders'][str(folder)]['scenes']['Hook__A']['asset']['filename'], '002__Hook__A.mov')
            (folder / '005__Hook__B.mov').write_bytes(b'x')
            with self.assertRaisesRegex(ValueError, 'Two files in the render folder hold the scene Hook__B'):
                update_record(again, folder, numbered_files(folder), [], 30)


class PassTests(unittest.TestCase):
    def setUp(self):
        self.asset = Asset('g', '/render/001__Hook__A.mov', '001__Hook__A.mov', 3.0, '60/1', '60/1', 60, 32, 32, 48000, 2,
                           'a' * 64, mtime=1.0, size=10, is_external=True)
        self.other = replace(self.asset, id='o', path='/render/logo.mov', filename='logo.mov')
        self.media = {a.id: MediaEntry(a.id, 'motion_graphics', a) for a in (self.asset, self.other)}
        self.assets = {'g': self.asset, 'o': self.other}
        clip = OverlayClip('mg:1:1', 'g', 0.0, 3.0, 0, 90, 1.0, talking_head=False, kind='motion_graphics')
        self.overlays = [clip, replace(clip, clip_id='late', source_in_s=2.0, start_frame=200, duration_frames=30),
                         replace(clip, clip_id='fast', source_out_s=2.0, start_frame=400, duration_frames=30, speed=2.0),
                         replace(clip, clip_id='other', asset_id='o', start_frame=600)]
        self.short = replace(self.asset, path='/render/002__Hook__A.mov', filename='002__Hook__A.mov', duration_s=1.0,
                             sha256='b' * 64)

    def run_pass(self, facts, layout=None, overlays=None):
        return apply_facts([], self.overlays if overlays is None else overlays, layout, self.media, self.assets, facts, 30)

    def test_a_shorter_file_cuts_its_clips_at_its_end_and_drops_those_that_start_after_it(self):
        before = deepcopy((self.overlays, self.media, self.assets))
        _, overlays, _, media, assets, changed = self.run_pass({'g': self.short})
        self.assertTrue(changed)
        self.assertEqual((self.overlays, self.media, self.assets), before)
        self.assertEqual([(c.clip_id, c.source_out_s, c.duration_frames, c.speed) for c in overlays],
                         [('mg:1:1', 1.0, 30, 1.0), ('fast', 1.0, 15, 2.0), ('other', 3.0, 90, 1.0)])
        self.assertEqual((media['g'].asset, assets['g']), (self.short, self.short))
        validate_overlays(overlays, assets, 30)

    def test_a_scene_without_a_file_leaves_the_bin_with_its_clips(self):
        _, overlays, _, media, assets, changed = self.run_pass({'g': None})
        self.assertEqual(([c.clip_id for c in overlays], list(media), list(assets), changed), (['other'], ['o'], ['o'], True))

    def test_equal_facts_and_unknown_scenes_change_nothing(self):
        unknown = replace(self.asset, id='new')
        result = self.run_pass({'g': self.asset, 'new': unknown, 'gone': None})
        self.assertEqual(result, ([], self.overlays, None, self.media, self.assets, False))

    def test_the_track_layout_is_cut_too_with_its_copies_fades_and_sound(self):
        layout = default_layout([], self.overlays[:1], self.assets)
        layout['baseline'] = default_layout([], self.overlays[:1], self.assets)
        layout = apply_layout(layout, dict(id=5, action='clip_opacity', clip_id='overlay:mg:1:1', video_fade_in_frames=30,
                                           video_fade_out_frames=30), self.assets)
        layout = apply_layout(layout, dict(id=6, action='place', asset_id='g', track_id='v2', start_frame=300,
                                           policy='motion_graphics'), self.assets)
        _, overlays, cut, _, assets, _ = self.run_pass({'g': self.short}, layout, self.overlays[:1])
        self.assertEqual(sorted((c['id'], c['duration_frames'], c['source_out_s']) for c in cut['clips']),
                         [('audio:overlay:mg:1:1', 30, 1.0), ('audio:placed:6', 30, 1.0), ('overlay:mg:1:1', 30, 1.0),
                          ('placed:6', 30, 1.0)])
        fades = next(c for c in cut['clips'] if c['id'] == 'overlay:mg:1:1')
        self.assertEqual((fades['video_fade_in_frames'], fades['video_fade_out_frames']), (15, 15))
        self.assertEqual([(c.clip_id, c.duration_frames) for c in overlays], [('mg:1:1', 30)])
        validate_layout(cut, assets)
        silent = replace(self.asset, has_audio=False, audio_channels=0)
        _, _, muted, _, _, _ = self.run_pass({'g': silent}, layout, self.overlays[:1])
        self.assertEqual(sorted(c['id'] for c in muted['clips']), ['overlay:mg:1:1', 'placed:6'])


class ReplayTests(unittest.TestCase):
    def setUp(self):
        PassTests.setUp(self)
        self.entry = asdict(self.media['g'])
        self.place = {'id': 1, 'kind': 'media_add', 'separate_layers': True, 'entries': [self.entry],
                      'clips': [asdict(self.overlays[0])]}
        self.track = {'id': 2, 'kind': 'timeline_edit', 'action': 'track_settings', 'track_id': 'v2', 'name': 'Screens'}

    def test_a_step_that_carries_graphics_facts_runs_the_pass_first(self):
        carried = {**self.track, 'graphics': encode_facts({'g': self.short})}
        state = replay_edits([], [self.place, carried], EditContext({}, {}, {}))
        self.assertEqual([entry['status'] for entry in state.log], ['applied', 'applied'])
        self.assertEqual((state.media['g'].asset, [c.duration_frames for c in state.overlays], state.behind),
                         (self.short, [30], False))
        self.assertFalse(replay_edits([], [self.place, carried], EditContext({}, {}, {}, graphics={'g': self.short})).behind)
        plain = replay_edits([], [self.place, self.track], EditContext({}, {}, {}))
        self.assertEqual((plain.media['g'].asset, [c.duration_frames for c in plain.overlays]), (self.asset, [90]))

    def test_the_end_of_a_replay_fits_the_timeline_to_the_record_without_storing_it(self):
        state = replay_edits([], [self.place, self.track], EditContext({}, {}, {}, graphics={'g': self.short}))
        self.assertTrue(state.behind)
        self.assertEqual((state.media['g'].asset, [c.duration_frames for c in state.overlays]), (self.short, [30]))
        self.assertEqual((state.checkpoint.media['g'].asset, [c.duration_frames for c in state.checkpoint.overlays]),
                         (self.asset, [90]))
        gone = replay_edits([], [self.place, self.track], EditContext({}, {}, {}, graphics={'g': None}))
        self.assertEqual((gone.media, gone.overlays, [c for c in gone.layout['clips']], gone.behind), ({}, [], [], True))

    def test_a_graphics_step_places_on_the_graphics_tracks_and_trims_what_is_there(self):
        hand = {'id': 3, 'kind': 'timeline_edit', 'action': 'place', 'asset_id': 'g', 'track_id': 'v3', 'start_frame': 60,
                'policy': 'motion_graphics'}
        fresh = replace(self.overlays[0], clip_id='mg:4:1')
        step = {'id': 4, 'kind': 'media_add', 'separate_layers': True, 'entries': [], 'remove_clip_ids': ['mg:1:1'],
                'clips': [asdict(fresh)], 'graphics': encode_facts({'g': self.asset})}
        state = replay_edits([], [self.place, self.track, hand, step], EditContext({}, {}, {}))
        self.assertEqual([entry['status'] for entry in state.log], ['applied'] * 4)
        self.assertEqual(sorted((c['id'], c['track_id'], c['start_frame'], c['duration_frames']) for c in state.layout['clips']),
                         [('audio:overlay:mg:4:1', 'a2', 0, 90), ('audio:placed:3', 'a3', 60, 90),
                          ('overlay:mg:4:1', 'v3', 0, 90), ('placed:3', 'v3', 90, 60)])
        old = {key: value for key, value in step.items() if key != 'graphics'}
        legacy = replay_edits([], [self.place, self.track, hand, old], EditContext({}, {}, {}))
        self.assertNotIn(('overlay:mg:4:1', 'v3'), {(c['id'], c['track_id']) for c in legacy.layout['clips']})

    def test_history_refuses_malformed_graphics_facts(self):
        with tempfile.TemporaryDirectory() as project:
            (Path(project) / 'edits.json').write_text(json.dumps({'schema_version': 1, 'cursor': 1, 'next_id': 2, 'revision': 1,
                                                                 'ops': [{**self.place, 'graphics': {'g': {'id': 'g'}}}]}))
            with self.assertRaisesRegex(HistoryError, 'Invalid graphics facts'):
                load_history(project)


class GraphicsRecordTests(unittest.TestCase):
    def two(self, folder, server):
        scene(folder, '001__Hook__A.mov', 30)
        scene(folder, '002__Hook__B.mov', 30)
        return server.m_motion_graphics_import({'folder': folder})

    def retime(self, folder, server):
        renumber(folder, [('002__Hook__B.mov', '003__Hook__B.mov'), ('001__Hook__A.mov', '002__Hook__A.mov')])
        scene(folder, '001__gap.mov', 20)
        return server.m_motion_graphics_import({'folder': folder})

    def test_render_all_swaps_drafts_in_place_and_keeps_a_hand_edit(self):
        names = ('001__Hook__A.mov', '002__Hook__B.mov', '003__Hook__C.mov')
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            for name in names:
                scene(folder, name, 30, size='8x8')
            server.m_motion_graphics_import({'folder': folder})
            edit(server, action='track_settings', track_id='v2', name='Screens')
            b = video(server, 'B')[0]
            edit(server, action='move', clip_id=b['id'], start_frame=b['start_frame'] + 45)
            b = video(server, 'B')[0]
            edit(server, action='trim', clip_id=b['id'], source_in_s=b['source_in_s'] + 0.1, source_out_s=b['source_out_s'] - 0.1)

            def placed():
                return {name: [(c['asset_id'], c['start_frame'], c['duration_frames'], c['source_in_s'], c['source_out_s'])
                               for c in video(server, name)] for name in 'ABC'}

            before = placed()
            for name in names:
                scene(folder, name, 30)
            again = server.m_motion_graphics_import({'folder': folder})
            self.assertEqual(again['motion_graphics'], {'placed': 2, 'kept': 1, 'overwritten': 0, 'removed': 0, 'gaps': 0, 'status': 'placed'})
            self.assertEqual(placed(), before)
            self.assertEqual({a.width for a in server._last.assets.values() if a.id != 'take'}, {32})
            self.assertTrue(export(server))

    def test_untouched_clips_follow_a_retime_with_a_layout_made_before_the_import(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            edit(server, action='track_settings', track_id='v2', name='Screens')
            self.two(folder, server)
            self.assertEqual(shown(server), [('A', 0, 15, 'v3'), ('B', 15, 15, 'v3')])
            again = self.retime(folder, server)
            self.assertEqual(again['motion_graphics'], {'placed': 2, 'kept': 0, 'overwritten': 0, 'removed': 0, 'gaps': 1, 'status': 'placed'})
            self.assertEqual(shown(server), [('A', 0, 25, 'v3'), ('B', 25, 15, 'v3')])
            self.assertTrue(export(server))

    def test_untouched_clips_follow_a_retime_with_a_layout_made_after_the_import(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            self.two(folder, server)
            edit(server, action='track_settings', track_id='v2', name='Screens')
            self.retime(folder, server)
            self.assertEqual(shown(server), [('A', 0, 25, 'v3'), ('B', 25, 15, 'v3')])
            self.assertEqual([c['track_id'] for c in server._last.layout['clips'] if c['kind'] == 'audio'
                              and c['origin_kind'] == 'overlay'], ['a2', 'a2'])

    def test_untouched_clips_follow_a_retime_after_undo_a_hand_edit_and_a_shortened_scene(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            scene(folder, '001__Hook__A.mov', 60)
            scene(folder, '002__Hook__B.mov', 30)
            server.m_motion_graphics_import({'folder': folder})
            edit(server, action='track_settings', track_id='v2', name='Screens')
            scene(folder, '001__Hook__A.mov', 20)
            server.m_motion_graphics_import({'folder': folder})
            server._move_history(-1)
            self.assertEqual(shown(server), [('A', 0, 10, 'v3'), ('B', 30, 15, 'v3')])
            edit(server, action='track_settings', track_id='v2', name='Screencasts')
            self.assertEqual(shown(server), [('A', 0, 10, 'v3'), ('B', 30, 15, 'v3')])
            again = self.retime(folder, server)
            self.assertEqual(again['motion_graphics'], {'placed': 2, 'kept': 0, 'overwritten': 0, 'removed': 0, 'gaps': 1, 'status': 'placed'})
            self.assertEqual(shown(server), [('A', 0, 20, 'v3'), ('B', 20, 15, 'v3')])
            self.assertTrue(export(server))

    def test_a_scene_deleted_by_hand_stays_deleted_through_a_retime(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            edit(server, action='track_settings', track_id='v2', name='Screens')
            self.two(folder, server)
            edit(server, action='delete', clip_id=video(server, 'A')[0]['id'])
            scene(folder, '001__Hook__A.mov', 20)
            server.m_motion_graphics_import({'folder': folder})
            self.assertEqual(shown(server), [('B', 0, 25, 'v3')])
            again = self.retime(folder, server)
            self.assertEqual((again['motion_graphics']['placed'], again['motion_graphics']['kept']), (1, 1))
            self.assertEqual(shown(server), [('B', 20, 15, 'v3')])

    def test_a_fresh_clip_removes_a_pasted_copy_and_the_sound_a_moved_clip_left_behind(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            self.two(folder, server)
            edit(server, action='add_track', track_kind='video')
            extra = next(t['id'] for t in server._last.layout['tracks'] if t['id'].startswith('track:'))
            a, b = (c.clip_id for c in server._last.overlays)
            snapshot = server.m_clipboard_copy({'clip_ids': ['overlay:' + b],
                                                'expected_revision': server._session.history.revision})
            edit(server, action='paste_clips', snapshot=snapshot, start_frame=32)
            edit(server, action='move', clip_id='overlay:' + b, track_id=extra, start_frame=15)

            def lanes():
                return sorted((c['track_id'], c['start_frame'], c['duration_frames'], c['origin_kind'], c.get('link_id') is not None)
                              for c in server._last.layout['clips'] if c['asset_id'] != 'take')

            before = lanes()
            self.assertEqual(before, [('a2', 0, 15, 'overlay', True), ('a2', 15, 15, 'overlay', True), ('a2', 32, 15, 'placed', True),
                                      (extra, 15, 15, 'overlay', True), ('v3', 0, 15, 'overlay', True), ('v3', 32, 15, 'placed', True)])
            scene(folder, '001__Hook__A.mov', 100)
            result = server.m_motion_graphics_import({'folder': folder})
            self.assertEqual([result['motion_graphics'][key] for key in ('placed', 'kept', 'overwritten')], [1, 0, 1])
            after = [('a2', 0, 60, 'overlay', True), (extra, 15, 15, 'overlay', False), ('v3', 0, 60, 'overlay', True)]
            self.assertEqual(lanes(), after)
            self.assertTrue(export(server))
            server._move_history(-1)
            self.assertEqual(lanes(), before)
            self.assertTrue(export(server))
            reopen(server)
            server._move_history(1)
            self.assertEqual(lanes(), after)
            self.assertTrue(export(server))

    def test_a_hand_moved_clip_stays_through_rerender_and_renumber(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            self.two(folder, server)
            [b] = video(server, 'B') if server._last.layout else [None]
            b_id = next(c.clip_id for c in server._last.overlays if c.start_frame == 15)
            edit(server, action='move', clip_id='overlay:' + b_id, start_frame=200)
            before = video(server, 'B')
            server.m_motion_graphics_import({'folder': folder})
            self.assertEqual(video(server, 'B'), before)
            scene(folder, '002__Hook__B.mov', 30, color='blue')
            server.m_motion_graphics_import({'folder': folder})
            self.assertEqual(video(server, 'B'), before)
            scene(folder, '003__Plan__C.mov', 30)
            renumber(folder, [('003__Plan__C.mov', 'x.mov'), ('002__Hook__B.mov', '003__Hook__B.mov'),
                              ('001__Hook__A.mov', '002__Hook__A.mov'), ('x.mov', '001__Plan__C.mov')])
            server.m_motion_graphics_import({'folder': folder})
            self.assertEqual(video(server, 'B'), before)
            asset = server._last.assets[before[0]['asset_id']]
            self.assertEqual(asset.filename, '003__Hook__B.mov')
            self.assertEqual(shown(server)[:2], [('C', 0, 15, 'v3'), ('A', 15, 15, 'v3')])
            self.assertTrue(export(server))

    def test_a_fade_or_a_size_set_by_hand_keeps_the_clip(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            self.two(folder, server)
            a, b = (c.clip_id for c in server._last.overlays)
            edit(server, action='clip_opacity', clip_id='overlay:' + a, video_fade_in_frames=5)
            edit(server, action='clip_motion', clip_id='overlay:' + b, motion=dict(offset_x=0, offset_y=0, scale=.5))
            again = self.retime(folder, server)
            self.assertEqual(again['motion_graphics']['kept'], 2)
            self.assertEqual(shown(server), [('A', 0, 15, 'v3'), ('B', 15, 15, 'v3')])
            self.assertEqual(video(server, 'A')[0]['video_fade_in_frames'], 5)
            self.assertEqual(video(server, 'B')[0]['motion']['scale'], .5)

    def test_gap_fill_preserves_hand_placed_graphics_and_sound(self):
        for lane in ('v3', 'a2'):
            with self.subTest(lane=lane), tempfile.TemporaryDirectory() as folder, aligned_server() as server:
                scene(folder, '001__gap.mov', 126)
                scene(folder, '002__Hook__Diagram.mov', 108)
                hand = scene(folder, 'hand.mov', 30)
                server.m_media_add({'paths': [str(hand)], 'role': 'motion_graphics'})
                [asset_id] = server._last.media
                for start in (60, 117):
                    identity = f'placed:{server._session.history.next_id}'
                    edit(server, action='place', asset_id=asset_id, track_id=lane, start_frame=start, source_out_s=.1)
                    if lane == 'v3':
                        edit(server, action='clip_opacity', clip_id=identity, opacity=.5)
                        edit(server, action='unlink', clip_id=identity)
                        edit(server, action='delete', clip_id=f'audio:{identity}')
                original = [c for c in server._last.layout['clips'] if c['asset_id'] == asset_id]
                self.assertEqual([(c['track_id'], c['start_frame'], c['duration_frames']) for c in original],
                                 [(lane, 60, 3), (lane, 117, 3)])

                result = server.m_motion_graphics_import({'folder': folder})

                self.assertEqual(result['motion_graphics']['placed'], 1)
                self.assertEqual([c for c in server._last.layout['clips'] if c['asset_id'] == asset_id], original)
                self.assertEqual(shown(server), [('Diagram', 63, 54, 'v3')])

    def test_a_kept_clip_a_fresh_scene_covers_is_counted_as_overwritten(self):
        for a_frames, b_start, counts, b_left in ((120, 40, [0, 1], []), (100, 40, [0, 1], [(50, 5)]),
                                                 (120, 200, [1, 0], [(200, 15)])):
            with (self.subTest(a_frames=a_frames, b_start=b_start), tempfile.TemporaryDirectory() as folder,
                  aligned_server() as server):
                self.two(folder, server)
                edit(server, action='move', clip_id='overlay:' + server._last.overlays[1].clip_id, start_frame=b_start)
                scene(folder, '001__Hook__A.mov', a_frames)
                result = server.m_motion_graphics_import({'folder': folder})['motion_graphics']
                self.assertEqual([result['kept'], result['overwritten']], counts)
                self.assertEqual([(c['start_frame'], c['duration_frames']) for c in video(server, 'B')], b_left)

    def test_a_fresh_clip_lands_on_the_graphics_track_and_trims_what_is_there(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            self.two(folder, server)
            edit(server, action='add_track', track_kind='video')
            a, b = (c.clip_id for c in server._last.overlays)
            edit(server, action='move', clip_id='overlay:' + b, start_frame=40)
            b_asset = server._last.overlays[1].asset_id
            edit(server, action='place', asset_id=b_asset, track_id='v3', start_frame=30)
            scene(folder, '001__Hook__A.mov', 100)
            server.m_motion_graphics_import({'folder': folder})
            lanes = sorted((c['track_id'], c['start_frame'], c['duration_frames'], c['origin_kind'])
                           for c in server._last.layout['clips'] if c['asset_id'] != 'take')
            self.assertEqual(lanes, [('a2', 0, 50, 'overlay'), ('a2', 50, 5, 'overlay'), ('a3', 30, 15, 'placed'),
                                     ('v3', 0, 50, 'overlay'), ('v3', 50, 5, 'overlay')])
            self.assertTrue(export(server))
            edit(server, action='track_settings', track_id='v3', locked=True)
            scene(folder, '001__Hook__A.mov', 80)
            revision = server._session.history.revision
            with self.assertRaisesRegex(RpcError, 'locked'):
                server.m_motion_graphics_import({'folder': folder})
            self.assertEqual(server._session.history.revision, revision)
            a_asset = next(a for a in server._last.assets.values() if a.filename == '001__Hook__A.mov')
            self.assertEqual(round(a_asset.duration_s * 30), 50)
            self.assertNotIn('"duration_s": 1.33', (Path(server._session.project) / 'graphics.json').read_text())

    def test_export_works_after_undo_redo_and_reopen(self):
        def replace_scene(folder):
            scene(folder, '001__Hook__A.mov', 30, color='blue')

        def shorten(folder):
            scene(folder, '001__Hook__A.mov', 10)

        def lengthen(folder):
            scene(folder, '001__Hook__A.mov', 50)

        def remove(folder):
            (Path(folder) / '001__Hook__A.mov').rename(Path(folder) / '001__gap.mov')

        def insert(folder):
            renumber(folder, [('002__Hook__B.mov', '003__Hook__B.mov'), ('001__Hook__A.mov', '002__Hook__A.mov')])
            scene(folder, '001__Plan__C.mov', 30)

        for change in (replace_scene, shorten, lengthen, remove, insert):
            for layout in (False, True):
                with self.subTest(change=change.__name__, layout=layout), \
                        tempfile.TemporaryDirectory() as folder, aligned_server() as server:
                    self.two(folder, server)
                    if layout:
                        edit(server, action='track_settings', track_id='v2', name='Screens')
                    change(folder)
                    server.m_motion_graphics_import({'folder': folder})
                    self.assertTrue(export(server))
                    head = shown(server)
                    server._move_history(-1)
                    self.assertTrue(export(server))
                    undone = shown(server)
                    assets = server._last.assets
                    self.assertTrue(all(c.source_out_s <= assets[c.asset_id].duration_s + 1e-9 for c in server._last.overlays))
                    if change is shorten:
                        self.assertEqual(undone[0][:3], ('A', 0, 5))
                    if change is lengthen:
                        self.assertEqual(undone[0][:3], ('A', 0, 15))
                    if change is remove:
                        self.assertEqual([c[0] for c in undone], ['B'])
                    reopen(server)
                    self.assertEqual(shown(server), undone)
                    self.assertTrue(export(server))
                    server._move_history(1)
                    self.assertEqual(shown(server), head)
                    self.assertFalse(server._last.behind)
                    self.assertTrue(export(server))
                    reopen(server)
                    self.assertEqual(shown(server), head)
                    self.assertTrue(export(server))

    def test_a_new_edit_in_an_undone_state_acts_on_what_is_shown(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            scene(folder, '001__Hook__A.mov', 180)
            scene(folder, '002__Hook__B.mov', 30)
            server.m_motion_graphics_import({'folder': folder})
            edit(server, action='track_settings', track_id='v2', name='Screens')
            a = server._last.overlays[0].asset_id
            scene(folder, '001__Hook__A.mov', 60)
            server.m_motion_graphics_import({'folder': folder})
            server._move_history(-1)
            self.assertTrue(server._last.behind)
            self.assertEqual(shown(server), [('A', 0, 30, 'v3'), ('B', 90, 15, 'v3')])
            neighbour = video(server, 'B')
            edit(server, action='place', asset_id=a, track_id='v3', start_frame=60)
            self.assertFalse(server._last.behind)
            self.assertEqual(video(server, 'B'), neighbour)
            placed = [c for c in video(server, 'A') if c['origin_kind'] == 'placed']
            self.assertEqual([(c['start_frame'], c['duration_frames']) for c in placed], [(60, 30)])
            reopen(server)
            placed = [c for c in video(server, 'A') if c['origin_kind'] == 'placed']
            self.assertEqual([(c['start_frame'], c['duration_frames']) for c in placed], [(60, 30)])
            self.assertEqual(video(server, 'B'), neighbour)
            self.assertTrue(export(server))

    def test_the_step_registers_what_the_history_lacks(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            self.two(folder, server)
            server._move_history(-1)
            self.assertEqual(shown(server), [])
            server.m_motion_graphics_import({'folder': folder})
            self.assertEqual(shown(server), [('A', 0, 15, None), ('B', 15, 15, None)])
            a = server._last.overlays[0].asset_id
            server.m_media_hide({'media_id': a})
            self.assertNotIn(a, [m['id'] for m in server.m_media_list({})['media']])
            server.m_motion_graphics_import({'folder': folder})
            self.assertEqual(shown(server), [('A', 0, 15, None), ('B', 15, 15, None)])
            self.assertIn(a, [m['id'] for m in server.m_media_list({})['media']])
            self.assertTrue(export(server))

    def test_an_old_project_with_two_ids_for_one_scene(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            def old_import(remove=()):
                scenes = read_render_folder(folder)
                assets = {s.path: ingest.external_asset(s.path, 30) for s in scenes}
                fresh = [a for a in assets.values() if a.id not in server._last.media]
                clips = scene_clips(scenes, assets, server._session.history.next_id, 30)
                server.m_edits_apply({'kind': 'media_add', 'remove_clip_ids': list(remove),
                                      'entries': [asdict(MediaEntry(a.id, 'motion_graphics', a)) for a in fresh],
                                      'clips': [asdict(c) for c in clips]})
            scene(folder, '001__Hook__A.mov', 30)
            scene(folder, '002__Hook__B.mov', 30)
            old_import()
            edit(server, action='track_settings', track_id='v2', name='Screens')
            first = [c.clip_id for c in server._last.overlays]
            renumber(folder, [('002__Hook__B.mov', '003__Hook__B.mov')])
            scene(folder, '002__gap.mov', 20)
            old_import(remove=first)
            self.assertEqual(len(server._last.media), 3)
            self.assertFalse((Path(server._session.project) / 'graphics.json').exists())
            project = Path(server._session.project)
            (project / 'bin.json').unlink()
            (project / 'edits.json').write_text(json.dumps({**json.loads((project / 'edits.json').read_text()),
                                                            'schema_version': 1}))
            reopen(server)
            server.m_motion_graphics_import({'folder': folder})
            record = json.loads((Path(server._session.project) / 'graphics.json').read_text())
            [entry] = record['folders'].values()
            self.assertEqual(len(entry['retired']), 1)
            self.assertEqual(len(server._last.media), 2)
            self.assertTrue(export(server))
            (Path(folder) / '002__gap.mov').unlink()
            renumber(folder, [('003__Hook__B.mov', '002__Hook__B.mov')])
            server.m_motion_graphics_import({'folder': folder})
            self.assertEqual([c[:3] for c in shown(server)], [('A', 0, 15), ('B', 15, 15)])
            self.assertTrue(export(server))
            for _ in range(2):
                server._move_history(-1)
                self.assertTrue(export(server))
            reopen(server)
            self.assertTrue(export(server))


class BehindTests(unittest.TestCase):
    def behind(self, folder, server):
        scene(folder, '001__Hook__A.mov', 60)
        scene(folder, '002__Hook__B.mov', 30)
        server.m_motion_graphics_import({'folder': folder})
        edit(server, action='track_settings', track_id='v2', name='Screens')
        scene(folder, '001__Hook__A.mov', 20)
        server.m_motion_graphics_import({'folder': folder})
        server._move_history(-1)
        self.assertTrue(server._last.behind)
        self.assertTrue(server.m_timeline_get({})['graphics_behind'])

    def test_fill_and_ai_edit_are_refused_until_one_hand_edit(self):
        from graycut.server import GRAPHICS_BEHIND
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            self.behind(folder, server)
            for run in (server._run_broll, server._run_ai):
                with self.assertRaises(RpcError) as refused:
                    run({})
                self.assertEqual(refused.exception.message, GRAPHICS_BEHIND)
            result = edit(server, action='track_settings', track_id='v2', name='Screencasts')
            self.assertFalse(result['timeline']['graphics_behind'])
            self.assertIn('graphics', server._session.history.active[-1])
            for run in (server._run_broll, server._run_ai):
                with self.assertRaises(Exception) as other:
                    run({})
                self.assertNotEqual(getattr(other.exception, 'message', ''), GRAPHICS_BEHIND)
            edit(server, action='track_settings', track_id='v2', name='Screens')
            self.assertNotIn('graphics', server._session.history.active[-1])

    def test_ai_edit_is_refused_when_it_is_the_first_call_after_reopening(self):
        from graycut.server import GRAPHICS_BEHIND
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            self.behind(folder, server)
            aligned, s = server._last, server._session
            server.m_project_open({'project': s.project, 'inputs': s.inputs, 'script': s.script})
            server._session.history = replace(server._session.history, source_generation='g')
            with patch.object(server, '_align', side_effect=lambda: setattr(server, '_last', aligned)), \
                    self.assertRaises(RpcError) as refused:
                server._run_ai({})
            self.assertEqual(refused.exception.message, GRAPHICS_BEHIND)

    def test_an_import_that_matches_the_shown_history_catches_the_timeline_up(self):
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as spare, aligned_server() as server:
            scene(folder, '001__Hook__A.mov', 60)
            server.m_motion_graphics_import({'folder': folder})
            server.m_edits_apply({'kind': 'overlay_move', 'clip_id': server._last.overlays[0].clip_id, 'start_frame': 40})
            backup = shutil.copy2(Path(folder) / '001__Hook__A.mov', spare)
            scene(folder, '001__Hook__A.mov', 20)
            server.m_motion_graphics_import({'folder': folder})
            server._move_history(-1)
            self.assertTrue(server._last.behind)
            shutil.copy2(backup, Path(folder) / '001__Hook__A.mov')
            again = server.m_motion_graphics_import({'folder': folder})
            self.assertEqual((again['motion_graphics']['kept'], again['timeline']['graphics_behind']), (1, False))
            self.assertEqual(shown(server), [('A', 40, 30, None)])

    def test_the_media_only_replay_runs_a_pass_that_a_track_edit_carries(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            self.behind(folder, server)
            edit(server, action='track_settings', track_id='v2', name='Screencasts')
            project = server._session.project
            record = Path(project) / 'graphics.json'
            facts = load_facts(project)
            current = {asset.filename: asset.duration_s for asset in facts.values() if asset is not None}
            state = replay_media(load_history(project), load_initial_media(project))
            self.assertEqual({e.asset.filename: e.asset.duration_s for e in state.media.values()}, current)
            self.assertTrue(all(c.source_out_s <= state.assets[c.asset_id].duration_s + 1e-9 for c in state.overlays))
            self.assertFalse(replay_media(load_history(project), load_initial_media(project), facts).behind)
            server._move_history(-1)
            stale = replay_media(load_history(project), load_initial_media(project))
            self.assertNotEqual({e.asset.filename: e.asset.duration_s for e in stale.media.values()}, current)
            caught_up = replay_media(load_history(project), load_initial_media(project), facts)
            self.assertTrue(caught_up.behind)
            self.assertEqual({e.asset.filename: e.asset.duration_s for e in caught_up.media.values()}, current)
            self.assertTrue(record.exists())


class ImportRuleTests(unittest.TestCase):
    def test_each_clip_starts_within_one_frame_of_its_first_word(self):
        words = [('Hook__A', 0.43), ('Hook__B', 2.117), ('Plan__C', 3.95), ('Plan__D', 7.383)]
        end = 9.05
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            cursor, number = 0, 0
            for (name, start), (_, stop) in zip(words, [*words[1:], ('end', end)]):
                first, last = round(start * 60), round(stop * 60)
                if first > cursor:
                    number += 1
                    scene(folder, f'{number:03d}__gap.mov', first - cursor)
                number += 1
                scene(folder, f'{number:03d}__{name}.mov', last - first)
                cursor = last
            server.m_motion_graphics_import({'folder': folder})
            starts = {a.filename.split('__', 1)[1][:-4]: c.start_frame for c in server._last.overlays
                      for a in [server._last.assets[c.asset_id]]}
            self.assertEqual(set(starts), {name for name, _ in words})
            for name, start in words:
                self.assertLessEqual(abs(starts[name] - start * 30), 1, name)

    def test_two_files_with_one_scene_name_are_refused(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            scene(folder, '001__Hook__A.mov', 30)
            render(folder, '002__Hook__A.mp4', 30, alpha=False)
            with self.assertRaisesRegex(RpcError, 'Two files in the render folder hold the scene Hook__A'):
                server.m_motion_graphics_import({'folder': folder})
            self.assertFalse((Path(server._session.project) / 'graphics.json').exists())

    def test_a_new_extension_keeps_the_clip_and_its_file_id(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            scene(folder, '001__Hook__A.mov', 30)
            server.m_motion_graphics_import({'folder': folder})
            [clip] = server._last.overlays
            edit(server, action='move', clip_id='overlay:' + clip.clip_id, start_frame=50)
            (Path(folder) / '001__Hook__A.mov').unlink()
            render(folder, '001__Hook__A.mp4', 30, alpha=False)
            server.m_motion_graphics_import({'folder': folder})
            [kept] = server._last.overlays
            self.assertEqual((kept.clip_id, kept.asset_id, kept.start_frame), (clip.clip_id, clip.asset_id, 50))
            self.assertEqual(server._last.assets[clip.asset_id].filename, '001__Hook__A.mp4')
            self.assertTrue(export(server))

    def test_open_warns_about_a_missing_graphics_file_from_the_record(self):
        with tempfile.TemporaryDirectory() as folder:
            scene(folder, '001__Hook__A.mov', 30)
            scene(folder, '002__Hook__B.mov', 30)
            media = [{'path': str(path), 'role': 'motion_graphics'} for path in sorted(Path(folder).iterdir())]
            with aligned_server(media) as server:
                renumber(folder, [('002__Hook__B.mov', '003__Hook__B.mov')])
                scene(folder, '002__gap.mov', 10)
                server.m_motion_graphics_import({'folder': folder})
                s = server._session
                opened = server.m_project_open({'project': s.project, 'inputs': s.inputs, 'script': s.script})
                self.assertEqual(opened['warnings'], [])
                (Path(folder) / '003__Hook__B.mov').unlink()
                opened = server.m_project_open({'project': s.project, 'inputs': s.inputs, 'script': s.script})
                self.assertEqual(len(opened['warnings']), 1)
                self.assertIn('003__Hook__B.mov', opened['warnings'][0])

    def test_old_steps_keep_their_meaning(self):
        def shorten(folder):
            scene(folder, '002__Hook__B.mov', 10)

        def lengthen(folder):
            scene(folder, '002__Hook__B.mov', 80)

        def rerender(folder):
            scene(folder, '002__Hook__B.mov', 30, color='blue')

        def remove(folder):
            (Path(folder) / '002__Hook__B.mov').rename(Path(folder) / '002__gap.mov')

        for change in (rerender, shorten, lengthen, remove):
            with self.subTest(change=change.__name__), tempfile.TemporaryDirectory() as folder, \
                    tempfile.TemporaryDirectory() as other, aligned_server() as server:
                screen = render(other, 'screen.mp4', 600, alpha=False)
                server.m_media_add({'paths': [str(screen)], 'role': 'screencast'})
                screen_id = next(e.asset.id for e in server._last.media.values() if e.role == 'screencast')
                scene(folder, '001__Hook__A.mov', 30)
                scene(folder, '002__Hook__B.mov', 30)
                server.m_motion_graphics_import({'folder': folder})
                a, b = (c.clip_id for c in sorted(server._last.overlays, key=lambda c: c.start_frame))
                b_asset = next(c.asset_id for c in server._last.overlays if c.clip_id == b)
                edit(server, action='place', asset_id=screen_id, track_id='v2', start_frame=0)
                edit(server, action='place', asset_id=b_asset, track_id='v2', start_frame=320)
                revision = server._session.history.revision
                snapshot = server.m_clipboard_copy({'clip_ids': ['overlay:' + b, 'segment:0'], 'expected_revision': revision})
                edit(server, action='paste_clips', snapshot=snapshot, start_frame=400)
                pasted = [c['id'] for c in server._last.layout['clips'] if c['id'].startswith('copy:') and c['kind'] == 'video']
                edit(server, action='move_clips', clip_ids=pasted, delta_frames=30)
                edit(server, action='split_clips', clip_ids=['placed:' + str(server._session.history.active[-4]['id'])],
                     at_frame=100)

                def others():
                    return sorted((c['id'], c['track_id'], c['start_frame'], c['duration_frames']) for c in
                                  server._last.layout['clips'] if c['asset_id'] != b_asset and 'overlay:mg:' not in c['id'])

                def statuses():
                    return [entry['status'] for entry in server._last.edit_log]

                before, log = others(), statuses()
                self.assertEqual(set(log), {'applied'})
                change(folder)
                server.m_motion_graphics_import({'folder': folder})
                self.assertEqual(others(), before)
                self.assertTrue(export(server))
                for step in (-1, 1):
                    server._move_history(step)
                    self.assertEqual(others(), before)
                    self.assertEqual(statuses()[:len(log)], log)
                    self.assertTrue(export(server))
                reopen(server)
                self.assertEqual(others(), before)
                self.assertEqual(statuses()[:len(log)], log)
                self.assertTrue(export(server))

    def test_graphics_cannot_be_placed_outside_the_first_sequence(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            scene(folder, '001__Hook__A.mov', 30)
            server.m_motion_graphics_import({'folder': folder})
            [clip] = server._last.overlays
            copy = server.m_sequences_duplicate({'id': 'main'})['sequence']['id']
            server.m_sequences_open({'id': copy})
            [track] = [t['id'] for t in server._track_layout(server._last)['tracks'] if t['kind'] == 'video'][-1:]
            revision = server._session.history.revision
            with self.assertRaisesRegex(RpcError, 'Motion graphics belong to the first sequence.'):
                edit(server, action='place', asset_id=clip.asset_id, track_id=track, start_frame=0)
            self.assertEqual(server._session.history.revision, revision)
            self.assertFalse(any(c['asset_id'] == clip.asset_id for c in server._track_layout(server._last)['clips']))
            self.assertTrue(export(server))

    def test_a_copy_that_already_holds_graphics_can_still_be_edited(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            scene(folder, '001__Hook__A.mov', 30)
            server.m_motion_graphics_import({'folder': folder})
            [clip] = server._last.overlays
            copy = server.m_sequences_duplicate({'id': 'main'})['sequence']['id']
            server.m_sequences_open({'id': copy})
            s = server._session
            history = s.history.append({'kind': 'timeline_edit', 'action': 'place', 'asset_id': clip.asset_id,
                                        'track_id': 'v3', 'start_frame': 0})
            save_history(s.project, history, s.history.revision, copy)
            server.m_sequences_open({'id': 'main'})
            server.m_sequences_open({'id': copy})

            def placed():
                return [c['id'] for c in server._track_layout(server._last)['clips'] if c['asset_id'] == clip.asset_id]
            stray = placed()
            self.assertTrue(stray)
            edit(server, action='add_track', track_kind='video')
            with self.assertRaisesRegex(RpcError, 'Motion graphics belong to the first sequence.'):
                edit(server, action='place', asset_id=clip.asset_id, track_id='v3', start_frame=200)
            edit(server, action='delete_clips', clip_ids=stray)
            self.assertEqual(placed(), [])


class NotPlacedTests(unittest.TestCase):
    def test_a_step_that_cannot_be_saved_leaves_the_engine_exportable_at_once(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            scene(folder, '001__Hook__A.mov', 60)
            server.m_motion_graphics_import({'folder': folder})
            scene(folder, '001__Hook__A.mov', 20)
            with patch('graycut.server.save_history', side_effect=HistoryError('disk full')):
                result = server.m_motion_graphics_import({'folder': folder})
            self.assertEqual((result['motion_graphics']['status'], result['motion_graphics']['reason']),
                             ('published_not_placed', 'disk full'))
            self.assertTrue(result['timeline']['graphics_behind'])
            self.assertEqual(shown(server), [('A', 0, 10, None)])
            self.assertTrue(export(server))
            again = server.m_motion_graphics_import({'folder': folder})
            self.assertEqual(again['motion_graphics']['status'], 'placed')
            self.assertFalse(again['timeline']['graphics_behind'])
            self.assertEqual(shown(server), [('A', 0, 10, None)])


class LockTests(unittest.TestCase):
    def test_a_locked_track_refuses_the_import_and_nothing_changes(self):
        for locked in ('v3', 'a2', 'extra'):
            with self.subTest(locked=locked), tempfile.TemporaryDirectory() as folder, aligned_server() as server:
                scene(folder, '001__Hook__A.mov', 60)
                scene(folder, '002__Hook__B.mov', 30)
                server.m_motion_graphics_import({'folder': folder})
                edit(server, action='add_track', track_kind='video')
                extra = server._last.layout['tracks'][3]['id']
                a, b = (c.clip_id for c in server._last.overlays)
                edit(server, action='move', clip_id='overlay:' + a, track_id=extra, start_frame=0)
                edit(server, action='track_settings', track_id=extra if locked == 'extra' else locked, locked=True)
                before = (shown(server), server._session.history.revision,
                          (Path(server._session.project) / 'graphics.json').read_bytes())
                scene(folder, '001__Hook__A.mov', 20)
                with self.assertRaisesRegex(RpcError, 'is locked. Unlock it before importing graphics.'):
                    server.m_motion_graphics_import({'folder': folder})
                self.assertEqual((shown(server), server._session.history.revision,
                                  (Path(server._session.project) / 'graphics.json').read_bytes()), before)
                edit(server, action='track_settings', track_id=extra if locked == 'extra' else locked, locked=False)
                self.assertEqual(server.m_motion_graphics_import({'folder': folder})['motion_graphics']['status'], 'placed')
                self.assertTrue(export(server))


    def test_a_locked_track_the_import_does_not_touch_does_not_refuse_it(self):
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as other, aligned_server() as server:
            screen = render(other, 'screen.mp4', 600, alpha=False)
            server.m_media_add({'paths': [str(screen)], 'role': 'screencast'})
            screen_id = next(e.asset.id for e in server._last.media.values() if e.role == 'screencast')
            scene(folder, '001__Hook__A.mov', 60)
            scene(folder, '002__Hook__B.mov', 30)
            server.m_motion_graphics_import({'folder': folder})
            edit(server, action='place', asset_id=screen_id, track_id='v2', start_frame=0)
            b = next(c.clip_id for c in server._last.overlays if c.start_frame == 30)
            edit(server, action='add_track', track_kind='video')
            extra = next(t['id'] for t in server._last.layout['tracks'] if t['id'].startswith('track:'))
            edit(server, action='move', clip_id='overlay:' + b, track_id=extra, start_frame=100)
            for locked in ('v1', 'a1', 'v2', 'a3', extra):
                edit(server, action='track_settings', track_id=locked, locked=True)
            scene(folder, '001__Hook__A.mov', 20)
            result = server.m_motion_graphics_import({'folder': folder})
            self.assertEqual(result['motion_graphics'], {'placed': 1, 'kept': 1, 'overwritten': 0, 'removed': 0, 'gaps': 0, 'status': 'placed'})
            self.assertTrue(export(server))


if __name__ == '__main__':
    unittest.main()
