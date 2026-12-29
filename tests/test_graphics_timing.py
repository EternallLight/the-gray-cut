import unittest
import json
import xml.etree.ElementTree as ET
from pathlib import Path

from graycut.export_xmeml import write_xmeml
from graycut.server import serialize_timeline
from dataclasses import asdict, replace

from graycut.broll_timeline import OverlayClip
from graycut.motion_graphics import RenderedScene, scene_clips
from graycut.models import Asset, EditSegment
from graycut.tracks import default_layout
from graycut.visual_brief import brief_data, graphic_minimum, readable_plan, write_plan_files
from graycut.broll_run import BrollRun, GraphicsBudget, coverage_from_results, word_frames
from graycut.broll_sections import ScriptSection, SectionSlot
from graycut.cancel import CancelToken
from graycut.edits import EditHistory, save_history
import hashlib
import tempfile
from graycut.broll_media import MediaEntry


class GraphicsGapTests(unittest.TestCase):
    def setUp(self):
        self.asset = Asset('graphic', '/missing/graphic.mp4', 'graphic.mp4', 4, '30/1', '30/1',
                           30, 1920, 1080, 48000, 1, 'a' * 64, is_external=True)
        self.head = replace(self.asset, id='head', duration_s=20)
        self.assets = {'graphic': self.asset, 'head': self.head}
        self.before = OverlayClip('hand-before', 'head', 0, 2, 0, 60, 1)
        self.after = OverlayClip('hand-after', 'head', 0, 2, 186, 60, 1)
        self.scene = RenderedScene(self.asset.path, 1, 2.1, 4)

    def placed(self, overlays=(), segments=(), layout=None):
        return scene_clips([self.scene], {self.asset.path: self.asset}, 2, 30,
                           layout=layout or default_layout(segments, overlays, self.assets))[0]

    def test_three_frame_gaps_extend_only_the_new_graphic(self):
        before, after = replace(self.before), replace(self.after)
        clip = self.placed([self.before, self.after])
        self.assertEqual((clip.start_frame, clip.end_frame), (60, 186))
        self.assertEqual((self.before, self.after), (before, after))
        self.assertEqual((clip.source_in_s, clip.source_out_s), (0, 4))
        self.assertAlmostEqual(clip.speed, 120 / 126)

    def test_preview_and_xml_use_the_extended_edges(self):
        clip = self.placed([self.before, self.after])
        take = EditSegment('head', 0, 0, 12, 0, 0, 1.0, seg_id='take')
        wire = serialize_timeline([take], self.assets, overlays=[self.before, clip, self.after])
        graphic = next(item for item in wire['overlays'] if item['kind'] == 'motion_graphics')
        self.assertEqual((graphic['timeline_start']['num'], graphic['duration']['num']), (60, 126))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'cut.xml'
            write_xmeml([take], self.assets, {}, str(path), overlays=[self.before, clip, self.after])
            item = ET.parse(path).find('./sequence/media/video/track[last()]/clipitem')
            self.assertEqual((item.findtext('start'), item.findtext('end')), ('60', '186'))

    def test_ai_screencasts_use_spare_frames_before_graphic_stretch(self):
        before = replace(self.before, run_id='auto', source_in_s=1, source_out_s=3, speed=1)
        after = replace(self.after, run_id='auto', source_in_s=1, source_out_s=3, speed=1)
        clips = scene_clips([self.scene], {self.asset.path: self.asset}, 2, 30,
                            layout=default_layout([], [before, after], self.assets),
                            screencasts=[before, after], assets=self.assets)
        self.assertEqual((clips[0].start_frame, clips[0].end_frame, clips[0].speed), (63, 183, 1))
        extensions = {clip.clip_id: clip for clip in clips[1:]}
        self.assertEqual((extensions[before.clip_id].end_frame, extensions[before.clip_id].source_out_s), (63, 3.1))
        self.assertEqual((extensions[after.clip_id].start_frame, extensions[after.clip_id].source_in_s), (183, .9))
        self.assertEqual((before.end_frame, after.start_frame), (60, 186))
        wire = serialize_timeline([], self.assets, overlays=clips)
        self.assertEqual(sorted((item['timeline_start']['num'], item['duration']['num']) for item in wire['overlays']),
                         [(0, 63), (63, 120), (183, 63)])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'extended.xml'
            write_xmeml([], self.assets, {}, str(path), overlays=clips)
            intervals = [(int(item.findtext('start')), int(item.findtext('end')))
                         for item in ET.parse(path).findall('./sequence/media/video/track/clipitem')]
            self.assertEqual(sorted(intervals), [(0, 63), (63, 183), (183, 246)])

    def test_a_nearer_take_cut_does_not_hide_an_extendable_screencast(self):
        before = replace(self.before, run_id='auto', source_in_s=1, source_out_s=3)
        take = EditSegment('head', 0, 0, 62 / 30, 0, 0, 1, seg_id='take')
        clips = scene_clips([self.scene], {self.asset.path: self.asset}, 2, 30,
                            layout=default_layout([take], [before], self.assets),
                            screencasts=[before], assets=self.assets)
        self.assertEqual((clips[0].start_frame, clips[0].speed), (63, 1))
        self.assertEqual(clips[1].end_frame, 63)

    def test_ai_screencast_extension_keeps_its_existing_speed(self):
        before = replace(self.before, run_id='auto', start_frame=30, duration_frames=30,
                         source_in_s=1, source_out_s=3, speed=2)
        clips = scene_clips([self.scene], {self.asset.path: self.asset}, 2, 30,
                            layout=default_layout([], [before], self.assets), screencasts=[before], assets=self.assets)
        self.assertEqual((clips[0].start_frame, clips[0].speed), (63, 1))
        self.assertEqual((clips[1].duration_frames, clips[1].source_out_s, clips[1].speed), (33, 3.2, 2))

    def test_v1_and_locked_screencasts_are_not_extended(self):
        for lane in ('v1', 'v2'):
            before = replace(self.before, run_id='auto', source_in_s=1, source_out_s=3, track_id=lane)
            layout = default_layout([], [before], self.assets)
            if lane == 'v2':
                next(track for track in layout['tracks'] if track['id'] == lane)['locked'] = True
            clips = scene_clips([self.scene], {self.asset.path: self.asset}, 2, 30,
                                layout=layout, screencasts=[before], assets=self.assets)
            self.assertEqual([(clip.start_frame, clip.end_frame) for clip in clips], [(60, 183)])

    def test_missing_source_handles_falls_back_to_the_graphic(self):
        before = replace(self.before, run_id='auto', source_in_s=18, source_out_s=20)
        after = replace(self.after, run_id='auto')
        clips = scene_clips([self.scene], {self.asset.path: self.asset}, 2, 30,
                            layout=default_layout([], [before, after], self.assets),
                            screencasts=[before, after], assets=self.assets)
        self.assertEqual([(clip.start_frame, clip.end_frame) for clip in clips], [(60, 186)])

    def test_small_graphic_fallback_keeps_sound_in_preview_and_xml(self):
        clip = self.placed([self.before])
        layout = default_layout([], [clip], self.assets)
        sound = next(item for item in layout['clips'] if item['kind'] == 'audio')
        self.assertFalse(sound['suppressed'])
        self.assertEqual(sound['speed'], clip.speed)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'sound.xml'
            write_xmeml([], self.assets, {}, str(path), overlays=[clip])
            sound = ET.parse(path).find('.//clipitem[@id="mg-audio-1"]')
            self.assertIsNotNone(sound)
            self.assertEqual((sound.findtext('start'), sound.findtext('end')), ('60', '183'))
            self.assertEqual(sound.findtext('filter/effect/mediatype'), 'audio')
            self.assertAlmostEqual(float(sound.findtext('filter/effect/parameter[parameterid="speed"]/value')),
                                   clip.speed * 100)

    def test_five_percent_and_larger_fallbacks_keep_the_existing_mute_rule(self):
        clip = self.placed([self.before, self.after])
        self.assertEqual(clip.duration_frames, 126)
        self.assertTrue(next(item for item in default_layout([], [clip], self.assets)['clips']
                             if item['kind'] == 'audio')['suppressed'])
        short = replace(clip, source_out_s=20 / 30, duration_frames=21, speed=20 / 21)
        self.assertTrue(next(item for item in default_layout([], [short], self.assets)['clips']
                             if item['kind'] == 'audio')['suppressed'])

    def test_twelve_frame_gap_stays(self):
        self.scene = replace(self.scene, start_s=2.4)
        clip = self.placed([self.before])
        self.assertEqual(clip.start_frame, 72)

    def test_nearby_take_cut_closes_the_gap(self):
        take = EditSegment('head', 0, 0, 2, 0, 0, 1.0, seg_id='take')
        clip = self.placed(segments=[take])
        self.assertEqual(clip.start_frame, 60)

    def test_covered_or_hidden_edges_do_not_snap(self):
        covering = replace(self.before, clip_id='cover', start_frame=60, duration_frames=12, source_out_s=.4)
        self.assertEqual(self.placed([self.before, covering]).start_frame, 63)
        layout = default_layout([], [self.before], self.assets)
        next(track for track in layout['tracks'] if track['id'] == 'v2')['visible'] = False
        self.assertEqual(self.placed(layout=layout).start_frame, 63)

    def test_neighbouring_new_graphics_close_only_small_gaps(self):
        other = RenderedScene(self.asset.path, 3, 6.2, 4)
        clips = scene_clips([self.scene, other], {self.asset.path: self.asset}, 2, 30,
                            layout=default_layout([], [], self.assets))
        self.assertEqual(clips[0].end_frame, clips[1].start_frame)


