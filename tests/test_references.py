import random
import unittest
from dataclasses import replace

from graycut.broll_timeline import OverlayClip
from graycut.edits import EditContext, replay_edits
from graycut.models import Asset, EditSegment
from graycut.references import capture, resolve, showing
from graycut.timeutil import snap
from graycut.tracks import apply_layout, default_layout


def asset(identity, duration=600.0, audio=True):
    return Asset(identity, f'/m/{identity}.mp4', f'{identity}.mp4', duration, '30/1', '30/1', 30, 1920, 1080,
                 48000 if audio else 0, 1 if audio else 0, 'x', has_audio=audio)


ASSETS = {'take': asset('take'), 'take2': asset('take2'), 'cast': asset('cast', audio=False),
          'mg': asset('mg', 12.0, audio=False)}


def segments():
    return [EditSegment('take', None, 10, 20, 0, 0, 1, seg_id='a', kind='source'),
            EditSegment('take', None, 30, 40, 0, 0, 1, seg_id='b', kind='source')]


def overlays(graphic='mg:5:1', start=300, length=4.0):
    return [OverlayClip('sc1', 'cast', 100.0, 106.0, 60, 180, 1.0, kind='screencast'),
            OverlayClip(graphic, 'mg', 0.0, length, start, round(length * 30), 1.0, talking_head=False,
                        kind='motion_graphics')]


def frames(found):
    return None if 'unresolved' in found else (round(found['timeline_start'] * 30), round(found['timeline_end'] * 30))


def ids(found):
    return [clip['clip_id'] for clip in found.get('clips', [])]


