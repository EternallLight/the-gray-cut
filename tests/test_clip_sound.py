import math
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import test_footprint
import test_tracks
from graycut.export_tracks import write_tracks
from graycut.ingest import external_asset
from graycut.server import RpcError
from graycut.tracks import apply_layout, default_layout
from test_extra_lines import _put_back
from test_footprint import batch, group

SOUND = 'audio:segment:story'


def sound(clip):
    return clip.get('gain_db', 0), clip.get('sound_fade_in_frames', 0), clip.get('sound_fade_out_frames', 0)


def heard(clips, track='a1'):
    return [(c['start_frame'], c['duration_frames'], *sound(c))
            for c in sorted(clips, key=lambda c: c['start_frame']) if c['track_id'] == track and c['kind'] == 'audio']


class ClipSoundTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_tracks.NarrationTranscriptTests(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.server = self.fixture.server

    def edit(self, action, **values):
        return self.server.m_edits_apply({'op': dict(kind='timeline_edit', action=action, **values)})

    def set(self, identity=SOUND, gain=-6, fade_in=30, fade_out=45):
        return self.edit('clip_sound', clip_id=identity, gain_db=gain, sound_fade_in_frames=fade_in, sound_fade_out_frames=fade_out)

    def heard(self, track='a1'):
        return heard(self.server._last.layout['clips'], track)

    def undone(self, before):
        self.server._move_history(-1)
        self.assertEqual(self.heard(), before)

    def test_answer_holds_both_volumes_and_one_setting_changes_alone(self):
        self.edit('track_settings', track_id='a1', gain_db=10)
        layout = self.set(gain=8)['timeline']['track_layout']
        clip = next(c for c in layout['clips'] if c['id'] == SOUND)
        self.assertEqual((next(t['gain_db'] for t in layout['tracks'] if t['id'] == 'a1'), sound(clip)), (10, (8, 30, 45)))
        self.edit('clip_sound', clip_id=SOUND, gain_db=-60)
        self.edit('batch', steps=[dict(action='clip_sound', clip_id=SOUND, sound_fade_in_frames=0)])
        self.assertEqual(self.heard(), [(0, 120, -60, 0, 45)])
        self.assertEqual(self.server._last.layout['clips'][1]['audio_fade_in_frames'], 3)

    def test_refuses_wrong_values_pictures_and_locked_tracks(self):
        self.set()
        before = deepcopy(self.server._last.layout)
        for values in [{}, dict(gain_db=12.5), dict(gain_db=-61), dict(gain_db=math.nan), dict(gain_db='3'), dict(gain_db=True), dict(gain_db=None),
                       dict(sound_fade_in_frames=76), dict(sound_fade_in_frames=-1), dict(sound_fade_out_frames=1.5), dict(clip_id='segment:story', gain_db=1)]:
            with self.subTest(values=values), self.assertRaises(RpcError):
                self.edit('clip_sound', **{'clip_id': SOUND, **values})
        self.assertEqual(self.server._last.layout, before)
        self.edit('track_settings', track_id='a1', locked=True)
        with self.assertRaisesRegex(RpcError, 'locked'):
            self.set(gain=0)

    def test_edits_keep_the_values_and_undo_and_reopening_bring_them_back(self):
        self.edit('unlink', clip_id=SOUND)
        self.set()
        whole = self.heard()
        clip_at = lambda start: next(c['id'] for c in self.server._last.layout['clips'] if c['track_id'] == 'a1' and c['start_frame'] == start)

        self.edit('split_clips', clip_ids=[SOUND], at_frame=60)
        halves = [(0, 60, -6, 30, 0), (60, 60, -6, 0, 45)]
        self.assertEqual(self.heard(), halves)
        self.edit('clip_sound', clip_id=SOUND, sound_fade_out_frames=12)
        self.assertEqual(self.heard()[0], (0, 60, -6, 30, 12))
        self.undone(halves)
        self.undone(whole)
        self.edit('split', clip_id=SOUND, at_frame=60)
        self.assertEqual(self.heard(), halves)
        self.undone(whole)

        self.edit('trim', clip_id=SOUND, source_in_s=0, source_out_s=1)
        self.assertEqual(self.heard(), [(0, 30, -6, 12, 18)])
        self.undone(whole)
        self.edit('speed', clip_id=SOUND, speed=3)
        self.assertEqual(self.heard(), [(0, 40, -6, 16, 24)])
        self.undone(whole)

        snapshot = self.server.m_clipboard_copy({'clip_ids': [SOUND], 'expected_revision': self.server._session.history.revision})
        self.edit('paste_clips', snapshot=snapshot, start_frame=200)
        self.assertEqual(self.heard(), [*whole, (200, 120, -6, 30, 45)])
        self.undone(whole)
        self.edit('paste_clips', snapshot=snapshot, start_frame=50, mode='insert')
        self.assertEqual(self.heard(), [(0, 50, -6, 30, 0), (50, 120, -6, 30, 45), (170, 70, -6, 0, 45)])
        self.undone(whole)

        self.edit('place', asset_id='take', track_id='a1', start_frame=50, source_in_s=7.1, source_out_s=7.5)
        self.assertEqual(self.heard(), [(0, 50, -6, 30, 0), (50, 12, 0, 0, 0), (62, 58, -6, 0, 45)])
        self.undone(whole)
        self.edit('ripple_delete', clip_id=SOUND, asset_id='take', source_in_s=1.5, source_out_s=2)
        self.assertEqual(self.heard(), [(0, 45, -6, 30, 0), (45, 60, -6, 0, 45)])
        self.undone(whole)
        self.edit('ripple_delete', clip_id=SOUND, asset_id='take', source_in_s=0, source_out_s=2)
        self.assertEqual(self.heard(), [(0, 60, -6, 0, 45)])
        self.undone(whole)
        self.edit('move_clips', clip_ids=[SOUND], delta_frames=90)
        self.edit('link', clip_id=SOUND)
        self.edit('unlink', clip_id=SOUND)
        self.assertEqual(self.heard(), [(90, 120, -6, 30, 45)])

        saved = self.server._last.layout
        self.server = self.fixture.open()
        self.assertEqual(self.server._last.layout, saved)
        self.server._move_history(-1)
        self.server._move_history(1)
        self.assertEqual(self.server._last.layout, saved)
        self.assertEqual(clip_at(90), SOUND)

    def test_script_split_trim_and_merge_keep_the_values(self):
        self.set()
        whole = self.heard()
        self.server.m_edits_apply(dict(kind='split', seg_id='story', at_s=2))
        halves = [(0, 60, -6, 30, 0), (60, 60, -6, 0, 45)]
        self.assertEqual(self.heard(), halves)
        merge = dict(kind='merge', seg_id='story')
        self.server.m_edits_apply(merge)
        self.assertEqual(self.heard(), whole)
        self.undone(halves)
        for clip, values, reason in [(SOUND, dict(gain_db=3), 'different volume'), (SOUND, dict(sound_fade_out_frames=5), 'fades at the join'),
                                     (f'{SOUND}:2', dict(sound_fade_in_frames=5), 'fades at the join')]:
            with self.subTest(values=values):
                self.edit('clip_sound', clip_id=clip, **values)
                with self.assertRaisesRegex(RpcError, reason):
                    self.server.m_edits_apply(merge)
                self.undone(halves)
        self.undone(whole)
        self.server.m_edits_apply(dict(kind='adjust', seg_id='story', edge='out', delta_ms=-2000))
        self.assertEqual(self.heard(), [(0, 60, -6, 24, 36)])


class SentenceEditTests(unittest.TestCase):
    def test_a_pause_a_merge_and_another_read_keep_the_values(self):
        case = test_footprint.FootprintCase(methodName='run')
        case.setUp()
        case.ctx.spoken_by_asset['2'][2] = replace(case.ctx.spoken_by_asset['2'][2], start=4, end=4.5)
        ops = [*case.ops, batch(2, action='clip_sound', clip_id='audio:segment:0', gain_db=-9, sound_fade_in_frames=8, sound_fade_out_frames=10)]
        values = lambda state: [entry[2:] for entry in heard(state.layout['clips'])]
        rest = values(case.replay(ops))[1:]
        for op in [dict(kind='adjust', seg_id='0', edge='out', delta_ms=300), dict(kind='restore_pause', seg_id='0', edge='out', ms=240)]:
            after = case.replay([*ops, group(**op)])
            case.applied(after)
            self.assertEqual(values(after), [(-9, 8, 10), *rest])
        ops.append(batch(3, action='split_clips', clip_ids=['segment:0'], at_frame=20))
        self.assertEqual(values(case.replay(ops)), [(-9, 8, 0), (-9, 0, 10), *rest])
        merged = case.replay([*ops, group(kind='merge', seg_id='0')])
        case.applied(merged)
        self.assertEqual(values(merged), [(-9, 8, 10), *rest])
        swapped = case.replay([*ops, case.alternate()])
        case.applied(swapped)
        new = values(swapped)[:-len(rest)]
        self.assertGreater(len(new), 1)
        self.assertEqual(new, [(-9, 8, 0), *[(-9, 0, 0)]*(len(new)-2), (-9, 0, 10)])
        for settings in (dict(gain_db=1), dict(sound_fade_in_frames=2)):
            uneven = [*ops, batch(4, action='clip_sound', clip_id='audio:segment:0:3.0', **settings)]
            case.unchanged(case.replay(uneven), case.replay([*uneven, case.alternate()]), 'Make them the same')


class LeftOutLineTests(unittest.TestCase):
    def test_a_line_put_back_takes_the_volume_and_the_outer_fade(self):
        set_sound = batch(1, action='clip_sound', clip_id='audio:segment:0', gain_db=-4, sound_fade_in_frames=6, sound_fade_out_frames=12)
        _, after = _put_back([(0, 3), (20, 23)], (4, 7), set_sound)
        self.assertEqual([entry[2:] for entry in heard(after.layout['clips'])], [(-4, 6, 0), (-4, 0, 12), (0, 0, 0)])


def levels(path):
    found = []
    for clip in ET.parse(path).iterfind('.//clipitem'):
        parameter = clip.find("filter/effect[effectid='audiolevels']/parameter")
        if parameter is not None:
            lo = int(clip.findtext('in'))
            found.append((float(parameter.findtext('value')), [(int(k.findtext('when'))-lo, float(k.findtext('value'))) for k in parameter.iterfind('keyframe')]))
    return found


class ClipSoundExportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        path = self.folder/'music.wav'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'sine=duration=12', '-ac', '2', '-ar', '48000', str(path)], check=True)
        asset = external_asset(path, allow_audio=True)
        self.assets = {asset.id: asset}
        self.layout = apply_layout(default_layout([], [], self.assets), dict(id=1, action='place', asset_id=asset.id, track_id='a2', start_frame=0), self.assets)

    def export(self, track_gain=0, resolve=False, **settings):
        layout = apply_layout(self.layout, dict(id=2, action='track_settings', track_id='a2', gain_db=track_gain), self.assets)
        if speed := settings.pop('speed', None):
            layout = apply_layout(layout, dict(id=3, action='speed', clip_id='placed:1', speed=speed), self.assets)
        if settings:
            layout = apply_layout(layout, dict(id=4, action='clip_sound', clip_id='placed:1', **settings), self.assets)
        write_tracks(layout, [], self.assets, self.folder/'cut.xml', resolve=resolve)
        (value, keys), = levels(self.folder/'cut.xml')
        return 20*math.log10(value), keys

    def test_track_and_clip_volume_add_up_and_stop_at_twelve(self):
        for resolve in (False, True):
            for track, clip, total in [(0, -12, -12), (-6, 3, -3), (12, 0, 12), (12, 12, 12), (6, 9, 12), (-60, -60, -120)]:
                with self.subTest(track=track, clip=clip, resolve=resolve):
                    self.assertAlmostEqual(self.export(track, resolve, gain_db=clip)[0], total, places=6)

    def test_own_fades_follow_the_straight_line_of_the_movie(self):
        for resolve in (False, True):
            for speed in (None, 1.5):
                for first, last in [(0, 90), (90, 0), (60, 90), (4, 3)]:
                    with self.subTest(first=first, last=last, speed=speed, resolve=resolve):
                        _, keys = self.export(0, resolve, gain_db=-6, sound_fade_in_frames=first, sound_fade_out_frames=last, speed=speed)
                        level, length = 10**(-6/20), 240 if speed else 360
                        wanted = lambda f: level*min(1, f/first if first else 1, (length-f)/last if last else 1)
                        self.assertEqual((keys[0][0], keys[-1][0]), (0, length))
                        self.assertLessEqual(len(keys), 18)
                        for (a, low), (b, high) in zip(keys, keys[1:]):
                            for frame in range(a, b+1):
                                share = (frame-a)/(b-a)
                                curves = [low+(high-low)*share] + ([low**(1-share)*high**share] if low and high else [])
                                if wanted(frame) < level/30:
                                    self.assertLess(max(curves), level/24)
                                    continue
                                for value in curves:
                                    self.assertLess(abs(20*math.log10(value/wanted(frame))), 0.5, (frame, keys))

    def test_the_tiny_fade_stays_beside_an_own_fade_and_comes_back_at_zero(self):
        layout = deepcopy(self.layout)
        layout['clips'][0].update(audio_fade_in_frames=3, audio_fade_out_frames=3)
        self.layout = layout
        before = self.export()
        self.assertEqual(before[1], [(0, 0), (3, 1), (357, 1), (360, 0)])
        mixed = self.export(sound_fade_out_frames=90)[1]
        self.assertEqual((mixed[:2], mixed[2]), ([(0, 0), (3, 1)], (270, 1)))
        self.assertEqual(self.export(gain_db=0, sound_fade_in_frames=0, sound_fade_out_frames=0), before)


if __name__ == '__main__':
    unittest.main()