class GraphicsImportFollowupTests(unittest.TestCase):
    def test_import_extends_only_untouched_ai_screencasts_and_undo_replays(self):
        from test_motion_graphics import aligned_server, render
        for manual in ('none', 'tracks', 'auto-moved', 'props', 'layout', 'batch', 'placed', 'audio-under', 'audio-limit'):
            with self.subTest(manual=manual), tempfile.TemporaryDirectory() as folder, aligned_server() as server:
                expected_start = 63 if manual in ('none', 'tracks', 'auto-moved') else 60
                expected_end = 186 if manual == 'audio-limit' else 183
                colliding_audio = manual in ('audio-under', 'audio-limit')
                folder = Path(folder)
                screen = render(folder, 'screen.mp4', 1200, False)
                server.m_media_add({'paths': [str(screen)], 'role': 'screencast'})
                asset = next(entry.asset for entry in server._last.media.values())
                before = OverlayClip('auto-before', asset.id, 1, 3, 3 if manual == 'auto-moved' else 0,
                                     60, 1, 'section:0', 'auto')
                after = OverlayClip('auto-after', asset.id, 1, 2, 186, 30, 1, 'section:0', 'auto')
                history = server._session.history
                operation = {'kind': 'broll_replace', 'run_id': 'auto', 'section_ids': ['section:0'],
                                      'clips': [asdict(before), asdict(after)],
                                      'results': [{'section_id': 'section:0', 'clips': [asdict(before), asdict(after)]}]}
                result_path = Path(server._session.project) / 'broll/runs/auto/result.json'
                result_path.parent.mkdir(parents=True)
                result_path.write_text(json.dumps(operation))
                server._session.history = history.append(operation)
                save_history(server._session.project, server._session.history, history.revision)
                server._reapply()
                if manual in ('tracks', 'auto-moved'):
                    server.m_edits_apply({'kind': 'timeline_edit', 'action': 'track_settings',
                                          'track_id': 'v2', 'name': 'Screens'})
                elif manual == 'props':
                    server.m_edits_apply({'kind': 'overlay_props', 'clip_id': before.clip_id, 'talking_head': False})
                elif manual == 'layout':
                    server.m_edits_apply({'kind': 'timeline_edit', 'action': 'clip_opacity', 'clip_id': 'overlay:auto-before',
                                          'video_fade_in_frames': 3})
                elif manual == 'batch':
                    server.m_edits_apply({'kind': 'group', 'ops': [
                        {'kind': 'timeline_edit', 'action': 'batch', 'steps': [
                            {'action': 'clip_opacity', 'clip_id': 'overlay:auto-before', 'video_fade_in_frames': 3}]}]})
                elif manual == 'placed':
                    server.m_edits_apply({'kind': 'overlay_delete', 'clip_id': before.clip_id})
                    server.m_edits_apply({'kind': 'overlay_place', 'clip': asdict(before)})
                elif colliding_audio:
                    audio_out = 5 + (expected_end - 60) / 30
                    server.m_edits_apply(dict(kind='timeline_edit', action='place', asset_id=asset.id,
                                              track_id='a3', start_frame=60, source_in_s=5, source_out_s=audio_out))
                if manual == 'auto-moved':
                    from test_screencast_update import update
                    history = server._session.history
                    moved = update(moves=[dict(clip_id=identity, start_frame=0, duration_frames=60,
                                               source_in_s=1, source_out_s=3)
                                          for identity in ('overlay:auto-before', 'audio:overlay:auto-before')])
                    result_path = Path(server._session.project) / 'broll/runs/new/result.json'
                    result_path.parent.mkdir(parents=True)
                    result_path.write_text(json.dumps(moved))
                    server._session.history = history.append(moved)
                    save_history(server._session.project, server._session.history, history.revision)
                    server._reapply()
                original = list(server._last.overlays)

                def hand_audio():
                    return [(c['start_frame'], c['duration_frames'], c['source_in_s'], c['source_out_s'])
                            for c in (server._last.layout or {'clips': []})['clips']
                            if c['kind'] == 'audio' and c['origin_kind'] == 'placed']

                original_audio = hand_audio()
                if colliding_audio:
                    self.assertEqual(original_audio, [(60, expected_end - 60, 5, audio_out)])
                renders = folder / 'renders'
                renders.mkdir()
                render(renders, '001__gap.mov', 126, False)
                render(renders, '002__Demo__Diagram.mov', 240, False)
                result = server.m_motion_graphics_import({'folder': str(renders)})
                self.assertEqual(result['motion_graphics']['placed'], 1)
                self.assertEqual(hand_audio(), original_audio)
                overlays = {clip.clip_id: clip for clip in server._last.overlays}
                graphic = next(clip for clip in overlays.values() if clip.kind == 'motion_graphics')
                self.assertEqual((graphic.start_frame, graphic.end_frame), (expected_start, expected_end))
                self.assertEqual((overlays[before.clip_id].end_frame, overlays[after.clip_id].start_frame),
                                 (expected_start, expected_end))
                if colliding_audio:
                    [sound] = [c for c in server._last.layout['clips']
                               if c['kind'] == 'audio' and c['origin_id'] == graphic.clip_id]
                    self.assertEqual(sound['suppressed'], manual == 'audio-limit')
                extended = list(server._last.overlays)
                server._move_history(-1)
                self.assertEqual(server._last.overlays, original)
                server._move_history(1)
                self.assertEqual(server._last.overlays, extended)
                self.assertEqual(hand_audio(), original_audio)
                server.m_motion_graphics_import({'folder': str(renders)})
                self.assertEqual(hand_audio(), original_audio)
                self.assertEqual([(clip.clip_id, clip.start_frame, clip.end_frame) for clip in server._last.overlays
                                  if clip.kind == 'screencast'],
                                 [(clip.clip_id, clip.start_frame, clip.end_frame) for clip in extended
                                  if clip.kind == 'screencast'])


