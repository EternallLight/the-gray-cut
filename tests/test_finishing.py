import copy
import json
import math
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from broll_fixtures import tiny_media
from test_caption_clip_xml import prores_clip
from test_sequence_server import Fixture
import test_tracks

from graycut.broll_inset import InsetAppearance, card_box
from graycut.broll_timeline import OverlayClip
from graycut.export_tracks import write_tracks
from graycut.export_xmeml import write_xmeml
from graycut.finishing import Finishing, Kit, graphics_modes, load_kit
from graycut.ingest import external_asset
from graycut.models import EditSegment, Sentence
from graycut.server import INVALID_PARAMS, RpcError
from graycut.tracks import default_layout

GOLDEN = Path(__file__).parent / 'fixtures' / 'finishing-golden.xml'
NESTS = [range(0, 1), range(1, 2), range(2, 3)]
CROP = dict(x=.2, y=.1, width=.6, height=.8)
OVERLAYS = [OverlayClip('screen', 'screen', 0, 1, 15, 30, 1),
            OverlayClip('graphic', 'graphic', 0, 1, 45, 30, 1, talking_head=False, kind='motion_graphics')]
LOOK = {'lut': '/looks/grade.cube', 'intensity': 70.0, 'key': 0x35702F, 'left': 17.0, 'right': 25.0, 'blur': 20.0,
        'background': '/looks/office.png'}
BUMPER_NESTS = [range(0, 1), range(2, 3), range(3, 4)]
SCALE = "filter/effect[effectid='basic']/parameter[parameterid='scale']"


def names(sequence, kind):
    return [lane.findtext('name') for lane in sequence.findall(f'./media/{kind}/track')]


def media(folder, name, kind, **options):
    return replace(external_asset(tiny_media(folder, name, **options)), id=kind)


def golden_fixture(folder):
    take = replace(media(folder, 'take.mp4', 'take', channels=2), is_external=False)
    assets = {a.id: a for a in (take, media(folder, 'screen.mp4', 'screen', audio=False),
                                media(folder, '001__demo__chart.mp4', 'graphic', channels=2))}
    segments = [EditSegment('take', i, i, i + 1, 0, 0, 1, seg_id=f's{i}', kind='speech') for i in range(3)]
    return default_layout(segments, OVERLAYS, assets), segments, assets


def bumper_fixture(folder):
    _, segments, assets = golden_fixture(folder)
    assets['intro'] = media(folder, 'intro.mp4', 'intro', channels=2)
    segments.insert(1, EditSegment('intro', None, 0, 1, 0, 0, 1, seg_id='intro:1', kind='external'))
    return default_layout(segments, OVERLAYS, assets), segments, assets


def export(folder, layout, segments, assets, nests=NESTS, **options):
    path = Path(folder) / 'Golden.xml'
    write_tracks(layout, segments, assets, path, nests=nests, name='Golden', **options)
    return path.read_text(encoding='utf-8').replace(Path(folder).resolve().as_uri(), 'file:///MEDIA')


def span(start, end):
    return {'start_frame': start, 'end_frame': end, 'start_s': round(start / 30, 3), 'end_s': round(end / 30, 3)}


def sound(folder, name, seconds, channels=2):
    path = Path(folder) / name
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', f'sine=frequency=220:sample_rate=48000:duration={seconds}',
                    '-ac', str(channels), str(path)], check=True)
    return str(path)


def lane(sequence, kind, name):
    return next(track for track in sequence.findall(f'./media/{kind}/track') if track.findtext('name') == name)


def timing(track):
    return [tuple(int(clip.findtext(key)) for key in ('start', 'end', 'in', 'out')) for clip in track.findall('clipitem')]


def scale_keys(clip):
    return [(int(key.findtext('when')), float(key.findtext('value'))) for key in clip.findall(SCALE + '/keyframe')]


def levels(track):
    return [float(clip.findtext("filter/effect[effectid='audiolevels']/parameter/value")) for clip in track.findall('clipitem')]