class ReferenceTests(unittest.TestCase):
    def setUp(self):
        base = default_layout(segments(), overlays(), ASSETS, 30)
        self.base = {**base, 'baseline': base}
        self.step = 100
        self.cast = capture(self.base, dict(kind='point', at=4.0, clip_id='overlay:sc1'))
        self.graphic = capture(self.base, dict(kind='point', at=11.0, clip_id='overlay:mg:5:1'))
        self.bare = capture(self.base, dict(kind='point', at=4.0))
        self.clip = capture(self.base, dict(kind='clip', clip_id='segment:a'))
        self.cut = capture(self.base, dict(kind='cut', clip_id='segment:b', edge='in'))
        self.range = capture(self.base, dict(kind='range', clip_ids=['segment:b', 'overlay:sc1']))

    def edit(self, layout, action, **values):
        self.step += 1
        return apply_layout(layout, dict(id=self.step, kind='timeline_edit', action=action, **values), ASSETS, 30)

    def test_a_reference_is_footage_and_the_place_it_had(self):
        self.assertEqual(self.cast, dict(kind='point', timeline_start=4.0, timeline_end=None, anchors=[
            dict(clip_id='overlay:sc1', media='video', asset_id='cast', start=102.0, end=102.0)]))
        self.assertEqual(self.bare['anchors'], [dict(clip_id='segment:a', media='video', asset_id='take', start=14.0, end=14.0)])
        self.assertEqual(self.clip, dict(kind='clip', timeline_start=0.0, timeline_end=10.0, anchors=[
            dict(clip_id='segment:a', media='video', asset_id='take', start=10.0, end=20.0)]))
        self.assertEqual(self.cut, dict(kind='cut', timeline_start=10.0, timeline_end=None, anchors=[
            dict(clip_id='segment:a', media='video', asset_id='take', start=20.0, end=20.0, side='left'),
            dict(clip_id='segment:b', media='video', asset_id='take', start=30.0, end=30.0, side='right')]))
        self.assertEqual((self.range['timeline_start'], self.range['timeline_end'],
                          [a['clip_id'] for a in self.range['anchors']]), (2.0, 20.0, ['overlay:sc1', 'segment:b']))
        self.assertEqual(resolve(self.graphic, self.base), dict(timeline_start=11.0, timeline_end=11.0, clips=[
            dict(clip_id='overlay:mg:5:1', track_id='v3', asset_id='mg', start=1.0, end=1.0)]))
        self.assertEqual([frames(resolve(r, self.base)) for r in (self.cast, self.bare, self.clip, self.cut, self.range)],
                         [(120, 120), (120, 120), (0, 300), (300, 300), (60, 600)])

    def test_a_point_follows_its_clip_when_the_clip_is_moved(self):
        moved = self.edit(self.base, 'move', clip_id='overlay:sc1', start_frame=900)
        self.assertEqual((frames(resolve(self.cast, moved)), ids(resolve(self.cast, moved))), ((960, 960), ['overlay:sc1']))
        lane = self.edit(self.base, 'add_track', track_kind='video')
        track = [t['id'] for t in lane['tracks'] if t['kind'] == 'video'][-1]
        lane = self.edit(lane, 'move_clips', clip_ids=['overlay:sc1'], delta_frames=30, track_targets={'overlay:sc1': track})
        found = resolve(self.cast, lane)
        self.assertEqual((frames(found), found['clips'][0]['track_id'], found['clips'][0]['start']), ((150, 150), track, 102.0))
        insert = dict(clip_ids=['overlay:mg:5:1'], track_targets={'overlay:mg:5:1': 'v2'}, mode='insert')
        pushed = self.edit(self.base, 'move_clips', delta_frames=-240, **insert)
        self.assertEqual((frames(resolve(self.cast, pushed)), ids(resolve(self.cast, pushed))), ((240, 240), ['overlay:sc1']))
        parted = self.edit(self.base, 'move_clips', delta_frames=-180, **insert)
        self.assertEqual((frames(resolve(self.cast, parted)), ids(resolve(self.cast, parted))),
                         ((240, 240), [f'overlay:sc1~{self.step}:insert']))

    def test_a_point_follows_a_speed_change_and_a_rate_stretch(self):
        slow = self.edit(self.base, 'speed', clip_id='overlay:sc1', speed=0.5)
        self.assertEqual(frames(resolve(self.cast, slow)), (180, 180))
        fast = self.edit(self.base, 'speed', clip_id='overlay:sc1', speed=2.0)
        self.assertEqual(frames(resolve(self.cast, fast)), (90, 90))
        stretched = self.edit(self.base, 'rate_stretch', clip_id='overlay:sc1', duration_frames=90)
        self.assertEqual(frames(resolve(self.cast, stretched)), (90, 90))
        self.assertEqual(capture(fast, dict(kind='point', at=2.5, clip_id='overlay:sc1'))['anchors'][0]['start'], 101.0)

    def test_references_after_later_edits(self):
        kept = self.edit(self.base, 'trim', clip_id='overlay:sc1', source_in_s=101.0, source_out_s=106.0)
        self.assertEqual(frames(resolve(self.cast, kept)), (120, 120))
        trimmed = self.edit(self.base, 'trim', clip_id='overlay:sc1', source_in_s=103.0, source_out_s=106.0)
        self.assertEqual(resolve(self.cast, trimmed), {'unresolved': 'gone'})
        split = self.edit(self.base, 'split_clips', clip_ids=['overlay:sc1'], at_frame=90)
        piece = ids(resolve(self.cast, split))
        self.assertEqual(piece, [c['id'] for c in split['clips'] if c['id'].startswith('overlay:sc1~')])
        far = self.edit(split, 'move', clip_id=piece[0], start_frame=1200)
        self.assertEqual(frames(resolve(self.cast, far)), (1230, 1230))
        gone = self.edit(self.base, 'delete', clip_id='overlay:sc1')
        self.assertEqual(resolve(self.cast, gone), {'unresolved': 'gone'})
        self.assertEqual(frames(resolve(self.cast, self.base)), (120, 120))
        copy = self.edit(self.base, 'clone_clips', clip_ids=['overlay:sc1'], delta_frames=600)
        self.assertEqual((frames(resolve(self.cast, copy)), ids(resolve(self.cast, copy))), ((120, 120), ['overlay:sc1']))
        ripple = self.edit(self.base, 'trim', clip_id='segment:a', source_in_s=15.0, source_out_s=20.0)
        self.assertEqual([frames(resolve(r, ripple)) for r in (self.cut, self.clip)], [(150, 150), (0, 150)])
        self.assertEqual(resolve(self.bare, ripple), {'unresolved': 'gone'})
        tail = self.edit(self.base, 'trim', clip_id='segment:a', source_in_s=10.0, source_out_s=15.0)
        self.assertEqual(resolve(self.cut, tail), {'unresolved': 'gone'})
        self.assertEqual(frames(resolve(self.bare, tail)), (120, 120))
        gap = self.edit(self.base, 'move_clips', clip_ids=['segment:b'], delta_frames=300)
        self.assertEqual(resolve(self.cut, gap), {'unresolved': 'gone'})
        self.assertEqual(frames(resolve(self.range, gap)), (60, 900))

    def test_copies_and_ambiguity(self):
        copy = self.edit(self.base, 'clone_clips', clip_ids=['overlay:sc1'], delta_frames=600)
        copies = [c['id'] for c in copy['clips'] if c['id'].startswith('copy:')]
        only = self.edit(copy, 'delete', clip_id='overlay:sc1')
        self.assertEqual((frames(resolve(self.cast, only)), ids(resolve(self.cast, only))), ((720, 720), copies))
        trimmed = self.edit(copy, 'trim', clip_id='overlay:sc1', source_in_s=103.0, source_out_s=106.0)
        self.assertEqual(ids(resolve(self.cast, trimmed)), copies)
        two = self.edit(copy, 'clone_clips', clip_ids=['overlay:sc1'], delta_frames=1200)
        self.assertEqual(resolve(self.cast, self.edit(two, 'delete', clip_id='overlay:sc1')), {'unresolved': 'ambiguous'})
        self.assertEqual(resolve(self.cast, self.edit(two, 'trim', clip_id='overlay:sc1', source_in_s=103.0, source_out_s=106.0)),
                         {'unresolved': 'ambiguous'})

    def test_a_cut_whose_clips_were_moved_apart_is_gone(self):
        apart = self.edit(self.base, 'move_clips', clip_ids=['segment:a'], delta_frames=900)
        self.assertEqual(resolve(self.cut, apart), {'unresolved': 'gone'})

    def test_a_cut_follows_its_clips_while_the_edges_still_touch_on_the_same_track(self):
        left, right = 'overlay:sc1', f'placed:{self.step + 1}'
        both = self.edit(self.base, 'place', asset_id='cast', track_id='v2', start_frame=240,
                         source_in_s=106, source_out_s=108)
        cut = capture(both, dict(kind='cut', clip_id=right, edge='in'))
        moved = self.edit(both, 'move_clips', clip_ids=[left, right], delta_frames=30)
        self.assertEqual((frames(resolve(cut, moved)), ids(resolve(cut, moved))), ((270, 270), [left, right]))
        apart = self.edit(moved, 'move_clips', clip_ids=[right], delta_frames=0, track_targets={right: 'v3'})
        self.assertEqual(resolve(cut, apart), {'unresolved': 'gone'})

    def test_screencast_and_graphics_references_resolve(self):
        for clip, where in (('overlay:sc1', (60, 240)), ('overlay:mg:5:1', (300, 420))):
            with self.subTest(clip=clip):
                self.assertEqual(frames(resolve(capture(self.base, dict(kind='clip', clip_id=clip)), self.base)), where)
                self.assertEqual(frames(resolve(capture(self.base, dict(kind='range', clip_ids=[clip])), self.base)), where)
        self.assertEqual([frames(resolve(r, self.base)) for r in (self.cast, self.graphic)], [(120, 120), (330, 330)])
        imported = default_layout(segments(), overlays('mg:9:1', 450), ASSETS, 30)
        found = resolve(self.graphic, imported)
        self.assertEqual((frames(found), ids(found)), ((480, 480), ['overlay:mg:9:1']))
        shorter = default_layout(segments(), overlays('mg:9:1', 450, 0.5), ASSETS, 30)
        self.assertEqual(resolve(self.graphic, shorter), {'unresolved': 'gone'})

    def test_which_clip_a_bare_time_picks(self):
        picked = lambda layout, at: capture(layout, dict(kind='point', at=at))['anchors'][0]
        self.assertEqual(picked(self.base, 11.0)['clip_id'], 'segment:b')
        voice = self.edit(self.edit(self.base, 'unlink', clip_id='segment:b'), 'delete', clip_id='segment:b')
        self.assertEqual((picked(voice, 11.0)['clip_id'], picked(voice, 11.0)['media']), ('audio:segment:b', 'audio'))
        headless = self.edit(self.base, 'delete_clips', clip_ids=['segment:b'])
        self.assertEqual(picked(headless, 11.0)['clip_id'], 'overlay:mg:5:1')
        both = self.edit(headless, 'move', clip_id='overlay:sc1', start_frame=300)
        self.assertEqual(picked(both, 11.0)['clip_id'], 'overlay:mg:5:1')
        self.assertEqual(picked(self.base, 20.0), dict(clip_id='segment:b', media='video', asset_id='take', start=40.0, end=40.0))
        self.assertEqual(frames(resolve(capture(self.base, dict(kind='point', at=20.0)), self.base)), (600, 600))
        gap = self.edit(self.base, 'move_clips', clip_ids=['segment:b'], delta_frames=300)
        self.assertEqual(picked(gap, 10.0)['clip_id'], 'overlay:mg:5:1')
        alone = self.edit(gap, 'delete', clip_id='overlay:mg:5:1')
        self.assertEqual(picked(alone, 10.0), dict(clip_id='segment:a', media='video', asset_id='take', start=20.0, end=20.0))
        hidden = self.edit(self.base, 'track_settings', track_id='v1', visible=False)
        self.assertEqual(picked(hidden, 11.0)['clip_id'], 'segment:b')

    def test_each_refusal_has_its_sentence(self):
        cases = [(dict(kind='clip', clip_id='segment:zz'), 'This clip is no longer on the timeline'),
                 (dict(kind='point', at=15.0), 'Nothing is on the timeline at this time'),
                 (dict(kind='point', at=100.0, clip_id='overlay:sc1'), 'Feedback timestamp is outside the timeline'),
                 (dict(kind='point', at=10.0, clip_id='overlay:sc1'), 'The playhead is not on this clip'),
                 (dict(kind='cut', clip_id='overlay:sc1', edge='out'),
                  'There is no cut here. Nothing touches this edge of the clip.'),
                 (dict(kind='cut', clip_id='segment:a', edge='in'),
                  'There is no cut here. Nothing touches this edge of the clip.'),
                 (dict(kind='range', clip_ids=[]), 'Select one or more clips first'),
                 (dict(kind='range', clip_ids=['segment:a', 'gone']), 'This clip is no longer on the timeline'),
                 (dict(kind='gap', at=1.0), 'Feedback target must be a point, clip, cut, or range'),
                 (dict(kind='cut', clip_id='segment:b', edge='middle'), 'Feedback target must be a point, clip, cut, or range'),
                 ('point', 'Feedback target must be a point, clip, cut, or range'),
                 (dict(kind='point', at=-1.0), 'Feedback timestamp is outside the timeline'),
                 (dict(kind='point', at='4'), 'Feedback timestamp is outside the timeline'),
                 (dict(kind='point', at=float('nan')), 'Feedback timestamp is outside the timeline')]
        gap = self.edit(self.edit(self.base, 'delete', clip_id='overlay:mg:5:1'), 'move_clips', clip_ids=['segment:b'], delta_frames=300)
        for target, sentence in cases:
            with self.subTest(target=target):
                with self.assertRaises(ValueError) as refused:
                    capture(gap, target)
                self.assertEqual(str(refused.exception), sentence)

    def test_a_locked_track_and_a_hidden_clip_still_capture_and_resolve(self):
        locked = self.edit(self.base, 'track_settings', track_id='v2', locked=True)
        self.assertEqual(frames(resolve(capture(locked, dict(kind='clip', clip_id='overlay:sc1')), locked)), (60, 240))
        self.assertEqual(frames(resolve(self.cast, locked)), (120, 120))

    def test_build_cut_replay_keeps_a_planned_clip_reference(self):
        planned = dict(id=1, kind='timeline_edit', action='place', asset_id='cast', track_id='v2', start_frame=45)
        moved = dict(id=2, kind='timeline_edit', action='move', clip_id='placed:1', start_frame=90)
        context = lambda: EditContext({}, {}, dict(ASSETS))
        before = replay_edits([], [planned, moved], context()).layout
        reference = capture(before, dict(kind='point', at=4.0, clip_id='placed:1'))
        after = replay_edits(segments(), [planned, moved], context()).layout
        self.assertEqual(resolve(reference, after), resolve(reference, before))
        self.assertEqual((frames(resolve(reference, after)), ids(resolve(reference, after))), ((120, 120), ['placed:1']))

    def test_showing_lists_the_clips_that_show_a_source_range(self):
        self.assertEqual(showing(self.base, 'cast', 'video', 102.0, 102.0), [
            dict(clip_id='overlay:sc1', track_id='v2', asset_id='cast', start=102.0, end=102.0,
                 source_in_s=100.0, source_out_s=106.0, timeline_start=4.0, timeline_end=4.0)])
        self.assertEqual([(c['clip_id'], c['start'], c['end'], c['timeline_start'], c['timeline_end'])
                          for c in showing(self.base, 'take', 'audio', 15.0, 35.0)],
                         [('audio:segment:a', 15.0, 20.0, 5.0, 10.0), ('audio:segment:b', 30.0, 35.0, 10.0, 15.0)])
        self.assertEqual(showing(self.base, 'cast', 'audio', 102.0, 102.0), [])


