import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
import opentimelineio as otio
from contextlib import contextmanager
from dataclasses import asdict, replace
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

from graycut import ingest
from graycut.broll_inset import InsetAppearance, inset_appearances
from graycut.broll_media import MediaEntry
from graycut.broll_run import BrollRun, EMPHASIS_INSTRUCTIONS
from graycut.broll_sections import ScriptSection, SectionSlot
from graycut.broll_timeline import OverlayClip, apply_overlay_operation
from graycut.cancel import Cancelled, CancelToken
from graycut.edits import EditContext, load_history, replay_edits, save_history
from graycut.export_xmeml import write_xmeml
from graycut.export_otio import write_otio
from graycut.models import Asset, EditSegment
from graycut.motion_graphics import (_probe_duration, imported_clips, is_full_screen, read_render_folder,
                                     read_setup_files, scene_clips, untouched)
from graycut.script_norm import normalize_script
from graycut.server import Server


def render(folder, name, frames, alpha, video=None):
    path = Path(folder) / name
    video = video or ('color=c=black@0.0:s=32x32:r=60,format=rgba,'
                      "geq=r=255:g=0:b=0:a='if(lt(X,8)*lt(Y,8),255,0)'" if alpha else 'color=c=red:s=64x64:r=60')
    codec = (['-c:v', 'prores_ks', '-profile:v', '4444', '-pix_fmt', 'yuva444p10le', '-c:a', 'pcm_s16le'] if alpha
             else ['-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac'])
    subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i', video, '-f', 'lavfi',
                    '-i', 'sine=frequency=440:sample_rate=48000', '-frames:v', str(frames), '-t', str(frames / 60 + .3),
                    '-ac', '2', *codec, str(path)], check=True)
    return path


@contextmanager
def aligned_server(media=(), takes=True):
    def build(*args, **kwargs):
        spans, tokens = normalize_script(script.read_text())
        take = Asset('take', str(take_path), '1.mp4', 20, '30/1', '30/1', 30, 32, 32, 48000, 1, hashlib.sha256(b'take').hexdigest())
        base = [EditSegment('take', span.span_id, i * 2, (i + 1) * 2, 0, 0, 1, seg_id=str(span.span_id))
                for i, span in enumerate(spans)]
        st = SimpleNamespace(assets=[take], by_id={'take': take}, spoken_by_asset={'take': []}, corrected={'take': []},
                             regions_by_asset={}, tokens=tokens, script_sha='sha', spans=spans, attempts=[])
        return st, base, {s.span_id: s for s in spans}, {}, {}

    with tempfile.TemporaryDirectory() as root, patch('graycut.server.build_segments', side_effect=build):
        take_path, script = Path(root) / '1.mp4', Path(root) / 'script.md'
        take_path.write_bytes(b'take')
        script.write_text('# Hook\nFirst sentence. Second sentence.\n# Demo\nThird sentence.')
        server = Server(io.StringIO())
        server.m_project_open({'project': f'{root}/project', 'inputs': [str(take_path)] if takes else [],
                               'script': str(script), 'media': list(media)})
        server._align()
        yield server


class CountingToken(CancelToken):
    def __init__(self, cancel_at=None):
        super().__init__()
        self.runs, self.cancel_at = 0, cancel_at

    def run(self, cmd, **kwargs):
        self.runs += 1
        if self.runs == self.cancel_at:
            self.cancel()
        super().run(cmd, **kwargs)


class MotionGraphicsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.folder = Path(cls.temp.name) / 'timeline'
        cls.folder.mkdir()
        render(cls.folder, '001__gap.mov', 10, alpha=True)
        render(cls.folder, '002__Hook__SceneH1.mov', 45, alpha=True)
        render(cls.folder, '003__Plan__SceneP1__hint.mp4', 90, alpha=False)
        cls.scenes = read_render_folder(cls.folder)
        cls.graphics = {scene.path: ingest.external_asset(scene.path, 30) for scene in cls.scenes}

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def setUp(self):
        self.screen = Asset('screen', '/missing/screen.mp4', 'screen.mp4', 30, '30/1', '30/1',
                            30, 32, 32, 48000, 1, 'a' * 64, is_external=True)
        self.assets = {'screen': self.screen, **{asset.id: asset for asset in self.graphics.values()}}
        self.clips = scene_clips(self.scenes, self.graphics, 2, 30)
        self.screencast = OverlayClip('sc', 'screen', 0, 2, 0, 60, 1)

    def import_op(self, op_id, entries=True):
        return {'id': op_id, 'kind': 'media_add', 'separate_layers': True,
                'entries': [asdict(MediaEntry(asset.id, 'motion_graphics', asset)) for asset in self.graphics.values()]
                if entries else [],
                'clips': [asdict(clip) for clip in scene_clips(self.scenes, self.graphics, op_id, 30)]}

    def test_scene_starts_come_from_video_durations_and_gaps_are_not_placed(self):
        self.assertEqual([s.index for s in self.scenes], [2, 3])
        self.assertEqual([round(s.start_s, 6) for s in self.scenes], [round(10 / 60, 6), round(55 / 60, 6)])
        self.assertEqual([s.duration_s for s in self.scenes], [.75, 1.5])
        self.assertEqual([(c.clip_id, c.start_frame, c.duration_frames, c.kind, c.talking_head) for c in self.clips],
                         [('mg:2:2', 5, 23, 'motion_graphics', False), ('mg:2:3', 28, 45, 'motion_graphics', False)])
        self.assertEqual(self.clips[0].end_frame, self.clips[1].start_frame)
        self.assertEqual([round(c.speed, 4) for c in self.clips], [round(22 / 23, 4), 1.0])
        self.assertTrue(Path(self.graphics[self.scenes[1].path].path).name.endswith('__hint.mp4'))

    def test_a_stalled_probe_refuses_the_folder_instead_of_hanging(self):
        def stalled(*args, timeout=None, **kwargs):
            if timeout is None:
                raise AssertionError('ffprobe would wait forever')
            raise subprocess.TimeoutExpired(args[0], timeout)
        _probe_duration.cache_clear()
        with patch('graycut.motion_graphics.subprocess.run', stalled):
            with self.assertRaisesRegex(ValueError, 'could not be read within 60 seconds'):
                read_render_folder(self.folder)

    def test_a_stalled_probe_of_a_new_scene_refuses_it_instead_of_hanging(self):
        limits = []
        def stalled(*args, timeout=None, **kwargs):
            limits.append(timeout)
            raise subprocess.TimeoutExpired(args[0], timeout or 0)
        fresh = Path(self.temp.name) / 'fresh.mov'
        shutil.copy(self.folder / '002__Hook__SceneH1.mov', fresh)
        with patch('graycut.ingest.subprocess.run', stalled):
            with self.assertRaises(ingest.ExternalMediaError):
                ingest.external_asset(str(fresh), 30)
        self.assertEqual(limits, [60])

    def test_setup_graphics_are_placed_on_the_first_cut_without_fill(self):
        media = [{'path': str(path), 'role': 'motion_graphics'} for path in self.folder.iterdir()]
        with aligned_server(media) as server:
            self.assertEqual([(c.start_frame, c.end_frame, c.kind) for c in server._last.overlays],
                             [(0, 28, 'motion_graphics'), (28, 73, 'motion_graphics')])
            self.assertEqual(len(server._session.history.active), 1)
            history = (Path(server._session.project) / 'edits.json').read_bytes()
            server._align()
            self.assertEqual((Path(server._session.project) / 'edits.json').read_bytes(), history)

    def test_setup_graphics_only_place_selected_files(self):
        media = [{'path': str(self.folder / name), 'role': 'motion_graphics'}
                 for name in ('001__gap.mov', '002__Hook__SceneH1.mov')]
        with aligned_server(media) as server:
            self.assertEqual([(c.start_frame, c.end_frame) for c in server._last.overlays], [(0, 27)])
            self.assertEqual({entry.asset.filename for entry in server._last.media.values()},
                             {'001__gap.mov', '002__Hook__SceneH1.mov'})

    def test_setup_graphics_accept_ordinary_filenames(self):
        with tempfile.TemporaryDirectory() as folder:
            for name in ('logo.mov', '001.mov', '002__Title.mov'):
                with self.subTest(name=name):
                    path = render(folder, name, 30, alpha=True)
                    with aligned_server([{'path': str(path), 'role': 'motion_graphics'}]) as server:
                        self.assertEqual([(c.start_frame, c.end_frame) for c in server._last.overlays], [(0, 15)])

    def test_setup_graphics_keep_numbered_timing_and_append_ordinary_clips(self):
        with tempfile.TemporaryDirectory() as folder:
            logo = render(folder, 'logo.mov', 30, alpha=True)
            media = [{'path': str(path), 'role': 'motion_graphics'} for path in
                     (logo, self.folder / '002__Hook__SceneH1.mov', self.folder / '001__gap.mov')]
            with aligned_server(media) as server:
                self.assertEqual([(server._last.assets[c.asset_id].filename, c.start_frame, c.end_frame)
                                  for c in server._last.overlays],
                                 [('002__Hook__SceneH1.mov', 0, 28), ('logo.mov', 28, 43)])

    def test_setup_graphics_keep_a_trailing_gap_before_ordinary_clips(self):
        with tempfile.TemporaryDirectory() as folder:
            paths = [render(folder, name, 30, alpha=True)
                     for name in ('001__Hook__Title.mov', '002__gap.mov', 'logo.mov')]
            with aligned_server([{'path': str(path), 'role': 'motion_graphics'} for path in paths]) as server:
                self.assertEqual([(c.start_frame, c.end_frame) for c in server._last.overlays], [(0, 15), (30, 45)])

    def test_setup_graphics_keep_manual_edits_and_undo_after_reopening(self):
        media = [{'path': str(path), 'role': 'motion_graphics'} for path in self.folder.iterdir()]
        with aligned_server(media) as server:
            first, second = server._last.overlays
            server.m_edits_apply({'kind': 'overlay_move', 'clip_id': first.clip_id, 'start_frame': 100})
            server.m_edits_apply({'kind': 'overlay_delete', 'clip_id': second.clip_id})
            project, inputs, script = server._session.project, server._session.inputs, server._session.script
            server.m_project_open({'project': project, 'inputs': inputs, 'script': script})
            server._align()
            self.assertEqual([(c.clip_id, c.start_frame) for c in server._last.overlays], [(first.clip_id, 100)])
        with aligned_server(media) as server:
            server._move_history(-1)
            server._align()
            self.assertEqual(server._last.overlays, [])
            server._move_history(1)
            self.assertEqual(len(server._last.overlays), 2)

    def test_setup_graphics_wait_for_a_talking_head_cut(self):
        media = [{'path': str(path), 'role': 'motion_graphics'} for path in self.folder.iterdir()]
        with aligned_server(media, takes=False) as server:
            self.assertEqual(server._last.overlays, [])
            self.assertEqual(server._session.history.ops, [])
            project, script = server._session.project, server._session.script
            server.m_project_open({'project': project, 'inputs': [str(Path(script).parent / '1.mp4')], 'script': script})
            server._align()
            self.assertEqual(len(server._last.overlays), 2)

    def test_setup_graphics_and_intro_are_both_placed_once(self):
        with tempfile.TemporaryDirectory() as folder:
            intro = render(folder, 'intro.mp4', 30, alpha=False)
            media = [{'path': str(path), 'role': 'motion_graphics'} for path in self.folder.iterdir()]
            with aligned_server([*media, {'path': str(intro), 'role': 'intro'}]) as server:
                self.assertTrue(any(segment.kind == 'external' for segment in server._last.segments))
                self.assertEqual(len(server._last.overlays), 2)
                self.assertEqual(len(server._session.history.active), 2)
                history = (Path(server._session.project) / 'edits.json').read_bytes()
                server._align()
                self.assertEqual((Path(server._session.project) / 'edits.json').read_bytes(), history)

    def test_folder_rejections(self):
        with tempfile.TemporaryDirectory() as empty, self.assertRaises(ValueError):
            read_render_folder(empty)
        for name, content in (('004__Hook__SceneH1.mov', self.folder / '002__Hook__SceneH1.mov'),
                              ('005__NoSection.mp4', self.folder / '003__Plan__SceneP1__hint.mp4'),
                              ('006__Hook__SceneText.mp4', None)):
            with tempfile.TemporaryDirectory() as broken, self.subTest(name=name):
                shutil.copy(self.folder / '002__Hook__SceneH1.mov', Path(broken) / '002__Hook__SceneH1.mov')
                if content is None:
                    (Path(broken) / name).write_text('not media')
                else:
                    shutil.copy(content, Path(broken) / name)
                if name.startswith('004'):
                    (Path(broken) / name).rename(Path(broken) / '002__Hook__SceneH1.mp4')
                with self.assertRaises(ValueError):
                    read_render_folder(broken)

    def test_webm_scene_without_stream_duration_reads_the_container_duration(self):
        encoders = subprocess.run(['ffmpeg', '-hide_banner', '-encoders'], capture_output=True, text=True).stdout
        if 'libvpx-vp9' not in encoders:
            self.skipTest('this ffmpeg has no libvpx-vp9 encoder')
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=black@0.0:s=32x32:r=60,format=rgba',
                            '-frames:v', '91', '-c:v', 'libvpx-vp9', '-pix_fmt', 'yuva420p',
                            str(Path(folder) / '001__Hook__SceneH1.webm')], check=True)
            [scene] = read_render_folder(folder)
            self.assertAlmostEqual(scene.duration_s, 91 / 60, delta=1 / 60)
            _probe_duration.cache_clear()
            no_duration = subprocess.CompletedProcess([], 0, '{"streams": [{"r_frame_rate": "60/1"}], "format": {}}')
            with patch('graycut.motion_graphics.subprocess.run', return_value=no_duration), \
                    self.assertRaisesRegex(ValueError, '001__Hook__SceneH1.webm'):
                read_render_folder(folder)

    def test_a_render_folder_probes_only_new_and_changed_files(self):
        def read():
            with patch('graycut.motion_graphics.subprocess.run', wraps=subprocess.run) as probe:
                scenes = read_render_folder(folder)
            return scenes, [Path(call.args[0][-1]).name for call in probe.call_args_list]
        with tempfile.TemporaryDirectory() as folder:
            shutil.copytree(self.folder, folder, dirs_exist_ok=True)
            scenes, probed = read()
            self.assertEqual(probed, ['001__gap.mov', '002__Hook__SceneH1.mov', '003__Plan__SceneP1__hint.mp4'])
            self.assertEqual(read(), (scenes, []))
            render(folder, '002__Hook__SceneH1.mov', 30, alpha=True)
            scenes, probed = read()
            self.assertEqual(probed, ['002__Hook__SceneH1.mov'])
            self.assertEqual([(round(s.start_s, 6), s.duration_s) for s in scenes],
                             [(round(10 / 60, 6), .5), (round(40 / 60, 6), 1.5)])
            os.utime(Path(folder) / '003__Plan__SceneP1__hint.mp4', (1, 1))
            self.assertEqual(read(), (scenes, ['003__Plan__SceneP1__hint.mp4']))
            with self.assertRaisesRegex(ValueError, 'missing.mov has no video stream'):
                read_setup_files([Path(folder) / 'missing.mov'])

    def test_an_unknown_frame_rate_falls_back_to_the_stream_duration(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / '001__Hook__SceneH1.mov').write_bytes(b'')
            probe = subprocess.CompletedProcess([], 0, '{"streams": [{"r_frame_rate": "0/0", "nb_frames": "30", '
                                                       '"duration": "0.5"}], "format": {}}')
            with patch('graycut.motion_graphics.subprocess.run', return_value=probe):
                self.assertEqual([scene.duration_s for scene in read_render_folder(folder)], [.5])

    def test_graphics_pushed_by_a_late_intro_without_a_layout_still_count_as_untouched(self):
        pushed = [replace(clip, start_frame=clip.start_frame + 90) for clip in self.clips]
        for asset in self.graphics.values():
            mine = [clip for clip in self.clips if clip.asset_id == asset.id]
            self.assertTrue(untouched(asset, mine, pushed, None, self.assets, 30))
            self.assertFalse(untouched(asset, mine, pushed, None, self.assets, 30, {'overlay:' + mine[0].clip_id}))

    def test_import_preserves_screencasts_reimports_in_place_and_replays_old_logs(self):
        place = {'id': 1, 'kind': 'overlay_place', 'clip': asdict(self.screencast)}
        state = replay_edits([], [place, self.import_op(2)], EditContext({}, {}, self.assets))
        self.assertEqual([entry['status'] for entry in state.log], ['applied', 'applied'])
        self.assertEqual([(c.clip_id, c.start_frame, c.end_frame, c.kind) for c in state.overlays],
                         [('sc', 0, 60, 'screencast'), ('mg:2:2', 5, 28, 'motion_graphics'),
                          ('mg:2:3', 28, 73, 'motion_graphics')])
        self.assertEqual(sorted(state.media), sorted(asset.id for asset in self.graphics.values()))
        again = replay_edits([], [place, self.import_op(2), self.import_op(3, entries=False)], EditContext({}, {}, self.assets))
        self.assertEqual(again.log[-1]['status'], 'applied')
        self.assertEqual([c.clip_id for c in again.overlays], ['sc', 'mg:3:2', 'mg:3:3'])
        self.assertEqual(len(again.media), 2)
        legacy = {**place, 'clip': {k: v for k, v in place['clip'].items() if k != 'kind'}}
        self.assertEqual(replay_edits([], [legacy, self.import_op(2)], EditContext({}, {}, self.assets)).overlays, state.overlays)

    def test_old_imports_keep_clip_identities_used_by_later_hand_edits(self):
        place = {'id': 1, 'kind': 'overlay_place', 'clip': asdict(self.screencast)}
        old_import = self.import_op(2)
        old_import.pop('separate_layers')
        trim = {'id': 3, 'kind': 'overlay_props', 'clip_id': 'sc~2:left', 'visible': False}
        state = replay_edits([], [place, old_import, trim], EditContext({}, {}, self.assets))
        self.assertEqual([entry['status'] for entry in state.log], ['applied'] * 3)
        self.assertFalse(next(c for c in state.overlays if c.clip_id == 'sc~2:left').visible)

    def test_fill_eligibility_excludes_only_full_screen_motion_graphics(self):
        with tempfile.TemporaryDirectory() as project, patch('graycut.broll_run.screencast_status', return_value={}):
            media = {'screen': MediaEntry('screen', 'screencast', self.screen),
                     **{asset.id: MediaEntry(asset.id, 'motion_graphics', asset) for asset in self.graphics.values()}}
            manual = replace(self.screencast, start_frame=10, duration_frames=10, source_out_s=1 / 3)
            for overlays, expected in ((self.clips, [(0, 28), (73, 120)]),
                                       ([self.clips[0], replace(self.clips[1], visible=False)], [(0, 120)]),
                                       ([self.clips[0], replace(self.clips[1], opacity=0.5)], [(0, 120)]),
                                       ([*self.clips, manual], [(0, 10), (20, 28), (73, 120)])):
                with self.subTest(expected=expected):
                    run = BrollRun(project, [ScriptSection('A', 'Demo', 0, [0])],
                                   [SectionSlot('A', 0, 120, 'Open settings.')], media, overlays,
                                   load_history(project), '', CancelToken(), lambda e: None,
                                   sequence=(32, 32), script='# Demo\nOpen settings.')
                    self.assertEqual(run._eligible('A'), expected)

    def test_opaque_alpha_video_is_full_screen_even_with_a_transparent_fade(self):
        with tempfile.TemporaryDirectory() as folder:
            path = render(folder, 'full.mov', 60, alpha=True,
                          video='color=c=red:s=32x32:r=60,format=rgba,fade=t=in:st=0:d=0.2:alpha=1')
            asset = ingest.external_asset(str(path), 30)
            clip = OverlayClip('full', asset.id, 0, 1, 0, 30, 1, talking_head=False, kind='motion_graphics')
            self.assertTrue(is_full_screen(clip, asset, (32, 32), CancelToken()))

    def test_opaque_graphic_only_blocks_when_its_fitted_size_fills_the_sequence(self):
        clip = self.clips[1]
        asset = self.assets[clip.asset_id]
        self.assertTrue(is_full_screen(clip, asset, (1920, 1920), CancelToken()))
        self.assertFalse(is_full_screen(clip, asset, (1920, 1080), CancelToken()))
        portrait = replace(asset, width=1080, height=1920, rotation=90)
        self.assertTrue(is_full_screen(clip, portrait, (1920, 1080), CancelToken()))
        self.assertFalse(is_full_screen(clip, replace(portrait, rotation=0), (1920, 1080), CancelToken()))
        with tempfile.TemporaryDirectory() as project:
            media = {asset.id: MediaEntry(asset.id, 'motion_graphics', asset)}
            run = BrollRun(project, [ScriptSection('A', 'Demo', 0, [0])], [SectionSlot('A', 0, 120, 'Open settings.')],
                           media, [clip], load_history(project), '', CancelToken(), lambda e: None,
                           sequence=(1920, 1080), script='# Demo\nOpen settings.')
            self.assertEqual(run._eligible('A'), [(0, 120)])

    def test_transparency_uses_the_trimmed_source_range(self):
        with tempfile.TemporaryDirectory() as folder:
            path = render(folder, 'mixed.mov', 60, alpha=True,
                          video="color=c=red:s=32x32:r=60,format=rgba,geq=r=255:g=0:b=0:a='if(lt(T,0.5),255,0)'")
            asset = ingest.external_asset(str(path), 30)
            clip = OverlayClip('mixed', asset.id, 0, 0.5, 0, 15, 1, talking_head=False, kind='motion_graphics')
            self.assertTrue(is_full_screen(clip, asset, (32, 32), CancelToken()))
            self.assertFalse(is_full_screen(replace(clip, source_in_s=0.5, source_out_s=1), asset, (32, 32), CancelToken()))

    def test_short_trims_inspect_the_frame_held_at_the_source_start(self):
        with tempfile.TemporaryDirectory() as folder:
            for fps in (2, 24):
                path = render(folder, f'held-{fps}.mov', 60, alpha=True,
                              video=f"color=c=red:s=32x32:r={fps},format=rgba,geq=r=255:g=0:b=0:a='if(lt(T,0.04),0,255)'")
                asset = ingest.external_asset(str(path), 30)
                for start, full in ((0.005, False), (0.505, True)):
                    with self.subTest(fps=fps, start=start):
                        clip = OverlayClip('held', asset.id, start, start + 1 / 30, 0, 1, 1,
                                           talking_head=False, kind='motion_graphics')
                        self.assertEqual(is_full_screen(clip, asset, (32, 32), CancelToken()), full)

    def test_transparency_uses_the_first_video_track_instead_of_the_default_track(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'two-videos.mov'
            subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i',
                            'color=c=red@0.0:s=32x32:r=30:d=1,format=rgba', '-f', 'lavfi', '-i',
                            'color=c=blue:s=64x64:r=30:d=1,format=rgba', '-map', '0:v', '-map', '1:v',
                            '-disposition:v:0', '0', '-disposition:v:1', 'default', '-c:v', 'prores_ks',
                            '-profile:v', '4444', '-pix_fmt', 'yuva444p10le', str(path)], check=True)
            asset = ingest.external_asset(str(path), 30)
            clip = OverlayClip('first', asset.id, 0, 1, 0, 30, 1, talking_head=False, kind='motion_graphics')
            self.assertFalse(is_full_screen(clip, asset, (32, 32), CancelToken()))

    def test_webm_transparency_uses_the_alpha_decoder(self):
        encoders = subprocess.run(['ffmpeg', '-hide_banner', '-encoders'], capture_output=True, text=True).stdout
        if 'libvpx-vp9' not in encoders:
            self.skipTest('this ffmpeg has no libvpx-vp9 encoder')
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'overlay.webm'
            subprocess.run(['ffmpeg', '-y', '-v', 'error', '-i', self.scenes[0].path,
                            '-an', '-c:v', 'libvpx-vp9', '-pix_fmt', 'yuva420p', str(path)], check=True)
            asset = ingest.external_asset(str(path), 30)
            clip = replace(self.clips[0], asset_id=asset.id)
            self.assertFalse(is_full_screen(clip, asset, (32, 32), CancelToken()))

    def test_transparency_errors_and_cancellation_do_not_silently_skip_footage(self):
        clip = self.clips[0]
        asset = self.assets[clip.asset_id]
        cancel = CancelToken()
        cancel.cancel()
        with self.assertRaises(Cancelled):
            is_full_screen(clip, asset, (32, 32), cancel)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'broken.mov'
            path.write_bytes(b'not video')
            with self.assertRaisesRegex(ValueError, 'broken.mov'):
                is_full_screen(clip, replace(asset, path=str(path), filename=path.name), (32, 32), CancelToken())

    def test_a_graphic_is_checked_again_only_when_its_file_or_trim_changes(self):
        def check(start, end):
            cancel = CountingToken()
            clip = OverlayClip('mixed', asset.id, start, end, 0, 15, 1, talking_head=False, kind='motion_graphics')
            return is_full_screen(clip, asset, (32, 32), cancel), cancel.runs > 0
        with tempfile.TemporaryDirectory() as folder:
            path = render(folder, 'mixed.mov', 60, alpha=True,
                          video="color=c=red:s=32x32:r=60,format=rgba,geq=r=255:g=0:b=0:a='if(lt(T,0.5),255,0)'")
            asset = ingest.external_asset(str(path), 30)
            self.assertEqual([check(0, .5), check(0, .5)], [(True, True), (True, False)])
            self.assertEqual([check(.5, 1), check(.5, 1)], [(False, True), (False, False)])
            self.assertEqual([check(0, 1), check(0, .5)], [(True, True), (True, False)])
            render(folder, 'mixed.mov', 60, alpha=True)
            self.assertEqual(check(0, .5), (False, True))
            os.utime(path, (1, 1))
            self.assertEqual(check(0, .5), (False, True))

    def test_a_failed_or_cancelled_check_is_not_remembered(self):
        clip = self.clips[1]
        source = self.assets[clip.asset_id]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'retry.mp4'
            asset = replace(source, path=str(path), filename=path.name)
            message = 'Cannot inspect motion-graphics transparency in retry.mp4'
            with self.assertRaisesRegex(ValueError, message):
                is_full_screen(clip, asset, (64, 64), CancelToken())
            path.write_bytes(b'not video')
            for _ in range(2):
                cancel = CountingToken()
                with self.assertRaisesRegex(ValueError, message):
                    is_full_screen(clip, asset, (64, 64), cancel)
                self.assertEqual(cancel.runs, 1)
            shutil.copy(source.path, path)
            with self.assertRaises(Cancelled):
                is_full_screen(clip, asset, (64, 64), CountingToken(cancel_at=2))
            cancel = CountingToken()
            self.assertTrue(is_full_screen(clip, asset, (64, 64), cancel))
            self.assertEqual(cancel.runs, 2)

    def test_fill_places_and_exports_screencasts_beneath_overlays_but_not_full_screen_graphics(self):
        with tempfile.TemporaryDirectory() as project:
            path = render(project, 'screen.mp4', 240, alpha=False)
            screen = ingest.external_asset(str(path), 30)
            media = {asset.id: MediaEntry(asset.id, 'motion_graphics', asset) for asset in self.graphics.values()}
            media[screen.id] = MediaEntry(screen.id, 'screencast', screen)
            status = {'readiness': 'ready', 'words': [{'asset_id': screen.id, 'start': 0, 'end': 4,
                                                     'text': 'Open settings.', 'confidence': 1}]}
            imports = self.import_op(1)
            imports['entries'].append(asdict(media[screen.id]))
            history = load_history(project).append(imports)
            save_history(project, history, 0)
            clips = scene_clips(self.scenes, self.graphics, 1, 30)
            run = BrollRun(project, [ScriptSection('A', 'Demo', 0, [0])], [SectionSlot('A', 0, 120, 'Open settings.')],
                           media, clips, history, '', CancelToken(), lambda e: None,
                           sequence=(64, 64), script='# Demo\nOpen settings.')

            def provider(name, prompt, tools, call, **kwargs):
                if prompt.startswith(EMPHASIS_INSTRUCTIONS):
                    draft = call('emphasis_draft', {'effects': []})
                else:
                    context = json.loads(prompt.split('Context:\n', 1)[1])
                    self.assertEqual(context['overlay_graphics'], [{'start_frame': 5, 'end_frame': 28}])
                    self.assertEqual(context['eligible'], [[0, 28], [73, 120]])
                    call('screencast_frames', {'asset_id': screen.id, 'start': 0, 'end': 4})
                    draft = call('section_draft', {'matches': [
                        {'asset_id': screen.id, 'source_in_s': lo / 30, 'source_out_s': hi / 30,
                         'start_frame': lo, 'end_frame': hi, 'reason': 'Shows settings'} for lo, hi in context['eligible']],
                        'unmatched': [], 'excluded': []})
                self.assertTrue(json.loads(draft['content'][0]['text'])['valid'])
                return {}

            with patch('graycut.broll_run.screencast_status', return_value=status), \
                    patch('graycut.broll_run.run_provider', side_effect=provider):
                run.execute('fake', model='fake')
            assets = {**self.assets, screen.id: screen}
            state = replay_edits([], load_history(project).active, EditContext({}, {}, assets))
            self.assertTrue(all(entry['status'] == 'applied' for entry in state.log), state.log)
            self.assertEqual([c for c in state.overlays if c.kind == 'motion_graphics'], clips)
            self.assertEqual([(c.start_frame, c.end_frame) for c in state.overlays if c.kind == 'screencast'],
                             [(0, 28), (73, 120)])
            take = replace(screen, id='take', is_external=False)
            assets['take'] = take
            segments = [EditSegment('take', 0, 0, 4, 0, 0, 1, seg_id='take')]
            xml = Path(project) / 'filled.xml'
            write_xmeml(segments, assets, {}, str(xml), overlays=state.overlays)
            tracks = ET.parse(xml).find('./sequence/media/video').findall('track')
            self.assertEqual([(c.findtext('start'), c.findtext('end')) for c in tracks[1]], [('0', '28'), ('73', '120')])
            self.assertEqual([(c.findtext('start'), c.findtext('end')) for c in tracks[-1]], [('5', '28'), ('28', '73')])

    def test_exports_keep_overlapping_screencasts_below_graphics(self):
        take = replace(self.screen, id='take', is_external=False)
        assets = {**self.assets, 'take': take}
        segments = [EditSegment('take', 1, 0, 5, 0, 0, 1, seg_id='one')]
        overlays = [self.screencast, *self.clips]
        with tempfile.TemporaryDirectory() as folder:
            xml, otio_path = Path(folder) / 'edit.xml', Path(folder) / 'edit.otio'
            write_xmeml(segments, assets, {}, str(xml), overlays=overlays)
            tracks = ET.parse(xml).find('./sequence/media/video').findall('track')
            self.assertEqual([(c.findtext('start'), c.findtext('end')) for c in tracks[1]], [('0', '60')])
            self.assertEqual([c.findtext('start') for c in tracks[-1]], ['5', '28'])
            write_otio(segments, assets, str(otio_path), overlays=overlays)
            timeline = otio.adapters.read_from_file(str(otio_path))
            self.assertEqual([track.name for track in timeline.tracks], ['V1', 'V2', 'V3'])
            self.assertEqual(timeline.tracks[1][0].duration().value, 60)
            self.assertEqual([c.metadata['graycut']['kind'] for c in timeline.tracks[2] if isinstance(c, otio.schema.Clip)],
                             ['motion_graphics', 'motion_graphics'])

    def test_no_inset_during_motion_graphics_and_turning_it_on_is_rejected(self):
        with tempfile.TemporaryDirectory() as project:
            take = replace(self.graphics[self.scenes[0].path], id='take', is_external=False)
            segments = [EditSegment('take', 1, 0, 5, 0, 0, 1, seg_id='one', kind='speech')]
            appearances, _, _ = inset_appearances(project, segments, self.clips, {**self.assets, 'take': take}, 30)
        self.assertEqual(appearances, [])
        with self.assertRaises(ValueError):
            apply_overlay_operation(self.clips, {'id': 3, 'kind': 'overlay_props', 'clip_id': 'mg:2:2', 'talking_head': True},
                                    self.assets, 30)
        with self.assertRaises(ValueError):
            apply_overlay_operation([], {'id': 3, 'kind': 'overlay_place', 'clip': {**asdict(self.clips[0]), 'talking_head': True}},
                                    self.assets, 30)

    def test_kind_survives_edits_and_merge_needs_equal_kinds(self):
        clip = replace(self.clips[0], source_out_s=22 / 30, duration_frames=22, speed=1.0)
        payload = {k: v for k, v in asdict(clip).items() if k != 'kind'}
        moved = apply_overlay_operation([clip], {'id': 3, 'kind': 'overlay_move', 'clip_id': clip.clip_id, 'start_frame': 100},
                                        self.assets, 30)
        trimmed = apply_overlay_operation([clip], {'id': 3, 'kind': 'overlay_trim', 'clip_id': clip.clip_id,
                                                   'clip': {**payload, 'source_out_s': .5, 'duration_frames': 15}}, self.assets, 30)
        sped = apply_overlay_operation([clip], {'id': 3, 'kind': 'overlay_speed', 'clip_id': clip.clip_id,
                                                'clip': {**payload, 'duration_frames': 11, 'speed': 2}}, self.assets, 30)
        split = apply_overlay_operation([clip], {'id': 3, 'kind': 'overlay_split', 'clip_id': clip.clip_id, 'at_frame': 15},
                                        self.assets, 30)
        for result in (moved, trimmed, sped, split):
            self.assertEqual({c.kind for c in result}, {'motion_graphics'})
        self.assertEqual([c.start_frame for c in moved], [100])
        self.assertEqual(len(split), 2)
        merged = apply_overlay_operation(split, {'id': 4, 'kind': 'overlay_merge', 'clip_id': split[0].clip_id}, self.assets, 30)
        self.assertEqual([(c.kind, c.duration_frames) for c in merged], [('motion_graphics', 22)])
        neighbour = OverlayClip('sc', 'screen', 0, 1, 27, 30, 1, talking_head=False)
        with self.assertRaises(ValueError):
            apply_overlay_operation([clip, neighbour], {'id': 5, 'kind': 'overlay_merge', 'clip_id': clip.clip_id}, self.assets, 30)

    def test_xml_motion_graphics_track_is_last_and_carries_stereo_sound(self):
        take = Asset('take', '/media/take.mp4', 'take.mp4', 90, '30/1', '30/1', 30, 1920, 1080, 48000, 1, 'b' * 64)
        assets = {**self.assets, 'take': take}
        sped = replace(self.clips[1], start_frame=80, duration_frames=22, speed=1.5 * 30 / 22, clip_id='fast')
        overlays = [OverlayClip('sc', 'screen', 0, 1, 0, 30, 1), replace(self.clips[0], visible=False),
                    replace(self.clips[1], opacity=.5), sped]
        segments = [EditSegment('take', 1, 0, 5, 0, 0, 1, seg_id='one')]
        with tempfile.TemporaryDirectory() as out:
            path = Path(out) / 'edit.xml'
            write_xmeml(segments, assets, {}, str(path), overlays=overlays, insets=[InsetAppearance('a1', 60, 120)],
                        inset_crops={'take': {'x': .3, 'y': 0, 'width': .4, 'height': .9}})
            main = ET.parse(path).find("./project/children/sequence[@id='sequence-main']")
        tracks = main.findall('./media/video/track')
        self.assertEqual([t.find('clipitem').get('id') for t in tracks], ['clipitem-1', 'clipitem-3', 'inset-spare', 'inset-1', 'mg-1'])
        self.assertEqual([c.find('file').get('id') for c in tracks[1]], ['file-screen'])
        names = {Path(scene.path).name for scene in self.scenes}
        self.assertEqual([c.findtext('name') for c in tracks[-1]][:2], sorted(names))
        self.assertEqual([c.findtext('enabled') for c in tracks[-1]], ['FALSE', 'TRUE', 'TRUE'])
        self.assertEqual([(c.findtext('start'), c.findtext('end')) for c in tracks[-1]], [('5', '28'), ('28', '73'), ('80', '102')])
        self.assertIsNotNone(tracks[-1][1].find("filter/effect[effectid='opacity']"))
        self.assertIsNotNone(tracks[-1][0].find("filter/effect[effectid='basic']"))
        audio = main.findall('./media/audio/track')
        self.assertEqual(len(audio), 2)
        sounds = audio[1].findall('clipitem')
        self.assertEqual([s.get('premiereChannelType') for s in sounds], ['stereo', 'stereo'])
        self.assertEqual([s.findtext('link/linkclipref') for s in sounds], ['mg-1', 'mg-2'])
        self.assertEqual({lk.findtext('linkclipref') for lk in tracks[-1][0].findall('link')}, {'mg-1', 'mg-audio-1'})
        self.assertEqual(tracks[-1][0].find("file/media/audio/channelcount").text, '2')


    def test_server_import_places_scenes_once_and_hand_placement_keeps_the_kind(self):
        with aligned_server() as server:
            result = server.m_motion_graphics_import({'folder': str(self.folder)})
            self.assertEqual(result['motion_graphics'], {'placed': 2, 'kept': 0, 'overwritten': 0, 'removed': 0, 'gaps': 1, 'status': 'placed'})
            overlays = result['timeline']['overlays']
            self.assertEqual([(c['kind'], c['talking_head'], c['timeline_start']['num']) for c in overlays],
                             [('motion_graphics', False, 0), ('motion_graphics', False, 28)])
            self.assertEqual({m['role'] for m in result['media']}, {'motion_graphics'})
            again = server.m_motion_graphics_import({'folder': str(self.folder)})
            self.assertEqual((again['motion_graphics']['placed'], len(again['media']), len(again['timeline']['overlays'])), (2, 2, 2))
            self.assertNotEqual([c['clip_id'] for c in again['timeline']['overlays']], [c['clip_id'] for c in overlays])
            self.assertEqual(server._session.history.active[-1]['entries'], [])
            asset_id = overlays[0]['asset_id']
            placed = server.m_edits_apply({'kind': 'overlay_place', 'clip': asdict(OverlayClip('hand', asset_id, 0, .5, 90, 15, 1))})
            hand = next(c for c in placed['timeline']['overlays'] if c['clip_id'] == 'hand')
            self.assertEqual((hand['kind'], hand['talking_head']), ('motion_graphics', False))

    def test_server_import_and_replay_preserve_screencasts_on_the_lower_layer(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            screen = render(folder, 'screen.mp4', 120, alpha=False)
            added = server.m_media_add({'paths': [str(screen)], 'role': 'screencast'})
            asset_id = added['media'][0]['asset']['id']
            server.m_edits_apply({'kind': 'overlay_place', 'clip': asdict(OverlayClip('screen', asset_id, 0, 2, 0, 60, 1))})
            before = list(server._last.overlays)
            server.m_motion_graphics_import({'folder': str(self.folder)})
            self.assertTrue(server._session.history.active[-1]['separate_layers'])
            server._align()
            self.assertEqual([c for c in server._last.overlays if c.kind == 'screencast'], before)
            self.assertEqual(len(server._last.overlays), 3)

    def test_reimporting_a_rerender_matches_a_clean_import_in_one_undo_step(self):
        def placed(result):
            return [{k: v for k, v in clip.items() if k != 'clip_id'} for clip in result['timeline']['overlays']]

        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / 'render'
            folder.mkdir()
            for name in ('001__Hook__SceneH1.mov', '002__Hook__SceneH2.mov', '003__Plan__SceneP1.mov'):
                render(folder, name, 30, alpha=True)
            with aligned_server() as server:
                first = server.m_motion_graphics_import({'folder': str(folder)})
                self.assertEqual(len(first['timeline']['overlays']), 3)
                before = (dict(server._last.media), list(server._last.overlays))
                ids = {Path(entry.asset.path).name: entry.id for entry in before[0].values()}
                (folder / '001__Hook__SceneH1.mov').rename(folder / '001__gap.mov')
                longer = render(folder, '002__Hook__SceneH2.mov', 40, alpha=True)
                (folder / '003__Plan__SceneP1.mov').unlink()
                again = server.m_motion_graphics_import({'folder': str(folder)})
                after = (dict(server._last.media), list(server._last.overlays))
                self.assertEqual(after[0][ids[longer.name]].asset, ingest.external_asset(str(longer), 30))
                self.assertNotEqual(after[0][ids[longer.name]].asset, before[0][ids[longer.name]].asset)
                self.assertEqual([clip['asset_id'] for clip in again['timeline']['overlays']], [ids[longer.name]])
                moved = folder.rename(folder.with_name('moved'))
                server._move_history(-1)
                self.assertEqual(server._last.media, {ids[longer.name]: after[0][ids[longer.name]]})
                self.assertEqual(server._last.overlays, [c for c in before[1] if c.asset_id == ids[longer.name]])
                self.assertTrue(server._last.behind)
                server._move_history(1)
                self.assertEqual((server._last.media, server._last.overlays), after)
                moved.rename(folder)
            with aligned_server() as clean:
                self.assertEqual(placed(again), placed(clean.m_motion_graphics_import({'folder': str(folder)})))

    def test_reimport_keeps_hand_edits_on_unchanged_scenes_in_one_undo_step(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            for name in ('001__Hook__SceneH1.mov', '002__Hook__SceneH2.mov', '003__Plan__SceneP1.mov'):
                render(folder, name, 30, alpha=True)
            server.m_motion_graphics_import({'folder': folder})
            moved, trimmed, shifted = server._last.overlays
            server.m_edits_apply({'kind': 'overlay_move', 'clip_id': moved.clip_id, 'start_frame': 120})
            server.m_edits_apply({'kind': 'overlay_trim', 'clip_id': trimmed.clip_id,
                                  'clip': {**asdict(trimmed), 'source_out_s': .3, 'duration_frames': 9}})
            before = (dict(server._last.media), list(server._last.overlays))
            render(folder, '002__Hook__SceneH2.mov', 40, alpha=True)
            added = render(folder, '004__Plan__SceneP2.mov', 30, alpha=True)
            again = server.m_motion_graphics_import({'folder': folder})
            after = (dict(server._last.media), list(server._last.overlays))
            new = next(entry.asset.id for entry in after[0].values() if Path(entry.asset.path).name == added.name)
            self.assertEqual(again['motion_graphics'], {'placed': 2, 'kept': 2, 'overwritten': 0, 'removed': 0, 'gaps': 0, 'status': 'placed'})
            self.assertEqual([(c.asset_id, c.start_frame, c.duration_frames) for c in after[1]],
                             [(trimmed.asset_id, 15, 9), (shifted.asset_id, 24, 26), (new, 50, 15),
                              (moved.asset_id, 120, 15)])
            self.assertEqual(after[1][-1], before[1][-1])
            server._move_history(-1)
            self.assertEqual(server._last.overlays, before[1])
            self.assertEqual(server._last.media, after[0])
            server._move_history(1)
            self.assertEqual((server._last.media, server._last.overlays), after)

    def test_hand_edited_scenes_are_placed_scenes_whose_clips_were_changed_by_hand(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            for name in ('001__Hook__SceneH1.mov', '002__Hook__SceneH2.mov', '003__Plan__SceneP1.mov'):
                render(folder, name, 30, alpha=True)
            server._graphics_adapter = lambda: SimpleNamespace(published=Path(folder))
            server.m_motion_graphics_import({'folder': folder})
            self.assertEqual(server._hand_edited_scenes(), set())
            first, trimmed, removed = server._last.overlays
            server.m_edits_apply({'kind': 'overlay_trim', 'clip_id': trimmed.clip_id,
                                  'clip': {**asdict(trimmed), 'source_out_s': .3, 'duration_frames': 9}})
            server.m_edits_apply({'kind': 'overlay_move', 'clip_id': removed.clip_id, 'start_frame': 120})
            self.assertEqual(server._hand_edited_scenes(), {'Hook__SceneH2', 'Plan__SceneP1'})
            server.m_edits_apply({'kind': 'overlay_delete', 'clip_id': removed.clip_id})
            self.assertEqual(server._hand_edited_scenes(), {'Hook__SceneH2'})

    def test_reimport_moves_an_unedited_unchanged_scene_with_the_render(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            for name in ('001__Hook__SceneH1.mov', '002__Hook__SceneH2.mov'):
                render(folder, name, 30, alpha=True)
            server.m_motion_graphics_import({'folder': folder})
            for frames, start in ((40, 20), (60, 30)):
                render(folder, '001__Hook__SceneH1.mov', frames, alpha=True)
                server.m_motion_graphics_import({'folder': folder})
                self.assertEqual([(c.start_frame, c.duration_frames) for c in server._last.overlays],
                                 [(0, start), (start, 15)])

    def test_reimport_refreshes_a_ripple_shifted_scene_and_keeps_a_hand_move(self):
        for hand_move in (None, 'before', 'after'):
            with self.subTest(hand_move=hand_move), tempfile.TemporaryDirectory() as folder, aligned_server() as server:
                scene = '002__Demo__SceneThirdSentence.mov'
                render(folder, '001__gap.mov', 240, alpha=False)
                render(folder, scene, 120, alpha=False)
                server.m_motion_graphics_import({'folder': folder})
                graphic, = server._last.overlays
                if hand_move == 'before':
                    server.m_edits_apply(dict(kind='overlay_move', clip_id=graphic.clip_id, start_frame=100))
                server.m_edits_apply(dict(kind='group', footprint=True, ops=[
                    dict(kind='adjust', seg_id='0', edge='out', delta_ms=-333)]))
                graphic, = server._last.overlays
                self.assertEqual((graphic.start_frame, graphic.duration_frames), (90 if hand_move == 'before' else 110, 60))
                if hand_move == 'after':
                    server.m_edits_apply(dict(kind='timeline_edit', action='move',
                        clip_id='overlay:'+graphic.clip_id, start_frame=120))
                before, = server._last.overlays
                render(folder, '001__gap.mov', 220, alpha=False)
                render(folder, scene, 180, alpha=False)
                result = server.m_motion_graphics_import({'folder': folder})['motion_graphics']
                self.assertEqual((result['placed'], result['kept']), (0, 1) if hand_move else (1, 0))
                updated, = server._last.overlays
                self.assertEqual((updated.start_frame, updated.duration_frames),
                                 (before.start_frame, before.duration_frames) if hand_move else (110, 90))

    def test_a_scene_deleted_by_hand_stays_deleted_after_a_reimport(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            for name in ('001__Hook__SceneH1.mov', '002__Hook__SceneH2.mov'):
                render(folder, name, 30, alpha=True)
            server.m_motion_graphics_import({'folder': folder})
            first, deleted = server._last.overlays
            server.m_edits_apply({'kind': 'overlay_delete', 'clip_id': deleted.clip_id})
            again = server.m_motion_graphics_import({'folder': folder})
            self.assertEqual(again['motion_graphics']['placed'], 1)
            self.assertEqual([(c.asset_id, c.start_frame) for c in server._last.overlays], [(first.asset_id, 0)])

    def test_a_scene_the_import_removed_is_placed_again_when_its_file_returns(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            for name in ('001__Hook__SceneH1.mov', '002__Hook__SceneH2.mov'):
                render(folder, name, 30, alpha=True)
            server.m_motion_graphics_import({'folder': folder})
            placed = [(c.asset_id, c.start_frame, c.duration_frames) for c in server._last.overlays]
            scene, gap = Path(folder) / '002__Hook__SceneH2.mov', Path(folder) / '002__gap.mov'
            scene.rename(gap)
            server.m_motion_graphics_import({'folder': folder})
            self.assertEqual(len(server._last.overlays), 1)
            gap.rename(scene)
            again = server.m_motion_graphics_import({'folder': folder})
            self.assertEqual(again['motion_graphics']['placed'], 2)
            self.assertEqual([(c.asset_id, c.start_frame, c.duration_frames) for c in server._last.overlays], placed)

    def test_a_hand_placed_file_in_the_render_folder_that_is_not_a_scene_keeps_its_clips(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            render(folder, '001__Hook__SceneH1.mov', 30, alpha=True)
            logo = render(folder, 'logo.mov', 30, alpha=True)
            server.m_media_add({'paths': [str(logo)], 'role': 'motion_graphics'})
            asset_id = next(entry.asset.id for entry in server._last.media.values() if entry.asset.filename == 'logo.mov')
            server.m_edits_apply({'kind': 'overlay_place', 'clip': asdict(OverlayClip('hand', asset_id, 0, .5, 90, 15, 1))})
            for _ in range(2):
                server.m_motion_graphics_import({'folder': folder})
                self.assertEqual([(c.clip_id, c.kind) for c in server._last.overlays if c.asset_id == asset_id],
                                 [('hand', 'motion_graphics')])

    def test_a_rerendered_scene_placed_only_by_hand_keeps_its_position(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            scene = render(folder, '001__Hook__SceneH1.mov', 30, alpha=True)
            server.m_media_add({'paths': [str(scene)], 'role': 'motion_graphics'})
            [entry] = server._last.media.values()
            server.m_edits_apply({'kind': 'overlay_place',
                                  'clip': asdict(OverlayClip('hand', entry.asset.id, 0, .5, 90, 15, 1))})
            render(folder, '001__Hook__SceneH1.mov', 40, alpha=True)
            server.m_motion_graphics_import({'folder': folder})
            self.assertEqual([(c.asset_id, c.start_frame, c.duration_frames) for c in server._last.overlays],
                             [(entry.asset.id, 90, 15)])

    def test_an_asset_an_import_placed_stays_import_placed_after_the_import_removed_its_clips(self):
        scene = OverlayClip('mg:2:1', 'a', 0, .5, 0, 15, 1, talking_head=False, kind='motion_graphics')
        hand = replace(scene, clip_id='hand', start_frame=90)
        operations = [{'kind': 'media_add', 'clips': [asdict(scene)]},
                      {'kind': 'media_add', 'clips': [], 'remove_clip_ids': [scene.clip_id]}]
        asset = replace(self.screen, id='a')
        self.assertEqual(imported_clips(operations), {'a': []})
        self.assertFalse(untouched(asset, [], [hand], None, {'a': asset}, 30))
        self.assertTrue(untouched(asset, [], [], None, {'a': asset}, 30))

    def test_a_fresh_scene_overlapping_a_kept_clip_wins_and_trims_it(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            for name in ('001__Hook__SceneH1.mov', '002__Hook__SceneH2.mov'):
                render(folder, name, 30, alpha=True)
            server.m_motion_graphics_import({'folder': folder})
            _, moved = server._last.overlays
            server.m_edits_apply({'kind': 'overlay_move', 'clip_id': moved.clip_id, 'start_frame': 40})
            render(folder, '001__Hook__SceneH1.mov', 100, alpha=True)
            server.m_motion_graphics_import({'folder': folder})
            first, trimmed = server._last.overlays
            self.assertEqual((first.start_frame, first.end_frame), (0, 50))
            self.assertEqual((trimmed.asset_id, trimmed.start_frame, trimmed.end_frame), (moved.asset_id, 50, 55))
            self.assertAlmostEqual(trimmed.source_in_s, 10 / 30)

    def test_reimport_with_every_scene_edited_by_hand_only_drops_deleted_files(self):
        with tempfile.TemporaryDirectory() as folder, aligned_server() as server:
            for name in ('001__Hook__SceneH1.mov', '002__Hook__SceneH2.mov'):
                render(folder, name, 30, alpha=True)
            server.m_motion_graphics_import({'folder': folder})
            for clip, start in zip(server._last.overlays, (100, 130)):
                server.m_edits_apply({'kind': 'overlay_move', 'clip_id': clip.clip_id, 'start_frame': start})
            edited, ops = list(server._last.overlays), len(server._session.history.active)
            again = server.m_motion_graphics_import({'folder': folder})
            self.assertEqual(again['motion_graphics'], {'placed': 0, 'kept': 2, 'overwritten': 0, 'removed': 0, 'gaps': 0, 'status': 'placed'})
            self.assertEqual((server._last.overlays, len(server._session.history.active)), (edited, ops))
            (Path(folder) / '002__Hook__SceneH2.mov').unlink()
            server.m_motion_graphics_import({'folder': folder})
            self.assertEqual(server._last.overlays, edited[:1])
            server._move_history(-1)
            self.assertEqual(server._last.overlays, edited[:1])


class VariableRateTests(unittest.TestCase):
    def next_start(self, gap_filter, seconds=2):
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i', f'color=black:s=32x32:r=30:d={seconds}', *gap_filter,
                            '-bf', '0', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(Path(folder) / '001__gap.mp4')], check=True)
            render(folder, '002__Demo__SceneTwo.mp4', 30, False)
            return read_render_folder(folder)[0].start_s

    def test_a_variable_rate_gap_lasts_as_long_as_it_plays(self):
        self.assertEqual(round(self.next_start(['-vf', "select='lt(n,30)+not(mod(n,3))'", '-fps_mode', 'vfr']) * 30), 58)

    def test_a_gap_with_dropped_frames_lasts_as_long_as_it_plays(self):
        self.assertEqual(round(self.next_start(['-vf', "select='not(eq(n,600)+eq(n,1200))'", '-fps_mode', 'vfr'], 60) * 30), 1800)

    def test_a_constant_rate_gap_still_counts_its_frames_exactly(self):
        self.assertEqual(self.next_start(['-frames:v', '50']), 50 / 30)


if __name__ == '__main__':
    unittest.main()