def decibels(clip):
    return [(int(key.findtext('when')), round(20 * math.log10(gain), 2) if (gain := float(key.findtext('value'))) else None)
            for key in clip.findall("filter/effect[effectid='audiolevels']/parameter/keyframe")]


def switched_off(sequence):
    return [('sound' if clip.get('premiereChannelType') else 'picture', clip.findtext('name'))
            for clip in sequence.iter('clipitem') if clip.findtext('enabled') == 'FALSE']


class FinishingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.layout, self.segments, self.assets = golden_fixture(self.folder)

    def export(self, **options):
        return export(self.folder, self.layout, self.segments, self.assets, **options)

    def manifest(self):
        return json.loads((self.folder / 'Golden finishing.json').read_text(encoding='utf-8'))

    def finish(self, kit, **options):
        path = self.folder / 'kit.json'
        path.write_text(json.dumps(kit), encoding='utf-8')
        layout, segments, assets = bumper_fixture(self.folder)
        loaded, skipped = load_kit(path)
        return ET.fromstring(export(self.folder, layout, segments, assets, BUMPER_NESTS, finishing=Finishing(
            kit=loaded, kit_path=str(path), skipped=skipped, intro_assets=frozenset({'intro'})), **options).encode())

    def test_load_kit_reads_a_flat_object_and_refuses_bad_kits(self):
        tiny_media(self.folder, 'wash.mp4', audio=False)
        path = self.folder / 'kit.json'
        path.write_text(json.dumps({'section_wash': 'wash.mp4', 'whoosh_db': -6, 'presets': {'inset_border': 'Card Stroke'}}))
        self.assertEqual(load_kit(path), (Kit(section_wash=str(self.folder / 'wash.mp4'), whoosh_db=-6,
                                              presets={'inset_border': 'Card Stroke'}), {}))
        for text, message in (('{', 'readable JSON'), ('[]', 'JSON object'), ('{"wash": 1}', 'unknown key'),
                              ('{"outro_music": 3}', 'file path'), ('{"outro_under_speech_db": 13}', 'between -60 and 12'),
                              ('{"wash_before_frames": -1}', 'negative'), ('{"wash_before_frames": 2.5}', 'whole number'),
                              ('{"whoosh_db": 13}', 'between -60 and 12'), ('{"intro_purr_db": -61}', 'between -60 and 12'),
                              ('{"end_hold_s": NaN}', 'finite'), ('{"end_hold_s": true}', 'finite'),
                              ('{"presets": {"narration": 3}}', 'presets')):
            with self.subTest(kit=text):
                path.write_text(text)
                with self.assertRaisesRegex(ValueError, message):
                    load_kit(path)
        with self.assertRaisesRegex(ValueError, 'readable JSON'):
            load_kit(self.folder / 'none.json')

    def test_load_kit_accepts_a_path_from_the_home_folder(self):
        tiny_media(self.folder, 'wash.mp4', audio=False)
        (self.folder / 'kit.json').write_text(json.dumps({'section_wash': 'wash.mp4'}))
        with patch.dict('os.environ', {'HOME': str(self.folder)}):
            self.assertEqual(load_kit('~/kit.json'), (Kit(section_wash=str(self.folder / 'wash.mp4')), {}))

    def test_load_kit_leaves_out_missing_files(self):
        tiny_media(self.folder, 'wash.mp4', audio=False)
        path = self.folder / 'kit.json'
        path.write_text(json.dumps({'section_wash': 'wash.mp4', 'outro_music': 'missing.mp3', 'intro_purr': None}))
        self.assertEqual(load_kit(path), (Kit(section_wash=str(self.folder / 'wash.mp4')),
                                          {'outro_music': str(self.folder / 'missing.mp3')}))

    def test_kit_opens_with_a_plate_a_whoosh_and_a_zoom_on_the_first_clip(self):
        tiny_media(self.folder, 'plate.mp4', audio=False)
        sound(self.folder, 'open.wav', 1)
        main = self.finish(dict(opening_plate='plate.mp4', opening_whoosh='open.wav')).find('sequence')
        self.assertEqual(timing(lane(main, 'video', 'Transitions')), [(0, 90, 0, 90)])
        whoosh = lane(main, 'audio', 'Whooshes')
        self.assertEqual(timing(whoosh), [(0, 30, 0, 30)])
        self.assertEqual([round(level, 3) for level in levels(whoosh)], [0.316])
        keyed = [clip for clip in main.iter('clipitem') if clip.find(SCALE + '/keyframe') is not None]
        self.assertEqual([clip.get('id') for clip in keyed], ['nest-video-1'])
        self.assertEqual(scale_keys(keyed[0]), [(0, 800.0), (13, 100.0)])

    def test_the_opening_zoom_reuses_basic_motion_and_leaves_keyed_scale_alone(self):
        layout = default_layout([], [OverlayClip('opening', 'screen', 0, 1, 0, 30, 1, track_id='v1')], self.assets)
        for change, keys in ((dict(motion=dict(scale=1.5, offset_x=0, offset_y=0)), [(0, 1200.0), (13, 150.0)]),
                             (dict(keyframes={'scale': [[0, 120], [1, 150]]}), None)):
            with self.subTest(change=change):
                changed = copy.deepcopy(layout)
                changed['clips'][0].update(change)
                first = lambda **options: ET.fromstring(export(self.folder, changed, [], self.assets, [], **options).encode()).find(
                    'sequence/media/video/track/clipitem')
                plain, finished = first(), first(finishing=Finishing(kit=Kit()))
                motion = finished.findall("filter/effect[effectid='basic']")
                self.assertEqual(len(motion), 1)
                if keys is None:
                    self.assertEqual(ET.tostring(motion[0]), ET.tostring(plain.find("filter/effect[effectid='basic']")))
                else:
                    self.assertEqual(scale_keys(finished), keys)
                    self.assertEqual(finished.findtext(SCALE + '/valuemax'), '10000')

    def test_kit_scores_the_bumper_and_holds_the_end(self):
        tiny_media(self.folder, 'wash.mp4', audio=False)
        for name, seconds, channels in (('whoosh.wav', 1, 2), ('music.wav', 2, 2), ('purr.wav', 2, 1), ('outro.wav', 5, 2)):
            sound(self.folder, name, seconds, channels)
        root = self.finish(dict(section_wash='wash.mp4', section_whoosh='whoosh.wav', intro_music='music.wav',
                                intro_purr='purr.wav', outro_music='outro.wav', purr_after_frames=10,
                                outro_before_frames=60, end_hold_s=1),
                           insets=[InsetAppearance('head', 0, 30)], inset_crops={'take': CROP},
                           captions=prores_clip(self.folder, 32, 32, 120))
        main = root.find("project/children/sequence[@id='sequence-main']")
        self.assertEqual(names(main, 'video')[-4:], ['Talking head inset (spare)', 'Talking head inset', 'Transitions', 'Captions'])
        self.assertEqual(names(main, 'audio'), ['Narration', 'Graphics sound', 'Source audio', 'Whooshes', 'Intro music',
                                                'Intro purr', 'Outro music'])
        music, purr, outro = (lane(main, 'audio', name) for name in ('Intro music', 'Intro purr', 'Outro music'))
        self.assertEqual([(track.get('premiereTrackType'), track.findtext('outputchannelindex')) for track in (music, purr)],
                         [('Stereo', None), ('Mono', '1')])
        self.assertEqual((timing(music), timing(purr), timing(outro)), ([(30, 60, 0, 30)], [(40, 60, 0, 20)], [(60, 150, 0, 90)]))
        self.assertEqual([round(level, 3) for level in levels(music) + levels(purr) + levels(outro)], [0.237, 1.413, 0.282])
        fade = outro.find("clipitem/filter/effect[effectid='audiolevels']/parameter")
        self.assertEqual([(int(k.findtext('when')), round(float(k.findtext('value')), 3)) for k in fade.findall('keyframe')],
                         [(0, 0), (30, 0.141), (60, 0.141), (66, 0.225), (90, 0)])
        self.assertEqual(main.findtext('duration'), '150')
        self.assertEqual(root.findtext("project/children/sequence[@id='sequence-inset']/duration"), '120')
        manifest = self.manifest()
        self.assertEqual((manifest['cut_frames'], manifest['duration_frames'], manifest['end_hold'], manifest['intro']),
                         (120, 150, span(120, 150), span(30, 60)))

    def test_the_outro_music_stays_low_under_speech_and_rises_at_the_last_cut(self):
        sound(self.folder, 'outro.wav', 5)
        for change, keys in ((dict(outro_before_frames=60, end_hold_s=2),
                              [(0, None), (30, -17), (60, -17), (66, -11), (90, -11), (120, None)]),
                             (dict(outro_before_frames=60, end_hold_s=2, outro_fade_frames=0, outro_under_speech_db=-30, outro_music_db=-6),
                              [(0, -30), (60, -30), (66, -6), (120, -6)]),
                             (dict(outro_before_frames=60, end_hold_s=0), [(0, None), (30, -17), (60, None)]),
                             (dict(outro_before_frames=10, end_hold_s=1, outro_fade_frames=100),
                              [(0, None), (10, -23.02), (16, -12.94), (20, -11), (40, None)])):
            with self.subTest(change=change):
                main = self.finish(dict(outro_music='outro.wav', **change)).find('sequence')
                self.assertEqual(decibels(lane(main, 'audio', 'Outro music').find('clipitem')), keys)

    def test_intro_music_switches_off_the_sound_of_the_bumper(self):
        sound(self.folder, 'music.wav', 2)
        for kit, off in ((dict(intro_music='music.wav'), [('sound', 'intro.mp4')]), (dict(intro_music='missing.wav'), []), ({}, [])):
            with self.subTest(kit=kit):
                self.assertEqual(switched_off(self.finish(kit).find('sequence')), off)

    def test_the_manifest_lists_what_the_kit_placed_and_skipped(self):
        tiny_media(self.folder, 'plate.mp4', audio=False)
        sound(self.folder, 'music.wav', 2)
        self.finish(dict(opening_plate='plate.mp4', intro_music='music.wav', section_whoosh='gone.wav'))
        manifest = self.manifest()
        self.assertEqual(manifest['placed'], [
            {'lane': 'Transitions', 'file': 'plate.mp4', 'start_frame': 0, 'length_frames': 90, 'db': None},
            {'lane': 'Intro music', 'file': 'music.wav', 'start_frame': 30, 'length_frames': 30, 'db': -12.5}])
        self.assertEqual(manifest['skipped'], [{'key': 'section_whoosh', 'path': str(self.folder / 'gone.wav')}])
        self.assertIs(manifest['opening_zoom'], True)
        self.finish(dict(opening_zoom_frames=0))
        self.assertIs(self.manifest()['opening_zoom'], False)

    def test_kit_places_washes_and_whooshes_at_section_boundaries(self):
        tiny_media(self.folder, 'wash.mp4', audio=False)
        sound(self.folder, 'whoosh.wav', 1)
        main = self.finish(dict(section_wash='wash.mp4', section_whoosh='whoosh.wav',
                                presets={'inset_border': 'Card Stroke'})).find('sequence')
        self.assertEqual(names(main, 'video')[-1], 'Transitions')
        self.assertEqual(names(main, 'audio'), ['Narration', 'Graphics sound', 'Source audio', 'Whooshes'])
        self.assertEqual(timing(lane(main, 'video', 'Transitions')), [(52, 72, 0, 20), (82, 102, 0, 20)])
        whooshes = lane(main, 'audio', 'Whooshes')
        self.assertEqual(timing(whooshes), [(49, 79, 0, 30), (79, 109, 0, 30)])
        self.assertEqual([round(level, 3) for level in levels(whooshes)], [0.316, 0.316])
        manifest = self.manifest()
        self.assertEqual(manifest['kit'], str(self.folder / 'kit.json'))
        self.assertEqual(manifest['presets']['inset_border'], 'Card Stroke')
        self.assertEqual([t['role'] for t in manifest['tracks'] if t['name'] in ('Transitions', 'Whooshes')],
                         ['transitions', 'whooshes'])

    def test_no_finishing_matches_the_golden_export(self):
        golden = GOLDEN.read_text(encoding='utf-8')
        self.segments[1].markers = ['low-confidence', 'needs-review']
        marked = dict(section_starts=[(0, 'Hook'), (30, 'Demo'), (60, 'Wrap')], spans={1: Sentence(1, 1, 0, 2, 'Bravo one.')})
        self.assertEqual(self.export(**marked), golden)
        self.assertEqual(list(self.folder.glob('*.json')), [])
        srt = str(self.folder / 'Golden.srt')
        self.assertEqual(self.export(finishing=Finishing(look=LOOK, graphics_modes={}, caption_srt=srt), **marked), golden)
        self.assertEqual(self.manifest()['captions'], {'srt': srt, 'clip': None})

    def test_markers_stay_in_the_main_sequence_of_an_inset_project(self):
        root = ET.fromstring(self.export(section_starts=[(0, 'Hook')], insets=[InsetAppearance('head', 0, 30)],
                                         inset_crops={'take': CROP}).encode())
        main = root.find("project/children/sequence[@id='sequence-main']")
        self.assertEqual([m.findtext('name') for m in main.findall('marker')], ['Hook'])
        self.assertEqual(len(list(root.iter('marker'))), 1)

    def test_the_kit_leaves_the_markers_in_place(self):
        layout, segments, assets = bumper_fixture(self.folder)
        segments[2].markers = ['needs-review']
        kit = Kit(intro_music=sound(self.folder, 'music.wav', 2), outro_music=sound(self.folder, 'outro.wav', 2), end_hold_s=1)
        for finishing in (None, Finishing(kit=kit, intro_assets=frozenset({'intro'}))):
            with self.subTest(kit=bool(finishing)):
                main = ET.fromstring(export(self.folder, layout, segments, assets, BUMPER_NESTS, finishing=finishing,
                                            section_starts=[(0, 'Hook'), (60, 'Demo')]).encode()).find('sequence')
                self.assertEqual([(m.findtext('in'), m.findtext('name')) for m in main.findall('marker')],
                                 [('0', 'Hook'), ('60', 'Demo'), ('60', 'needs-review')])

    def test_an_export_with_a_bumper_and_no_kit_stays_the_same(self):
        fixture = bumper_fixture(self.folder)
        plain = export(self.folder, *fixture, BUMPER_NESTS)
        self.assertEqual(export(self.folder, *fixture, BUMPER_NESTS, finishing=Finishing(intro_assets=frozenset({'intro'}))), plain)
        self.assertEqual(switched_off(ET.fromstring(plain.encode()).find('sequence')), [])
        manifest = self.manifest()
        self.assertEqual([manifest[key] for key in ('placed', 'skipped', 'opening_zoom')], [[], [], False])

    def test_manifest_describes_the_export(self):
        layout, segments, assets = bumper_fixture(self.folder)
        screen, caption_clip = assets['screen'].path, prores_clip(self.folder, 32, 32, 120)
        main = ET.fromstring(export(
            self.folder, layout, segments, assets, BUMPER_NESTS,
            effect_media=[dict(start_frame=0, end_frame=90, multiply=screen, glow=screen)],
            insets=[InsetAppearance('head', 0, 30)], inset_crops={'take': CROP}, captions=caption_clip,
            finishing=Finishing(look=LOOK, graphics_modes={'graphic': 'full'}, intro_assets=frozenset({'intro'}),
                                caption_srt='/exports/Golden.srt')).encode()).find("project/children/sequence[@id='sequence-main']")
        manifest = self.manifest()
        self.assertEqual([(t['track'], t['name']) for t in manifest['tracks']],
                         [(f'V{n}', name) for n, name in enumerate(names(main, 'video'), 1)]
                         + [(f'A{n}', name) for n, name in enumerate(names(main, 'audio'), 1)])
        self.assertEqual([t['role'] for t in manifest['tracks']],
                         ['talking_head', 'screencasts', 'graphics_full', 'highlights', 'highlight_glow', 'inset_spare',
                          'inset', 'captions', 'narration', 'graphics_sound', 'source_audio'])
        sections = [span(0, 30), span(60, 90), span(90, 120)]
        self.assertEqual({key: manifest[key] for key in ('sections', 'hook', 'intro', 'outro', 'end_hold')},
                         {'sections': sections, 'hook': sections[0], 'intro': span(30, 60), 'outro': sections[-1],
                          'end_hold': None})
        self.assertEqual([int(c.findtext('start')) for c in main.find('media/video/track').findall('clipitem')], [0, 30, 60, 90])
        self.assertEqual(manifest['look'], {'background': '/looks/office.png', 'lut': '/looks/grade.cube', 'lut_intensity': 70.0,
                                            'key_color': '#35702F', 'crop_left_percent': 17.0, 'crop_right_percent': 25.0,
                                            'background_blur': 20.0})
        x, y, width, height = card_box(32, 32)
        self.assertEqual(manifest['inset']['count'], 1)
        for key, value in (('x', x), ('y', y), ('width', width), ('height', height)):
            self.assertAlmostEqual(manifest['inset'][key], value, places=3)
        self.assertEqual({key: manifest[key] for key in ('schema_version', 'xml', 'fps', 'width', 'height', 'cut_frames',
                                                         'duration_frames', 'presets', 'captions', 'kit')},
                         {'schema_version': 1, 'xml': 'Golden.xml', 'fps': 30, 'width': 32, 'height': 32, 'cut_frames': 120,
                          'duration_frames': 120,
                          'presets': {'talking_head': 'Green Screen + LUT', 'inset_border': 'TH Stroke', 'narration': 'Voice chain'},
                          'captions': {'srt': '/exports/Golden.srt', 'clip': caption_clip}, 'kit': None})
        self.assertTrue(manifest['notes'])

    def test_graphics_modes_split_the_graphics_lane(self):
        note = media(self.folder, '002__demo__note.mp4', 'note', channels=2)
        assets = {**self.assets, 'note': note}
        layout = default_layout(self.segments, [*OVERLAYS, OverlayClip(
            'note', 'note', 0, .5, 75, 15, 1, talking_head=False, kind='motion_graphics')], assets)
        main = ET.fromstring(export(self.folder, layout, self.segments, assets, finishing=Finishing(
            graphics_modes={'graphic': 'full', 'note': 'overlay'})).encode()).find('sequence')
        self.assertEqual(names(main, 'video'), ['Talking head', 'Screencasts', 'Graphics full screen', 'Graphics overlay'])
        self.assertEqual(names(main, 'audio'), ['Narration', 'Graphics sound', 'Source audio'])
        full, overlay = main.findall('./media/video/track')[2:]
        self.assertEqual([c.findtext('name') for c in full.findall('clipitem')], ['001__demo__chart.mp4'])
        self.assertEqual([c.findtext('name') for c in overlay.findall('clipitem')], ['002__demo__note.mp4'])
        self.assertTrue(overlay.findall('clipitem/link'))
        test_tracks.TrackMediaTests.assert_export_links(self, main)

    def test_graphics_modes_come_from_the_brief(self):
        project = self.folder / 'project'
        project.mkdir()
        assets = {**self.assets, 'note': media(self.folder, '002__demo__note.mp4', 'note')}
        self.assertEqual(graphics_modes(project, assets), {})
        brief = project / 'motion-graphics-brief.json'
        brief.write_text('{')
        self.assertEqual(graphics_modes(project, assets), {})
        brief.write_text(json.dumps({'scenes': [{'section': 'demo', 'id': 'chart', 'mode': 'full'},
                                                {'section': 'demo', 'id': 'note', 'mode': 'overlay'},
                                                {'section': 'other', 'id': 'unused', 'mode': 'overlay'}]}))
        self.assertEqual(graphics_modes(project, assets), {'graphic': 'full', 'note': 'overlay'})

    def test_every_track_of_every_sequence_has_a_name(self):
        screen = self.assets['screen'].path
        root = ET.fromstring(self.export(
            effect_media=[dict(start_frame=0, end_frame=90, multiply=screen, glow=screen)],
            insets=[InsetAppearance('head', 0, 30)], inset_crops={'take': CROP},
            captions=prores_clip(self.folder, 32, 32, 90)).encode())
        sequences = {s.get('id'): s for s in root.iter('sequence') if s.find('media') is not None}
        for sequence in sequences.values():
            for lane in sequence.findall('./media/*/track'):
                self.assertTrue(lane.findtext('name'), sequence.findtext('name'))
        self.assertEqual(names(sequences['sequence-main'], 'video'),
                         ['Talking head', 'Screencasts', 'Graphics', 'Highlight and dimming', 'Highlight glow',
                          'Talking head inset (spare)', 'Talking head inset', 'Captions'])
        self.assertEqual(names(sequences['sequence-edit'], 'video'), ['Talking head'])
        self.assertEqual(names(sequences['sequence-inset'], 'video'), ['Inset background', 'Talking head'])

    def test_the_legacy_export_names_its_inset_lanes(self):
        path = self.folder / 'legacy.xml'
        write_xmeml(self.segments, self.assets, {}, str(path), insets=[InsetAppearance('head', 0, 30)],
                    inset_crops={'take': CROP})
        root = ET.parse(path).getroot()
        sequences = {s.get('id'): s for s in root.iter('sequence') if s.find('media') is not None}
        self.assertEqual(names(sequences['sequence-main'], 'video'),
                         [None, 'Spare', 'Talking head inset (spare)', 'Talking head inset'])
        self.assertEqual(names(sequences['sequence-edit'], 'video'), ['Talking head'])
        self.assertEqual(names(sequences['sequence-inset'], 'video'), ['Inset background', 'Talking head'])



