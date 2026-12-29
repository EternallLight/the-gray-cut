import json
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import test_broll_server as fixtures
from graycut.broll_inset import CropRect, InsetFraming, _save_framing, display_size
from graycut.broll_timeline import OverlayClip
from graycut.cut_report import cut_report, numbers_line
from graycut.finishing import DATA_FILE
from graycut.models import Asset, EditSegment
from graycut.section_script import document
from graycut.store import atomic_write
from graycut.tracks import default_layout
from graycut.words import CorrectedWord


def asset(name):
    return Asset(name, f'/{name}.mov', f'{name}.mov', 2000, '30/1', '30/1', 30, 1920, 1080, 48000, 1, 'a' * 64)


ASSETS = {name: asset(name) for name in ('take', 'screen', 'graphic')}
ASSETS |= {'phone': replace(asset('phone'), width=1080, height=1920), 'laptop': replace(asset('laptop'), width=3024, height=1964)}
ZOOM = dict(id='z', kind='zoom', rect=[.1, .1, .4, .4], enabled=True, stays_in=False)
HIGHLIGHT = dict(id='h', kind='highlight', rect=[.1, .1, .4, .4], enabled=True)


def talking(*lengths, gap=1.0):
    segments, source = [], 0.0
    for i, frames in enumerate(lengths):
        segments.append(EditSegment('take', i, source, source + frames / 30, 0, 0, 1, seg_id=str(i)))
        source += frames / 30 + gap
    return segments


def over(name, start, frames, *effects, clip_id=None, source=0.0, **values):
    kind = 'motion_graphics' if name == 'graphic' else 'screencast'
    return OverlayClip(clip_id or f'{name}{start}', name, source, source + frames / 30, start, frames, 1.0,
                       talking_head=False, kind=kind, effects=list(effects), **values)


def report(segments=(), overlays=(), change=None, **options):
    layout = default_layout(list(segments), list(overlays), ASSETS)
    if change:
        change({c['id']: c for c in layout['clips']}, {t['id']: t for t in layout['tracks']})
    return cut_report(layout, ASSETS, (1920, 1080), **options)


def texts(result):
    return [(item['at_s'], item['text']) for item in result['items']]


def hold(at_s, seconds):
    return at_s, f'{seconds} s with no cut, zoom or highlight'


def chapters(*named):
    return [(round(start * 1000), SimpleNamespace(id=f'section:{i}', heading_index=i, title=title)) for i, (start, title) in enumerate(named)]


