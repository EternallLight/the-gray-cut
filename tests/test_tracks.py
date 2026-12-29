import copy
import io
import json
import math
import subprocess
import tempfile
import unittest
import wave
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import unquote, urlparse

from broll_fixtures import tiny_media
from graycut.broll_timeline import OverlayClip
from graycut.broll_inset import InsetAppearance
from graycut.cancel import CancelToken, Cancelled
from graycut.edits import EditContext, EditHistory, load_history, replay_edits, save_history
from graycut.models import Asset, Attempt, EditSegment, SpokenToken
from graycut.reconciler import _greedy_window
from graycut.script_norm import normalize_script
from graycut.server import RpcError, Server
from graycut.transcript import write_edited_transcript
from graycut.tracks import apply_layout, clipboard_snapshot, default_layout, narration_signature, validate_layout
from graycut.words import corrected_by_asset
from graycut.broll_media import register_media
from graycut.export_tracks import write_tracks
from graycut.ingest import external_asset, ingest, ExternalMediaError
from graycut.server import serialize_timeline


class TrackTests(unittest.TestCase):
    def setUp(self):
        self.asset = Asset('take', '/take.mov', 'take.mov', 20, '30/1', '30/1', 30,
                           160, 90, 48000, 2, 'a'*64)
        self.assets = {'take': self.asset, 'silent': replace(self.asset, id='silent', has_audio=False)}
        self.segments = [EditSegment('take', 1, 0, 4, 0, 0, 1, seg_id='speech')]
        self.screen = OverlayClip('screen', 'take', 0, 4, 150, 120, 1)
        self.graphic = replace(self.screen, clip_id='graphic', kind='motion_graphics', talking_head=False)
        self.base = default_layout(self.segments, [self.screen, self.graphic], self.assets)

    def edit(self, layout, action, **values):
        return apply_layout(layout, dict(id=20, action=action, **values), self.assets)

    def replay(self, operations):
        return replay_edits(self.segments, operations, EditContext({}, {}, self.assets))

    def test_narration_signature_covers_component_fields_and_membership(self):
        before = narration_signature(self.base, self.segments)
        self.assertEqual(before, narration_signature(None, self.segments))
        changes = dict(id='audio:segment:other', asset_id='other', span_id=2, policy='external',
                       track_id='a2', start_frame=30, duration_frames=60, source_in_s=1,
                       source_out_s=3, speed=2.0, suppressed=True, link_id=None, kind='video')
        for key, value in changes.items():
            with self.subTest(field=key):
                layout = copy.deepcopy(self.base)
                audio = next(c for c in layout['clips'] if c['id'] == 'audio:segment:speech')
                audio[key] = value
                self.assertNotEqual(before, narration_signature(layout, self.segments))
        removed = copy.deepcopy(self.base)
        removed['clips'] = [c for c in removed['clips'] if c['id'] != 'audio:segment:speech']
        self.assertNotEqual(before, narration_signature(removed, self.segments))
        added = copy.deepcopy(self.base)
        audio = next(c for c in added['clips'] if c['id'] == 'audio:segment:speech')
        added['clips'].append({**audio, 'id': 'audio:segment:extra'})
        self.assertNotEqual(before, narration_signature(added, self.segments))

    def test_linked_moves_and_vertical_moves_preserve_source_and_sync(self):
        layout = self.edit(self.base, 'add_track', track_kind='video')
        moved = self.edit(layout, 'move', clip_id='segment:speech', start_frame=30, track_id='track:20')
        video = next(c for c in moved['clips'] if c['id'] == 'segment:speech')
        audio = next(c for c in moved['clips'] if c['id'] == 'audio:segment:speech')
        self.assertEqual((video['start_frame'], audio['start_frame']), (30, 30))
        self.assertEqual((video['duration_frames'], video['source_in_s']), (120, 0))
        moved = self.edit(moved, 'move', clip_id=audio['id'], track_id='a3')
        self.assertEqual([c['start_frame'] for c in moved['clips'] if c['link_id'] == video['link_id']], [30, 30])

    def test_landing_on_talking_head_clips_cuts_them_like_any_other_clip(self):
        layout = self.edit(self.base, 'place', asset_id='take', track_id='a1', start_frame=120)
        narration = self.edit(layout, 'move', clip_id='placed:20', start_frame=30)
        self.assertEqual(self.shapes(narration, 'speech'), [('segment:speech', 'v1', 0, 120, 0, 4, None),
                                                            ('audio:segment:speech', 'a1', 0, 30, 0, 1, None)])
        picture = self.edit(layout, 'move', clip_id='overlay:screen', track_id='v1', start_frame=60)
        self.assertEqual(self.shapes(picture, 'speech'), [('segment:speech', 'v1', 0, 60, 0, 2, None),
                                                          ('audio:segment:speech', 'a1', 0, 120, 0, 4, None)])
        with self.assertRaisesRegex(ValueError, 'matching tracks'):
            self.edit(self.base, 'move', clip_id='segment:speech', track_id='a1')

    def shapes(self, layout, origin):
        return [(c['id'], c['track_id'], c['start_frame'], c['duration_frames'], c['source_in_s'], c['source_out_s'], c['link_id'])
                for c in layout['clips'] if c['origin_id'].startswith(origin)]

    def test_landing_on_a_clip_trims_its_tail_and_unlinks_its_untouched_audio(self):
        moved = self.edit(self.base, 'move', clip_id='overlay:screen', track_id='v3', start_frame=240)
        self.assertEqual(self.shapes(moved, 'graphic'), [('overlay:graphic', 'v3', 150, 90, 0, 3, None),
                                                         ('audio:overlay:graphic', 'a2', 150, 120, 0, 4, None)])
        self.assertEqual([c['start_frame'] for c in moved['clips'] if c['origin_id'] == 'screen'], [240, 240])

    def test_landing_on_a_clip_trims_its_head(self):
        moved = self.edit(self.base, 'move', clip_id='overlay:screen', track_id='v3', start_frame=60)
        self.assertEqual(self.shapes(moved, 'graphic')[0], ('overlay:graphic', 'v3', 180, 90, 1, 4, None))

    def test_covering_a_clip_removes_it_and_keeps_an_even_cut_pair_linked(self):
        moved = self.edit(self.base, 'move', clip_id='overlay:screen', track_id='v3', start_frame=150)
        self.assertEqual(self.shapes(moved, 'graphic'), [('audio:overlay:graphic', 'a2', 150, 120, 0, 4, None)])
        self.assertIn('overlay:graphic', moved['removed'])
        even = self.edit(self.edit(self.base, 'move', clip_id='audio:overlay:screen', track_id='a2', start_frame=400), 'move', clip_id='overlay:screen', track_id='v3', start_frame=150)
        self.assertEqual(self.shapes(even, 'graphic'), [])
        self.assertEqual([c['link_id'] for c in even['clips'] if c['origin_id'] == 'screen'], ['overlay:screen', 'overlay:screen'])

    def test_insert_paste_whose_clone_name_exists_is_refused_when_new_and_replays_as_before(self):
        snapshot = clipboard_snapshot(self.base, ['overlay:screen'], self.assets)
        pasted = self.edit(self.base, 'paste_clips', snapshot=snapshot, start_frame=0, mode='insert')
        again = dict(id=20, action='paste_clips', snapshot=snapshot, start_frame=300, mode='insert')
        with self.assertRaisesRegex(ValueError, 'Invalid or duplicate clip'):
            apply_layout(pasted, again, self.assets, strict=True)
        replayed = apply_layout(pasted, again, self.assets)
        self.assertEqual(sorted((c['id'], c['start_frame']) for c in replayed['clips'] if c['id'].startswith(('copy:', 'audio:copy:'))),
                         [('audio:copy:20:1', 300), ('copy:20:1', 300)])

    def test_landing_inside_a_clip_splits_it_around_the_landed_clip(self):
        short = self.edit(self.base, 'trim', clip_id='overlay:screen', source_in_s=1, source_out_s=3)
        moved = self.edit(short, 'move', clip_id='overlay:screen', track_id='v3', start_frame=180)
        self.assertEqual(self.shapes(moved, 'graphic'), [('overlay:graphic', 'v3', 150, 30, 0, 1, None),
                                                         ('overlay:graphic~20:right', 'v3', 240, 30, 3, 4, None),
                                                         ('audio:overlay:graphic', 'a2', 150, 120, 0, 4, None)])
        right = next(c for c in moved['clips'] if c['id'] == 'overlay:graphic~20:right')
        self.assertEqual((right['origin_kind'], right['origin_id']), ('overlay', 'graphic~20:right'))

    def test_an_even_split_links_each_right_piece_to_its_own_audio(self):
        short = self.edit(self.base, 'trim', clip_id='overlay:screen', source_in_s=1, source_out_s=3)
        beside = self.edit(short, 'move', clip_id='audio:overlay:screen', track_id='a2', start_frame=400)
        split = self.edit(beside, 'move', clip_id='overlay:screen', track_id='v3', start_frame=180)
        moved = self.edit(split, 'move', clip_id='overlay:graphic~20:right', start_frame=270)
        self.assertEqual(self.shapes(moved, 'graphic'), [('overlay:graphic', 'v3', 150, 30, 0, 1, 'overlay:graphic'),
                                                         ('overlay:graphic~20:right', 'v3', 270, 30, 3, 4, 'overlay:graphic~20:right'),
                                                         ('audio:overlay:graphic', 'a2', 150, 30, 0, 1, 'overlay:graphic'),
                                                         ('audio:overlay:graphic~20:right', 'a2', 270, 30, 3, 4, 'overlay:graphic~20:right')])

    def test_placing_media_overwrites_the_clips_beneath_it(self):
        placed = self.edit(self.base, 'place', asset_id='take', track_id='v2', start_frame=200)
        self.assertEqual(self.shapes(placed, 'screen')[0], ('overlay:screen', 'v2', 150, 50, 0, 50/30, None))
        self.assertEqual([(c['track_id'], c['start_frame']) for c in placed['clips'] if c['origin_kind'] == 'placed'], [('v2', 200), ('audio:placed:20', 200)])

    def test_linked_audio_of_a_placed_video_takes_the_first_free_track_after_a1(self):
        bare = default_layout(self.segments, [], self.assets)
        placed = self.edit(bare, 'place', asset_id='take', track_id='v2', start_frame=200)
        self.assertEqual(next(c for c in placed['clips'] if c['id'] == 'audio:placed:20')['track_id'], 'a2')
        locked = self.edit(bare, 'track_settings', track_id='a2', locked=True)
        placed = self.edit(locked, 'place', asset_id='take', track_id='v2', start_frame=200)
        self.assertEqual(next(c for c in placed['clips'] if c['id'] == 'audio:placed:20')['track_id'], 'a3')

    def test_insert_place_pushes_every_later_clip_on_every_track_and_leaves_earlier_clips(self):
        placed = self.edit(self.base, 'place', asset_id='take', track_id='v1', start_frame=150,
                           source_in_s=0, source_out_s=1, mode='insert')
        clips = {c['id']: c for c in placed['clips']}
        for clip in self.base['clips']:
            with self.subTest(clip=clip['id']):
                if clip['start_frame'] >= 150:
                    self.assertEqual(clips[clip['id']], {**clip, 'start_frame': clip['start_frame'] + 30,
                                                         'manual': True, 'hand_edited': True})
                else:
                    self.assertEqual(clips[clip['id']], clip)
        self.assertEqual([(c['track_id'], c['start_frame'], c['duration_frames']) for c in placed['clips']
                          if c['origin_kind'] == 'placed'], [('v1', 150, 30), ('a2', 150, 30)])

    def test_insert_place_refuses_a_locked_track_it_would_push(self):
        locked = self.edit(self.base, 'track_settings', track_id='v3', locked=True)
        with self.assertRaisesRegex(ValueError, 'An affected track or linked partner is locked. Unlock it before inserting.'):
            self.edit(locked, 'place', asset_id='take', track_id='v1', start_frame=150, mode='insert')

    def test_place_overwrites_by_default_and_refuses_unknown_modes(self):
        values = dict(asset_id='take', track_id='v2', start_frame=200)
        self.assertEqual(self.edit(self.base, 'place', mode='overwrite', **values), self.edit(self.base, 'place', **values))
        for mode in ('ripple', None, True):
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, 'Choose overwrite or insert'):
                self.edit(self.base, 'place', mode=mode, **values)

    def placed_between(self, right_inset):
        screens = [self.screen, replace(self.screen, clip_id='later', start_frame=400, talking_head=right_inset)]
        layout = default_layout(self.segments, screens, self.assets)
        placed = self.edit(layout, 'place', asset_id='silent', track_id='v2', start_frame=300,
                           source_in_s=0, source_out_s=1, policy='screencast')
        return next(c for c in placed['clips'] if c['id'] == 'placed:20')['talking_head']

    def test_a_screencast_placed_between_inset_screencasts_keeps_the_inset(self):
        self.assertTrue(self.placed_between(True))
        self.assertFalse(self.placed_between(False))
        alone = self.edit(self.base, 'place', asset_id='silent', track_id='v2', start_frame=300,
                          source_in_s=0, source_out_s=1, policy='screencast')
        self.assertFalse(next(c for c in alone['clips'] if c['id'] == 'placed:20')['talking_head'])

    def gapped(self, screen_start=207):
        overlays = [replace(self.screen, start_frame=screen_start), replace(self.graphic, start_frame=207)]
        layout = default_layout(self.segments, overlays, self.assets)
        return self.edit(layout, 'place', asset_id='silent', track_id='v1', start_frame=207, source_in_s=0, source_out_s=1)

    def test_close_gap_on_every_track_pulls_all_later_clips_back(self):
        layout = self.gapped()
        closed = self.edit(layout, 'close_gap', track_id='v1', start_frame=120, end_frame=207, all_tracks=True)
        clips = {c['id']: c for c in closed['clips']}
        for clip in layout['clips']:
            with self.subTest(clip=clip['id']):
                expected = clip['start_frame'] - 87 if clip['start_frame'] >= 207 else clip['start_frame']
                self.assertEqual(clips[clip['id']]['start_frame'], expected)
        self.assertEqual(sorted(c['start_frame'] for c in closed['clips'] if c['start_frame'] > 0), [120] * 5)
        one = self.edit(layout, 'close_gap', track_id='v1', start_frame=120, end_frame=207)
        self.assertEqual(next(c for c in one['clips'] if c['id'] == 'overlay:screen')['start_frame'], 207)

    def test_close_gap_on_every_track_refuses_content_in_the_gap_or_a_locked_later_track(self):
        with self.assertRaisesRegex(ValueError, 'V2 Screencasts has a clip in this gap'):
            self.edit(self.gapped(screen_start=180), 'close_gap', track_id='v1', start_frame=120, end_frame=207, all_tracks=True)
        locked = self.edit(self.gapped(), 'track_settings', track_id='v3', locked=True)
        with self.assertRaisesRegex(ValueError, 'V3 Graphics is locked'):
            self.edit(locked, 'close_gap', track_id='v1', start_frame=120, end_frame=207, all_tracks=True)
        with self.assertRaisesRegex(ValueError, 'Choose a valid gap and track'):
            self.edit(self.gapped(), 'close_gap', track_id='v1', start_frame=120, end_frame=207, all_tracks=1)

    def test_collision_relocation_keeps_other_clips_off_v1_and_a1(self):
        state = self.replay([dict(id=1, kind='timeline_edit', action='place', asset_id='take', track_id='v2', start_frame=200),
                             dict(id=2, kind='timeline_edit', action='place', asset_id='take', track_id='a3', start_frame=200),
                             dict(id=3, kind='overlay_place', clip=vars(replace(self.screen, start_frame=300)), separate_layers=True)])
        self.assertEqual([entry['status'] for entry in state.log], ['applied']*3)
        lanes = {c['id']: c['track_id'] for c in state.layout['clips']}
        self.assertEqual([identity for identity, lane in lanes.items() if lane in {'v1', 'a1'}],
                         ['segment:speech', 'audio:segment:speech'])
        self.assertEqual((lanes['overlay:screen'], lanes['audio:overlay:screen']), ('v3', 'import:audio:overlay:screen'))

    def test_undo_restores_the_clips_an_overwrite_cut(self):
        operations = [dict(id=1, kind='overlay_place', clip=vars(self.screen), separate_layers=True),
                      dict(id=2, kind='overlay_place', clip=vars(self.graphic), separate_layers=True),
                      dict(id=3, kind='timeline_edit', action='move', clip_id='overlay:screen', track_id='v3', start_frame=240)]
        history = EditHistory()
        for operation in operations:
            history = history.append(operation)
        cut = self.replay(history.active)
        self.assertEqual([entry['status'] for entry in cut.log], ['applied']*3)
        self.assertEqual(sorted((c.clip_id, c.duration_frames, c.source_out_s) for c in cut.overlays), [('graphic', 90, 3), ('screen', 120, 4)])
        restored = self.replay(history.move(-1).active)
        self.assertEqual(sorted((c.clip_id, c.duration_frames, c.source_out_s) for c in restored.overlays), [('graphic', 120, 4), ('screen', 120, 4)])
        shown = restored.layout or default_layout(restored.segments, restored.overlays, self.assets)
        self.assertEqual(self.shapes(shown, 'graphic'), [('overlay:graphic', 'v3', 150, 120, 0, 4, 'overlay:graphic'),
                                                                   ('audio:overlay:graphic', 'a2', 150, 120, 0, 4, 'overlay:graphic')])

    def test_talking_head_trims_ripple_only_their_own_track_and_partners(self):
        layout = default_layout([*self.segments, EditSegment('take', 2, 5, 9, 0, 0, 1, seg_id='more')], [self.screen, self.graphic], self.assets)
        spans = lambda result: {c['id']: (c['start_frame'], c['duration_frames']) for c in result['clips']}
        before = spans(layout)
        for grabbed, edges, head, shift in [('segment:speech', (0, 3), (0, 90), -30), ('audio:segment:speech', (0, 5), (0, 150), 30),
                                            ('segment:speech', (1, 4), (0, 90), -30), ('segment:speech', (0, 7), (0, 210), 90)]:
            with self.subTest(grabbed=grabbed, edges=edges):
                after = spans(self.edit(layout, 'trim', clip_id=grabbed, source_in_s=edges[0], source_out_s=edges[1]))
                self.assertEqual(after, {**before, 'segment:speech': head, 'audio:segment:speech': head,
                                         'segment:more': (120+shift, 120), 'audio:segment:more': (120+shift, 120)})
        self.assertEqual(spans(self.edit(layout, 'trim', clip_id='overlay:screen', source_in_s=0, source_out_s=3)),
                         {**before, 'overlay:screen': (150, 90), 'audio:overlay:screen': (150, 90)})
        narration = self.edit(layout, 'place', asset_id='take', track_id='a1', start_frame=300)
        self.assertEqual(spans(self.edit(narration, 'trim', clip_id='segment:speech', source_in_s=0, source_out_s=5))['audio:segment:more'], (150, 120))
        with self.assertRaisesRegex(ValueError, 'occupied'):
            self.edit(narration, 'trim', clip_id='segment:speech', source_in_s=0, source_out_s=7)

    def test_linked_trim_then_unlink_allows_independent_audio(self):
        trimmed = self.edit(self.base, 'trim', clip_id='overlay:graphic', source_in_s=1, source_out_s=3)
        components = [c for c in trimmed['clips'] if c['link_id'] == 'overlay:graphic']
        self.assertEqual([(c['start_frame'], c['duration_frames'], c['source_in_s']) for c in components], [(180, 60, 1), (180, 60, 1)])
        unlinked = self.edit(trimmed, 'unlink', clip_id=components[1]['id'])
        independent = self.edit(unlinked, 'move', clip_id=components[1]['id'], start_frame=210)
        self.assertEqual(next(c for c in independent['clips'] if c['id'] == components[0]['id'])['start_frame'], 180)

    def test_close_gap_moves_later_clips_and_linked_partners_without_changing_sources(self):
        segments = [*self.segments, replace(self.segments[0], seg_id='second'), replace(self.segments[0], seg_id='third')]
        layout = default_layout(segments, [self.screen, self.graphic], self.assets)
        layout = self.edit(layout, 'move', clip_id='segment:third', start_frame=330)
        layout = self.edit(layout, 'move', clip_id='segment:second', start_frame=180)
        for lane in ('v1', 'a1'):
            with self.subTest(lane=lane):
                closed = self.edit(layout, 'close_gap', track_id=lane, start_frame=120, end_frame=180)
                expected = copy.deepcopy(layout)
                for clip in expected['clips']:
                    if clip['origin_id'] in ('second', 'third'):
                        clip['start_frame'] -= 60
                        clip['manual'] = True
                self.assertEqual(closed, expected)
        self.assertEqual([c['start_frame'] for c in layout['clips'] if c['origin_id'] == 'second'], [180, 180])

    def test_close_gap_handles_leading_gaps_and_unlinked_audio(self):
        closed = self.edit(self.base, 'close_gap', track_id='v2', start_frame=0, end_frame=150)
        self.assertEqual([c['start_frame'] for c in closed['clips'] if c['origin_id'] == 'screen'], [0, 0])
        unlinked = self.edit(self.base, 'unlink', clip_id='audio:overlay:screen')
        closed = self.edit(unlinked, 'close_gap', track_id='a3', start_frame=0, end_frame=150)
        self.assertEqual([c['start_frame'] for c in closed['clips'] if c['origin_id'] == 'screen'], [150, 0])

    def test_close_gap_rejects_stale_occupied_empty_and_invalid_ranges(self):
        for lane, lo, hi in [('v1', 0, 120), ('v2', 1, 150), ('v2', 0, 151), ('v2', 270, 300),
                             ('v2', -1, 150), ('v2', 150, 150), ('v2', 151, 150), ('v2', False, 150),
                             ('v2', 0, 150.0), ('v2', 0, 2**53), ('missing', 0, 150)]:
            with self.subTest(lane=lane, lo=lo, hi=hi), self.assertRaises(ValueError):
                self.edit(self.base, 'close_gap', track_id=lane, start_frame=lo, end_frame=hi)

    def test_close_gap_refuses_locked_partners_and_collisions_without_changing_the_layout(self):
        for locked in ('v2', 'a3'):
            layout = self.edit(self.base, 'track_settings', track_id=locked, locked=True)
            before = copy.deepcopy(layout)
            with self.assertRaisesRegex(ValueError, 'locked'):
                self.edit(layout, 'close_gap', track_id='v2', start_frame=0, end_frame=150)
            self.assertEqual(layout, before)
        layout = self.edit(self.base, 'place', track_id='a3', asset_id='take', start_frame=300)
        layout = self.edit(layout, 'trim', clip_id='placed:20', source_in_s=0, source_out_s=1)
        layout = self.edit(layout, 'move', clip_id='placed:20', start_frame=0)
        before = copy.deepcopy(layout)
        with self.assertRaisesRegex(ValueError, 'occupied'):
            self.edit(layout, 'close_gap', track_id='v2', start_frame=0, end_frame=150)
        self.assertEqual(layout, before)

    def test_link_toggle_restores_the_pair_without_moving_either_clip(self):
        unlinked = self.edit(self.base, 'unlink', clip_id='overlay:screen')
        apart = self.edit(unlinked, 'move', clip_id='audio:overlay:screen', start_frame=210)
        linked = self.edit(apart, 'link', clip_id='audio:overlay:screen')
        pair = [c for c in linked['clips'] if c['origin_id'] == 'screen']
        self.assertEqual([(c['link_id'], c['start_frame']) for c in pair], [('overlay:screen', 150), ('overlay:screen', 210)])
        together = self.edit(linked, 'move', clip_id='overlay:screen', start_frame=160)
        self.assertEqual([c['start_frame'] for c in together['clips'] if c['origin_id'] == 'screen'], [160, 220])
        toggled = self.edit(linked, 'unlink', clip_id='overlay:screen')
        self.assertEqual([c['link_id'] for c in toggled['clips'] if c['origin_id'] == 'screen'], [None, None])
        with self.assertRaisesRegex(ValueError, 'no longer'):
            self.edit(self.edit(unlinked, 'delete', clip_id='audio:overlay:screen'), 'link', clip_id='overlay:screen')

    def test_relinked_audio_keeps_its_own_position_through_later_edits(self):
        operations = [dict(id=1, kind='overlay_place', clip=vars(self.screen)),
                      dict(id=2, kind='timeline_edit', action='unlink', clip_id='audio:overlay:screen'),
                      dict(id=3, kind='timeline_edit', action='move', clip_id='audio:overlay:screen', start_frame=210),
                      dict(id=4, kind='timeline_edit', action='link', clip_id='overlay:screen'),
                      dict(id=5, kind='timeline_edit', action='add_track', track_kind='video')]
        state = self.replay(operations)
        self.assertEqual([entry['status'] for entry in state.log], ['applied']*5)
        pair = {c['id']: c for c in state.layout['clips'] if c['origin_id'] == 'screen'}
        self.assertEqual((pair['overlay:screen']['start_frame'], pair['audio:overlay:screen']['start_frame']), (150, 210))
        self.assertEqual({c['link_id'] for c in pair.values()}, {'overlay:screen'})

    def test_relinked_components_of_different_lengths_trim_and_retime_together(self):
        layout = self.edit(self.base, 'unlink', clip_id='overlay:graphic')
        layout = self.edit(layout, 'trim', clip_id='audio:overlay:graphic', source_in_s=0, source_out_s=2)
        layout = self.edit(self.edit(layout, 'link', clip_id='overlay:graphic'), 'trim', clip_id='overlay:graphic', source_in_s=0.5, source_out_s=3)
        slowed = self.edit(layout, 'speed', clip_id='audio:overlay:graphic', speed=0.5)
        shape = lambda result: [(c['start_frame'], c['duration_frames'], c['source_in_s'], c['source_out_s'], c['speed'])
                                for c in result['clips'] if c['origin_id'] == 'graphic']
        self.assertEqual(shape(layout), [(165, 75, 0.5, 3, 1), (165, 15, 0.5, 1, 1)])
        self.assertEqual(shape(slowed), [(165, 150, 0.5, 3, 0.5), (165, 30, 0.5, 1, 0.5)])

    def test_a_malformed_overlay_merge_is_rejected(self):
        for clip_id in ({}, {'clip_id': 5}):
            state = self.replay([dict(id=1, kind='timeline_edit', action='add_track', track_kind='video'),
                                 dict(id=2, kind='overlay_merge', **clip_id)])
            self.assertEqual([entry['status'] for entry in state.log], ['applied', 'rejected'])
        state = self.replay([dict(id=1, kind='overlay_place', clip=vars(self.screen)), dict(id=2, kind='overlay_split', clip_id='screen', at_frame=210),
                             dict(id=3, kind='timeline_edit', action='add_track', track_kind='audio'),
                             dict(id=4, kind='timeline_edit', action='move', clip_id='audio:overlay:screen~2:right', track_id='track:3'),
                             dict(id=5, kind='overlay_merge', clip_id='screen~2:left')])
        self.assertEqual((state.log[-1]['status'], state.log[-1]['note']), ('rejected', 'Merge requires adjacent components on the same tracks'))
        self.assertEqual(len(state.overlays), 2)

    def test_gain_mute_and_invalid_numbers(self):
        for gain in (0, 5, -7):
            changed = self.edit(self.base, 'track_settings', track_id='a2', gain_db=gain, muted=True)
            self.assertEqual(next(t for t in changed['tracks'] if t['id'] == 'a1')['gain_db'], 0)
            restored = self.edit(changed, 'track_settings', track_id='a2', muted=False)
            self.assertEqual(next(t for t in restored['tracks'] if t['id'] == 'a2')['gain_db'], gain)
        for value in (math.nan, math.inf, -61, 13, True, '5'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.edit(self.base, 'track_settings', track_id='a1', gain_db=value)

    def test_populated_removal_requires_choice_and_keeps_other_component(self):
        with self.assertRaisesRegex(ValueError, 'Confirm'):
            self.edit(self.base, 'remove_track', track_id='v2')
        removed = self.edit(self.base, 'remove_track', track_id='v2', delete_contents=True)
        audio = next(c for c in removed['clips'] if c['id'] == 'audio:overlay:screen')
        self.assertIsNone(audio['link_id'])
        self.assertEqual(audio['start_frame'], 150)
        self.assertEqual(len(removed['clips']), len(self.base['clips'])-1)

    def test_removing_the_track_of_linked_audio_keeps_its_picture_in_the_edit(self):
        state = self.replay([dict(id=1, kind='overlay_place', clip=vars(self.screen)),
                             dict(id=2, kind='timeline_edit', action='add_track', track_kind='audio'),
                             dict(id=3, kind='timeline_edit', action='move', clip_id='audio:segment:speech', track_id='track:2'),
                             dict(id=4, kind='timeline_edit', action='remove_track', track_id='track:2', delete_contents=True),
                             dict(id=5, kind='timeline_edit', action='remove_track', track_id='a3', delete_contents=True)])
        self.assertEqual([entry['status'] for entry in state.log], ['applied']*5)
        self.assertEqual(([s.seg_id for s in state.segments], [o.clip_id for o in state.overlays]), (['speech'], ['screen']))
        self.assertEqual(sorted(c['id'] for c in state.layout['clips']), ['overlay:screen', 'segment:speech'])
        covered = self.edit(state.layout, 'place', asset_id='take', track_id='v1', start_frame=0)
        self.assertEqual([c['id'] for c in covered['clips'] if c['track_id'] == 'v1'], ['placed:20'])

    def tracks(self, layout, kind):
        return [t['id'] for t in layout['tracks'] if t['kind'] == kind]

    def test_projects_start_with_visible_unlocked_tracks_and_require_only_v1_and_a1(self):
        self.assertEqual([(t['id'], t['visible'], t['locked'], t['required']) for t in self.base['tracks']],
                         [('v1', True, False, True), ('v2', True, False, False), ('v3', True, False, False),
                          ('a1', True, False, True), ('a2', True, False, False), ('a3', True, False, False)])
        added = self.edit(self.base, 'add_track', track_kind='audio')
        self.assertEqual({k: added['tracks'][-1][k] for k in ('visible', 'locked', 'required')},
                         dict(visible=True, locked=False, required=False))

    def test_required_tracks_cannot_be_removed_or_moved(self):
        for identity, message in [('v1', "V1 Talking head can't be deleted. Every project needs one talking-head track."),
                                  ('a1', "A1 Narration can't be deleted. Every project needs one narration track.")]:
            for confirm in (False, True):
                with self.subTest(identity=identity, confirm=confirm), self.assertRaises(ValueError) as caught:
                    self.edit(self.base, 'remove_track', track_id=identity, delete_contents=confirm)
                self.assertEqual(str(caught.exception), message)
        for identity, direction, message in [('v1', 'up', "V1 Talking head can't be moved"), ('v2', 'down', "V1 Talking head can't be moved"),
                                             ('a1', 'down', "A1 Narration can't be moved"), ('a2', 'up', "A1 Narration can't be moved")]:
            with self.subTest(identity=identity, direction=direction), self.assertRaisesRegex(ValueError, message):
                self.edit(self.base, 'move_track', track_id=identity, direction=direction)

    def test_move_track_swaps_with_its_neighbor_in_screen_order(self):
        layout = self.edit(self.base, 'move_track', track_id='v2', direction='up')
        self.assertEqual(self.tracks(layout, 'video'), ['v1', 'v3', 'v2'])
        layout = self.edit(layout, 'move_track', track_id='a3', direction='up')
        self.assertEqual(self.tracks(layout, 'audio'), ['a1', 'a3', 'a2'])
        layout = self.edit(layout, 'move_track', track_id='a3', direction='down')
        self.assertEqual(self.tracks(layout, 'audio'), ['a1', 'a2', 'a3'])
        self.assertEqual([(c['id'], c['track_id']) for c in layout['clips']], [(c['id'], c['track_id']) for c in self.base['clips']])
        for identity, direction, edge in [('v2', 'up', 'top'), ('a3', 'down', 'bottom')]:
            with self.subTest(identity=identity), self.assertRaisesRegex(ValueError, f'already at the {edge}'):
                self.edit(self.base if identity == 'a3' else layout, 'move_track', track_id=identity, direction=direction)
        with self.assertRaisesRegex(ValueError, 'up or down'):
            self.edit(self.base, 'move_track', track_id='v2', direction='left')

    def test_add_track_goes_beside_its_anchor_with_a_numbered_name(self):
        layout = self.edit(self.base, 'add_track', track_kind='video', anchor_track_id='v1')
        self.assertEqual([(t['id'], t['name']) for t in layout['tracks'] if t['kind'] == 'video'],
                         [('v1', 'Talking head'), ('track:20', 'Video 4'), ('v2', 'Screencasts'), ('v3', 'Graphics')])
        layout = apply_layout(layout, dict(id=21, action='add_track', track_kind='audio', anchor_track_id='a1'), self.assets)
        self.assertEqual([(t['id'], t['name']) for t in layout['tracks'] if t['kind'] == 'audio'],
                         [('a1', 'Narration'), ('track:21', 'Audio 4'), ('a2', 'Graphics sound'), ('a3', 'Source audio')])
        layout = apply_layout(layout, dict(id=22, action='add_track', track_kind='video'), self.assets)
        self.assertEqual(layout['tracks'][4], dict(layout['tracks'][4], id='track:22', name='Video 5'))
        renamed = {**self.base, 'tracks': [dict(t, name='Video 4') if t['id'] == 'v3' else t for t in self.base['tracks']]}
        self.assertEqual(self.edit(renamed, 'add_track', track_kind='video')['tracks'][3]['name'], 'Video 5')
        for anchor in ('a1', 'missing'):
            with self.subTest(anchor=anchor), self.assertRaisesRegex(ValueError, 'Choose a video track'):
                self.edit(self.base, 'add_track', track_kind='video', anchor_track_id=anchor)

    def test_track_settings_rename_hide_and_lock(self):
        changed = self.edit(self.base, 'track_settings', track_id='v2', name='  Screen  ', visible=False, locked=True)
        self.assertEqual({k: changed['tracks'][1][k] for k in ('name', 'visible', 'locked')}, dict(name='Screen', visible=False, locked=True))
        self.assertEqual(self.edit(changed, 'track_settings', track_id='v2', locked=False)['tracks'][1]['locked'], False)
        self.assertTrue(self.edit(self.base, 'track_settings', track_id='a2', locked=True)['tracks'][4]['locked'])
        for values in (dict(name='   '), dict(name='x'*61), dict(name=5), dict(visible='no'), dict(locked=1)):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.edit(self.base, 'track_settings', track_id='v2', **values)
        with self.assertRaisesRegex(ValueError, 'Only video tracks can be hidden'):
            self.edit(self.base, 'track_settings', track_id='a2', visible=False)

    def test_locked_tracks_reject_every_hand_edit_of_their_clips(self):
        locked = self.edit(self.base, 'track_settings', track_id='v2', locked=True)
        short = self.edit(self.edit(self.base, 'trim', clip_id='overlay:graphic', source_in_s=1, source_out_s=3), 'track_settings', track_id='v2', locked=True)
        placed = self.edit(self.edit(self.base, 'place', asset_id='silent', track_id='v2', start_frame=400), 'track_settings', track_id='v2', locked=True)
        for layout, action, values in [(locked, 'move', dict(clip_id='overlay:screen', start_frame=300)),
                                       (locked, 'move', dict(clip_id='audio:overlay:screen', start_frame=300)),
                                       (locked, 'trim', dict(clip_id='overlay:screen', source_in_s=1, source_out_s=3)),
                                       (placed, 'split', dict(clip_id='placed:20', at_frame=450)),
                                       (locked, 'speed', dict(clip_id='overlay:screen', speed=2.0)),
                                       (locked, 'delete', dict(clip_id='overlay:screen')),
                                       (locked, 'unlink', dict(clip_id='overlay:screen')),
                                       (locked, 'place', dict(asset_id='silent', track_id='v2', start_frame=400)),
                                       (short, 'move', dict(clip_id='overlay:graphic', track_id='v2', start_frame=180)),
                                       (locked, 'move', dict(clip_id='overlay:graphic', track_id='v2', start_frame=400)),
                                       (locked, 'remove_track', dict(track_id='v2', delete_contents=True))]:
            with self.subTest(action=action, values=values), self.assertRaisesRegex(ValueError, 'V2 Screencasts is locked. Unlock it to edit its clips.'):
                self.edit(layout, action, **values)
        moved = self.edit(locked, 'move', clip_id='overlay:graphic', start_frame=400)
        self.assertEqual(next(c for c in moved['clips'] if c['id'] == 'overlay:graphic')['start_frame'], 400)
        audio_locked = self.edit(self.base, 'track_settings', track_id='a1', locked=True)
        placed = self.edit(audio_locked, 'place', asset_id='take', track_id='v2', start_frame=400)
        self.assertEqual(next(c for c in placed['clips'] if c['id'] == 'audio:placed:20')['track_id'], 'a2')

    def test_lock_keeps_transcript_edits_and_undo_restores_hand_edits(self):
        lock = dict(id=1, kind='timeline_edit', action='track_settings', track_id='v1', locked=True)
        move = dict(id=3, kind='timeline_edit', action='move', clip_id='segment:speech', start_frame=60)
        state = self.replay([lock, dict(id=2, kind='split', seg_id='speech', at_s=2), move])
        self.assertEqual([entry['status'] for entry in state.log], ['applied', 'applied', 'rejected'])
        self.assertEqual([(c['track_id'], c['start_frame'], c['duration_frames']) for c in state.layout['clips'] if c['kind'] == 'video' and c['origin_kind'] == 'segment'],
                         [('v1', 0, 60), ('v1', 60, 60)])
        history = EditHistory().append(lock).append(dict(lock, id=2, locked=False)).append(move)
        self.assertEqual([entry['status'] for entry in self.replay(history.active).log], ['applied']*3)
        self.assertTrue(self.replay(history.move(-1).move(-1).active).layout['tracks'][0]['locked'])

    def test_a_history_that_removed_v1_now_keeps_it(self):
        state = self.replay([dict(id=1, kind='timeline_edit', action='remove_track', track_id='v1', delete_contents=True)])
        self.assertEqual(state.log[0]['status'], 'rejected')
        shown = state.layout or default_layout(state.segments, state.overlays, self.assets)
        self.assertIn(('segment:speech', 'v1'), [(c['id'], c['track_id']) for c in shown['clips']])

    def test_unavailable_sources_replay_and_reject_track_edits(self):
        missing = EditContext({}, {}, {})
        split = dict(id=1, kind='split', seg_id='speech', at_s=2)
        state = replay_edits(self.segments, [split], missing)
        self.assertEqual((state.log[0]['status'], state.layout), ('applied', None))
        self.assertEqual([(s.source_in_s, s.source_out_s) for s in state.segments], [(0, 2), (2, 4)])
        state = replay_edits(self.segments, [split, dict(id=2, kind='timeline_edit', action='add_track', track_kind='video')], missing)
        self.assertEqual([entry['status'] for entry in state.log], ['applied', 'rejected'])
        self.assertEqual(state.log[1]['note'], 'Clip source is unavailable or has no audio')
        self.assertIsNone(state.layout)

    def test_empty_track_removal_leaves_every_clip_unchanged(self):
        added = self.edit(self.base, 'add_track', track_kind='video')
        removed = self.edit(added, 'remove_track', track_id='track:20')
        self.assertEqual(removed['clips'], self.base['clips'])
        self.assertEqual(removed['tracks'], self.base['tracks'])

    def test_silent_media_and_legacy_screencast_audio(self):
        self.assertTrue(next(c for c in self.base['clips'] if c['id'] == 'audio:overlay:screen')['suppressed'])
        moved = self.edit(self.base, 'move', clip_id='overlay:screen', start_frame=180)
        self.assertTrue(next(c for c in moved['clips'] if c['id'] == 'audio:overlay:screen')['suppressed'])
        silent = default_layout([], [replace(self.screen, asset_id='silent')], self.assets)
        self.assertFalse(any(c['kind'] == 'audio' for c in silent['clips']))

    def test_transcript_edits_after_a_talking_head_drop_ripple_later_clips(self):
        assets = {**self.assets, 'card': replace(self.asset, id='card', duration_s=1, has_audio=False)}
        segments = [EditSegment('take', 1, 0, 4, 0, 0, 1, seg_id='a'), EditSegment('take', 2, 5, 9, 0, 0, 1, seg_id='b'),
                    EditSegment('take', 3, 10, 14, 0, 0, 1, seg_id='c')]
        drop = dict(id=1, kind='timeline_edit', action='place', asset_id='card', track_id='v1', start_frame=45)
        for edit, start in [(dict(kind='adjust', seg_id='b', edge='out', delta_ms=-300), 231), (dict(kind='delete', seg_id='b'), 120)]:
            with self.subTest(edit=edit):
                state = replay_edits(segments, [drop, dict(edit, id=2)], EditContext({}, {}, assets), accepting_op_id=2)
                self.assertEqual([entry['status'] for entry in state.log], ['applied']*2)
                self.assertEqual(next(c['start_frame'] for c in state.layout['clips'] if c['id'] == 'segment:c'), start)

    def test_the_right_piece_of_a_cut_talking_head_is_its_own_segment(self):
        self.assets['card'] = replace(self.asset, id='card', duration_s=1, has_audio=False)
        state = self.replay([dict(id=1, kind='timeline_edit', action='place', asset_id='card', track_id='v1', start_frame=45),
                             dict(id=2, kind='timeline_edit', action='move', clip_id='segment:speech~1:right', start_frame=200),
                             dict(id=3, kind='split', seg_id='speech~1:right', at_s=3)])
        self.assertEqual([entry['status'] for entry in state.log], ['applied']*3)
        self.assertEqual([(s.seg_id, s.source_in_s, s.source_out_s, s.timeline_start_frame) for s in state.segments],
                         [('speech', 0, 1.5, 0), ('speech~1:right', 2.5, 3, 200), ('speech~1:right:3', 3, 4, 215)])

    def test_history_reopen_undo_redo_and_split_after_move(self):
        operations = [dict(kind='timeline_edit', id=1, action='add_track', track_kind='video'),
                      dict(kind='timeline_edit', id=2, action='move', clip_id='segment:speech', track_id='track:1', start_frame=60),
                      dict(kind='split', id=3, seg_id='speech', at_s=2)]
        split = self.replay(operations)
        clips = [c for c in split.layout['clips'] if c['kind'] == 'video']
        self.assertEqual([(c['track_id'], c['start_frame'], c['duration_frames']) for c in clips], [('track:1', 60, 60), ('track:1', 120, 60)])
        validate_layout(split.layout, self.assets)
        with tempfile.TemporaryDirectory() as directory:
            history = EditHistory()
            for operation in operations:
                previous, history = history, history.append(operation)
                save_history(directory, history, previous.revision)
            loaded = load_history(directory)
            self.assertEqual(self.replay(loaded.active).layout, split.layout)
            self.assertEqual(len(self.replay(loaded.move(-1).active).segments), 1)
            self.assertEqual(self.replay(loaded.move(-1).move(1).active).layout, split.layout)

    def test_talking_head_pieces_moved_apart_fade_their_audio_at_the_gap(self):
        def fades(start):
            state = self.replay([dict(kind='split', id=1, seg_id='speech', at_s=2),
                                 dict(kind='timeline_edit', id=2, action='move', clip_id='segment:speech:1', start_frame=start)])
            return [(c['start_frame'], c['audio_fade_in_frames'], c['audio_fade_out_frames'])
                    for c in state.layout['clips'] if c['kind'] == 'audio']
        self.assertEqual(fades(60), [(0, 3, 0), (60, 0, 3)])
        self.assertEqual(fades(90), [(0, 3, 3), (90, 3, 3)])

    def test_six_video_and_four_audio_tracks_are_not_a_limit(self):
        layout = self.base
        for identity, kind in enumerate(['video']*4+['audio']*2, 1):
            layout = apply_layout(layout, dict(id=identity, action='add_track', track_kind=kind), self.assets)
        self.assertEqual(sum(t['kind'] == 'video' for t in layout['tracks']), 7)
        self.assertEqual(sum(t['kind'] == 'audio' for t in layout['tracks']), 5)
        validate_layout(layout, self.assets)

    def test_overlay_move_then_split_uses_its_new_track_and_trimmed_range(self):
        operations = [dict(id=1, kind='overlay_place', clip=vars(self.screen)),
                      dict(id=2, kind='timeline_edit', action='add_track', track_kind='video'),
                      dict(id=3, kind='timeline_edit', action='move', clip_id='overlay:screen', track_id='track:2', start_frame=180),
                      dict(id=4, kind='timeline_edit', action='trim', clip_id='overlay:screen', source_in_s=1, source_out_s=3),
                      dict(id=5, kind='overlay_split', clip_id='screen', at_frame=240)]
        state = self.replay(operations)
        clips = [c for c in state.layout['clips'] if c['origin_kind'] == 'overlay' and c['kind'] == 'video']
        self.assertEqual([(c['track_id'], c['start_frame'], c['duration_frames'], c['source_in_s']) for c in clips],
                         [('track:2', 210, 30, 1), ('track:2', 240, 30, 2)])

    def test_unlinked_audio_survives_video_trim_split_and_delete(self):
        unlink = dict(id=1, kind='timeline_edit', action='unlink', clip_id='segment:speech')
        for operation in [dict(id=2, kind='adjust', seg_id='speech', edge='out', delta_ms=-1000),
                          dict(id=2, kind='split', seg_id='speech', at_s=2),
                          dict(id=2, kind='delete', seg_id='speech')]:
            state = self.replay([unlink, operation])
            audio = [c for c in state.layout['clips'] if c['kind'] == 'audio']
            self.assertEqual(len(audio), 1)
            self.assertEqual((audio[0]['start_frame'], audio[0]['duration_frames'], audio[0]['source_out_s']), (0, 120, 4))
            self.assertEqual(audio[0]['audio_fade_out_frames'], 3)

    def test_merge_does_not_remove_material_on_another_track(self):
        operations = [dict(id=1, kind='split', seg_id='speech', at_s=2),
                      dict(id=2, kind='timeline_edit', action='add_track', track_kind='video'),
                      dict(id=3, kind='timeline_edit', action='move', clip_id='segment:speech:1', track_id='track:2'),
                      dict(id=4, kind='merge', seg_id='speech')]
        state = self.replay(operations)
        self.assertEqual(state.log[-1]['status'], 'rejected')
        self.assertEqual(len(state.segments), 2)

    def test_automatic_placement_keeps_manual_material_and_extra_tracks(self):
        generated = replace(self.screen, clip_id='generated', owner_section_id='section', run_id='run')
        operations = [dict(id=1, kind='overlay_place', clip=vars(self.screen)),
                      dict(id=2, kind='timeline_edit', action='add_track', track_kind='video'),
                      dict(id=3, kind='timeline_edit', action='move', clip_id='overlay:screen', start_frame=150),
                      dict(id=4, kind='broll_replace', run_id='run', section_ids=['section'],
                           clips=[vars(generated)], results=[dict(section_id='section')])]
        state = self.replay(operations)
        video = [c for c in state.layout['clips'] if c['origin_kind'] == 'overlay' and c['kind'] == 'video']
        self.assertEqual(len(video), 2)
        self.assertEqual(next(c for c in video if c['id'] == 'overlay:screen')['start_frame'], 150)
        self.assertNotEqual(video[0]['track_id'], video[1]['track_id'])
        self.assertIn('track:2', [t['id'] for t in state.layout['tracks']])

    def test_legacy_writers_reject_flexible_layouts_before_writing(self):
        from graycut.export_xmeml import write_xmeml
        from graycut.export_otio import write_otio
        from graycut.render import render
        state = self.replay([dict(id=1, kind='timeline_edit', action='add_track', track_kind='video')])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'existing.xml'
            path.write_text('previous export')
            for writer in (lambda: write_xmeml(state.segments, self.assets, {}, path),
                           lambda: write_otio(state.segments, self.assets, path),
                           lambda: render(state.segments, self.assets, path, directory)):
                with self.assertRaisesRegex(ValueError, 'Premiere'):
                    writer()
                self.assertEqual(path.read_text(), 'previous export')

    def test_independent_audio_split_keeps_video_and_sound_ranges(self):
        layout = self.edit(self.base, 'unlink', clip_id='audio:segment:speech')
        split = self.edit(layout, 'split', clip_id='audio:segment:speech', at_frame=60)
        self.assertEqual([c for c in split['clips'] if c['kind'] == 'video'], [c for c in layout['clips'] if c['kind'] == 'video'])
        audio = [c for c in split['clips'] if c['origin_id'] == 'speech' and c['kind'] == 'audio']
        self.assertEqual([(c['start_frame'], c['duration_frames'], c['source_in_s'], c['source_out_s']) for c in audio],
                         [(0, 60, 0, 2), (60, 60, 2, 4)])
        self.assertEqual([(c['audio_fade_in_frames'], c['audio_fade_out_frames']) for c in audio], [(3, 0), (0, 3)])

    def test_timeline_wire_keeps_retimed_subframe_bounds_as_exact_rationals(self):
        fast = self.edit(self.base, 'speed', clip_id='overlay:screen', speed=1.5)
        layout = self.edit(fast, 'trim', clip_id='overlay:screen', source_in_s=0.05, source_out_s=3.95)
        stored = copy.deepcopy(layout)
        wire = serialize_timeline(self.segments, self.assets, layout=layout)
        self.assertEqual(layout, stored)
        self.assertNotIn('source_in_s', json.dumps(wire))
        clips = {c['id']: c for c in wire['track_layout']['clips']}
        for identity in ('overlay:screen', 'audio:overlay:screen'):
            self.assertEqual((clips[identity]['source_in'], clips[identity]['source_out']),
                             ({'num': 1, 'den': 20}, {'num': 79, 'den': 20}))
        self.assertEqual(clips['overlay:screen']['speed'], 1.5)


class TrackMediaTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.media = Path(directory.name)

    def test_add_track_and_export_when_narration_ends_at_take_boundary(self):
        take = self.media/'take.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=32x32:r=30000/1001:d=24.09',
                        '-f', 'lavfi', '-i', 'sine=sample_rate=48000:duration=24.091',
                        '-c:v', 'libx264', '-c:a', 'aac', str(take)], check=True)
        asset, = ingest([str(take)], self.media)
        self.assertEqual(asset.duration_s, 24.091)
        assets = {asset.id: asset}
        segments = [EditSegment(asset.id, 1, 0, asset.duration_s, 0, 0, 1, seg_id='speech')]
        baseline = default_layout(segments, [], assets)
        before = serialize_timeline(segments, assets, layout=baseline)
        state = replay_edits(segments, [dict(id=1, kind='timeline_edit', action='add_track', track_kind='video')],
                             EditContext({}, {}, assets))
        self.assertEqual((state.log[-1]['status'], state.log[-1]['note']), ('applied', ''))
        self.assertIn('track:1', [t['id'] for t in state.layout['tracks']])
        after = serialize_timeline(state.segments, assets, layout=state.layout)
        self.assertEqual(after['track_layout']['clips'], before['track_layout']['clips'])

        output = self.media/'edit.xml'
        write_tracks(state.layout, state.segments, assets, output)
        sequence = ET.parse(output).getroot().find('sequence')
        for kind in ('video', 'audio'):
            clip = sequence.find(f'./media/{kind}/track/clipitem')
            self.assertEqual((clip.findtext('out'), clip.findtext('end'), clip.findtext('file/duration')), ('723', '723', '723'))

        with self.assertRaisesRegex(ValueError, 'Invalid source range'):
            apply_layout(state.layout, dict(id=2, action='trim', clip_id='segment:speech',
                                            source_in_s=0, source_out_s=724/30), assets)
        past_end = copy.deepcopy(state.layout)
        for clip in past_end['clips']:
            clip.update(source_in_s=24.095, speed=.01, duration_frames=15)
        with self.assertRaisesRegex(ValueError, 'Invalid source range'):
            validate_layout(past_end, assets)
        trimmed_start = apply_layout(state.layout, dict(id=2, action='trim', clip_id='segment:speech',
                                                        source_in_s=1/30, source_out_s=723/30), assets)
        self.assertEqual([clip['source_out_s'] for clip in trimmed_start['clips']], [723/30, 723/30])
        for action in (dict(action='rate_stretch', duration_frames=72300), dict(action='speed', speed=.01)):
            with self.subTest(action=action['action']):
                slowed = apply_layout(state.layout, dict(id=2, clip_id='segment:speech', **action), assets)
                expected_frames = action.get('duration_frames', 72273)
                self.assertEqual([(clip['source_out_s'], clip['duration_frames']) for clip in slowed['clips']],
                                 [(asset.duration_s, expected_frames)] * 2)
        shortened = apply_layout(slowed, dict(id=3, action='trim', clip_id='segment:speech',
                                              source_in_s=0, source_out_s=24.09), assets)
        at_end = apply_layout(shortened, dict(id=4, action='trim', clip_id='segment:speech',
                                              source_in_s=0, source_out_s=asset.duration_s), assets)
        self.assertEqual([clip['source_out_s'] for clip in at_end['clips']], [asset.duration_s, asset.duration_s])
        for source_out in (24.095, 723/30):
            with self.subTest(source_out=source_out), self.assertRaisesRegex(ValueError, 'Invalid source range'):
                apply_layout(at_end, dict(id=5, action='trim', clip_id='segment:speech',
                                          source_in_s=0, source_out_s=source_out), assets)

    def test_track_xml_audio_and_video_share_rounded_file_duration(self):
        take = self.media/'take.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=32x32:r=60:d=2.05',
                        '-f', 'lavfi', '-i', 'sine=sample_rate=48000:duration=2.05',
                        '-c:v', 'libx264', '-c:a', 'aac', str(take)], check=True)
        asset, = ingest([str(take)], self.media)
        self.assertEqual(asset.duration_s, 2.05)
        assets = {asset.id: asset}
        segments = [EditSegment(asset.id, 1, 0, asset.duration_s, 0, 0, 1, seg_id='speech')]
        layout = default_layout(segments, [], assets)
        output = self.media/'edit.xml'
        write_tracks(layout, segments, assets, output)
        for kind in ('video', 'audio'):
            clip = ET.parse(output).find(f'./sequence/media/{kind}/track/clipitem')
            self.assertEqual((clip.findtext('out'), clip.findtext('file/duration')), ('62', '62'))

    def assert_export_links(self, sequence):
        for parent in [sequence, *sequence.findall('.//sequence')]:
            if parent.find('media') is None:
                continue
            locations = {clip.get('id'): (kind, index, ordinal)
                         for kind in ('video', 'audio')
                         for index, lane in enumerate(parent.findall(f'./media/{kind}/track'), 1)
                         for ordinal, clip in enumerate(lane.findall('clipitem'), 1)}
            for clip in parent.findall('./media/video/track/clipitem') + parent.findall('./media/audio/track/clipitem'):
                for link in clip.findall('link'):
                    self.assertIn(link.findtext('linkclipref'), locations)
                    self.assertEqual((link.findtext('mediatype'), int(link.findtext('trackindex')), int(link.findtext('clipindex'))),
                                     locations[link.findtext('linkclipref')])

    def test_standalone_audio_import_and_type_validation(self):
        path = self.media/'tone.wav'
        with wave.open(str(path), 'wb') as output:
            output.setnchannels(2)
            output.setsampwidth(2)
            output.setframerate(48000)
            output.writeframes(bytes(48000*4*8))
        entry = register_media([str(path)], 'audio', {}, 30)[0]
        self.assertEqual((entry.role, entry.asset.width, entry.asset.audio_channels), ('audio', 0, 2))
        with self.assertRaises(ExternalMediaError):
            external_asset(str(path))
        assets = {entry.asset.id: entry.asset}
        layout = default_layout([], [], assets)
        with self.assertRaisesRegex(ValueError, 'Audio files'):
            apply_layout(layout, dict(id=1, action='place', asset_id=entry.asset.id, track_id='v1', start_frame=0), assets)
        placed = apply_layout(layout, dict(id=1, action='place', asset_id=entry.asset.id, track_id='a1', start_frame=30), assets)
        self.assertEqual(placed['clips'][0]['start_frame'], 30)

    def test_audio_with_cover_art_imports_as_audio(self):
        path = self.media/'song.mp3'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'sine=duration=2', '-f', 'lavfi', '-i', 'color=s=16x16:d=0.04',
                        '-map', '0:a', '-map', '1:v', '-c:v', 'mjpeg', '-disposition:v', 'attached_pic', str(path)], check=True)
        entry = register_media([str(path)], 'audio', {}, 30)[0]
        self.assertEqual((entry.role, entry.asset.width, entry.asset.has_audio, entry.asset.duration_s), ('audio', 0, True, 2))

    def test_export_keeps_sources_links_channels_gains_mute_visibility_and_lock(self):
        narration = replace(external_asset(tiny_media(self.media, 'take.mp4')), id='prepared-0', is_external=False)
        graphic = external_asset(tiny_media(self.media, 'badge.mp4', channels=2))
        assets = {a.id: a for a in (narration, graphic)}
        segments = [EditSegment(narration.id, None, 0, 2, 0, 0, 1, seg_id='narration', kind='speech')]
        overlay = OverlayClip('graphic', graphic.id, 0, 3, 15, 90, 1, talking_head=False, kind='motion_graphics')
        layout = default_layout(segments, [overlay], assets)
        for track in layout['tracks']:
            if track['id'] == 'a1': track.update(gain_db=-7, muted=True)
            if track['id'] == 'a2': track.update(gain_db=5, locked=True)
            if track['id'] == 'v3': track.update(visible=False, locked=True)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root/'edit.xml'
            progress = []
            with patch.object(CancelToken, 'run', side_effect=AssertionError('XML export must not render audio')):
                write_tracks(layout, segments, assets, output, log=progress.append)
            self.assertEqual(list(root.iterdir()), [output])
            self.assertTrue(progress[0].startswith('Checking'))
            self.assertTrue(any(message.startswith('[0/') for message in progress))
            self.assertEqual(progress[-1], f"[{len(layout['clips'])}/{len(layout['clips'])}] Timeline saved")
            sequence = ET.parse(output).getroot().find('sequence')
            lanes = [(t.findtext('enabled'), t.findtext('locked')) for t in sequence.findall('./media/*/track')]
            self.assertEqual(lanes, [('TRUE', 'FALSE'), ('TRUE', 'FALSE'), ('FALSE', 'TRUE'), ('FALSE', 'FALSE'), ('TRUE', 'TRUE'), ('TRUE', 'FALSE')])
            tracks = sequence.findall('./media/audio/track')
            self.assertEqual(tracks[0].get('premiereTrackType'), 'Mono')
            self.assertEqual(tracks[0].findtext('enabled'), 'FALSE')
            self.assertEqual(tracks[1].get('premiereTrackType'), 'Stereo')
            self.assertEqual(tracks[1].findtext('./clipitem/filter/effect/effecttype'), 'audiolevels')
            self.assertAlmostEqual(float(tracks[1].findtext('./clipitem/filter/effect/parameter/value')), 10**(5/20))
            self.assertAlmostEqual(float(tracks[0].findtext('./clipitem/filter/effect/parameter/value')), 10**(-7/20))
            self.assertEqual(tracks[1].findtext('./clipitem/start'), '15')
            for path in sequence.findall('.//file/pathurl'):
                self.assertTrue(Path(unquote(urlparse(path.text).path)).is_file())
            video_paths = {Path(unquote(urlparse(path.text).path)) for path in sequence.findall('./media/video/track/clipitem/file/pathurl')}
            self.assertEqual(video_paths, {Path(asset.path) for asset in assets.values()})
            self.assertEqual(len(sequence.findall('.//link')), 8)
            files = {file.get('id'): file for file in sequence.findall('.//file') if file.find('pathurl') is not None}
            for clip in sequence.findall('./media/audio/track/clipitem'):
                file = files[clip.find('file').get('id')]
                self.assertIsNone(file.find('media/video'))
                self.assertEqual(file.findtext('media/audio/samplecharacteristics/samplerate'), '16000')
            self.assertEqual({f.findtext('pathurl') for f in files.values()}, {Path(a.path).as_uri() for a in assets.values()})

    def test_export_keeps_stereo_narration_and_mono_clips_on_a_stereo_track(self):
        stereo = external_asset(tiny_media(self.media, 'stereo.mp4', channels=2))
        mono = external_asset(tiny_media(self.media, 'mono.mp4'))
        assets = {a.id: a for a in (stereo, mono)}
        segments = [EditSegment(a.id, None, 0, 1, 0, 0, 1, seg_id=a.id, kind='speech') for a in (stereo, mono)]
        layout = default_layout(segments, [], assets)
        output = self.media/'edit.xml'
        write_tracks(layout, segments, assets, output)
        track = ET.parse(output).getroot().find('sequence/media/audio/track')
        self.assertEqual(track.get('premiereTrackType'), 'Stereo')
        self.assertEqual([c.get('premiereChannelType') for c in track.findall('clipitem')], ['stereo', 'mono'])
        self.assertEqual([c.findtext('file/media/audio/channelcount') for c in track.findall('clipitem')], ['2', '1'])
        previous = output.read_bytes()
        with self.assertRaisesRegex(ValueError, 'mono or stereo'):
            write_tracks(layout, segments, {**assets, stereo.id: replace(stereo, audio_channels=6)}, output)
        self.assertEqual(output.read_bytes(), previous)

    def test_export_accepts_piece_ids_from_a_batch_cut(self):
        from graycut.tracks import project_layout
        stereo = external_asset(tiny_media(self.media, 'stereo.mp4', channels=2))
        mono = external_asset(tiny_media(self.media, 'mono.mp4'))
        assets = {a.id: a for a in (stereo, mono)}
        segments = [EditSegment(a.id, None, 0, 1, 0, 0, 1, seg_id=a.id, kind='speech') for a in (stereo, mono)]
        layout = apply_layout(default_layout(segments, [], assets), dict(id=7, action='batch', steps=[
            dict(action='ripple_delete', clip_id='segment:' + stereo.id, asset_id=stereo.id,
                 source_in_s=.4, source_out_s=.6)]), assets)
        self.assertTrue(any(c['id'].endswith('~7.0:right') for c in layout['clips']))
        segments, _ = project_layout(layout, segments, [])
        output = self.media / 'cut.xml'
        write_tracks(layout, segments, assets, output)
        self.assertEqual(len(ET.parse(output).getroot().findall('sequence/media/video/track[1]/clipitem')), 3)

    def test_export_inset_links_original_cuts_and_keeps_timing_speed_and_nests(self):
        take = external_asset(tiny_media(self.media, 'take.mp4', channels=2))
        screen = external_asset(tiny_media(self.media, 'screen.mp4', audio=False))
        assets = {a.id: a for a in (take, screen)}
        segments = [EditSegment(take.id, None, 0, 1, 0, 0, 1, seg_id='take', kind='speech')]
        graphic = OverlayClip('graphic', screen.id, 0, .5, 45, 15, 1, kind='motion_graphics')
        layout = default_layout(segments, [graphic], assets)
        for c in layout['clips']:
            if c['origin_kind'] == 'segment':
                c.update(start_frame=30, duration_frames=30, source_in_s=1, source_out_s=3, speed=2)
        crop = dict(x=.2, y=.1, width=.6, height=.8)
        output = self.media/'edit.xml'
        write_tracks(layout, segments, assets, output, insets=[InsetAppearance('head', 30, 15)],
                     inset_crops={take.id: crop}, nests=[range(0, 1)])
        root = ET.parse(output).getroot()
        main = root.find("project/children/sequence[@id='sequence-main']")
        self.assertEqual(main.findtext('media/video/track/clipitem/name'), '1')
        edit = root.find("project/children/sequence[@id='sequence-edit']/media/video/track/clipitem")
        self.assertEqual([edit.findtext(k) for k in ('start', 'end', 'in', 'out')], ['30', '60', '15', '45'])
        self.assertEqual(edit.findtext('file/pathurl'), Path(take.path).as_uri())
        self.assertIsNotNone(edit.find("filter/effect[effectid='timeremap']"))
        placements = [c for c in main.findall('media/video/track/clipitem') if c.find('sequence') is not None and c.find('sequence').get('id') == 'sequence-inset']
        self.assertEqual([(c.findtext('start'), c.findtext('end')) for c in placements if c.findtext('enabled') == 'TRUE'], [('30', '45')])
        definitions = [f.get('id') for f in root.findall('.//file') if f.find('pathurl') is not None]
        self.assertEqual(len(definitions), len(set(definitions)))
        self.assert_export_links(main)
        for t in layout['tracks']:
            if t['id'] == 'v1': t['visible'] = False
        write_tracks(layout, segments, assets, output, insets=[InsetAppearance('head', 30, 45)], inset_crops={take.id: crop})
        self.assertIsNone(ET.parse(output).getroot().find('project'))

    def test_highlight_effect_tracks_leave_the_inset_above_them(self):
        take = external_asset(tiny_media(self.media, 'take.mp4', channels=2))
        screen = external_asset(tiny_media(self.media, 'screen.mp4', audio=False))
        assets = {a.id: a for a in (take, screen)}
        segments = [EditSegment(take.id, None, 0, 3, 0, 0, 1, seg_id='take', kind='speech')]
        layout = default_layout(segments, [OverlayClip('screen', screen.id, 0, 3, 0, 90, 1)], assets)
        output = self.media/'highlight-inset.xml'
        effects = [dict(start_frame=0, end_frame=90, multiply=screen.path, glow=screen.path)]
        write_tracks(layout, segments, assets, output, effect_media=effects,
                     insets=[InsetAppearance('head', 0, 90)],
                     inset_crops={take.id: dict(x=.2, y=.1, width=.6, height=.8)})
        tracks = ET.parse(output).findall("project/children/sequence[@id='sequence-main']/media/video/track")
        inset_index = next(i for i, t in enumerate(tracks) if t.find("clipitem[@id='inset-1']") is not None)
        for kind in ('multiply', 'glow'):
            effect_index = next(i for i, t in enumerate(tracks) if t.find(f"clipitem[@id='focus-{kind}-0']") is not None)
            self.assertLess(effect_index, inset_index)

    def test_effect_assets_are_linked_and_failed_or_cancelled_exports_keep_the_previous_xml(self):
        source = external_asset(tiny_media(self.media, 'screen.mp4', audio=False))
        assets = {source.id: source}
        layout = default_layout([], [OverlayClip('screen', source.id, 0, 3, 0, 90, 1)], assets)
        exports = self.media/'exports'
        exports.mkdir()
        output = exports/'edit.xml'
        effects = [dict(start_frame=0, end_frame=90, multiply=source.path, glow=source.path)]
        write_tracks(layout, [], assets, output, effect_media=effects)
        previous = output.read_bytes()
        self.assertEqual(list(exports.iterdir()), [output])
        root = ET.parse(output).getroot()
        self.assertEqual({p.text for p in root.findall('.//file/pathurl')}, {Path(source.path).as_uri()})
        cancel = CancelToken()
        with self.assertRaises(Cancelled):
            write_tracks(layout, [], assets, output, effect_media=effects, cancel=cancel, log=lambda _: cancel.cancel())
        self.assertEqual(output.read_bytes(), previous)
        with patch.object(Path, 'replace', side_effect=OSError('write failed')), self.assertRaises(OSError):
            write_tracks(layout, [], assets, output, effect_media=effects)
        self.assertEqual(output.read_bytes(), previous)
        with self.assertRaises(ValueError):
            write_tracks(layout, [], assets, output, effect_media=[{**effects[0], 'end_frame': 89}])
        with self.assertRaises(ExternalMediaError):
            write_tracks(layout, [], assets, output, effect_media=[{**effects[0], 'multiply': str(self.media/'missing.mov')}])
        self.assertEqual(output.read_bytes(), previous)
        self.assertEqual(list(exports.iterdir()), [output])

    def test_a_cancel_after_the_xml_is_moved_into_place_keeps_the_export(self):
        class CancelAfterCommit(CancelToken):
            def commit(self, action):
                result = super().commit(action)
                self.cancel()
                return result
        source = external_asset(tiny_media(self.media, 'screen.mp4', audio=False))
        assets = {source.id: source}
        layout = default_layout([], [OverlayClip('screen', source.id, 0, 3, 0, 90, 1)], assets)
        output = self.media/'late.xml'
        token = CancelAfterCommit()
        write_tracks(layout, [], assets, output, cancel=token, log=lambda _: token.check())
        self.assertTrue(token.cancelled())
        self.assertEqual(ET.parse(output).getroot().tag, 'xmeml')

    def test_section_nests_keep_reordered_tracks_stereo_audio_gains_and_links(self):
        narration = replace(external_asset(tiny_media(self.media, 'take.mp4', channels=2)), id='take', is_external=False)
        graphic = external_asset(tiny_media(self.media, 'badge.mp4', channels=2))
        assets = {a.id: a for a in (narration, graphic)}
        segments = [EditSegment(narration.id, i, i/2, (i+1)/2, 0, 0, 1, seg_id=f's{i}', kind='speech') for i in range(4)]
        layout = default_layout(segments, [OverlayClip('graphic', graphic.id, 0, 2, 0, 60, 1, talking_head=False, kind='motion_graphics')], assets)
        layout['tracks'].sort(key=lambda t: t['id'] in {'v1', 'a1'})
        for track in layout['tracks']:
            if track['id'] == 'v1': track['locked'] = True
            if track['id'] == 'a1': track.update(gain_db=-7, muted=True)
            if track['id'] == 'a2': track['gain_db'] = 5
        for clip in layout['clips']:
            if clip['track_id'] == 'a1': clip['policy'] = 'source'
        output = self.media/'nested.xml'
        write_tracks(layout, segments, assets, output, nests=[range(0, 2), range(2, 4)])
        sequence = ET.parse(output).getroot().find('sequence')
        lanes = {t.findtext('name'): t for t in sequence.findall('./media/video/track') + sequence.findall('./media/audio/track')}
        video, audio = lanes['Talking head'].findall('clipitem'), lanes['Narration'].findall('clipitem')
        self.assertEqual([c.findtext('name') for c in video], ['1', '2'])
        self.assertEqual([c.findtext('name') for c in audio], ['1', '2'])
        self.assertEqual([(int(c.findtext('start')), int(c.findtext('end'))) for c in video], [(0, 30), (30, 60)])
        self.assertEqual(lanes['Talking head'].findtext('locked'), 'TRUE')
        self.assertEqual(lanes['Narration'].findtext('enabled'), 'FALSE')
        self.assertEqual([c.get('premiereChannelType') for c in audio], ['stereo', 'stereo'])
        for index, clip in enumerate(video):
            nested = clip.find('sequence')
            self.assertEqual(nested.findtext('duration'), '30')
            self.assertEqual(nested.findtext('./media/video/track/name'), 'Talking head')
            self.assertEqual(nested.find('./media/audio/track').get('premiereTrackType'), 'Stereo')
            children = nested.findall('./media/video/track/clipitem')
            self.assertEqual([(int(c.findtext('start')), int(c.findtext('end'))) for c in children], [(0, 15), (15, 30)])
            self.assertEqual([int(c.findtext('in')) for c in children], [index*30, index*30+15])
            for child in nested.findall('./media/audio/track/clipitem'):
                self.assertAlmostEqual(float(child.findtext('filter/effect/parameter/value')), 10**(-7/20))
        self.assertEqual(len(lanes['Graphics'].findall('clipitem')), 1)
        self.assertAlmostEqual(float(lanes['Graphics sound'].findtext('clipitem/filter/effect/parameter/value')), 10**(5/20))
        self.assert_export_links(sequence)

    def test_graphics_sound_defaults_to_minus_ten_db_in_export(self):
        narration = replace(external_asset(tiny_media(self.media, 'take.mp4', channels=2)), id='take', is_external=False)
        graphic = external_asset(tiny_media(self.media, 'badge.mp4', channels=2))
        assets = {a.id: a for a in (narration, graphic)}
        segments = [EditSegment(narration.id, 0, 0, 2, 0, 0, 1, seg_id='s0', kind='speech')]
        layout = default_layout(segments, [OverlayClip('graphic', graphic.id, 0, 2, 0, 60, 1, talking_head=False, kind='motion_graphics')], assets)
        self.assertEqual({t['id']: t['gain_db'] for t in layout['tracks']},
                         dict(v1=0, v2=0, v3=0, a1=0, a2=-10, a3=0))
        output = self.media/'graphics-sound.xml'
        write_tracks(layout, segments, assets, output)
        sequence = ET.parse(output).getroot().find('sequence')
        lanes = {t.findtext('name'): t for t in sequence.findall('./media/audio/track')}
        levels = [float(v.text) for v in lanes['Graphics sound'].findall('clipitem/filter/effect/parameter/value')]
        self.assertTrue(levels)
        for level in levels:
            self.assertAlmostEqual(level, 10**(-10/20))
        self.assertAlmostEqual(float(lanes['Narration'].findtext('clipitem/filter/effect/parameter/value')), 1.0)

    def test_section_nests_leave_cross_boundary_audio_in_place_and_relink_it(self):
        asset = replace(external_asset(tiny_media(self.media, 'take.mp4')), id='take', is_external=False)
        assets = {asset.id: asset}
        segments = [EditSegment(asset.id, i, i, i+1, 0, 0, 1, seg_id=f's{i}', kind='speech') for i in range(3)]
        layout = default_layout(segments, [], assets)
        audio = [c for c in layout['clips'] if c['kind'] == 'audio']
        audio[0].update(duration_frames=15, source_out_s=0.5)
        audio[1].update(start_frame=15, duration_frames=45, source_out_s=2.5)
        output = self.media/'nested.xml'
        write_tracks(layout, segments, assets, output, nests=[range(1, 3)])
        sequence = ET.parse(output).getroot().find('sequence')
        video = sequence.findall('./media/video/track/clipitem')
        sound = sequence.findall('./media/audio/track/clipitem')
        self.assertEqual([c.findtext('name') for c in video], ['take.mp4', '1'])
        self.assertEqual([(int(c.findtext('start')), int(c.findtext('end'))) for c in sound], [(0, 15), (15, 60), (60, 90)])
        self.assertEqual(video[1].findall('sequence/media/audio/track/clipitem'), [])
        self.assertTrue(any(link.findtext('linkclipref') == video[1].get('id') for link in sound[1].findall('link')))
        self.assert_export_links(sequence)

    def test_a_highlight_trimmed_out_of_its_clip_needs_no_effect_media(self):
        screen = external_asset(tiny_media(self.media, 'screen.mp4', audio=False))
        assets = {screen.id: screen}
        highlight = dict(id='h', kind='highlight', in_s=0, out_s=1, rect=[.2, .2, .3, .3], enabled=True)
        overlay = OverlayClip('screen', screen.id, 0, 3, 0, 90, 1, effects=[highlight])
        layout = default_layout([], [overlay], assets)
        output = self.media/'edit.xml'
        with self.assertRaisesRegex(ValueError, 'needs supporting effect media'):
            write_tracks(layout, [], assets, output)
        layout = apply_layout(layout, dict(id=1, action='trim', clip_id='overlay:screen', source_in_s=2, source_out_s=3), assets)
        write_tracks(layout, [], assets, output)
        self.assertEqual(ET.parse(output).getroot().findtext('sequence/duration'), '90')