def legacy_anchored(segment, anchor):
    return segment.asset_id == anchor['asset_id'] and (
        segment.seg_id == anchor['seg_id'] or segment.seg_id.startswith(anchor['seg_id'] + ':'))


def legacy_capture(segments, kind, start, end, seg_id):
    if kind not in {'point', 'clip', 'cut', 'range'}:
        raise ValueError('Feedback target must be a point, clip, cut, or range')
    placed, cursor = [], 0
    for s in segments:
        lo, hi = snap(s.source_in_s, s.source_out_s, 30)
        placed.append((s, cursor / 30, (cursor + hi - lo) / 30, lo / 30, hi / 30))
        cursor += hi - lo
    if kind == 'clip':
        match = next((row for row in placed if row[0].seg_id == seg_id), None)
        if match is None:
            raise ValueError('This clip is no longer on the timeline')
        s, _, _, lo, hi = match
        return [{'seg_id': s.seg_id, 'asset_id': s.asset_id, 'start': lo, 'end': hi}]
    if type(start) not in (int, float) or not 0 <= start <= cursor / 30:
        raise ValueError('Feedback timestamp is outside the timeline')
    if kind == 'cut':
        index = next((i for i, row in enumerate(placed) if i and abs(row[1] - start) <= 1 / 60), None)
        if index is None:
            raise ValueError('Select a cut between two clips')
        left, right = placed[index - 1], placed[index]
        return [{'seg_id': row[0].seg_id, 'asset_id': row[0].asset_id, 'start': at, 'end': at, 'side': side}
                for row, at, side in ((left, left[4], 'left'), (right, right[3], 'right'))]
    if kind == 'point':
        end = start
    elif type(end) not in (int, float) or not start < end <= cursor / 30:
        raise ValueError('Feedback range is outside the timeline')
    anchors = []
    for s, at, until, lo, hi in placed:
        if (kind == 'point' and (at <= start < until or start == until == cursor / 30)
                or kind == 'range' and at < end and start < until):
            anchors.append({'seg_id': s.seg_id, 'asset_id': s.asset_id,
                            'start': lo + max(0, start - at), 'end': lo + min(until - at, end - at)})
    return anchors


