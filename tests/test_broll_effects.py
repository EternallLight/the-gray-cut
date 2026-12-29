import unittest
from dataclasses import replace

from graycut.broll_effects import Transform, effect_plan, fit_zoom_rect, frame_rect, frame_target
from graycut.broll_timeline import OverlayClip, apply_overlay_operation
from graycut.effect_rules import fit_zoom, placed_effects, zoom_under_card
from graycut.models import Asset

SEQUENCE = (1920, 1080)


def zoom(effect_id, in_s, out_s, rect=(.25, .25, .5, .5), enabled=True, stays_in=False):
    return {'id': effect_id, 'kind': 'zoom', 'in_s': in_s, 'out_s': out_s, 'rect': list(rect),
            'enabled': enabled, 'stays_in': stays_in}


def highlight(effect_id, in_s, out_s, rect=(.1, .1, .2, .1), enabled=True):
    return {'id': effect_id, 'kind': 'highlight', 'in_s': in_s, 'out_s': out_s, 'rect': list(rect), 'enabled': enabled}


class EffectPlanTests(unittest.TestCase):
    def setUp(self):
        self.asset = Asset('screen', '/missing/screen.mp4', 'screen.mp4', 60, '30/1', '30/1',
                           30, 3840, 2160, 48000, 1, 'a' * 64, is_external=True)
        self.clip = OverlayClip('clip', 'screen', 10, 30, 300, 600, 1)

    def plan(self, *effects, clip=None, asset=None, sequence=SEQUENCE):
        return effect_plan(replace(clip or self.clip, effects=list(effects)), asset or self.asset, sequence, 30)

    def schedule(self, zoom_plan):
        return tuple(round(t, 6) for t in (zoom_plan.start_s, zoom_plan.in_end_s, zoom_plan.out_start_s, zoom_plan.end_s))

    def test_zoom_maps_its_rect_onto_the_frame_relative_to_the_conform_scale(self):
        rotated = replace(self.asset, width=2160, height=3840, rotation=90)
        for asset in (self.asset, rotated):
            plan = self.plan(zoom('z', 12, 18, rect=(0, 0, .5, .5)), asset=asset)
            self.assertEqual(plan.conform, Transform(.5, 960, 540))
            [zoom_plan] = plan.zooms
            self.assertEqual((zoom_plan.status, zoom_plan.amount), ('applied', 2))
            self.assertEqual(frame_rect(zoom_plan.rect, zoom_plan.hold, (3840, 2160)), (0, 0, 1920, 1080))
            self.assertEqual(self.schedule(zoom_plan), (12, 13, 17, 18))

    def test_a_zoom_target_is_checked_against_the_card_where_the_held_zoom_shows_it(self):
        shifted = dict(scale=1, offset_x=0, offset_y=-600)
        for target, motion, covered in (((.7, .85, .25, .1), None, True), ((.3, .3, .4, .4), None, True),
                                        ((.1, .85, .25, .1), None, False), ((.3, .45, .4, .1), None, False),
                                        ((.7, .1, .25, .1), None, False), ((.7, .85, .25, .1), shifted, False)):
            with self.subTest(target=target, motion=motion):
                clip = replace(self.clip, effects=[zoom('z', 12, 18, fit_zoom(target, self.asset, SEQUENCE))])
                [placed] = placed_effects(clip, self.asset, SEQUENCE)
                self.assertEqual(zoom_under_card(placed, target, self.asset, SEQUENCE, motion), covered)

    def test_moves_and_fades_are_clamped_to_a_third_on_a_fast_clip(self):
        fast = replace(self.clip, duration_frames=150, speed=4)
        plan = self.plan(zoom('z', 12, 14), highlight('h', 16, 17), clip=fast)
        self.assertEqual(self.schedule(plan.zooms[0]), (10.5, round(10.5 + 1/6, 6), round(11 - 1/6, 6), 11))
        self.assertAlmostEqual(plan.highlights[0].fade_in_s, 1/12)
        self.assertAlmostEqual(plan.highlights[0].fade_out_s, 1/12)
        slow = self.plan(zoom('z', 12, 18), highlight('h', 12, 14))
        self.assertEqual((slow.highlights[0].fade_in_s, slow.highlights[0].fade_out_s), (.2, .2))

    def test_clip_edges_cut_zooms_and_extension_restores_the_move_out(self):
        trimmed = replace(self.clip, source_out_s=16, duration_frames=180)
        self.assertEqual(self.schedule(self.plan(zoom('z', 12, 18), clip=trimmed).zooms[0]), (12, 13, 16, 16))
        self.assertEqual(self.schedule(self.plan(zoom('z', 12, 18)).zooms[0]), (12, 13, 17, 18))
        late = replace(self.clip, source_in_s=13, duration_frames=510)
        self.assertEqual(self.schedule(self.plan(zoom('z', 12, 18), clip=late).zooms[0]), (10, 10, 14, 15))
        gone = replace(self.clip, source_in_s=20, duration_frames=300)
        self.assertEqual(self.plan(zoom('z', 12, 18), highlight('h', 12, 14), clip=gone).zooms, ())
        self.assertEqual(self.plan(zoom('z', 12, 18), highlight('h', 12, 14), clip=gone).highlights, ())
        self.assertEqual(len(self.plan(zoom('z', 12, 18), highlight('h', 12, 14)).zooms), 1)

    def test_stays_in_zoom_holds_to_the_current_clip_end(self):
        stays = zoom('z', 12, 14, stays_in=True)
        for clip in (self.clip, replace(self.clip, source_out_s=16, duration_frames=180),
                     replace(self.clip, source_out_s=40, duration_frames=900)):
            with self.subTest(end=clip.source_out_s):
                end = clip.end_frame / 30
                self.assertEqual(self.schedule(self.plan(stays, clip=clip).zooms[0]), (12, 13, end, end))
        right = replace(self.clip, source_in_s=15, start_frame=450, duration_frames=450)
        self.assertEqual(self.schedule(self.plan(stays, clip=right).zooms[0]), (15, 15, 30, 30))

    def test_highlight_glow_breathes_between_its_fades_and_skips_a_fade_cut_by_the_clip(self):
        [glow] = [h.glow for h in self.plan(highlight('h', 12, 15)).highlights]
        self.assertEqual([(round(t, 6), round(level, 6)) for t, level in glow],
                         [(12, 0), (12.2, 1), (12.9, .45), (13.6, 1), (14.3, .45), (14.8, .842857), (15, 0)])
        clip = replace(self.clip, source_in_s=13, source_out_s=16, duration_frames=90)
        [cut] = [h.glow for h in self.plan(highlight('h', 12, 17), clip=clip).highlights]
        self.assertEqual([(round(t, 6), round(level, 6)) for t, level in cut],
                         [(10, .528571), (10.6, 1), (11.3, .45), (12, 1), (12.7, .45), (13, .685714)])

    def test_a_split_inside_a_highlight_keeps_the_glow_level_across_the_join(self):
        hd = replace(self.asset, id='hd', width=1920, height=1080)
        clip = OverlayClip('c', 'hd', 5.0, 15.0, 900, 300, 1.0, effects=[highlight('h', 6, 9)])
        for at in (931, 960, 975, 990):
            pieces = apply_overlay_operation([clip], {'kind': 'overlay_split', 'id': 1, 'clip_id': 'c', 'at_frame': at},
                                             {'hd': hd}, 30)
            left, right = (effect_plan(piece, hd, SEQUENCE, 30).highlights[0].glow for piece in pieces)
            self.assertEqual(left[-1], right[0])

    def test_a_split_on_a_highlight_edge_still_plans_both_pieces(self):
        hd = replace(self.asset, id='hd', width=1920, height=1080)
        clip = OverlayClip('c', 'hd', 5.0, 15.0, 900, 300, 1.0, effects=[highlight('h', 6.1, 8.1)])
        pieces = apply_overlay_operation([clip], {'kind': 'overlay_split', 'id': 1, 'clip_id': 'c', 'at_frame': 933},
                                         {'hd': hd}, 30)
        plans = [effect_plan(piece, hd, SEQUENCE, 30) for piece in pieces]
        self.assertTrue(all(key[0] <= h.end_s for plan in plans for h in plan.highlights for key in h.glow))

    def test_highlight_cut_at_an_edge_shows_without_that_fade_and_respects_visibility(self):
        clip = replace(self.clip, source_in_s=13, source_out_s=16, duration_frames=90)
        [cut] = self.plan(highlight('h', 12, 17), clip=clip).highlights
        self.assertEqual((cut.start_s, cut.end_s, cut.fade_in_s, cut.fade_out_s), (10, 13, 0, 0))
        [sliver] = self.plan(highlight('h', 12, 14), clip=replace(self.clip, source_in_s=13.9, duration_frames=483)).highlights
        self.assertEqual(sliver.fade_in_s, 0)
        self.assertAlmostEqual(sliver.fade_out_s, (sliver.end_s - sliver.start_s) / 3)
        statuses = [h.status for h in self.plan(highlight('a', 12, 14), highlight('b', 15, 16, enabled=False)).highlights]
        self.assertEqual(statuses, ['shown', 'disabled'])
        hidden = self.plan(highlight('a', 12, 14), clip=replace(self.clip, visible=False, opacity=.3))
        self.assertEqual([h.status for h in hidden.highlights], ['clip_hidden'])

    def test_earliest_enabled_zoom_wins_and_later_overlapping_zooms_are_skipped(self):
        plan = self.plan(zoom('b', 12, 20), zoom('a', 15, 25), zoom('c', 21, 26), zoom('d', 11, 22, enabled=False),
                         zoom('e', 13, 14, enabled=False))
        self.assertEqual({z.effect_id: z.status for z in plan.zooms},
                         {'b': 'applied', 'a': 'skipped', 'c': 'applied', 'd': 'disabled', 'e': 'disabled'})
        tie = self.plan(zoom('y', 12, 18), zoom('x', 12, 14))
        self.assertEqual({z.effect_id: z.status for z in tie.zooms}, {'x': 'applied', 'y': 'skipped'})
        stays = self.plan(zoom('s', 12, 14, stays_in=True), zoom('t', 25, 28))
        self.assertEqual({z.effect_id: z.status for z in stays.zooms}, {'s': 'applied', 't': 'skipped'})
        cut = self.plan(zoom('b', 8, 14), zoom('a', 12, 18), clip=replace(self.clip, source_in_s=13, duration_frames=510))
        self.assertEqual({z.effect_id: z.status for z in cut.zooms}, {'a': 'applied', 'b': 'skipped'})

    def test_highlight_uses_the_hold_of_the_earliest_applied_zoom_it_overlaps(self):
        plan = self.plan(zoom('a', 12, 15, rect=(0, 0, .5, .5)), zoom('c', 16, 19, rect=(.5, .5, .5, .5)),
                         zoom('skipped', 13, 20), zoom('off', 24, 27, enabled=False),
                         highlight('across', 14, 17, rect=(.1, .1, .2, .1)), highlight('in_move', 12.1, 12.3),
                         highlight('only_skipped', 19.5, 20, rect=(.5, .5, .25, .25)),
                         highlight('only_disabled', 25, 26), highlight('alone', 28, 29))
        zooms = {z.effect_id: z for z in plan.zooms}
        found = {h.effect_id: h for h in plan.highlights}
        self.assertEqual((found['across'].zoom_id, found['across'].transform), ('a', zooms['a'].hold))
        self.assertEqual(found['across'].frame_rect, (384, 216, 768, 216))
        self.assertEqual((found['in_move'].zoom_id, found['in_move'].transform), ('a', zooms['a'].hold))
        for name in ('only_skipped', 'only_disabled', 'alone'):
            self.assertEqual((found[name].zoom_id, found[name].transform), (None, plan.conform))
        self.assertEqual(found['only_skipped'].frame_rect, (960, 540, 480, 270))

    def test_highlight_keeps_its_saved_padding_and_an_old_one_keeps_40_and_20(self):
        plan = self.plan(zoom('a', 12, 15), {**highlight('fitted', 13, 14), 'pad': [14.5, 6]}, highlight('old', 25, 26))
        self.assertEqual([h.pad for h in plan.highlights], [(14.5, 6), (40, 20)])

    def test_stored_zoom_rect_is_fitted_inside_the_source_on_a_taller_sequence(self):
        portrait = (1080, 1920)
        fitted = fit_zoom_rect((.6, .1, .4, .4), (3840, 2160), portrait)
        x, y, w, h = fitted
        self.assertTrue(0 <= x and 0 <= y and x + w <= 1 + 1e-12 and y + h <= 1 + 1e-12, fitted)
        self.assertAlmostEqual(h, 1)
        self.assertAlmostEqual(w * 3840 / (h * 2160), 1080 / 1920)
        self.assertAlmostEqual(x + w / 2, .8)
        [zoom_plan] = self.plan(zoom('z', 12, 18, rect=(.6, .1, .4, .4)), sequence=portrait).zooms
        self.assertEqual(zoom_plan.rect, fitted)
        self.assertEqual([round(v, 6) for v in frame_rect(zoom_plan.rect, zoom_plan.hold, (3840, 2160))],
                         [0, 0, 1080, 1920])
        edge = fit_zoom_rect((.8, .9, .2, .1), (3840, 2160), SEQUENCE)
        self.assertAlmostEqual(edge[1] + edge[3], 1)
        self.assertAlmostEqual(edge[0] + edge[2] / 2, .9)
        self.assertAlmostEqual(edge[2] * 3840 / (edge[3] * 2160), 16 / 9)

    def test_a_zoom_starting_just_after_a_cut_or_ending_near_one_is_in_at_that_cut(self):
        self.assertEqual(self.schedule(self.plan(zoom('z', 10.4, 15)).zooms[0]), (10, 10, 14, 15))
        self.assertEqual(self.schedule(self.plan(zoom('z', 10.5, 15)).zooms[0]), (10.5, 11.5, 14, 15))
        self.assertEqual(self.schedule(self.plan(zoom('z', 12, 27.1)).zooms[0]), (12, 13, 30, 30))
        self.assertEqual(self.schedule(self.plan(zoom('z', 12, 27)).zooms[0]), (12, 13, 26, 27))
        self.assertEqual(self.schedule(self.plan(zoom('z', 10.1, 29.8)).zooms[0]), (10, 10, 30, 30))

    def test_cut_snapping_measures_output_time_on_a_retimed_clip(self):
        retimed = replace(self.clip, speed=1.76, duration_frames=341)
        end = 10 + 341 / 30
        self.assertEqual(self.schedule(self.plan(zoom('z', 10.8, 29.2), clip=retimed).zooms[0]),
                         (10, 10, round(end, 6), round(end, 6)))
        moving = self.plan(zoom('z', 10.8, 29.2)).zooms[0]
        self.assertEqual(self.schedule(moving), (10.8, 11.8, 30, 30))

    def test_zoom_frames_its_target_centred_with_room_around_it(self):
        for target in ((.3, .3, .4, .1), (.45, .2, .1, .4)):
            with self.subTest(target=target):
                x, y, w, h = rect = frame_target(target, (3840, 2160), SEQUENCE, 3)
                self.assertAlmostEqual(x + w / 2, target[0] + target[2] / 2)
                self.assertAlmostEqual(y + h / 2, target[1] + target[3] / 2)
                self.assertAlmostEqual(max(target[2] / w, target[3] / h), .8)
                self.assertAlmostEqual(w * 3840 / (h * 2160), 16 / 9)
                [zoom_plan] = self.plan(zoom('z', 12, 18, rect=rect)).zooms
                self.assertAlmostEqual(zoom_plan.amount, 2)
                self.assertEqual([round(v, 9) for v in zoom_plan.rect], [round(v, 9) for v in rect])

    def test_zoom_on_a_small_target_is_capped_and_stays_centred_inside_the_frame(self):
        x, y, w, h = frame_target((.4, .4, .02, .02), (3840, 2160), SEQUENCE, 3)
        self.assertAlmostEqual(self.plan(zoom('z', 12, 18, rect=(x, y, w, h))).zooms[0].amount, 3)
        self.assertEqual((round(x + w / 2, 9), round(y + h / 2, 9)), (.41, .41))
        x, y, w, h = frame_target((.9, .02, .08, .1), (3840, 2160), SEQUENCE, 3)
        self.assertEqual((round(x + w, 9), round(y, 9), round(w * 3840 / (h * 2160), 9)), (1, 0, round(16 / 9, 9)))
        self.assertTrue(x <= .9 and .98 <= x + w and .12 <= y + h)
        portrait = (1080, 1920)
        x, y, w, h = frame_target((.4, .4, .05, .1), (3840, 2160), portrait, 3)
        self.assertAlmostEqual(w * 3840 / (h * 2160), 1080 / 1920)
        self.assertAlmostEqual(x + w / 2, .425)
        big = frame_target((.1, .1, .7, .7), (3840, 2160), SEQUENCE, 3)
        self.assertLess(self.plan(zoom('z', 12, 18, rect=big)).zooms[0].amount, 1.5)

    def test_zoom_on_a_wide_target_stays_inside_a_square_frame(self):
        x, y, w, h = frame_target((.1, .4, .85, .05), (1080, 1080), SEQUENCE, 3)
        self.assertTrue(x >= 0 and x + w <= 1 + 1e-9 and y >= 0 and y + h <= 1 + 1e-9)


if __name__ == '__main__':
    unittest.main()