class FinishingServerTests(Fixture):
    def setUp(self):
        super().setUp()
        verify = patch('graycut.export_tracks._verify_sources')
        verify.start()
        self.addCleanup(verify.stop)
        self.kit = self.root / 'kit.json'
        self.out = self.root / 'out.xml'

    def export(self, **params):
        return self.server.m_export({'out_xml': str(self.out), 'track_export': True, **params})

    def main(self):
        return ET.parse(self.out).getroot().find('sequence')

    def manifest(self):
        return json.loads((self.root / 'out finishing.json').read_text(encoding='utf-8'))

    def test_export_writes_the_manifest_with_the_kit_and_shorts_leave_the_kit_out(self):
        tiny_media(self.root, 'plate.mp4', audio=False)
        sound(self.root, 'outro.wav', 2)
        self.kit.write_text(json.dumps({'opening_plate': 'plate.mp4', 'outro_music': 'outro.wav'}))
        self.ready()
        srt = str(self.root / 'out.srt')
        reply = self.export(look=LOOK, finishing_kit=str(self.kit), caption_srt=srt)
        self.assertEqual(reply['finishing'], str(self.root / 'out finishing.json'))
        manifest = self.manifest()
        self.assertEqual((manifest['kit'], manifest['look']['key_color'], manifest['captions']['srt']),
                         (str(self.kit), '#35702F', srt))
        self.assertEqual(names(self.main(), 'video')[-1], 'Transitions')
        self.assertEqual(names(self.main(), 'audio')[-1], 'Outro music')
        self.switch(self.short('Tall', 2))
        self.export(look=LOOK, finishing_kit=str(self.kit))
        self.assertFalse({'Transitions', 'Outro music'} & {*names(self.main(), 'video'), *names(self.main(), 'audio')})
        self.assertEqual((self.manifest()['kit'], self.manifest()['end_hold']), (None, None))

    def test_a_project_exports_with_a_kit_a_missing_file_and_no_kit(self):
        intro = self.root / 'intro.mp4'
        intro.write_bytes(b'intro')
        for name in ('music.wav', 'outro.wav'):
            sound(self.root, name, 2)
        self.kit.write_text(json.dumps({'intro_music': 'music.wav', 'outro_music': 'outro.wav'}))
        self.ready(media=[{'path': str(intro), 'role': 'intro'}])
        missing = str(self.root / 'music.wav')
        warning = f'The finishing kit file for intro_music does not exist, so the export left it out: {missing}'
        for params, lanes, off, warnings, skipped in (
                (dict(finishing_kit=str(self.kit)), ['Intro music', 'Outro music'], [('sound', 'intro.mp4')], [], []),
                (dict(finishing_kit=str(self.kit)), ['Outro music'], [], [warning], [{'key': 'intro_music', 'path': missing}]),
                ({}, [], [], [], [])):
            with self.subTest(lanes=lanes):
                if warnings:
                    Path(missing).rename(self.root / 'renamed.wav')
                reply = self.export(**params)
                self.assertEqual(names(self.main(), 'audio')[3:], lanes)
                self.assertEqual(switched_off(self.main()), off)
                self.assertEqual([w for w in reply['warnings'] if 'finishing kit' in w], warnings)
                self.assertEqual((self.manifest()['skipped'], [p['lane'] for p in self.manifest()['placed']]), (skipped, lanes[::-1]))

    def test_a_shorts_export_does_not_read_the_kit(self):
        self.kit.write_text(json.dumps({'opening_plate': 'missing.mp4'}))
        self.ready()
        self.switch(self.short('Tall', 2))
        self.export(finishing_kit=str(self.kit))
        self.assertFalse({'Transitions', 'Outro music'} & {*names(self.main(), 'video'), *names(self.main(), 'audio')})
        self.assertIsNone(self.manifest()['kit'])

    def test_a_bad_kit_or_look_is_refused_before_writing(self):
        self.kit.write_text('{"wash": 1}')
        self.ready()
        for params, message in ((dict(finishing_kit=str(self.kit)), 'unknown key'), (dict(look='green'), 'look')):
            with self.subTest(params=params):
                with self.assertRaises(RpcError) as caught:
                    self.export(**params)
                self.assertEqual(caught.exception.code, INVALID_PARAMS)
                self.assertIn(message, caught.exception.message)
                self.assertFalse(self.out.exists())

    def test_a_kit_named_like_an_export_companion_is_refused_and_kept(self):
        self.ready()
        for short in (False, True):
            if short:
                self.switch(self.short('Tall', 2))
            for name in ('out finishing.json', 'out redactions.json', 'OUT Finishing.json'):
                with self.subTest(short=short, name=name):
                    kit = self.root / name
                    kit.write_text('{"end_hold_s": 1}')
                    if not (self.root / name.lower()).exists():
                        kit.unlink()
                        continue
                    with self.assertRaises(RpcError) as caught:
                        self.export(finishing_kit=str(kit))
                    self.assertEqual(caught.exception.code, INVALID_PARAMS)
                    self.assertEqual(kit.read_text(), '{"end_hold_s": 1}')
                    self.assertFalse(self.out.exists())
                    kit.unlink()

    def test_the_plain_xml_export_warns_that_the_kit_needs_the_track_timeline(self):
        self.kit.write_text(json.dumps({'opening_plate': 'missing.mp4'}))
        self.ready()
        reply = self.server.m_export({'out_xml': str(self.out), 'finishing_kit': str(self.kit)})
        self.assertIn('The finishing kit and finishing.json need the track timeline.', reply['warnings'])
        self.assertNotIn('finishing', reply)
        self.assertFalse((self.root / 'out finishing.json').exists())


if __name__ == '__main__':
    unittest.main()
