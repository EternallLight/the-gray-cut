import copy
import io
import json
import shutil
import tempfile
import unittest
import wave
from dataclasses import replace
from pathlib import Path

from broll_fixtures import tiny_media
from graycut import template, tracks
from graycut.broll_timeline import OverlayClip
from graycut.models import Asset, EditSegment
from graycut.server import RpcError, Server
from graycut.tracks import apply_layout, default_layout, resolve_clip_group

TAKE = Asset('take', '/take.mov', 'take.mov', 60, '30/1', '30/1', 30, 160, 90, 48000, 2, 'a' * 64)
ASSETS = {'take': TAKE, 'title': replace(TAKE, id='title', has_audio=False), 'music': replace(TAKE, id='music', width=0, height=0)}
BLANK = template.read(template.FOLDER / 'blank.json')


def blank(clips, locked=()):
    layout = default_layout([], [], ASSETS, template=BLANK)
    for name, (asset, track, start, length) in clips.items():
        layout = apply_layout(layout, dict(id=name, action='place', asset_id=asset, track_id=track, start_frame=start,
                                           source_in_s=0, source_out_s=length/30), ASSETS)
    for track in layout['tracks']:
        track['locked'] = track['id'] in locked
    return layout


def delete(layout, *ids, **options):
    return apply_layout(layout, dict(id=99, action='delete_clips', clip_ids=list(ids), **options), ASSETS)


def starts(layout):
    return {c['id'].replace('placed:', ''): c['start_frame'] for c in layout['clips']}


def in_the_way(layout, *ids):
    layout = copy.deepcopy(layout)
    return tracks.delete_group(layout, resolve_clip_group(layout, list(ids)), True)