class GraphicsReadingTests(unittest.TestCase):
    script = b'# Demo\n\nThrough a local proxy. Then open the browser. Check the server.\n# End\nKeep watching.\n'
    times = {0: (0, 1.8), 1: (2, 4.2), 2: (4.4, 7), 3: (8, 20)}

    def plan(self, idea='My computer → Browser → Local proxy → Dev server', span=0):
        return {'schema_version': 1, 'script_sha256': hashlib.sha256(self.script).hexdigest(),
                'passages': [{'span_id': span, 'verdict': 'motion_graphics', 'reason': 'diagram',
                              'mode': 'full', 'idea': idea},
                             *({'span_id': i, 'verdict': 'talking_head', 'reason': 'narration'}
                               for i in self.times if i != span)]}

    def data(self, **kwargs):
        words = [dict(span_id=i, start_ms=a * 1000, end_ms=b * 1000, text=str(i))
                 for i, (a, b) in self.times.items()]
        return brief_data(self.script, self.plan(**kwargs), words)

    def test_short_sentence_reserves_following_sentences(self):
        data = self.data()
        self.assertEqual(data['scenes'][0]['at'], [0, 1])
        self.assertGreaterEqual(data['words'][1][1] - data['words'][0][0], 4)

    def test_recording_keeps_both_planned_scenes_when_the_first_read_is_short(self):
        script = self.script.replace(b'Through a local proxy. Then open the browser.',
                                     b'Through a local proxy to reach the app we use every day. '
                                     b'Then open the browser to see what the app sends back to us.')
        plan = self.plan()
        plan['script_sha256'] = hashlib.sha256(script).hexdigest()
        plan['passages'][1] = {**plan['passages'][0], 'span_id': 1, 'idea': 'Another diagram'}
        estimated = brief_data(script, plan)
        words = [dict(span_id=i, start_ms=a * 1000, end_ms=b * 1000, text=str(i))
                 for i, (a, b) in self.times.items()]
        recorded = brief_data(script, plan, words)
        self.assertEqual([scene['id'] for scene in recorded['scenes']],
                         [scene['id'] for scene in estimated['scenes']])
        self.assertEqual([scene['at'] for scene in recorded['scenes']], [[0, 0], [1, 2]])

    def test_one_planned_interval_can_cover_two_sentences_without_gaining_a_scene(self):
        idea = dict(reason='Diagram', mode='full', idea='Flow diagram')
        draft = {'graphics': [dict(start_frame=0, end_frame=126, **idea),
                              dict(start_frame=132, end_frame=210, **idea)]}
        words = [dict(span_id=i, start_ms=a * 1000, end_ms=b * 1000, text=str(i))
                 for i, (a, b) in self.times.items()]
        plan = coverage_from_results([{'draft': draft}], word_frames(words), hashlib.sha256(self.script).hexdigest())
        self.assertEqual([scene['at'] for scene in brief_data(self.script, plan, words)['scenes']], [[0, 1], [2, 2]])

    def test_busy_graphic_gets_six_seconds(self):
        self.assertEqual(self.data(idea='Five labelled boxes: Computer, Browser, Proxy, Server, Agent')
                         ['scenes'][0]['at'], [0, 2])

    def test_label_counts_and_four_part_diagram(self):
        for idea in ('Five labelled boxes', '6 rows', 'A row of 5 icons: Git, npm, Docker, Node, Python',
                     'A → B → C → D → E', 'A -> B -> C -> D -> E', 'Labels: "A" "B" "C" "D" "E"'):
            self.assertEqual(graphic_minimum(idea), 6, idea)
        self.assertEqual(graphic_minimum('My computer → Browser → Local proxy → Dev server'), 4)

    def test_punctuation_in_a_single_title_card_does_not_extend_the_hold(self):
        ideas = (
            "A single title card: the tool's name, large, centered, with a soft glow, then it fades out.",
            'One title card; big type; dark background; soft glow; slow fade.',
            'One title card\nLarge type\nCentered\nWith a soft glow\nThen fade it out.',
        )
        for idea in ideas:
            with self.subTest(idea=idea):
                self.assertEqual(self.data(idea=idea)['scenes'][0]['at'], [0, 1])

    def test_reservation_is_stable_and_cannot_cross_another_planned_scene(self):
        from graycut.broll_sections import parse_sections
        from graycut.script_norm import normalize_script
        plan = self.plan()
        plan['passages'][1] = {**plan['passages'][0], 'span_id': 1, 'idea': 'Another diagram'}
        plan['passages'][0]['end_span_id'] = 2
        sections = parse_sections(self.script.decode(), normalize_script(self.script.decode())[0])
        result = readable_plan({p['span_id']: p for p in plan['passages']}, self.times, sections)
        self.assertNotIn('end_span_id', result[0])
        self.assertEqual(result[2]['scene_span_id'], 1)
        self.assertEqual(readable_plan(result, self.times, sections), result)
        data = brief_data(self.script, plan, [dict(span_id=i, start_ms=a*1000, end_ms=b*1000, text=str(i))
                                              for i, (a, b) in self.times.items()])
        self.assertEqual([scene['at'] for scene in data['scenes']], [[0, 0], [1, 2]])

    def test_section_end_limits_the_hold(self):
        self.assertEqual(self.data(span=2)['scenes'][0]['at'], [2, 2])

    def test_an_unrelated_split_sentence_does_not_shorten_the_hold(self):
        rows = [(0, 0, 1.8), (1, 2, 4.2), (2, 4.4, 5), (None, 5.1, 5.5),
                (2, 5.6, 7), (3, 8, 20)]
        words = [dict(span_id=i, start_ms=a*1000, end_ms=b*1000, text=str(i)) for i, a, b in rows]
        data = brief_data(self.script, self.plan(), words)
        self.assertEqual(data['scenes'][0]['at'], [0, 1])
        self.assertEqual(data['split'], [])
        split = brief_data(self.script, self.plan(span=2), words)
        self.assertEqual(split['scenes'][0]['at'], [2, 2])
        self.assertEqual(len(split['split']), 1)

    def test_planner_counts_stretched_time_and_removes_competing_visuals(self):
        section = ScriptSection('section:0', 'Demo', 0, [0, 1, 2])
        slots = [SectionSlot(section.id, round(a * 30), round(b * 30), str(i))
                 for i, (a, b) in self.times.items() if i < 3]
        words = [dict(span_id=i, start_ms=a * 1000, end_ms=b * 1000, text=str(i))
                 for i, (a, b) in self.times.items() if i < 3]
        with tempfile.TemporaryDirectory() as project:
            run = BrollRun(project, [section], slots, {}, [], EditHistory(), {}, CancelToken(),
                           lambda event: None, sequence=(1920, 1080), words=words, plan=True,
                           budget=GraphicsBudget(.3, self.times, 0))
            session = run.sessions[section.id]
            draft = {'matches': [], 'excluded': [],
                     'graphics': [dict(start_frame=0, end_frame=54, reason='diagram', mode='full',
                                       idea='Four boxes')],
                     'unmatched': [dict(start_frame=60, end_frame=126, reason='next'),
                                   dict(start_frame=132, end_frame=210, reason='last')]}
            reply = run.call_tool(session, 'section_draft', draft)
            self.assertTrue(reply['valid'], reply)
            self.assertEqual(reply['graphics']['this_section_s'], 4.2)
            run.budget = GraphicsBudget(.3, {**self.times, 3: (8, 9)}, 0)
            reply = run.call_tool(session, 'section_draft', draft)
            self.assertFalse(reply['valid'], reply)
            self.assertIn('4.2', reply['errors'][0]['error'])
            asset = Asset('screen', '/missing/screen.mp4', 'screen.mp4', 20, '30/1', '30/1',
                          30, 1920, 1080, 48000, 1, 'b' * 64, is_external=True)
            run.assets['screen'] = asset
            run.media['screen'] = MediaEntry('screen', 'screencast', asset)
            run.statuses, run.maps = {'screen': {'readiness': 'no_audio'}}, {'screen': []}
            session.coverage = [('screen', 0, 10)]
            session.draft = {**draft, 'unmatched': [], 'matches': [
                dict(start_frame=60, end_frame=126, reason='browser', asset_id='screen', source_in_s=0, source_out_s=2.2),
                dict(start_frame=132, end_frame=210, reason='server', asset_id='screen', source_in_s=3, source_out_s=5.6)]}
            result = run.validate([session])
            self.assertTrue(result['valid'], result)
            self.assertEqual([(c['start_frame'], c['duration_frames']) for c in result['results'][0]['clips']],
                             [(132, 78)])

    def test_recorded_hold_over_the_cap_warns_and_writes_the_brief(self):
        script = self.script.replace(b'Keep watching.', b' '.join([b'Keep watching the whole demonstration.'] * 10))
        plan = self.plan()
        plan['script_sha256'] = hashlib.sha256(script).hexdigest()
        words = [dict(span_id=i, start_ms=a*1000, end_ms=b*1000, text=str(i))
                 for i, (a, b) in self.times.items()]
        with tempfile.TemporaryDirectory() as project:
            result = write_plan_files(project, script, plan, words)
            self.assertEqual(result['graphics']['seconds'], 4.2)
            self.assertNotIn('warning', result)
            shorter = [*words[:3], {**words[3], 'end_ms': 9000}]
            result = write_plan_files(project, script, plan, shorter)
            self.assertEqual(result['graphics'], {'seconds': 4.2, 'narration_s': 7.6, 'cap': 0.3})
            self.assertEqual(result['warning'], 'Graphics cover 55.3% of the recorded narration, over the 30% cap.')
            data = json.loads(Path(result['json_path']).read_text())
            self.assertEqual(data['words'][-1], [8.0, 9.0, '3'])
            self.assertEqual(data['scenes'][0]['at'], [0, 1])
            self.assertTrue(Path(result['path']).is_file())
            self.assertTrue(Path(result['record']['path']).is_file())
            unmatched = [*shorter[:3], dict(span_id=None, start_ms=7200, end_ms=7300, text='um'),
                         shorter[3], dict(span_id=None, start_ms=40000, end_ms=40100, text='um')]
            result = write_plan_files(project, script, plan, unmatched)
            self.assertEqual(result['graphics']['narration_s'], 7.8)
            self.assertEqual(result['warning'], 'Graphics cover 53.8% of the recorded narration, over the 30% cap.')



if __name__ == '__main__':
    unittest.main()
