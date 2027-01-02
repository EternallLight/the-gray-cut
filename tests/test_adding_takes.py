import io
import json
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from graycut.broll_run import result_path
from graycut.broll_timeline import OverlayClip
from graycut.edits import load_history, save_history
from graycut.export_xmeml import write_xmeml
from graycut.ingest import external_asset
from graycut.models import Asset, EditSegment, SpokenToken
from graycut.script_norm import normalize_script
from graycut.sequences import MAIN, load_sequences, save_sequences
from graycut.server import RpcError, Server
from graycut.words import CorrectedWord

SIZES = {'1.mp4': (1920, 1080), 'intro.mp4': (640, 360), 'screen.mp4': (1280, 720), 'tone.wav': (0, 0)}


class ProjectSteps:
    def start(self, take):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / 'project'
        self.script = self.root / 'script.md'
        self.script.write_text('# Hook\nOpen settings.\n# Demo\nSave changes.')
        self.take = take
        self.server = Server(io.StringIO())
        builder = patch('graycut.server.build_segments', side_effect=self.build)
        builder.start()
        self.addCleanup(builder.stop)

    def build(self, *args, **kwargs):
        spans, tokens = normalize_script(self.script.read_text())
        take = self.take()
        words = [CorrectedWord(token.idx, take.id, span.span_id, span.span_id + offset * .5,
                               span.span_id + (offset + 1) * .5, span.text[token.char_lo:token.char_hi],
                               token.char_lo, token.char_hi)
                 for span in spans for offset, token in enumerate(tokens[span.lo:span.hi])]
        spoken = [SpokenToken(word.idx, take.id, word.start, word.end, word.text, 1) for word in words]
        st = SimpleNamespace(assets=[take], by_id={take.id: take}, spoken_by_asset={take.id: spoken},
                             corrected={take.id: words}, regions_by_asset={}, tokens=tokens, script_sha='sha',
                             spans=spans, attempts=[])
        return st, [EditSegment(take.id, 0, 0, 2, 0, 0, 1, seg_id='0')], {s.span_id: s for s in spans}, {}, {}

    def open(self, takes=False, media=None, sequence=MAIN):
        payload = {'project': str(self.project), 'script': str(self.script), 'sequence': sequence,
                   'inputs': [str(self.root / '1.mp4')] if takes else []}
        if media is not None:
            payload['media'] = [{'path': str(self.root / name), 'role': role} for name, role in media]
        self.server.m_project_open(payload)
        return self.server._align()

    def add(self, name):
        return self.server.m_media_add({'paths': [str(self.root / name)]})

    def edit(self, **op):
        return self.server.m_edits_apply({'kind': 'timeline_edit', **op})

    def size(self):
        wire = self.server.m_timeline_get({})['sequence_format']
        return wire['width'], wire['height']