def legacy_resolve(note, segments):
    for anchor in note['anchors']:
        candidates = [s for s in segments if legacy_anchored(s, anchor)]
        cursor = anchor['start']
        found = False
        for s in sorted(candidates, key=lambda s: s.source_in_s):
            lo, hi = (frame / 30 for frame in snap(s.source_in_s, s.source_out_s, 30))
            if lo <= cursor + 1e-8 and hi >= cursor - 1e-8:
                cursor = max(cursor, hi)
                found = True
        if not found or cursor < anchor['end'] - 1e-8:
            return 'Target footage was removed or its occurrence changed'
    return None


def legacy_listing(note, segments):
    unresolved = legacy_resolve(note, segments)
    positions, cursor = [], 0
    if unresolved is None:
        for segment in segments:
            lo, hi = snap(segment.source_in_s, segment.source_out_s, 30)
            for anchor in note['anchors']:
                if not legacy_anchored(segment, anchor):
                    continue
                start, end = max(lo / 30, anchor['start']), min(hi / 30, anchor['end'])
                if start <= end:
                    positions.extend((cursor / 30 + start - lo / 30, cursor / 30 + end - lo / 30))
            cursor += hi - lo
    return unresolved, min(positions) if positions else None, max(positions) if positions else None


def random_cut(rng):
    cut = []
    for index in range(rng.randint(1, 8)):
        start = round(rng.uniform(0, 500), rng.choice([0, 1, 3]))
        cut.append(EditSegment(rng.choice(['take', 'take2']), None, start,
                               start + round(rng.uniform(0.2, 40), rng.choice([0, 1, 3])), 0, 0, 1,
                               seg_id=f's{index}', kind='source'))
    return cut