class DeleteAndCloseTests(unittest.TestCase):
    three = {'A': ('take', 'v1', 0, 90), 'B': ('take', 'v1', 90, 90), 'C': ('take', 'v1', 180, 90)}
    base = {**three, 'title': ('title', 'v2', 200, 60), 'music': ('music', 'a2', 0, 600)}
    straddled = {**three, 'wide': ('title', 'v2', 160, 60), 'next': ('title', 'v2', 250, 30)}

    def check(self, clips, chosen, expected, blocker=None, locked=()):
        layout = blank(clips, locked)
        before = copy.deepcopy(layout)
        ids = [name if ':' in name else 'placed:'+name for name in chosen]
        closed = delete(layout, *ids, close=True)
        pictures = {k: v for k, v in starts(closed).items() if not k.startswith('audio:')}
        self.assertEqual(pictures, expected)
        for name, start in starts(closed).items():
            if name.startswith('audio:'):
                self.assertEqual(start, pictures[name.removeprefix('audio:')], name)
        self.assertEqual(in_the_way(layout, *ids), blocker)
        self.assertEqual(layout, before)
        old = {c['id']: c for c in layout['clips']}
        for clip in closed['clips']:
            self.assertEqual(clip, {**old[clip['id']], 'start_frame': clip['start_frame'], 'manual': clip['manual']})

    def test_what_moves(self):
        rest = {'A': 0, 'title': 200, 'music': 0}
        cases = [
            ('a clip in the middle', self.base, ['B'], {**rest, 'C': 90, 'title': 110}, {}),
            ('the title track is locked', self.base, ['B'], {**rest, 'C': 90}, dict(locked=['v2'])),
            ('a title over another video', self.base, ['title'], {'A': 0, 'B': 90, 'C': 180, 'music': 0}, {}),
            ('music under video', self.base, ['music'], {'A': 0, 'B': 90, 'C': 180, 'title': 200}, {}),
            ('a clip in the way', self.straddled, ['B'], {'A': 0, 'C': 150, 'wide': 160, 'next': 220}, dict(blocker='placed:wide')),
            ('no room at all', {**self.three, 'wide': ('title', 'v2', 160, 60), 'next': ('title', 'v2', 220, 30)}, ['B'],
             {'A': 0, 'C': 180, 'wide': 160, 'next': 220}, dict(blocker='placed:wide')),
            ('chosen by its linked sound', self.base, ['audio:placed:B'], {**rest, 'C': 90, 'title': 110}, {}),
            ('the first clip', self.base, ['A'], {'B': 0, 'C': 90, 'title': 110, 'music': 0}, {}),
            ('the last clip', self.base, ['C'], {**rest, 'B': 90}, {}),
            ('a clip and the title over it', self.base, ['C', 'title'], {'A': 0, 'B': 90, 'music': 0}, {}),
            ('two clips side by side', self.base, ['A', 'B'], {'C': 0, 'title': 20, 'music': 0}, {}),
            ('two clips with another between', self.base, ['A', 'C'], {'B': 0, 'title': 110, 'music': 0}, {}),
            ('two clips with an old hole between',
             {'A': ('take', 'v1', 0, 90), 'B': ('take', 'v1', 120, 90), 'C': ('take', 'v1', 210, 90)}, ['A', 'B'], {'C': 30}, {}),
        ]
        for label, clips, chosen, expected, options in cases:
            with self.subTest(label):
                self.check(clips, chosen, expected, **options)

    def test_a_hidden_video_below_does_not_hold_the_gap_open(self):
        layout = blank({'A': ('take', 'v1', 0, 300), 'one': ('title', 'v2', 0, 60), 'two': ('title', 'v2', 60, 60)})
        self.assertEqual(starts(delete(layout, 'placed:one', close=True))['two'], 60)
        layout['tracks'][0]['visible'] = False
        self.assertEqual(starts(delete(layout, 'placed:one', close=True))['two'], 0)

    def test_sound_that_ends_later_than_its_picture_does_not_stop_the_next_clip(self):
        layout = blank(self.three)
        by_id = {c['id']: c for c in layout['clips']}
        for name, start, length in (('B', 90, 100), ('C', 190, 80)):
            sound = by_id[f'audio:placed:{name}']
            sound.update(start_frame=start, duration_frames=length, source_in_s=(start-by_id[f'placed:{name}']['start_frame'])/30)
            sound['source_out_s'] = sound['source_in_s']+length/30
        self.assertEqual(starts(delete(layout, 'placed:B', close=True)), {'A': 0, 'audio:A': 0, 'C': 90, 'audio:C': 100})

    def test_a_locked_partner_refuses_and_changes_nothing(self):
        layout = blank(self.base, ['a1'])
        before = copy.deepcopy(layout)
        with self.assertRaisesRegex(ValueError, 'A1 .* is locked'):
            delete(layout, 'placed:B', close=True)
        self.assertEqual(layout, before)
        for wrong in (1, 'yes', None):
            with self.assertRaisesRegex(ValueError, 'close'):
                delete(blank(self.base), 'placed:B', close=wrong)

    def test_without_close_nothing_else_changes(self):
        layout = blank(self.base)
        for options in ({}, {'close': False}):
            result = delete(layout, 'placed:B', **options)
            gone = {'placed:B', 'audio:placed:B'}
            self.assertEqual(result['clips'], [c for c in layout['clips'] if c['id'] not in gone])
            self.assertEqual(result['removed'], sorted(gone))

    def test_later_screencasts_stay_on_their_words_and_are_not_hand_edited(self):
        words = [EditSegment('take', i, i*5, i*5+4, 0, 0, 1, seg_id=str(i)) for i in range(4)]
        screen = OverlayClip('early', 'take', 0, 2, 130, 60, 1)
        layout = default_layout(words, [screen, replace(screen, clip_id='later', start_frame=270),
                                        replace(screen, clip_id='last', start_frame=400)], ASSETS)
        kept = starts(delete(layout, 'overlay:early', close=True))
        self.assertEqual((kept['overlay:later'], kept['segment:2']), (270, 240))
        closed = delete(layout, 'segment:1', 'overlay:early', close=True)
        now = starts(closed)
        self.assertEqual([now[i] for i in ('segment:0', 'segment:2', 'segment:3', 'overlay:later', 'overlay:last')], [0, 120, 240, 150, 280])
        moved = {c['id']: c for c in closed['clips'] if c['start_frame'] != next(o['start_frame'] for o in layout['clips'] if o['id'] == c['id'])}
        self.assertIn('overlay:later', moved)
        self.assertTrue(all(c['manual'] and not c.get('hand_edited') for c in moved.values()))


class SavedProjectTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.project = self.root / 'project'
        self.project.mkdir()
        (self.project / 'project.json').write_text('{}')
        shutil.copy(template.FOLDER / 'blank.json', self.project / template.FILE)
        self.server = self.opened()
        with wave.open(str(self.root / 'music.wav'), 'wb') as sound:
            sound.setparams((1, 2, 16000, 0, 'NONE', ''))
            sound.writeframes(bytes(2 * 16000 * 12))
        self.server.m_media_add({'paths': [tiny_media(self.root, 'cam.mp4'), tiny_media(self.root, 'title.mp4', audio=False, seconds=2),
                                           str(self.root / 'music.wav')]})
        self.assets = {e.asset.filename: e.asset.id for e in self.server._last.media.values()}
        for name, track, start in (('cam.mp4', 'v1', 0), ('cam.mp4', 'v1', 90), ('cam.mp4', 'v1', 180), ('title.mp4', 'v2', 200), ('music.wav', 'a2', 0)):
            self.edit(action='place', asset_id=self.assets[name], track_id=track, start_frame=start)

    def opened(self):
        server = Server(io.StringIO())
        server.m_project_open({'project': str(self.project), 'inputs': []})
        server._align()
        return server

    def edit(self, **op):
        return self.server.m_edits_apply({'kind': 'timeline_edit', **op})

    def at(self, track, start):
        return next(c['id'] for c in self.server._last.layout['clips'] if (c['track_id'], c['start_frame']) == (track, start))

    def places(self, server=None):
        return sorted((c['track_id'], c['start_frame'], c['duration_frames']) for c in (server or self.server)._last.layout['clips'])

    def test_close_undo_redo_and_open_again(self):
        old = copy.deepcopy(self.server._last.layout['clips'])
        answer = self.edit(action='delete_clips', clip_ids=[self.at('v1', 90)], close=True)
        self.assertIsNone(answer['blocking_clip_id'])
        closed = self.places()
        self.assertEqual(closed, [('a1', 0, 90), ('a1', 90, 90), ('a2', 0, 360), ('v1', 0, 90), ('v1', 90, 90), ('v2', 110, 60)])
        self.assertEqual(self.places(self.opened()), closed)
        saved = json.loads((self.project / 'edits.json').read_text())
        self.assertEqual(set(saved['ops'][-1]), {'id', 'kind', 'action', 'clip_ids', 'close'})
        self.server._move_history(-1)
        self.assertEqual(self.server._last.layout['clips'], old)
        self.assertEqual(self.opened()._last.layout['clips'], old)
        self.server._move_history(1)
        self.assertEqual(self.places(), closed)

    def test_the_answer_names_the_clip_in_the_way_and_is_silent_for_a_plain_delete(self):
        title = self.at('v2', 200)
        self.edit(action='move_clips', clip_ids=[title], delta_frames=-40)
        self.edit(action='place', asset_id=self.assets['title.mp4'], track_id='v2', start_frame=250)
        self.assertEqual(self.edit(action='delete_clips', clip_ids=[self.at('v1', 90)], close=True)['blocking_clip_id'], title)
        self.assertEqual([p for p in self.places() if p[0][0] == 'v'], [('v1', 0, 90), ('v1', 150, 90), ('v2', 160, 60), ('v2', 220, 60)])
        self.assertNotIn('blocking_clip_id', self.edit(action='delete_clips', clip_ids=[self.at('v1', 0)]))
        with self.assertRaisesRegex(RpcError, 'close'):
            self.edit(action='delete_clips', clip_ids=[self.at('v1', 150)], close='yes')


if __name__ == '__main__':
    unittest.main()