class AddingTakesTests(ProjectSteps, unittest.TestCase):
    def setUp(self):
        self.start(lambda: Asset('1', str((self.root / '1.mp4').resolve()), '1.mp4', 20, '30/1', '30/1', 30,
                                 1920, 1080, 48000, 1, 'b' * 64))
        for name in SIZES:
            (self.root / name).write_bytes(name.encode())
        probe = patch('graycut.broll_media.ingest.external_asset', side_effect=self.asset)
        probe.start()
        self.addCleanup(probe.stop)

    def asset(self, path, timebase=30, allow_audio=False):
        name = Path(path).name
        return Asset(Path(path).stem, str(Path(path).resolve()), name, 4, '30/1', '30/1', timebase,
                     *SIZES[name], 48000, 1, 'a' * 64, is_external=True)

    def plan(self, start_frame):
        clip = OverlayClip('plan', 'screen', 0, 2, start_frame, 60, 1, 'section:1', 'run')
        op = {'kind': 'broll_replace', 'run_id': 'run', 'section_ids': ['section:1'], 'clips': [asdict(clip)],
              'results': [{'section_id': 'section:1'}]}
        session = self.server._session
        path = result_path(session.project, 'run')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(op))
        history = session.history.append(op)
        save_history(session.project, history, session.history.revision)
        session.history = history
        self.server._reapply()

    def planned_day_one(self):
        self.open(media=[('screen.mp4', 'screencast'), ('intro.mp4', 'intro')])
        self.plan(0)

    def ops(self):
        return [op['kind'] for op in self.server._session.history.ops]

    def saved_segments(self):
        return json.loads((self.project / 'timeline.json').read_text())['segments']

    def reserved(self):
        return [(c['id'], c['track_id']) for c in self.server._last.layout['clips']
                if c['track_id'] in {'v1', 'a1'} and c['origin_kind'] != 'segment']

    def test_v1_and_a1_refuse_place_and_move_without_takes(self):
        self.open(media=[('screen.mp4', 'screencast')])
        self.add('tone.wav')
        refusals = [dict(action='place', asset_id='screen', track_id='v1', start_frame=0),
                    dict(action='place', asset_id='tone', track_id='a1', start_frame=0)]
        for op in refusals:
            with self.subTest(op=op), self.assertRaisesRegex(RpcError, 'V1 and A1'):
                self.edit(**op)
        self.edit(action='place', asset_id='screen', track_id='v2', start_frame=0)
        self.edit(action='place', asset_id='tone', track_id='a3', start_frame=200)
        clips = {c['asset_id'] + c['kind']: c['id'] for c in self.server._last.layout['clips']}
        saved = (self.project / 'edits.json').read_bytes()
        for op in (dict(action='move', clip_id=clips['screenvideo'], track_id='v1', start_frame=0),
                   dict(action='move', clip_id=clips['toneaudio'], track_id='a1')):
            with self.subTest(op=op), self.assertRaisesRegex(RpcError, 'V1 and A1'):
                self.edit(**op)
        self.assertEqual((self.project / 'edits.json').read_bytes(), saved)
        self.edit(action='move', clip_id=clips['screenvideo'], track_id='v2', start_frame=300)
        self.assertEqual(self.reserved(), [])
        self.assertEqual(next(c for c in self.server._last.layout['clips'] if c['id'] == clips['screenvideo'])
                         ['start_frame'], 300)

    def test_v1_and_a1_refuse_group_moves_copies_and_pastes_without_takes(self):
        self.open(media=[('screen.mp4', 'screencast')])
        self.add('tone.wav')
        self.edit(action='place', asset_id='screen', track_id='v2', start_frame=0)
        self.edit(action='place', asset_id='tone', track_id='a3', start_frame=200)
        clips = {c['asset_id'] + c['kind']: c['id'] for c in self.server._last.layout['clips']}
        screen, tone = clips['screenvideo'], clips['toneaudio']

        def paste(track_id, start_frame):
            snapshot = self.server.m_clipboard_copy({'clip_ids': [screen],
                                                     'expected_revision': self.server._session.history.revision})
            next(c for c in snapshot['clips'] if c['id'] == screen)['track_id'] = track_id
            snapshot['tracks'] = {c['track_id']: c['kind'] for c in snapshot['clips']}
            return dict(action='paste_clips', snapshot=snapshot, start_frame=start_frame)

        def edits(video_track, audio_track, delta):
            return [dict(action='move_clips', clip_ids=[screen], delta_frames=delta, track_targets={screen: video_track}),
                    dict(action='move_clips', clip_ids=[tone], delta_frames=delta, track_targets={tone: audio_track}),
                    dict(action='move_clips', clip_ids=[screen], delta_frames=delta, track_targets={screen: video_track},
                         mode='insert'),
                    dict(action='clone_clips', clip_ids=[screen], delta_frames=delta, track_targets={screen: video_track}),
                    paste(video_track, 2000 + delta)]

        saved = (self.project / 'edits.json').read_bytes()
        for op in edits('v1', 'a1', 0):
            with self.subTest(op=op['action'], targets=op.get('track_targets')):
                with self.assertRaisesRegex(RpcError, 'V1 and A1'):
                    self.edit(**op)
                self.assertEqual((self.project / 'edits.json').read_bytes(), saved)
        for count, op in enumerate(edits('v2', 'a3', 600), 2):
            self.edit(**op)
            self.assertEqual(len(self.server._session.history.ops), count + 1)
        self.assertEqual(self.reserved(), [])

    def test_first_cut_refuses_an_old_group_move_onto_v1_and_saves_no_cut(self):
        self.open(media=[('screen.mp4', 'screencast')])
        self.edit(action='place', asset_id='screen', track_id='v2', start_frame=30)
        screen = next(c['id'] for c in self.server._last.layout['clips'] if c['kind'] == 'video')
        self.edit(action='move_clips', clip_ids=[screen], delta_frames=0, track_targets={screen: 'v3'})
        edits = self.project / 'edits.json'
        data = json.loads(edits.read_text())
        data['ops'][-1]['track_targets'][screen] = 'v1'
        edits.write_text(json.dumps(data))
        with self.assertRaisesRegex(RpcError, '^Undo the edits that put these clips on V1 or A1 before building '
                                              r'the cut: screen\.mp4$'):
            self.open(takes=True)
        self.assertEqual(self.saved_segments(), [])
        self.assertEqual(load_history(self.project).ops, data['ops'])

    def test_first_cut_ignores_a_rejected_old_placement_on_v1(self):
        self.open(media=[('screen.mp4', 'screencast')])
        self.edit(action='place', asset_id='screen', track_id='v2', start_frame=30)
        edits = self.project / 'edits.json'
        data = json.loads(edits.read_text())
        data['ops'][-1].update(asset_id='gone', track_id='v1')
        edits.write_text(json.dumps(data))
        self.open(takes=True)
        self.assertNotEqual(self.saved_segments(), [])

    def test_first_cut_refuses_old_v1_and_a1_placements_and_saves_no_cut(self):
        self.open(media=[('screen.mp4', 'screencast')])
        self.add('tone.wav')
        self.edit(action='place', asset_id='screen', track_id='v2', start_frame=30)
        self.edit(action='place', asset_id='tone', track_id='a3', start_frame=0)
        tone = next(c['id'] for c in self.server._last.layout['clips'] if c['asset_id'] == 'tone')
        self.edit(action='move', clip_id=tone, track_id='a2', start_frame=0)
        edits = self.project / 'edits.json'
        data = json.loads(edits.read_text())
        for op, track_id in zip(data['ops'][-3:], ('v1', 'a3', 'a1')):
            op['track_id'] = track_id
        edits.write_text(json.dumps(data))
        with self.assertRaisesRegex(RpcError, '^Undo the edits that put these clips on V1 or A1 before building '
                                              r'the cut: screen\.mp4, tone\.wav$'):
            self.open(takes=True)
        self.assertEqual(self.saved_segments(), [])
        self.assertEqual(load_history(self.project).ops, data['ops'])

    def test_first_cut_of_a_planned_project_places_the_intro_in_one_appended_op(self):
        self.planned_day_one()
        self.assertEqual((self.ops(), self.saved_segments()), (['broll_replace'], []))
        self.open(takes=True)
        self.assertEqual(self.ops(), ['broll_replace', 'intro_place'])
        self.assertEqual(load_history(self.project), self.server._session.history)
        self.assertEqual([s.asset_id for s in self.server._last.segments], ['1', 'intro', '1'])
        self.assertEqual([(c.clip_id, c.start_frame, c.duration_frames) for c in self.server._last.overlays], [('plan', 0, 60)])
        self.assertNotEqual(self.saved_segments(), [])
        self.open(takes=True)
        self.assertEqual(self.ops(), ['broll_replace', 'intro_place'])

    def test_intro_added_from_the_bin_on_day_one_is_placed_on_the_first_cut(self):
        self.open()
        self.add('intro.mp4')
        self.assertEqual(self.server._last.segments, [])
        self.open(takes=True)
        self.assertEqual(self.ops(), ['intro_place'])
        self.assertEqual([s.asset_id for s in self.server._last.segments], ['1', 'intro', '1'])

    def test_intro_placed_on_a_track_on_day_one_is_not_placed_again_on_the_first_cut(self):
        self.open(media=[('intro.mp4', 'intro')])
        self.edit(action='place', asset_id='intro', track_id='v2', start_frame=0)
        self.open(takes=True)
        self.assertEqual(self.ops(), ['timeline_edit'])
        self.assertEqual([(c['track_id'], c['start_frame']) for c in self.server._last.layout['clips']
                          if c['asset_id'] == 'intro' and c['kind'] == 'video'], [('v2', 0)])

    def test_missing_timeline_json_places_nothing_in_a_project_with_edits(self):
        self.planned_day_one()
        (self.project / 'timeline.json').unlink()
        self.open(takes=True)
        self.assertEqual(self.ops(), ['broll_replace'])
        self.assertEqual([s.asset_id for s in self.server._last.segments], ['1'])

    def test_reopening_a_takes_project_with_edits_never_adds_an_intro(self):
        self.open(takes=True)
        with patch('graycut.server.intro_operation', return_value=None):
            self.add('intro.mp4')
        self.server.m_edits_apply({'kind': 'mark', 'span_id': 0, 'mark': 'needs-review'})
        self.open(takes=True)
        self.assertEqual(self.ops(), ['mark'])
        self.assertEqual([s.asset_id for s in self.server._last.segments], ['1'])

    def test_failed_history_save_keeps_the_first_cut_signal(self):
        self.planned_day_one()
        self.server.m_project_open({'project': str(self.project), 'script': str(self.script),
                                    'inputs': [str(self.root / '1.mp4')]})
        with patch('graycut.server.save_history', side_effect=OSError('disk full')), \
                self.assertRaisesRegex(OSError, 'disk full'):
            self.server._align()
        self.assertEqual(self.saved_segments(), [])
        self.assertEqual(load_history(self.project).ops[-1]['kind'], 'broll_replace')
        self.server._align()
        self.assertEqual(self.ops(), ['broll_replace', 'intro_place'])

    def test_first_cut_after_a_day_one_track_edit_keeps_the_hook_remainder_on_v1(self):
        self.open(media=[('screen.mp4', 'screencast'), ('intro.mp4', 'intro')])
        self.edit(action='place', asset_id='screen', track_id='v2', start_frame=300)
        self.open(takes=True)
        v1 = sorted((c['start_frame'], c['duration_frames'], c['asset_id'])
                    for c in self.server._last.layout['clips'] if c['track_id'] == 'v1')
        self.assertEqual(v1, [(0, 30, '1'), (30, 120, 'intro'), (150, 30, '1')])

    def test_day_one_audio_and_plan_leave_v1_and_a1_to_the_talking_head(self):
        self.open(media=[('screen.mp4', 'screencast'), ('intro.mp4', 'intro')])
        self.add('tone.wav')
        self.edit(action='place', asset_id='tone', track_id='a3', start_frame=0)
        self.plan(100)
        self.assertEqual(self.reserved(), [])
        self.open(takes=True)
        self.assertEqual(self.ops()[-1], 'intro_place')
        self.assertEqual(self.reserved(), [])
        self.assertEqual(sorted(c['asset_id'] for c in self.server._last.layout['clips'] if c['track_id'] == 'a1'),
                         ['1', '1', 'intro'])