class HoldTests(unittest.TestCase):
    def test_a_25_second_screencast_is_one_hold_until_a_zoom_or_a_highlight_breaks_it(self):
        self.assertEqual(texts(report(overlays=[over('screen', 0, 750)])), [hold(0, 25)])
        for effect in (dict(ZOOM, in_s=12, out_s=16), dict(HIGHLIGHT, in_s=12, out_s=15)):
            self.assertEqual(texts(report(overlays=[over('screen', 0, 750, effect)])), [], effect['kind'])
            off = dict(effect, enabled=False)
            self.assertEqual(texts(report(overlays=[over('screen', 0, 750, off)])), [hold(0, 25)], effect['kind'])

    def test_a_hold_starts_just_above_20_seconds(self):
        self.assertEqual(texts(report(overlays=[over('screen', 0, 600)])), [])
        self.assertEqual(texts(report(overlays=[over('screen', 0, 601)])), [hold(0, 20)])

    def test_the_way_back_out_of_a_zoom_is_a_move_too(self):
        long = dict(ZOOM, in_s=10, out_s=28)
        self.assertEqual(texts(report(overlays=[over('screen', 0, 1350, long)])), [])

    def test_a_zoom_that_is_in_from_the_first_frame_is_no_move(self):
        held = dict(ZOOM, in_s=0, out_s=25, stays_in=True)
        self.assertEqual(texts(report(overlays=[over('screen', 0, 750, held)])), [hold(0, 25)])

    def test_a_zoom_made_with_keyframes_breaks_a_hold(self):
        def keyed(points):
            return lambda clips, _: clips['overlay:screen0'].update(keyframes={'scale': points})
        screen = [over('screen', 0, 750)]
        self.assertEqual(texts(report(overlays=screen, change=keyed([[12, 100], [13, 150]]))), [])
        self.assertEqual(texts(report(overlays=screen, change=keyed([[12, 150], [13, 150]]))), [hold(0, 25)])

    def test_time_while_the_picture_moves_is_no_hold_but_standing_still_after_the_move_is(self):
        def moving(**keys):
            return report(overlays=[over('screen', 0, 1200)], change=lambda clips, _: clips['overlay:screen0'].update(keyframes=keys))
        for keys in (dict(scale=[[0, 100], [40, 160]]), dict(position=[[0, 0, 0], [40, 200, 0]]),
                     dict(scale=[[0, 100], [19, 130], [40, 160]])):
            self.assertEqual((texts(moving(**keys)), moving(**keys)['numbers']['longest_hold_s']), ([], None), keys)
        self.assertEqual(texts(moving(scale=[[0, 100], [10, 160]])), [hold(10, 30)])
        self.assertEqual(texts(moving(scale=[[25, 100], [40, 160]])), [hold(0, 25)])
        for out_s, still in ((30, hold(6, 23)), (12, hold(12, 28))):
            self.assertEqual(texts(report(overlays=[over('screen', 0, 1200, dict(ZOOM, in_s=5, out_s=out_s))])), [still])

    def test_a_move_the_viewer_cannot_see_does_not_break_a_hold(self):
        pushed = lambda clips, _: clips['overlay:screen0'].update(keyframes={'scale': [[0, 100], [40, 160]]})
        layers = [over('screen', 0, 1200), over('screen', 0, 900, clip_id='top', track_id='v3')]
        self.assertEqual(texts(report(overlays=layers, change=pushed)), [hold(0, 30)])

    def test_cuts_the_viewer_cannot_see_do_not_break_a_hold(self):
        sentences = talking(*[150] * 6)
        self.assertEqual(texts(report(sentences)), [])
        self.assertEqual(texts(report(sentences, [over('screen', 0, 750)])), [hold(0, 25)])
        zoomed = [over('screen', 0, 1200, dict(ZOOM, in_s=12, out_s=16)), over('screen', 150, 750, clip_id='top', track_id='v3')]
        self.assertEqual(texts(report(overlays=zoomed)), [hold(5, 25)])

    def test_sentences_that_run_on_in_the_recording_are_one_picture(self):
        self.assertEqual(texts(report(talking(*[150] * 5, gap=0))), [hold(0, 25)])

    def test_a_split_with_both_halves_left_in_place_is_no_cut(self):
        halves = [over('screen', 0, 740, clip_id='a'), over('screen', 740, 10, clip_id='b', source=740 / 30)]
        self.assertEqual(texts(report(overlays=halves)), [hold(0, 25)])
        for change, seen in ((dict(motion=dict(offset_x=0, offset_y=0, scale=1.4)), 10), (dict(video_fade_in_frames=5), 9)):
            split = report(overlays=halves, change=lambda clips, _: clips['overlay:b'].update(change))
            self.assertEqual([text for _, text in texts(split)], ['25 s with no cut, zoom or highlight', f'{seen} frames on screen'])
        neutral = lambda clips, _: clips['overlay:b'].update(motion=dict(offset_x=0, offset_y=0, scale=1))
        self.assertEqual(texts(report(overlays=halves, change=neutral)), [hold(0, 25)])
        lit = [over('screen', 0, 123, clip_id='a'),
               over('screen', 123, 577, dict(HIGHLIGHT, in_s=4.1, out_s=6), clip_id='b', source=4.1)]
        self.assertEqual(texts(report(overlays=lit)), [])
        held = dict(ZOOM, in_s=4, out_s=30)
        split = [over('screen', 0, 400, held, clip_id='a'), over('screen', 400, 500, held, clip_id='b', source=400 / 30)]
        self.assertEqual(texts(report(overlays=split)), [hold(5, 25)])
        zoomed = [over('screen', 0, 300, dict(ZOOM, in_s=4, out_s=10, stays_in=True), clip_id='a'),
                  over('screen', 300, 600, clip_id='b', source=10)]
        self.assertEqual(texts(report(overlays=zoomed)), [])
        self.assertEqual(report(overlays=zoomed)['numbers']['longest_hold_s'], 20)

    def test_a_split_with_its_halves_on_two_tracks_is_no_cut_either(self):
        for at in (450, 890):
            for tracks in (('v2', 'v3'), ('v3', 'v2')):
                halves = [over('screen', 0, at, clip_id='a', track_id=tracks[0]),
                          over('screen', at, 900 - at, clip_id='b', source=at / 30, track_id=tracks[1])]
                self.assertEqual(texts(report(overlays=halves)), [hold(0, 30)], (at, tracks))
        self.assertEqual(report(talking(150, 150, 150, gap=0), [over('phone', 100, 300)])['numbers']['longest_hold_s'], 10)

    def test_a_hold_is_named_after_the_top_picture(self):
        item, = report(talking(900), [over('phone', 0, 900)])['items']
        self.assertEqual((item['detail'], item['key']), ('Long hold on phone.mov', 'hold:overlay:phone0:0:30'))

    def test_a_clip_that_covers_the_end_of_the_one_before_it_is_a_cut(self):
        layers = [over('screen', 0, 450), over('screen', 300, 450, clip_id='b', source=15, track_id='v3')]
        self.assertEqual((texts(report(overlays=layers)), report(overlays=layers)['numbers']['longest_hold_s']), ([], 15))

    def test_a_split_inside_a_highlight_is_no_cut_unless_only_one_half_has_the_highlight(self):
        lit = dict(HIGHLIGHT, in_s=2, out_s=20)
        for left, expected in ((lit, [hold(2, 28)]), (dict(lit, enabled=False), [])):
            halves = [over('screen', 0, 360, left, clip_id='a'), over('screen', 360, 540, lit, clip_id='b', source=12)]
            self.assertEqual(texts(report(overlays=halves)), expected)

    def test_cuts_seen_through_a_video_fade_count(self):
        for fade, longest in ((dict(video_fade_in_frames=300), 20), (dict(video_fade_out_frames=300), 20),
                              (dict(video_fade_in_frames=300, video_fade_out_frames=300), 10)):
            faded = lambda clips, _: clips['overlay:screen0'].update(fade)
            result = report(talking(*[150] * 6), [over('screen', 0, 900)], change=faded)
            self.assertEqual((texts(result), result['numbers']['longest_hold_s']), ([], longest), fade)

    def test_a_full_screen_graphic_is_never_a_hold_but_its_edges_are_changes(self):
        self.assertEqual(texts(report(overlays=[over('graphic', 0, 750)])), [])
        split = [over('screen', 0, 1200), over('graphic', 550, 100)]
        self.assertEqual(texts(report(overlays=split)), [])

    def test_a_full_screen_graphic_that_fades_or_scales_in_by_keyframes_is_still_no_hold(self):
        for keys in ({'opacity': [[0, 0.0], [.5, 1.0]]}, {'scale': [[0, 90], [.5, 100]]}):
            faded = lambda clips, _: clips['overlay:graphic0'].update(keyframes=keys)
            self.assertEqual(texts(report(overlays=[over('graphic', 0, 750)], change=faded)), [], keys)

    def test_cuts_under_a_screencast_that_has_faded_in_by_keyframes_are_hidden(self):
        faded = lambda clips, _: clips['overlay:screen0'].update(keyframes={'opacity': [[0, 0.0], [.5, 1.0]]})
        result = report(talking(*[150] * 6), [over('screen', 0, 900)], change=faded)
        self.assertEqual([text for _, text in texts(result)], ['30 s with no cut, zoom or highlight'])
        self.assertEqual(result['numbers']['full_face'], .001)

    def test_the_footage_beside_a_small_graphic_can_still_be_a_hold(self):
        layers = [over('screen', 0, 900), over('graphic', 60, 750)]
        self.assertEqual(texts(report(overlays=layers, side_graphics={'graphic'})), [hold(2, 25)])

    def test_hidden_clips_and_tracks_change_nothing(self):
        layers = [over('screen', 0, 750), over('graphic', 300, 10)]
        shown = report(overlays=layers)
        self.assertEqual(texts(shown), [(10, '10 frames on screen')])
        for change in (lambda clips, _: clips['overlay:graphic300'].update(visible=False),
                       lambda clips, _: clips['overlay:graphic300'].update(opacity=0.0),
                       lambda clips, _: clips['overlay:graphic300'].update(suppressed=True),
                       lambda _, tracks: tracks['v3'].update(visible=False)):
            self.assertEqual(texts(report(overlays=layers, change=change)), [hold(0, 25)])
        self.assertEqual(texts(report(talking(*[150] * 5), [over('screen', 0, 750, visible=False)])), [])

    def test_a_footage_change_under_a_see_through_clip_counts(self):
        self.assertEqual(texts(report(talking(*[150] * 5), [over('screen', 0, 750, opacity=.5)])), [])
        for look in (dict(keyframes={'opacity': [[5, 1.0], [6, .5]]}), dict(keyframes={'scale': [[5, 30]]}),
                     dict(motion=dict(offset_x=0, offset_y=0, scale=.3))):
            seen = report(talking(*[150] * 5), [over('screen', 0, 750)], change=lambda clips, _: clips['overlay:screen0'].update(look))
            self.assertEqual(seen['numbers']['longest_hold_s'], 5, look)

    def test_a_clip_moved_off_the_frame_hides_nothing(self):
        for look in (dict(motion=dict(offset_x=1920, offset_y=0, scale=1)), dict(keyframes={'position': [[0, 0, -1080]]})):
            away = report(talking(*[150] * 6), [over('screen', 0, 900)], change=lambda clips, _: clips['overlay:screen0'].update(look))
            self.assertEqual((texts(away), numbers_line(away['numbers'])), ([], 'Full face 100% · Longest hold 5 s'), look)
        half = lambda clips, _: clips['overlay:screen0'].update(motion=dict(offset_x=960, offset_y=0, scale=1))
        self.assertEqual(report(talking(*[150] * 6), [over('screen', 0, 900)], change=half)['numbers']['longest_hold_s'], 5)

    def test_a_clip_moved_a_little_still_hides_what_is_under_it(self):
        for motion in (dict(offset_x=20, offset_y=10, scale=1), dict(offset_x=350, offset_y=0, scale=1.4)):
            nudged = lambda clips, _: clips['overlay:screen0'].update(motion=motion)
            self.assertEqual(texts(report(talking(*[150] * 6), [over('screen', 0, 900)], change=nudged)), [hold(0, 30)], motion)

    def test_a_zoom_can_bring_a_moved_clip_back_into_the_frame(self):
        away = lambda clips, _: clips['overlay:screen60'].update(motion=dict(offset_x=1920, offset_y=0, scale=1))
        held = dict(ZOOM, rect=[.25, .25, .5, .5], in_s=0, out_s=14 / 30, stays_in=True)
        result = report(talking(300), [over('screen', 60, 14, held)], change=away)
        self.assertEqual(texts(result), [(2, '14 frames on screen')])
        self.assertEqual(result['numbers']['full_face'], round(286 / 300, 3))

    def test_a_tall_recording_hides_the_footage_beside_it_only_while_a_zoom_fills_the_frame(self):
        sentences = talking(*[150] * 6)
        longest = lambda *layers: report(sentences, layers)['numbers']['longest_hold_s']
        self.assertEqual(longest(over('laptop', 0, 900)), 30)
        self.assertEqual(longest(over('phone', 0, 900)), 5)
        self.assertEqual(longest(over('phone', 0, 900, dict(ZOOM, rect=[.1, .4, .8, .2], in_s=8, out_s=18))), 8)

    def test_two_holds_in_one_clip_have_their_own_keys_that_survive_a_move(self):
        layers = [over('screen', 0, 2100), over('graphic', 900, 300)]
        keys = [item['key'] for item in report(overlays=layers)['items']]
        self.assertEqual(len(set(keys)), 2)
        moved = [replace(clip, start_frame=clip.start_frame + 90) for clip in layers]
        self.assertEqual([item['key'] for item in report(talking(90), moved)['items']], keys)