def edited(rng, cut):
    cut = [replace(s) for s in cut]
    for _ in range(rng.randint(0, 5)):
        if not cut:
            break
        index = rng.randrange(len(cut))
        s = cut[index]
        move = rng.choice(['split', 'trim_in', 'trim_out', 'delete', 'rename', 'reorder', 'extend'])
        length = s.source_out_s - s.source_in_s
        if move == 'split' and length > 0.3:
            at = s.source_in_s + rng.uniform(0.1, length - 0.1)
            if rng.random() < .3:
                at = round(at * 30) / 30
            cut[index:index + 1] = [replace(s, source_out_s=at),
                                    replace(s, source_in_s=at, seg_id=f'{s.seg_id}:{rng.randint(1, 99)}')]
        elif move == 'trim_in' and length > 0.3:
            cut[index] = replace(s, source_in_s=s.source_in_s + rng.uniform(0.05, length - 0.1))
        elif move == 'trim_out' and length > 0.3:
            cut[index] = replace(s, source_out_s=s.source_out_s - rng.uniform(0.05, length - 0.1))
        elif move == 'extend':
            cut[index] = replace(s, source_in_s=max(0, s.source_in_s - rng.uniform(0, 5)),
                                 source_out_s=s.source_out_s + rng.uniform(0, 5))
        elif move == 'delete':
            del cut[index]
        elif move == 'rename':
            cut[index] = replace(s, seg_id=f'ai:new:{rng.randint(1, 999)}')
        elif move == 'reorder':
            rng.shuffle(cut)
    return list({s.seg_id: s for s in reversed(cut)}.values())[::-1]