def media(path, size, audio=True):
    command = ['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i', f'color=c=blue:s={size}:r=30:d=2']
    if audio:
        command += ['-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=16000:duration=2',
                    '-c:a', 'aac', '-shortest']
    subprocess.run([*command, '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(path)], check=True)


class SequenceSizeTests(ProjectSteps, unittest.TestCase):
    def setUp(self):
        self.start(lambda: replace(external_asset(str(self.root / '1.mp4')), id='1', is_external=False))
        for name, size in (('1.mp4', '128x72'), ('intro.mp4', '64x36'), ('screen.mp4', '96x54')):
            media(self.root / name, size)
        subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i', 'sine=duration=2',
                        str(self.root / 'tone.wav')], check=True)

    def role(self, role):
        return next(e.asset.id for e in self.server._last.media.values() if e.role == role)

    def exported(self):
        path = self.root / 'out.xml'
        self.server.m_export({'out_xml': str(path)})
        return self.written(path)

    def written(self, path):
        format = ET.parse(path).getroot().find('sequence/media/video/format/samplecharacteristics')
        return int(format.findtext('width')), int(format.findtext('height'))

    def test_no_takes_project_takes_the_first_screencast_size_everywhere(self):
        self.open(media=[('intro.mp4', 'intro'), ('screen.mp4', 'screencast')])
        self.assertEqual(self.size(), (96, 54))
        legacy = self.root / 'legacy.xml'
        write_xmeml([], self.server._last.assets, {}, str(legacy), media=self.server._last.media.values())
        self.assertEqual(self.written(legacy), (96, 54))
        self.edit(action='place', asset_id=self.role('intro'), track_id='v2', start_frame=0)
        self.assertEqual(self.exported(), (96, 54))

    def test_a_graphics_only_project_takes_the_graphic_size_in_every_writer(self):
        self.open(media=[('screen.mp4', 'motion_graphics')])
        graphic = self.role('motion_graphics')
        self.edit(action='place', asset_id=graphic, track_id='v2', start_frame=0)
        legacy = self.root / 'legacy.xml'
        write_xmeml([], self.server._last.assets, {}, str(legacy), media=self.server._last.media.values(),
                    overlays=[OverlayClip('graphic', graphic, 0, 2, 0, 60, 1, kind='motion_graphics')])
        self.assertEqual((self.size(), self.exported(), self.written(legacy)), ((96, 54),) * 3)

    def test_an_audio_file_first_never_sizes_the_sequence(self):
        self.open()
        self.add('tone.wav')
        self.assertEqual(self.size(), (1920, 1080))
        self.add('intro.mp4')
        self.assertEqual(self.size(), (64, 36))

    def test_motion_limit_uses_the_screencast_canvas_without_takes(self):
        self.open(media=[('intro.mp4', 'intro'), ('screen.mp4', 'screencast')])
        placed = self.edit(action='place', asset_id=self.role('intro'), track_id='v2', start_frame=0)
        clip = next(c for c in placed['timeline']['track_layout']['clips'] if c['track_id'] == 'v2')
        with self.assertRaisesRegex(RpcError, 'within 1,000%'):
            self.edit(action='clip_motion', clip_id=clip['id'], motion=dict(offset_x=0, offset_y=0, scale=9))

    def test_takes_keep_the_first_take_size(self):
        self.open(takes=True, media=[('intro.mp4', 'intro'), ('screen.mp4', 'screencast')])
        self.assertEqual(self.size(), (128, 72))
        self.assertEqual(self.exported(), (128, 72))
        self.edit(action='place', asset_id=self.role('screencast'), track_id='v2', start_frame=400)
        self.assertEqual(self.exported(), (128, 72))

    def test_a_pasted_clip_stays_with_its_original_when_takes_bring_another_size(self):
        video = lambda: [c for c in self.server._last.layout['clips'] if c['kind'] == 'video' and c['track_id'] == 'v2']
        for size, offset in ((None, (24, 13.5)), ((640, 360), (160, 90))):
            with self.subTest(size=size):
                self.setUp()
                self.open(media=[('screen.mp4', 'screencast')])
                self.edit(action='place', asset_id=self.role('screencast'), track_id='v2', start_frame=0)
                self.edit(action='clip_motion', clip_id=video()[0]['id'], motion={'offset_x': 24.0, 'offset_y': 13.5, 'scale': .5})
                copied = self.server.m_clipboard_copy({'clip_ids': [video()[0]['id']], 'expected_revision': self.server._session.history.revision})
                self.edit(action='paste_clips', snapshot=copied, start_frame=90)
                if size:
                    self.server.m_edits_apply({'kind': 'resize', 'width': size[0], 'height': size[1]})
                self.open(takes=True)
                self.assertEqual([(c['motion']['offset_x'], c['motion']['offset_y']) for c in video()], [offset] * 2)

    def test_a_size_picked_for_an_unedited_cut_stays_when_the_take_changes(self):
        media(self.root / '1.mp4', '640x360')
        self.open(takes=True)
        self.server.m_sequences_update({'id': MAIN, 'width': 640, 'height': 360})
        media(self.root / '1.mp4', '128x72')
        self.open(takes=True)
        self.assertEqual((self.size(), self.exported()), ((640, 360),) * 2)

    def test_a_picked_size_leaves_the_project_as_new_for_the_first_cut(self):
        for pick, undone in ((None, False), ((1280, 720), False), ((1280, 720), True)):
            with self.subTest(pick=pick, undone=undone):
                self.setUp()
                for name in ('scene-01.mp4', '1.mp4', 'intro.mp4'):
                    media(self.root / name, '640x360')
                self.open(media=[('scene-01.mp4', 'motion_graphics'), ('intro.mp4', 'intro')])
                if pick:
                    self.server.m_sequences_update({'id': MAIN, 'width': pick[0], 'height': pick[1]})
                if undone:
                    self.server._move_history(-1)
                graphic, intro = self.role('motion_graphics'), self.role('intro')
                self.open(takes=True)
                used = {c['asset_id'] for c in self.server._track_layout(self.server._last)['clips']}
                self.assertEqual(({graphic, intro} <= used, self.size()), (True, (640, 360) if undone or not pick else pick))

    def test_a_size_picked_after_undo_does_not_bring_the_intro_and_graphics_back(self):
        for undone in (False, True):
            with self.subTest(undone=undone):
                self.setUp()
                for name in ('scene-01.mp4', '1.mp4', 'intro.mp4'):
                    media(self.root / name, '640x360')
                self.open(media=[('scene-01.mp4', 'motion_graphics'), ('intro.mp4', 'intro')])
                self.open(takes=True)
                while self.server._session.history.cursor:
                    self.server._move_history(-1)
                self.server.m_sequences_update({'id': MAIN, 'width': 1280, 'height': 720})
                if undone:
                    self.server._move_history(-1)
                before = self.server._session.history
                self.open(takes=True)
                self.assertEqual(self.server._session.history, before)

    def test_graphics_are_placed_in_an_ai_project_with_a_picked_size(self):
        for name in ('scene-01.mp4', '1.mp4'):
            media(self.root / name, '640x360')
        self.open(media=[('scene-01.mp4', 'motion_graphics')])
        self.server.m_sequences_update({'id': MAIN, 'width': 1280, 'height': 720})
        st, base, *_ = self.build()
        generation = 'a' * 64
        with patch('graycut.source.prepare_sources', return_value=generation), patch('graycut.source.source_state', return_value=(st, base)), \
                patch('graycut.source.load_generation'), patch('graycut.server.associate_source_words', side_effect=lambda sections, stream: stream):
            self.server.m_project_open({'project': str(self.project), 'script': str(self.script), 'inputs': [str(self.root / '1.mp4')]})
            self.server._prepare_ai({})
            self.assertEqual([op['kind'] for op in self.server._session.history.active], ['resize', 'media_add'])

    def test_a_picked_size_does_not_block_the_ai_edit_or_opening_without_the_script(self):
        media(self.root / '1.mp4', '640x360')
        self.open(takes=True)
        self.server.m_sequences_update({'id': MAIN, 'width': 1280, 'height': 720})
        with patch('graycut.source.prepare_sources', side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.server._prepare_ai({})
        with patch('graycut.server.first_cut_had_script', return_value=True):
            self.server.m_project_open({'project': str(self.project), 'inputs': [str(self.root / '1.mp4')]})
        self.assertEqual(self.server._stored_size(), (1280, 720))

    def test_an_edited_cut_keeps_its_size_when_the_take_changes(self):
        self.open(takes=True)
        media(self.root / '1.mp4', '64x36')
        self.open(takes=True)
        self.assertEqual(self.size(), (64, 36))
        self.server.m_edits_apply({'kind': 'mark', 'span_id': 0, 'mark': 'needs-review'})
        media(self.root / '1.mp4', '128x72')
        self.open(takes=True)
        video = self.root / 'out.mp4'
        self.server._render({'out': str(video)})
        drawn = external_asset(str(video))
        self.assertEqual((self.size(), self.exported(), (drawn.width, drawn.height)), ((64, 36),) * 3)

    def test_an_old_cut_that_opens_on_another_sequence_keeps_its_size(self):
        media(self.root / '1.mp4', '64x36')
        self.open(takes=True)
        self.server.m_edits_apply({'kind': 'mark', 'span_id': 0, 'mark': 'needs-review'})
        other = self.server.m_sequences_create({'name': 'Other', 'shape': 'wide'})['sequence']['id']
        entries = load_sequences(self.project)
        del entries[0]['size']
        save_sequences(self.project, entries)
        self.open(takes=True, sequence=other)
        media(self.root / '1.mp4', '128x72')
        self.open(takes=True)
        self.assertEqual((self.size(), self.exported()), ((64, 36),) * 2)

    def test_a_tutorial_filmed_upright_is_not_a_short(self):
        media(self.root / '1.mp4', '1080x1920')
        self.open(takes=True)
        self.server.m_edits_apply({'kind': 'mark', 'span_id': 0, 'mark': 'needs-review'})
        self.open(takes=True)
        self.assertEqual(self.server._last.ctx.frame_size, (1080, 1920))
        self.assertNotIn('tall', self.server.m_timeline_get({}))
        self.assertNotIn('shorts_layout', self.server.m_sequences_list({})['sequences'][0])
        self.assertEqual(self.server._export_refusals(self.server._last), {})


if __name__ == '__main__':
    unittest.main()