class NarrationTranscriptTests(unittest.TestCase):
    def setUp(self):
        spans, tokens = normalize_script('Hello there.')
        span = spans[0]
        asset = Asset('take', '/take.mov', 'take.mov', 20, '30/1', '30/1', 30, 160, 90, 48000, 2, 'a'*64)
        spoken = {'take': [SpokenToken(0, 'take', 1.0, 1.5, 'Hello', 1), SpokenToken(1, 'take', 2.0, 2.5, 'there.', 1)]}
        window = _greedy_window(tokens[span.lo:span.hi], spoken['take'], 0)
        attempt = Attempt('take', span.span_id, 0, 2, 1, 1, matched_idxs=window.matched_idxs, matched_pairs=window.pairs)
        self.ctx = EditContext(spoken, {span.span_id: span}, {'take': asset}, tokens=tokens, attempts=[attempt])
        self.ctx.corrected = corrected_by_asset([attempt], tokens, self.ctx.span_by_id, spoken)
        self.base = [EditSegment('take', span.span_id, 0, 4, 0, 0, 1, seg_id='story')]
        self.project = tempfile.TemporaryDirectory()
        self.addCleanup(self.project.cleanup)
        self.server = self.open()

    def open(self):
        server = Server(io.StringIO())
        server._session = SimpleNamespace(project=self.project.name, history=load_history(self.project.name),
                                          initial_media={}, script=None, vocabulary=(), inputs=['/take.mov'])
        st = SimpleNamespace(by_id=self.ctx.assets, assets=list(self.ctx.assets.values()), spans=list(self.ctx.span_by_id.values()),
                             tokens=self.ctx.tokens, spoken_by_asset=self.ctx.spoken_by_asset, corrected=self.ctx.corrected,
                             attempts=self.ctx.attempts)
        server._last = SimpleNamespace(st=st, base=self.base, ctx=self.ctx, segments=self.base, assets=self.ctx.assets,
                                       summary={}, span_by_id=self.ctx.span_by_id, mfa_stats={}, forces={}, media={},
                                       overlays=[], corrections=[], constraints=[], edit_log=[])
        server._reapply()
        return server

    def edit(self, action, **values):
        return self.server.m_edits_apply({'op': dict(kind='timeline_edit', action=action, **values)})

    def words(self, server=None):
        return [(w['text'], w['start_ms'], w['end_ms']) for w in (server or self.server)._words()]

    def captions(self):
        out = Path(self.project.name) / 'out'
        out.mkdir(exist_ok=True)
        self.server.m_export({'out_srt': str(out / 'words.srt'), 'out_transcript_srt': str(out / 'cues.srt')})
        return (out / 'words.srt').read_text(), (out / 'cues.srt').read_text()

    def test_batch_cut_moves_words_and_exports_captions_with_piece_ids(self):
        before = self.words()
        self.edit('batch', steps=[dict(action='ripple_delete', clip_id='segment:story', asset_id='take',
                                      source_in_s=1.6, source_out_s=1.9)])
        self.assertEqual(self.words(), [before[0], (before[1][0], before[1][1] - 300, before[1][2] - 300)])
        self.assertTrue(all(text.strip() for text in self.captions()))
        self.assertTrue(any(c['kind'] == 'audio' and '.0:right' in c['id']
                            for c in self.server._last.layout['clips']))

    def test_a_tiny_track_gain_prepares_the_audio_the_player_looks_up(self):
        with patch('graycut.render.normalized_audio', return_value='speech.wav'), \
             patch('graycut.render.prepared_gain', side_effect=lambda path, gain, cancel: f'{path}@{gain}'):
            paths = self.server.m_audio_prepare({'assets': [dict(id='take', kind='speech', gain_db=1e-7)]})['paths']
        self.assertEqual(set(paths['take']), {'speech', 'speech@%.6f' % 1e-7})

    def test_moved_narration_moves_its_words_cues_and_captions(self):
        original = self.server._edit_result()
        before = self.words()
        self.assertEqual(before[0], ('Hello', 1000, 1500))
        self.edit('unlink', clip_id='audio:segment:story')
        result = self.edit('move', clip_id='audio:segment:story', track_id='a1', start_frame=90)
        self.assertEqual(self.words(), [(text, start + 3000, end + 3000) for text, start, end in before])
        self.assertEqual(result['words'], self.server.m_words_get({})['words'])
        self.assertEqual([c['start_ms'] for c in result['cues']], [4000])
        self.assertEqual(result['timeline']['segments'][0]['timeline_start']['num'], 0)
        words, cues = self.captions()
        self.assertIn('00:00:04,000 --> 00:00:04,500\nHello', words)
        self.assertTrue(cues.startswith('1\n00:00:04,000 --> '))
        undone = self.server._move_history(-1)
        self.assertEqual((undone['words'], undone['cues']), (original['words'], original['cues']))
        self.assertEqual(self.words()[0], ('Hello', 1000, 1500))
        self.server._move_history(1)
        self.assertEqual(self.words()[0], ('Hello', 4000, 4500))
        self.assertEqual(self.words(self.open())[0], ('Hello', 4000, 4500))

    def test_a_drop_on_the_talking_head_cuts_only_its_picture_until_undone(self):
        before = self.words()
        self.ctx.assets['card'] = replace(self.ctx.assets['take'], id='card', duration_s=1)
        self.server = self.open()
        shapes = lambda: [(c['id'], c['track_id'], c['start_frame'], c['duration_frames'], c['source_in_s'], c['source_out_s'], c['link_id'])
                          for c in self.server._track_layout(self.server._last)['clips']]
        self.edit('place', asset_id='card', track_id='v1', start_frame=45)
        dropped = [('segment:story', 'v1', 0, 45, 0, 1.5, None), ('segment:story~1:right', 'v1', 75, 45, 2.5, 4, None),
                   ('audio:segment:story', 'a1', 0, 120, 0, 4, None),
                   ('placed:1', 'v1', 45, 30, 0, 1, 'placed:1'), ('audio:placed:1', 'a2', 45, 30, 0, 1, 'placed:1')]
        self.assertEqual(shapes(), dropped)
        self.assertEqual(self.words(), before)
        self.server._move_history(-1)
        self.assertEqual(shapes(), [('segment:story', 'v1', 0, 120, 0, 4, 'segment:story'),
                                    ('audio:segment:story', 'a1', 0, 120, 0, 4, 'segment:story')])
        self.assertEqual(self.words(), before)
        self.server._move_history(1)
        self.assertEqual(shapes(), dropped)
        self.assertEqual(self.words(self.open()), before)

    def test_picture_removal_keeps_the_retained_narration_words(self):
        before = self.words()
        removals = [
            [dict(action='unlink', clip_id='segment:story'), dict(action='delete', clip_id='segment:story')],
            [dict(action='move', clip_id='segment:story', track_id='v2', start_frame=0),
             dict(action='remove_track', track_id='v2', delete_contents=True)],
            [dict(action='unlink', clip_id='segment:story'), dict(kind='delete', seg_id='story')],
            [dict(action='unlink', clip_id='segment:story'), dict(kind='drop_span', span_id=self.base[0].span_id)],
        ]
        for steps in removals:
            with self.subTest(steps=steps):
                self.project.cleanup()
                self.project = tempfile.TemporaryDirectory()
                self.server = self.open()
                for step in steps:
                    result = self.server.m_edits_apply({'op': {'kind': 'timeline_edit', **step}})
                self.assertEqual(result['timeline']['segments'], [])
                self.assertEqual([c['id'] for c in result['timeline']['track_layout']['clips']], ['audio:segment:story'])
                self.assertEqual(self.words(), before)
                self.assertEqual([c['text'] for c in self.server.m_transcript_get({})['cues']], ['Hello there.'])
                self.assertIn('00:00:01,000 --> 00:00:01,500\nHello', self.captions()[0])
                self.assertEqual(self.words(self.open()), before)
        self.edit('move', clip_id='audio:segment:story', track_id='a1', start_frame=90)
        self.assertEqual(self.words()[0], ('Hello', 4000, 4500))

    def test_deleting_linked_picture_and_narration_removes_their_words(self):
        span = self.base[0].span_id
        for op in (dict(kind='timeline_edit', action='delete', clip_id='segment:story'), dict(kind='drop_span', span_id=span)):
            with self.subTest(op=op):
                self.project.cleanup()
                self.project = tempfile.TemporaryDirectory()
                self.server = self.open()
                result = self.server.m_edits_apply({'op': op})
                self.assertEqual((result['words'], result['cues'], result['excluded_spans']), ([], [], [span]))

    def test_gap_delete_updates_words_captions_and_survives_undo_redo_and_reload(self):
        self.edit('move', clip_id='segment:story', start_frame=90)
        before = self.server._edit_result()['timeline']['track_layout']
        result = self.edit('close_gap', track_id='v1', start_frame=0, end_frame=90)
        after = result['timeline']['track_layout']
        self.assertEqual([c['start_frame'] for c in after['clips']], [0, 0])
        self.assertEqual(self.words(), [('Hello', 1000, 1500), ('there.', 2000, 2500)])
        self.assertIn('00:00:01,000 --> 00:00:01,500\nHello', self.captions()[0])
        self.assertEqual(self.open()._edit_result()['timeline']['track_layout'], after)
        self.server._move_history(-1)
        self.assertEqual(self.server._edit_result()['timeline']['track_layout'], before)
        self.assertEqual(self.words()[0], ('Hello', 4000, 4500))
        self.server._move_history(1)
        self.assertEqual(self.server._edit_result()['timeline']['track_layout'], after)
        self.assertEqual(self.words(self.open()), [('Hello', 1000, 1500), ('there.', 2000, 2500)])

    def test_split_and_trimmed_narration_keeps_one_word_stream(self):
        self.edit('unlink', clip_id='audio:segment:story')
        self.edit('move', clip_id='audio:segment:story', track_id='a1', start_frame=90)
        self.edit('split', clip_id='audio:segment:story', at_frame=135)
        right = next(c['id'] for c in self.server._last.layout['clips'] if c['id'].startswith('audio:segment:story~'))
        self.edit('move', clip_id=right, track_id='a1', start_frame=300)
        self.assertEqual(self.words(), [('Hello', 4000, 4500), ('there.', 10500, 11000)])
        self.assertEqual([c['start_ms'] for c in self.server._edit_result()['cues']], [4000, 10500])
        trimmed = self.edit('trim', clip_id='audio:segment:story', source_in_s=0.0, source_out_s=1.2)
        self.assertEqual(self.words(), [('there.', 10500, 11000)])
        self.assertEqual([(w['text'], w['start_ms'], w['end_ms']) for w in trimmed['words']], [('there.', 10500, 11000)])
        self.assertEqual([(c['text'], c['start_ms'], c['end_ms']) for c in trimmed['cues']], [('there.', 10500, 11000)])
        self.assertEqual(self.server._last.segments[0].source_out_s, 4)

    def test_non_narration_replies_omit_transcript_and_keep_it_available(self):
        before = self.server._edit_result()
        for action, values in [('add_track', dict(track_kind='video')),
                               ('track_settings', dict(track_id='v2', visible=False)),
                               ('place', dict(asset_id='take', track_id='v3', start_frame=0))]:
            with self.subTest(action=action):
                result = self.edit(action, **values)
                self.assertNotIn('words', result)
                self.assertNotIn('cues', result)
                self.assertEqual(result['revision'], self.server._session.history.revision)
                self.assertTrue(all(op['status'] == 'applied' for op in result['log']))
                self.assertEqual(self.server.m_words_get({})['words'], before['words'])
                self.assertEqual(self.server.m_transcript_get({})['cues'], before['cues'])
                persisted = (Path(self.project.name) / 'transcript.edited.md').read_text()
                self.assertIn(f'revision {result["revision"]}', persisted)
                self.assertIn('**1.00s** Hello there.', persisted)
                self.server._reapply()
                rebuilt = self.server._edit_result()
                self.assertEqual(rebuilt, {**result, 'words': before['words'], 'cues': before['cues']})

    def test_a_warm_motion_edit_reuses_the_checked_transcript(self):
        cue = self.server.m_transcript_get({})['cues'][0]
        self.server.m_transcript_correct({'id': cue['id'], 'text': 'Howdy there.',
                                          'revision': self.server._session.history.revision})
        self.edit('clip_motion', clip_id='segment:story', motion=dict(offset_x=5, offset_y=0, scale=1))
        with patch.object(self.server, '_update_transcript', wraps=self.server._update_transcript) as rebuild, \
             patch('graycut.server.write_edited_transcript', wraps=write_edited_transcript) as write:
            result = self.edit('clip_motion', clip_id='segment:story', motion=dict(offset_x=10, offset_y=0, scale=1))
        self.assertEqual((rebuild.call_count, write.call_count), (0, 1))
        self.assertNotIn('words', result)
        self.assertNotIn('cues', result)
        persisted = (Path(self.project.name) / 'transcript.edited.md').read_text()
        self.assertIn(f'revision {result["revision"]}', persisted)
        warm = (self.server.m_words_get({})['words'], self.server.m_transcript_get({})['cues'], self.captions())
        self.assertEqual(warm[1][0]['text'], 'Howdy there.')
        self.server = self.open()
        self.assertEqual((self.server.m_words_get({})['words'], self.server.m_transcript_get({})['cues'],
                          self.captions()), warm)

    def test_a_ripple_cut_still_rebuilds_the_transcript_once(self):
        with patch.object(self.server, '_update_transcript', wraps=self.server._update_transcript) as rebuild:
            result = self.edit('batch', steps=[dict(action='ripple_delete', clip_id='segment:story', asset_id='take',
                                                    source_in_s=1.6, source_out_s=1.9)])
        self.assertEqual(rebuild.call_count, 1)
        self.assertEqual([(w['text'], w['start_ms'], w['end_ms']) for w in result['words']],
                         [('Hello', 1000, 1500), ('there.', 1700, 2200)])

    def test_legacy_edit_keeps_the_full_reply_after_track_edits(self):
        self.edit('add_track', track_kind='video')
        result = self.server.m_edits_apply({'op': dict(kind='split', seg_id='story', at_s=2)})
        self.assertEqual([(w['text'], w['start_ms'], w['end_ms']) for w in result['words']],
                         [('Hello', 1000, 1500), ('there.', 2000, 2500)])
        self.assertEqual([(c['text'], c['start_ms'], c['end_ms']) for c in result['cues']],
                         [('Hello', 1000, 1500), ('there.', 2000, 2500)])

    def test_narration_track_speed_suppression_and_link_changes_return_transcript(self):
        for action, values in [('move', dict(track_id='a2', start_frame=0)),
                               ('speed', dict(speed=2.0)),
                               ('audio_enabled', dict(enabled=False)),
                               ('unlink', {}), ('link', {})]:
            with self.subTest(action=action):
                result = self.edit(action, clip_id='audio:segment:story', **values)
                self.server._reapply()
                rebuilt = self.server._edit_result()
                self.assertEqual((result['words'], result['cues']), (rebuilt['words'], rebuilt['cues']))

    def test_corrected_transcript_keeps_word_origins_after_non_narration_edits(self):
        cue = self.server.m_transcript_get({})['cues'][0]
        corrected = self.server.m_transcript_correct({'id': cue['id'], 'text': 'Howdy there.',
                                                     'revision': self.server._session.history.revision})
        before = self.server._broll_words(sections=[], data={})
        self.edit('add_track', track_kind='video')
        self.assertEqual(self.server._broll_words(sections=[], data={}), before)
        self.assertEqual(self.server.m_words_get({})['words'], corrected['words'])
        self.assertEqual(self.server.m_transcript_get({})['cues'], corrected['cues'])

    def test_a_rippled_talking_head_trim_carries_the_words_through_undo_and_reload(self):
        self.server.m_edits_apply({'op': dict(kind='split', seg_id='story', at_s=2)})
        with patch('graycut.server.replay_edits', wraps=replay_edits) as replay:
            trimmed = self.edit('trim', clip_id='segment:story', source_in_s=0.5, source_out_s=1.8)
            self.assertEqual(max(len(c.args[1]) for c in replay.call_args_list), 1)
        rippled = [('Hello', 500, 1000), ('there.', 1300, 1800)]
        self.assertEqual(self.words(), rippled)
        clips = self.server._last.layout['clips']
        self.server._reapply()
        self.assertEqual((self.server._last.layout['clips'], self.server._edit_result()['cues']), (clips, trimmed['cues']))
        self.server._move_history(-1)
        self.assertEqual(self.words(), [('Hello', 1000, 1500), ('there.', 2000, 2500)])
        self.server._move_history(1)
        self.assertEqual(self.words(), rippled)
        self.assertEqual(self.words(self.open()), rippled)

    def test_independent_track_moves_and_muting_keep_the_transcript(self):
        before = self.words()
        self.edit('unlink', clip_id='segment:story')
        self.edit('move', clip_id='audio:segment:story', track_id='a2', start_frame=0)
        result = self.edit('move', clip_id='segment:story', track_id='v1', start_frame=300)
        self.assertEqual(result['timeline']['segments'][0]['timeline_start']['num'], 300)
        self.assertEqual(self.words(), before)
        self.edit('track_settings', track_id='a2', muted=True)
        self.edit('audio_enabled', clip_id='audio:segment:story', enabled=False)
        self.assertEqual(self.words(), before)

    def test_rejected_narration_edit_keeps_history_and_transcript(self):
        self.edit('unlink', clip_id='audio:segment:story')
        self.edit('move', clip_id='audio:segment:story', track_id='a1', start_frame=90)
        saved = (Path(self.project.name) / 'edits.json').read_bytes()
        words = self.words()
        with self.assertRaisesRegex(RpcError, 'matching tracks'):
            self.edit('move', clip_id='audio:segment:story', track_id='v2', start_frame=0)
        self.assertEqual((Path(self.project.name) / 'edits.json').read_bytes(), saved)
        self.assertEqual(self.words(), words)

    def test_cue_correction_on_moved_narration_keeps_its_position(self):
        self.edit('unlink', clip_id='audio:segment:story')
        self.edit('move', clip_id='audio:segment:story', track_id='a1', start_frame=90)
        cue = self.server._edit_result()['cues'][0]
        result = self.server.m_transcript_correct({'id': cue['id'], 'text': 'Howdy there.',
                                                   'revision': self.server._session.history.revision})
        self.assertEqual([(c['text'], c['start_ms']) for c in result['cues']], [('Howdy there.', 4000)])

    def test_resumed_replay_and_full_replay_give_the_same_transcript(self):
        with patch('graycut.server.replay_edits', wraps=replay_edits) as replay:
            for action, values in [('unlink', dict(clip_id='audio:segment:story')),
                                   ('move', dict(clip_id='audio:segment:story', track_id='a1', start_frame=90)),
                                   ('delete', dict(clip_id='segment:story'))]:
                replay.reset_mock()
                resumed = self.edit(action, **values)
                self.assertEqual(max(len(c.args[1]) for c in replay.call_args_list), 1)
                retained = self.server._edit_result()
                if action == 'delete':
                    self.assertNotIn('words', resumed)
                    self.assertNotIn('cues', resumed)
                else:
                    self.assertEqual((retained['words'], retained['cues']), (resumed['words'], resumed['cues']))
                self.server._reapply()
                self.assertEqual(self.server._edit_result()['words'], retained['words'])
                self.assertEqual(self.server._edit_result()['cues'], retained['cues'])
        self.assertEqual(self.words()[0], ('Hello', 4000, 4500))

    def test_transcript_cache_follows_a_layout_only_change(self):
        self.edit('unlink', clip_id='audio:segment:story')
        last = self.server._last
        self.assertEqual(self.words()[0], ('Hello', 1000, 1500))
        last.layout = apply_layout(last.layout, dict(id=99, action='move', clip_id='audio:segment:story', start_frame=90), last.assets)
        self.assertEqual(self.words()[0], ('Hello', 4000, 4500))


if __name__ == '__main__':
    unittest.main()