def footage_left(note, cut):
    for anchor in note['anchors']:
        for s in cut:
            lo, hi = (frame / 30 for frame in snap(s.source_in_s, s.source_out_s, 30))
            if s.asset_id == anchor['asset_id'] and lo <= anchor['end'] + 1e-8 and hi >= anchor['start'] - 1e-8:
                return True
    return False


class LegacyNoteTests(unittest.TestCase):
    def test_notes_made_by_the_old_code_resolve_at_the_same_start(self):
        rng = random.Random(7)
        counts = dict(cases=0, same=0, other_start=0, other_end=0, now_resolves=0, unresolved=0,
                      old_gave_no_time=0, lost_cut=0)
        while counts['cases'] < 2000:
            before = random_cut(rng)
            total = sum(hi - lo for lo, hi in (snap(s.source_in_s, s.source_out_s, 30) for s in before)) / 30
            kind = rng.choice(['point', 'clip', 'cut', 'range'])
            try:
                if kind == 'point':
                    start, end, seg_id = rng.choice([0, total, rng.uniform(0, total)]), None, None
                elif kind == 'clip':
                    start, end, seg_id = None, None, rng.choice(before).seg_id
                elif kind == 'cut':
                    if len(before) < 2:
                        continue
                    edge = rng.randrange(1, len(before))
                    start = sum(hi - lo for lo, hi in (snap(s.source_in_s, s.source_out_s, 30) for s in before[:edge])) / 30
                    end, seg_id = None, None
                else:
                    start = rng.uniform(0, total * .9)
                    end, seg_id = rng.uniform(start + .01, total), None
                note = dict(kind=kind, anchors=legacy_capture(before, kind, start, end, seg_id))
            except ValueError:
                continue
            after = edited(rng, before) if rng.random() < .85 else before
            unresolved, old_start, old_end = legacy_listing(note, after)
            found = resolve(note, default_layout(after, [], ASSETS, 30))
            counts['cases'] += 1
            if kind == 'cut' and unresolved is None and found == {'unresolved': 'gone'}:
                left, right = note['anchors']
                self.assertFalse(any(legacy_anchored(a, left) and legacy_anchored(b, right)
                                     and snap(a.source_in_s, a.source_out_s, 30)[1] == round(left['start'] * 30)
                                     and snap(b.source_in_s, b.source_out_s, 30)[0] == round(right['start'] * 30)
                                     for a, b in zip(after, after[1:])), (note, after))
                counts['lost_cut'] += 1
            elif unresolved is None and old_start is None:
                counts['old_gave_no_time'] += 1
                self.assertNotIn('unresolved', found)
            elif unresolved is None:
                self.assertNotIn('unresolved', found, (note, after))
                same = abs(found['timeline_start'] - old_start) < 1e-6
                counts['same' if same else 'other_start'] += 1
                counts['other_end'] += abs(found['timeline_end'] - old_end) >= 1e-6
            elif 'unresolved' in found:
                counts['unresolved'] += 1
            else:
                counts['now_resolves'] += 1
            if not footage_left(note, after):
                self.assertEqual(found, {'unresolved': 'gone'}, (note, after))
        self.assertEqual(counts, dict(cases=2000, same=1313, other_start=0, other_end=0, now_resolves=317,
                                      unresolved=282, old_gave_no_time=7, lost_cut=81))


if __name__ == '__main__':
    unittest.main()
