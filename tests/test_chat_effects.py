import hashlib
import json
import unittest
from dataclasses import asdict, replace
from unittest.mock import patch

from graycut.broll_effects import effect_plan
from graycut.broll_run import load_settings, result_path, save_settings
from graycut.broll_timeline import OverlayClip
from graycut.edits import save_history
from graycut.tracks import public_layout
from test_chat_edit import EditFixture
from test_group_entry import generate


ZOOM = [.25, .25, .5, .5]
CLEAR_ZOOM = [.25, .4, .5, .1]
HIGHLIGHT = [.3, .3, .2, .2]


class ChatEffectsTests(EditFixture):
    def fill(self):
        clip = OverlayClip('fill', 'long', 100, 120, 6000, 600, 1, 'section', 'run')
        op = dict(kind='broll_replace', run_id='run', section_ids=['section'], clips=[asdict(clip)],
                  results=[dict(section_id='section')])
        session = self.server._session
        path = result_path(session.project, 'run')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(op))
        history = session.history.append(op)
        save_history(session.project, history, session.history.revision)
        session.history = history
        self.server._reapply()
        return 'overlay:fill'

    def effect(self, clip, **fields):
        return self.change(dict(do='effect', clip_id=clip, **fields))

    def applied(self, clip, **fields):
        active = self.server._session.history.active
        text, error = self.effect(clip, **fields)
        self.assertFalse(error, text)
        self.assertEqual(len(self.server._session.history.active), len(active) + 1)
        return self.server._session.history.active[-1], text

    def assert_stored(self, op, clip, effect):
        if clip.startswith('overlay:'):
            self.assertEqual(op['kind'], 'group')
            child, = [item for item in op['ops'] if item['kind'] == 'overlay_effect_set']
            self.assertEqual(child['effect'], effect)
            self.assertIn(effect, self.server._last.overlays[0].effects)
        else:
            self.assertEqual((op['kind'], op['action']), ('timeline_edit', 'batch'))
            child, = [item for item in op['steps'] if item['action'] == 'clip_effect_set']
            self.assertEqual(child['effect'], effect)

    def test_add_and_change_on_fill_and_hand_clips(self):
        self.add('long.mp4')
        for clip, start, original in ((self.fill(), 200, 100), (self.place(length=600, source=80), 220, 80)):
            with self.subTest(clip=clip):
                op, _ = self.applied(clip, add='zoom', start=start+4, end=start+9, box=ZOOM)
                zoom, = self.clip(clip)['effects']
                self.assertEqual(zoom, dict(id=zoom['id'], kind='zoom', in_s=original+4, out_s=original+9,
                                            rect=[.1875, .1875, .625, .625], enabled=True, stays_in=False))
                self.assert_stored(op, clip, zoom)
                op, _ = self.applied(clip, add='highlight', start=start+5, end=start+7, box=HIGHLIGHT)
                highlight, = [e for e in self.clip(clip)['effects'] if e['kind'] == 'highlight']
                self.assertEqual(highlight, dict(id=highlight['id'], kind='highlight', in_s=original+5,
                                                 out_s=original+7, rect=HIGHLIGHT, enabled=True))
                self.assert_stored(op, clip, highlight)
                before = self.layout()
                op, _ = self.applied(clip, effect_id=zoom['id'], box=[.2, .2, .5, .5])
                changed = next(e for e in self.clip(clip)['effects'] if e['id'] == zoom['id'])
                self.assertNotEqual(changed['rect'], zoom['rect'])
                self.assertEqual({**changed, 'rect': zoom['rect']}, zoom)
                self.assert_stored(op, clip, changed)
                rows = self.tool('timeline', start=start, end=start+12)
                self.assertIn(zoom['id'], rows)
                self.assertIn(highlight['id'], rows)
                after = self.layout()
                self.server = self.opened()
                self.assertEqual(self.layout(), after)
                self.result('edits.undo')
                self.assertEqual(self.layout(), before)
                self.result('edits.redo')
                self.assertEqual(self.layout(), after)

    def test_change_only_end_keeps_box_and_converts_source_time(self):
        self.add('long.mp4')
        clip = self.place(length=600, source=80)
        self.hand('speed', clip_id=clip, speed=2)
        self.applied(clip, add='zoom', start=221, end=226, box=ZOOM)
        prior, = self.clip(clip)['effects']
        self.applied(clip, effect_id=prior['id'], end=227)
        after, = self.clip(clip)['effects']
        self.assertEqual(after, {**prior, 'in_s': 82, 'out_s': 94})
        self.assertEqual(after['rect'], prior['rect'])

    def test_reframing_a_zoom_keeps_it_held_to_the_clip_end(self):
        self.add('long.mp4')
        clip = self.place(length=240)
        effect = dict(id='held', kind='zoom', in_s=2, out_s=8, rect=ZOOM, enabled=True, stays_in=True)
        self.hand('clip_effect_set', clip_id=clip, effect=effect)
        self.applied(clip, effect_id='held', box=[.2, .2, .5, .5])
        reframed, = self.clip(clip)['effects']
        self.assertNotEqual(reframed['rect'], effect['rect'])
        self.assertEqual({**reframed, 'rect': effect['rect']}, effect)

        self.hand('trim', clip_id=clip, source_in_s=0, source_out_s=14)
        placed = self.clip(clip)
        overlay = OverlayClip(clip, 'long', placed['source_in_s'], placed['source_out_s'], placed['start_frame'],
                              placed['duration_frames'], placed['speed'], effects=placed['effects'])
        zoom, = effect_plan(overlay, self.server._last.assets['long'], (32, 32), 30).zooms
        self.assertEqual((zoom.out_start_s, zoom.end_s), (234, 234))

        self.applied(clip, effect_id='held', start=223)
        shifted, = self.clip(clip)['effects']
        self.assertEqual((shifted['in_s'], shifted['stays_in']), (3, True))
        self.applied(clip, effect_id='held', end=228)
        fixed, = self.clip(clip)['effects']
        self.assertEqual((fixed['in_s'], fixed['out_s'], fixed['stays_in']), (3, 8, False))

    def test_a_highlight_is_fitted_when_its_box_is_set_and_keeps_the_fit_when_only_its_time_changes(self):
        self.add('long.mp4')
        clip = self.place(length=600)
        fit = lambda effect, *rest: {**effect, 'pad': [14.5, 6]}
        with patch('graycut.chat.fit_highlight', side_effect=fit) as fitted:
            self.applied(clip, add='highlight', start=224, end=226, box=HIGHLIGHT)
            added, = self.clip(clip)['effects']
            self.assertEqual(added['pad'], [14.5, 6])
            self.applied(clip, effect_id=added['id'], end=227)
            longer, = self.clip(clip)['effects']
            self.assertEqual(longer, {**added, 'out_s': longer['out_s']})
            self.assertEqual(fitted.call_count, 1)
            self.applied(clip, effect_id=added['id'], box=[.1, .1, .2, .2])
            self.assertEqual(fitted.call_count, 2)

    def test_a_highlight_that_grows_under_the_card_turns_the_card_off(self):
        self.add('long.mp4')
        clip = self.place(length=600)
        self.change(dict(do='set', clip_id=clip, talking_head=True))
        with patch('graycut.chat.fit_highlight', side_effect=lambda effect, *rest: {**effect, 'rect': [.7, .7, .25, .25]}):
            self.applied(clip, add='highlight', start=224, end=226, box=[.05, .05, .2, .2])
        self.assertFalse(self.clip(clip)['talking_head'])

    def test_change_disabled_highlight_keeps_it_and_the_card_in_place(self):
        self.add('long.mp4')
        clip = self.place(length=600)
        self.change(dict(do='set', clip_id=clip, talking_head=True))
        self.applied(clip, add='highlight', start=224, end=226, box=[.05, .05, .2, .2])
        identity = self.clip(clip)['effects'][0]['id']
        self.applied(clip, effect_id=identity, on=False)
        box = [.7, .7, .25, .25]
        self.applied(clip, effect_id=identity, box=box)
        effect, = self.clip(clip)['effects']
        self.assertEqual((effect['rect'], effect['enabled'], self.clip(clip)['talking_head']), (box, False, True))
        before = self.layout()
        _, text = self.applied(clip, effect_id=identity, on=True)
        self.assertTrue(self.clip(clip)['effects'][0]['enabled'])
        self.assertFalse(self.clip(clip)['talking_head'])
        self.assertIn('The talking-head card is now off', text)
        self.result('edits.undo')
        self.assertEqual(self.layout(), before)

    def test_change_box_keeps_source_bounds_after_trim(self):
        self.add('long.mp4')
        clip = self.place(length=600)
        self.applied(clip, add='highlight', start=224, end=228, box=HIGHLIGHT)
        before, = self.clip(clip)['effects']
        self.hand('trim', clip_id=clip, source_in_s=5, source_out_s=20)
        box = [.2, .2, .2, .2]
        self.applied(clip, effect_id=before['id'], box=box)
        self.assertEqual(self.clip(clip)['effects'], [{**before, 'rect': box}])

    def test_fitted_zoom_also_respects_the_two_times_limit(self):
        with patch('graycut.broll_media.ingest.external_asset', side_effect=lambda path, *args, **kwargs:
                   replace(self.asset(path), width=2100, height=1000)):
            self.add('long.mp4')
        clip = self.place(length=600)
        revision = self.revision()
        text, error = self.effect(clip, add='zoom', start=224, end=229, box=[.275, .25, .45, .5])
        self.assertTrue(error, text)
        self.assertIn('over 2x', text)
        self.assertEqual(self.revision(), revision)

    def test_refusals_preserve_revision_layout_and_history_bytes(self):
        self.add('long.mp4')
        clip = self.place(length=600)
        zoom = dict(add='zoom', start=224, end=229, box=ZOOM)
        self.applied(clip, **zoom)
        effect_id = self.clip(clip)['effects'][0]['id']
        cases = [
            ({**zoom, 'box': [.9, 0, .2, .2]}, 'inside the frame'),
            ({**zoom, 'box': [.45, .45, .07, .07]}, 'asks for a'),
            ({**zoom, 'box': [0, 0, 1, 1]}, 'under 1.2'),
            ({**zoom, 'end': 225}, 'hold'),
            ({**zoom, 'start': 230, 'end': 240}, 'outside 1.5-8 s'),
            ({**zoom, 'add': 'highlight', 'end': 232}, 'highlight length'),
            ({**zoom, 'start': 219}, 'inside the clip'),
            ({**zoom, 'end': 230}, 'overlaps'),
            (dict(add='highlight', start=225, end=227, box=[.02, .02, .12, .12]), 'outside its hold or its rect'),
            ({**zoom, 'clip_id': 'segment:0'}, 'talking head'),
            ({**zoom, 'clip_id': 'audio:segment:0'}, 'sound clip'),
            ({**zoom, 'add': 'blur'}, 'add is zoom or highlight'),
            ({**zoom, 'effect_id': effect_id}, 'adds one with add'),
            (dict(effect_id=effect_id, on=False, box=ZOOM), 'adds one with add'),
            (dict(effect_id='bad', box=ZOOM), 'has no effect bad'),
        ]
        history = self.project / 'edits.json'
        before = self.revision(), self.layout(), history.read_bytes()
        for kwargs, reason in cases:
            with self.subTest(kwargs=kwargs):
                target = kwargs.get('clip_id', clip)
                text, error = self.effect(target, **{key: value for key, value in kwargs.items() if key != 'clip_id'})
                self.assertTrue(error, text)
                self.assertIn(reason, text)
                self.assertEqual((self.revision(), self.layout(), history.read_bytes()), before)

    def test_zooms_at_the_printed_clip_edges_start_and_end_on_its_source_edges(self):
        self.add('long.mp4')
        self.place(at=5900, length=101)
        clip = self.place(at=6001, length=601, source=10)
        self.assertEqual(self.printed(clip), (200.0, 220.1))
        for speed in (1, 2):
            with self.subTest(speed=speed):
                self.hand('speed', clip_id=clip, speed=speed)
                lo, hi = self.printed(clip)
                first, last = self.clip(clip)['source_in_s'], self.clip(clip)['source_out_s']
                before = self.layout()
                for start, end, field, edge in ((lo, lo + 5, 'in_s', first), (hi - 5, hi, 'out_s', last)):
                    self.applied(clip, add='zoom', start=start, end=end, box=ZOOM)
                    effect, = self.clip(clip)['effects']
                    self.assertEqual(effect[field], edge)
                    self.result('edits.undo')
                    self.assertEqual(self.layout(), before)
                history = self.project / 'edits.json'
                before = self.revision(), self.layout(), history.read_bytes()
                for start, end in ((lo - .1, lo + 5), (hi - 5, hi + .1)):
                    text, error = self.effect(clip, add='zoom', start=start, end=end, box=ZOOM)
                    self.assertTrue(error, text)
                    self.assertIn('inside the clip', text)
                    self.assertEqual((self.revision(), self.layout(), history.read_bytes()), before)

    def test_no_gap_rule_for_separate_highlights(self):
        self.add('long.mp4')
        clip = self.place(length=600)
        for start in (222, 225):
            self.applied(clip, add='highlight', start=start, end=start+1.5, box=HIGHLIGHT)
        self.assertEqual(len(self.clip(clip)['effects']), 2)

    def test_effect_steps_cannot_change_a_locked_fill_track(self):
        self.add('long.mp4')
        clip = self.fill()
        self.applied(clip, add='highlight', start=204, end=206, box=HIGHLIGHT)
        effect_id = self.clip(clip)['effects'][0]['id']
        self.hand('track_settings', track_id='v2', locked=True)
        history = self.project / 'edits.json'
        before = self.revision(), self.layout(), history.read_bytes()
        for fields in (dict(add='highlight', start=208, end=210, box=HIGHLIGHT),
                       dict(effect_id=effect_id, end=207), dict(effect_id=effect_id, on=False),
                       dict(effect_id=effect_id, remove=True)):
            with self.subTest(fields=fields):
                text, error = self.effect(clip, **fields)
                self.assertTrue(error, text)
                self.assertIn('V2 Screencasts is locked', text)
                self.assertEqual((self.revision(), self.layout(), history.read_bytes()), before)

    def test_card_only_turns_off_for_an_effect_under_it(self):
        self.add('long.mp4')
        for clip, start in ((self.fill(), 200), (self.place(length=600), 220)):
            with self.subTest(clip=clip):
                text, error = self.change(dict(do='set', clip_id=clip, talking_head=True))
                self.assertTrue(self.clip(clip)['talking_head'], text)
                for kind, box, should_switch in (('zoom', CLEAR_ZOOM, False), ('zoom', ZOOM, True),
                                                 ('highlight', [.05, .05, .2, .2], False),
                                                 ('highlight', [.7, .7, .25, .25], True)):
                    before = self.layout()
                    _, text = self.applied(clip, add=kind, start=start+4,
                                           end=start+(9 if kind == 'zoom' else 6), box=box)
                    self.assertEqual(self.clip(clip)['talking_head'], not should_switch)
                    self.assertEqual('The talking-head card is now off' in text, should_switch)
                    self.result('edits.undo')
                    self.assertEqual(self.layout(), before)

    def test_card_turns_off_for_every_new_zoom_when_the_project_hides_it_on_zooms(self):
        self.add('long.mp4')
        project = self.server._session.project
        save_settings(project, {**load_settings(project), 'hide_head_on_zooms': True})
        for clip, start in ((self.fill(), 200), (self.place(length=600), 220)):
            with self.subTest(clip=clip):
                card_on = dict(do='set', clip_id=clip, talking_head=True)
                self.change(card_on)
                self.applied(clip, add='highlight', start=start+15, end=start+17, box=[.05, .05, .2, .2])
                self.assertTrue(self.clip(clip)['talking_head'])
                _, text = self.applied(clip, add='zoom', start=start+4, end=start+9, box=CLEAR_ZOOM)
                self.assertFalse(self.clip(clip)['talking_head'])
                self.assertIn('so it does not hide what the zoom shows', text)
                self.change(card_on)
                zoom = next(e['id'] for e in self.clip(clip)['effects'] if e['kind'] == 'zoom')
                self.applied(clip, effect_id=zoom, end=start+10)
                self.applied(clip, effect_id=zoom, on=False)
                self.assertTrue(self.clip(clip)['talking_head'])
                self.applied(clip, effect_id=zoom, on=True)
                self.assertFalse(self.clip(clip)['talking_head'])

    def test_adding_zoom_turns_off_card_if_it_moves_a_highlight_under_it(self):
        self.add('long.mp4')
        clip = self.place(length=600)
        self.change(dict(do='set', clip_id=clip, talking_head=True))
        self.applied(clip, add='highlight', start=225, end=227, box=[.64, .64, .05, .05])
        self.assertTrue(self.clip(clip)['talking_head'])
        before = self.layout()
        _, text = self.applied(clip, add='zoom', start=224, end=229, box=[.15625, .35, .5, .1])
        self.assertFalse(self.clip(clip)['talking_head'])
        self.assertIn('so it does not hide the highlight', text)
        self.result('edits.undo')
        self.assertEqual(self.layout(), before)

    def test_card_check_follows_clip_motion(self):
        self.add('long.mp4')
        for start in (200, 220):
            with self.subTest(start=start):
                clip = self.place(at=start*30, length=600)
                self.change(dict(do='set', clip_id=clip, talking_head=True))
                if start == 200:
                    self.hand('clip_motion', clip_id=clip, motion=dict(scale=1, offset_x=8, offset_y=8))
                else:
                    self.change(*(dict(do='key', clip_id=clip, setting='position', at=start+at, x=x, y=y)
                                  for at, x, y in [(4, 18, 24), (6, 24, 18)]))
                _, text = self.applied(clip, add='highlight', start=start+4, end=start+6, box=[.64, .64, .05, .05])
                self.assertFalse(self.clip(clip)['talking_head'])
                self.assertIn('The talking-head card is now off', text)

    def test_card_note_uses_the_final_track_name_and_card_state(self):
        self.add('long.mp4')
        clip = self.place(length=600)
        card_on = dict(do='set', clip_id=clip, talking_head=True)
        self.change(card_on)
        highlight = dict(do='effect', clip_id=clip, add='highlight', start=224, end=226, box=[.7, .7, .25, .25])
        text, error = self.change(highlight, dict(do='track', change='rename', track='V2', name='Source clips'))
        self.assertFalse(error, text)
        line, = [line for line in text.splitlines() if 'The talking-head card is now off' in line]
        self.assertIn('V2 Source clips', line)
        self.result('edits.undo')
        text, error = self.change(highlight, card_on)
        self.assertFalse(error, text)
        self.assertTrue(self.clip(clip)['talking_head'])
        self.assertNotIn('The talking-head card is now off', text)

    def test_automatic_effects_replay_unchanged(self):
        self.furnished()
        generate(self)
        self.server = self.opened()
        layout = public_layout(self.server._track_layout(self.server._last))
        overlays = [asdict(clip) for clip in self.server._last.overlays]
        self.assertEqual([hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
                          for data in (layout, overlays)],
                         ['d7111171e52944ec74a28a85e7e2173b653b384000bb2b43884967132a707643',
                          '0c9b3049300739c6dd5f0001dd6f1fefe3fb96d8898fbc8908e5ee767886e2db'])


if __name__ == '__main__':
    unittest.main()