class ShortClipTests(unittest.TestCase):
    def test_14_frames_are_listed_and_15_are_not(self):
        self.assertEqual(texts(report(talking(90, 14, 90))), [(3, '14 frames on screen')])
        self.assertEqual(texts(report(talking(90, 15, 90))), [])

    def test_only_the_frames_a_keyframed_clip_can_be_seen_on_count(self):
        def seen(points):
            keyed = lambda clips, _: clips['overlay:screen60'].update(keyframes={'opacity': points})
            return texts(report(talking(300), [over('screen', 60, 14)], change=keyed))
        self.assertEqual(seen([[0, 0.0], [.2, 0.0]]), [])
        self.assertEqual(seen([[0, 1.0]]), [(2, '14 frames on screen')])

    def test_a_click_lands_on_the_first_frame_and_not_the_one_before(self):
        self.assertEqual(texts(report(talking(91, 14, 90))), [(3.034, '14 frames on screen')])

    def test_a_flash_of_the_face_between_two_screencasts_is_listed(self):
        for gap, expected in ((14, [(5, '14 frames on screen')]), (15, [])):
            layers = [over('screen', 0, 150), over('screen', 150 + gap, 150, source=60)]
            self.assertEqual(texts(report(talking(300 + gap), layers)), expected)


class ChapterTests(unittest.TestCase):
    def found(self, *named, seconds=100):
        cuts = talking(*[150] * (seconds // 5))
        return texts(report(cuts, chapters=chapters(*named)))

    def test_a_closing_name_alone_says_nothing_but_more_words_do(self):
        for title in ('Conclusion', 'Takeaway', 'Wrap-up', 'The key takeaways', 'wrapping up', 'In conclusion:'):
            self.assertEqual(self.found((0, 'The results'), (50, title)), [(50, f'A chapter named “{title}”')])
        for title in ('Conclusion: buy the small one', 'Wrap the model in a loop', 'In the final', '結論'):
            self.assertEqual(self.found((0, 'The results'), (50, title)), [])

    def test_a_cut_without_a_results_chapter_is_listed(self):
        missing = [(0, 'No chapter name mentions results, scores, cost, a comparison or a verdict')]
        self.assertEqual(self.found((0, 'Hook'), (50, 'Setup')), missing)
        for title in ('Results', 'Final score', 'What it costs', 'Opus vs Sonnet', 'My verdict', 'A comparison'):
            self.assertEqual(self.found((0, 'Hook'), (50, title)), [], title)

    def test_a_first_results_chapter_after_75_percent_is_listed(self):
        self.assertEqual(self.found((0, 'Hook'), (75, 'Results')), [])
        self.assertEqual(self.found((0, 'Hook'), (76, 'Results')),
                         [(76, 'The first chapter about results starts 76% into the video')])
        self.assertEqual(self.found((0, 'Hook'), (30, 'Cost'), (90, 'Results')), [])

    def test_a_last_section_over_60_seconds_is_listed(self):
        self.assertEqual(self.found((0, 'Results'), (40, 'Next')), [])
        self.assertEqual(self.found((0, 'Results'), (39, 'Next')), [(39, 'The last section runs 61 s')])

    def test_a_hint_that_got_worse_has_a_new_key(self):
        def key(seconds, *named):
            return report(talking(*[150] * (seconds // 5)), chapters=chapters(*named))['items'][0]['key']
        self.assertNotEqual(key(105, (0, 'Results'), (40, 'Next')), key(240, (0, 'Results'), (40, 'Next')))
        self.assertNotEqual(key(100, (0, 'Hook'), (76, 'Results')), key(100, (0, 'Hook'), (98, 'Results')))
        self.assertEqual(key(105, (0, 'Results'), (40, 'Next')), key(105, (0, 'Results'), (40, 'After that')))

    def test_a_video_without_two_chapters_gets_no_chapter_hints(self):
        self.assertEqual(self.found(), [])
        self.assertEqual(self.found((0, 'Conclusion')), [])


class NumberTests(unittest.TestCase):
    def test_the_four_numbers(self):
        zoom = dict(ZOOM, in_s=2, out_s=7)
        numbers = report(talking(600), [over('screen', 300, 300, zoom)], insets=[(300, 450)])['numbers']
        self.assertEqual(numbers, dict(screencast_zoomed=.5, screencast_small_head=.5, full_face=.5, longest_hold_s=10))
        self.assertEqual(numbers_line(numbers), 'Zoomed 50% · Small head 50% · Full face 50% · Longest hold 10 s')

    def test_a_graphic_over_the_screencast_leaves_no_screencast_time_there(self):
        zoom = dict(ZOOM, in_s=4, out_s=9)
        layers = [over('screen', 0, 300, zoom), over('graphic', 150, 150)]
        self.assertEqual(report(overlays=layers)['numbers']['screencast_zoomed'], .2)

    def test_a_zoom_hidden_by_another_screencast_is_not_zoomed_time(self):
        layers = [over('screen', 0, 600, dict(ZOOM, in_s=5, out_s=15)), over('screen', 150, 300, clip_id='top', track_id='v3')]
        self.assertEqual(report(overlays=layers)['numbers']['screencast_zoomed'], 0)

    def test_a_zoom_made_with_keyframes_is_zoomed_time(self):
        keyed = lambda clips, _: clips['overlay:screen0'].update(keyframes={'scale': [[5, 100], [6, 150]]})
        self.assertEqual(report(overlays=[over('screen', 0, 600)], change=keyed)['numbers']['screencast_zoomed'], .748)

    def test_a_screencast_made_bigger_for_good_is_zoomed_time(self):
        bigger = lambda clips, _: clips['overlay:screen0'].update(motion=dict(offset_x=0, offset_y=0, scale=1.5))
        self.assertEqual(report(overlays=[over('screen', 0, 600)], change=bigger)['numbers']['screencast_zoomed'], 1)

    def test_a_face_behind_a_smaller_screencast_is_not_full_screen(self):
        small = lambda clips, _: clips['overlay:screen0'].update(motion=dict(offset_x=0, offset_y=0, scale=.9))
        self.assertEqual(report(talking(600), [over('screen', 0, 300)], change=small)['numbers']['full_face'], .5)
        self.assertEqual(report(talking(600), [over('graphic', 0, 300)], side_graphics={'graphic'})['numbers']['full_face'], 1)

    def test_an_intro_file_is_not_the_face(self):
        segments = talking(300, 300)
        segments[0].kind = 'external'
        self.assertEqual(report(segments)['numbers']['full_face'], .5)

    def test_a_cut_without_screencasts_shows_two_numbers(self):
        self.assertEqual(numbers_line(report(talking(300))['numbers']), 'Full face 100% · Longest hold 10 s')

    def test_an_empty_timeline_says_nothing(self):
        result = report()
        self.assertEqual((result['items'], numbers_line(result['numbers'])), ([], ''))


class ServerTests(unittest.TestCase):
    open = fixtures.BrollServerTests.open
    add = fixtures.BrollServerTests.add
    retakes = 1

    def setUp(self):
        fixtures.BrollServerTests.setUp(self)
        self.script.write_text('# Hook\nAlpha one. Alpha two.\n# Demo\nBravo one.\n# Conclusion\nCharlie one.')
        self.length = 8.0

    def asset(self, path, timebase=30):
        return replace(asset('x'), id=path.rsplit('/', 1)[-1].split('.')[0], path=str(path), filename=path.rsplit('/', 1)[-1],
                       is_external=True)

    def build(self, *args, **kwargs):
        st, base, spans, stats, forces = fixtures.BrollServerTests.build(self, *args, **kwargs)
        step = self.length + 1
        for i, segment in enumerate(base):
            segment.source_in_s, segment.source_out_s = i * step, i * step + self.length
        st.assets[0].duration_s = len(base) * step
        words = []
        for i, span in enumerate(st.spans * self.retakes):
            offset = 0
            for j, token in enumerate(span.text.split()):
                start = i * step + .2 + j * .4
                words.append(CorrectedWord(len(words), '1', span.span_id if i < len(base) else None, start, start + .3, token,
                                           offset, offset + len(token)))
                offset += len(token) + 1
        st.corrected = {'1': words}
        return st, base, spans, stats, forces

    def ready(self):
        self.open()
        self.server._align()

    def place(self, asset_id, track_id, start_frame, seconds, policy='screencast'):
        self.server.m_edits_apply({'op': dict(kind='timeline_edit', action='place', asset_id=asset_id, track_id=track_id,
                                              start_frame=start_frame, source_in_s=0, source_out_s=seconds, policy=policy)})

    def replace_script(self, text):
        atomic_write(self.root / 'project' / 'section-script.json', document('new.md', text))

    def found(self):
        reply = self.server.m_review_get({})
        return [(i['at_s'], i['text']) for i in reply['items'] if i['kind'] == 'cut-report'], reply

    def test_review_lists_the_hints_at_their_moment_and_follows_each_edit(self):
        self.ready()
        chapter_hints = [(0, 'No chapter name mentions results, scores, cost, a comparison or a verdict'),
                         (24.2, 'A chapter named “Conclusion”')]
        items, reply = self.found()
        self.assertEqual(items, chapter_hints)
        self.assertEqual(reply['cut_numbers'], 'Full face 100% · Longest hold 8 s')
        self.add()
        self.place('screen', 'v2', 60, 25)
        items, reply = self.found()
        self.assertIn(hold(2, 25), items)
        self.assertEqual(reply['cut_numbers'], 'Zoomed 0% · Small head 0% · Full face 22% · Longest hold 25 s')
        clip = next(c for c in self.server.m_timeline_get({})['track_layout']['clips']
                    if c['asset_id'] == 'screen' and c['kind'] == 'video')
        self.server.m_edits_apply({'op': dict(kind='timeline_edit', action='clip_effect_set', clip_id=clip['id'],
                                              effect=dict(ZOOM, in_s=12, out_s=16))})
        self.assertEqual(self.found()[0], chapter_hints)
        self.server._move_history(-1)
        self.assertIn(hold(2, 25), self.found()[0])

    def test_a_ticked_hint_stays_ticked_and_leaves_the_count(self):
        self.ready()
        reply = self.server.m_review_get({})
        item = next(i for i in reply['items'] if i['kind'] == 'cut-report')
        self.server.m_review_mark({'key': item['key']})
        after = self.server.m_review_get({})
        self.assertTrue(next(i for i in after['items'] if i['key'] == item['key'])['reviewed'])
        self.assertEqual(after['counts']['total'], reply['counts']['total'] - 1)

    def test_a_tick_outlives_a_new_heading_but_not_a_longer_last_section(self):
        self.length = 40.0
        self.ready()
        text = '# Cost\nAlpha one. Alpha two.\n# Conclusion\nBravo one. Charlie one.'
        self.replace_script(text)
        ticked = lambda: {i['text']: i['reviewed'] for i in self.server.m_review_get({})['items'] if i['kind'] == 'cut-report'}
        for item in self.server.m_review_get({})['items']:
            self.server.m_review_mark({'key': item['key']})
        hints = ['A chapter named “Conclusion”', 'The last section runs 80 s']
        self.assertEqual([ticked()[hint] for hint in hints], [True, True])
        self.replace_script(text.replace('# Cost', '# What it costs'))
        self.assertEqual([ticked()[hint] for hint in hints], [True, True])
        self.replace_script(text.replace(' Alpha two.', '').replace('Bravo', 'Alpha two. Bravo'))
        self.assertEqual((ticked()['A chapter named “Conclusion”'], ticked()['The last section runs 120 s']), (True, False))

    def test_the_small_head_time_reaches_the_report(self):
        self.ready()
        self.add()
        self.place('screen', 'v2', 60, 5)
        self.place('screen', 'v2', 300, 15)
        last = self.server._last
        next(c for c in last.layout['clips'] if c['start_frame'] == 300 and c['kind'] == 'video')['talking_head'] = True
        take = last.assets['1']
        _save_framing(str(self.root / 'project'), InsetFraming(take.sha256, 'ready', *display_size(take), CropRect(.3, .1, .2109375, .5)))
        with patch('graycut.broll_inset._source_error', return_value=None):
            self.assertEqual(self.server.m_cut_report({})['numbers']['screencast_small_head'], .75)

    def test_a_graphic_the_plan_puts_beside_the_footage_does_not_hide_a_hold(self):
        self.ready()
        self.add()
        self.add('01__Hook__SceneAlpha.mov', 'motion_graphics')
        self.place('screen', 'v2', 0, 30)
        self.place('01__Hook__SceneAlpha', 'v3', 60, 25, 'motion_graphics')
        self.assertNotIn(hold(2, 25), self.found()[0])
        for mode, beside in (('overlay', True), ('full', False)):
            (self.root / 'project' / DATA_FILE).write_text(json.dumps({'scenes': [dict(section='Hook', id='SceneAlpha', mode=mode)]}))
            self.assertEqual(hold(2, 25) in self.found()[0], beside, mode)

    def test_the_engine_method_returns_the_same_hints_and_the_raw_numbers(self):
        self.ready()
        result = self.server._methods['cut.report'][0]({})
        self.assertEqual([(i['at_s'], i['text']) for i in result['items']], self.found()[0])
        self.assertEqual(result['numbers']['longest_hold_s'], 8)

    def test_a_broken_section_script_keeps_the_rest_of_the_report(self):
        self.ready()
        (self.root / 'project' / 'section-script.json').write_text('broken')
        self.assertEqual(self.found(), ([], self.server.m_review_get({})))

    def test_a_tall_short_has_no_report(self):
        self.ready()
        self.server._is_tall = lambda: True
        self.assertEqual(self.server.m_cut_report({}), {'items': [], 'numbers': {}, 'line': ''})

    def test_a_12_minute_project_takes_under_a_fifth_of_a_second(self):
        self.length = 3.0
        self.script.write_text('\n'.join(f'# Part {i}\n' + ' '.join(f'Some words number {i} and {j}.' for j in range(20))
                                         for i in range(12)))
        self.ready()
        last = self.server._last
        last.assets['screen'] = replace(ASSETS['screen'])
        last.overlays = [replace(over('screen', start, 150, dict(ZOOM, in_s=1, out_s=4), dict(HIGHLIGHT, in_s=2, out_s=3)),
                                 talking_head=True) for start in range(0, 21600, 180)]
        self.assertEqual(self.server.m_timeline_get({})['track_layout']['clips'][-1]['kind'], 'audio')
        took = []
        for _ in range(3):
            began = time.process_time()
            result = self.server.m_cut_report({})
            took.append(time.process_time() - began)
        self.assertEqual(result['numbers']['longest_hold_s'], 3)
        self.assertLess(min(took), .2)

    def test_a_replaced_script_with_four_times_more_footage_than_cut_stays_fast_after_each_edit(self):
        self.length, self.retakes = 3.0, 4
        text = '\n'.join(f'# Part {i}\n' + ' '.join(f'Some words number {i} and {j}.' for j in range(20)) for i in range(12))
        self.script.write_text(text)
        self.ready()
        self.replace_script(text.replace('# Part 11', '# Conclusion'))
        for i in range(3):
            self.server.m_edits_apply({'kind': 'delete', 'seg_id': str(i)})
            began = time.process_time()
            found = texts(self.server.m_cut_report({}))
            self.assertLess(time.process_time() - began, .2)
            self.assertIn('A chapter named “Conclusion”', [text for _, text in found])

    def test_the_chapters_follow_an_edit_a_new_script_a_word_fix_and_a_new_take(self):
        self.ready()
        text = '# Hook\nAlpha one. Alpha two.\n# Conclusion\n'
        named = lambda: [at_s for at_s, text in self.found()[0] if text == 'A chapter named “Conclusion”']
        self.replace_script(text + 'Charlie one.')
        self.assertEqual(named(), [24.2])
        self.server.m_edits_apply({'kind': 'delete', 'seg_id': '0'})
        self.assertEqual(named(), [16.2])
        self.replace_script(text + 'Bravo one.')
        self.assertEqual(named(), [8.2])
        self.replace_script(text + 'Delta one.')
        self.assertEqual(named(), [])
        cue = next(c for c in self.server.m_transcript_get({})['cues'] if 'Charlie' in c['text'])
        self.server.m_transcript_correct({'id': cue['id'], 'text': 'Delta one.', 'revision': self.server._session.history.revision})
        self.assertEqual(named(), [16.2])
        self.server._move_history(-1)
        self.assertEqual(named(), [])
        self.script.write_text(self.script.read_text().replace('Charlie', 'Delta'))
        self.server._align()
        self.assertEqual(named(), [16.2])


if __name__ == '__main__':
    unittest.main()
