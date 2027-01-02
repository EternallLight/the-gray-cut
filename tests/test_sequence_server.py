import hashlib
import io
import json
import queue
import random
import threading
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_broll_server
import test_chat
from test_waveform_async import Wire

from graycut import chat, graphics_jobs, server as server_module
from graycut.broll_run import load_settings, result_path
from graycut.broll_timeline import OverlayClip
from graycut.edits import EditHistory, HistoryError, load_history, replay_edits, save_history, sequence_start_op
from graycut.models import EditSegment
from graycut.pipeline import AUTOSCRIPT_MD, AUTOSCRIPT_PROVENANCE
from graycut.script_norm import normalize_script
from graycut.sequences import MAIN, PER_SEQUENCE, TALL, load_sequences, size_problem
from graycut.server import BUSY, INVALID_EDIT, INVALID_PARAMS, WRONG_SEQUENCE, RpcError, Server
from graycut.trim import audit_post_edit
from graycut.words import CorrectedWord


def per_sequence(relative):
    return any(relative == name or relative.startswith(name + '/') for name in PER_SEQUENCE)


class Fixture(unittest.TestCase):
    setUp = test_broll_server.BrollServerTests.setUp
    sha, shift, dims, tail = 'a' * 64, 0, (32, 32), 0

    def asset(self, path, timebase=30, allow_audio=False):
        made = test_broll_server.BrollServerTests.asset(self, path, timebase)
        return replace(made, width=0, height=0) if allow_audio else made

    def build(self, *args, **kwargs):
        text = self.script.read_text()
        spans, tokens = normalize_script(text)
        asset = replace(self.asset(str(self.take)), is_external=False, duration_s=20, sha256=self.sha,
                        width=self.dims[0], height=self.dims[1])
        spoken = [span for span in spans if span.span_id >= self.shift]
        base = [EditSegment(asset.id, span.span_id, (span.span_id - self.shift) * 2, (span.span_id - self.shift + 1) * 2,
                            0, 0, 1, seg_id=str(span.span_id)) for span in spoken]
        base[-1].source_out_s += self.tail / 30
        words = [CorrectedWord(i, asset.id, span.span_id, (span.span_id - self.shift) * 2,
                               (span.span_id - self.shift + 1) * 2, span.text, 0, len(span.text))
                 for i, span in enumerate(spoken)]
        st = SimpleNamespace(assets=[asset], by_id={asset.id: asset}, spoken_by_asset={asset.id: []},
                             corrected={asset.id: words}, regions_by_asset={}, tokens=tokens,
                             script_sha=hashlib.sha256(text.encode()).hexdigest(), spans=spans, attempts=[])
        return st, base, {s.span_id: s for s in spans}, {}, {}

    @property
    def project(self):
        return self.root / 'project'

    def ready(self, server=None, sequence=None, media=None):
        if server is not None:
            self.server = server
        payload = {'project': str(self.project), 'inputs': [str(self.take)], 'script': str(self.script)}
        if media is not None:
            payload['media'] = media
        if sequence is not None:
            payload['sequence'] = sequence
        opened = self.server.m_project_open(payload)
        summary = self.server._align()
        return opened, summary

    def fresh(self, sequence=None):
        return self.ready(Server(io.StringIO()), sequence)

    def duplicate(self):
        return self.server.m_sequences_duplicate({'id': self.server._sequence()})['sequence']['id']

    def switch(self, sequence):
        return self.server.m_sequences_open({'id': sequence})

    def correct(self, index=0, text='Fixed words here.'):
        cue = [c for c in self.server.m_transcript_get({})['cues'] if c['scripted']][index]
        return self.server.m_transcript_correct({'id': cue['id'], 'text': text,
                                                 'revision': self.server._session.history.revision})

    def timeline(self):
        return self.server.m_timeline_get({})

    def files(self, folder, keep=lambda relative: True):
        return {str(p.relative_to(folder)): p.read_bytes() for p in Path(folder).rglob('*')
                if p.is_file() and keep(str(p.relative_to(folder)))}

    def short(self, name='Short', count=2, size=TALL):
        last = self.server._last
        state = SimpleNamespace(segments=last.segments[:count], corrections=last.corrections,
                                constraints=last.constraints)
        op = sequence_start_op(state, last.ctx, last.assets, last.st.script_sha,
                               self.server._session.history.source_generation, keep_tracks=False)
        return self.server._add_sequence(op, name, size, {'on': True, 'style': 'default'})['sequence']['id']

    def dispatch(self, method, params):
        out = io.StringIO()
        self.server._out = out
        self.server._dispatch({'jsonrpc': '2.0', 'id': 7, 'method': method, 'params': params})
        return json.loads(out.getvalue().splitlines()[-1])


class SequenceServerTests(Fixture):
    def test_cancel_during_align_publication_does_not_deadlock(self):
        self.ready()
        wire = self.server._out = Wire()
        entered, release = threading.Event(), threading.Event()
        test_thread = threading.current_thread()
        real = server_module.write_edited_transcript

        def held(*args, **kwargs):
            if threading.current_thread() is not test_thread:
                entered.set()
                release.wait(5)
            return real(*args, **kwargs)

        self.enterContext(patch('graycut.server.write_edited_transcript', side_effect=held))
        self.server._dispatch({'id': 1, 'method': 'align', 'params': {}})
        self.assertTrue(entered.wait(5))
        cancel = threading.Thread(target=self.server._dispatch, args=({'id': 2, 'method': 'cancel', 'params': {}},))
        cancel.start()
        with self.assertRaises(queue.Empty):
            wire.responses.get(timeout=0.3)
        release.set()
        replies = {}
        while len(replies) < 2:
            message = wire.responses.get(timeout=5)
            replies[message['id']] = message
        cancel.join(5)
        self.assertTrue(replies[2]['result']['cancelled'])
        self.assertIn('result', replies[1])

    def test_reprocessed_trim_that_no_longer_fits_is_orphaned_instead_of_blocking_open(self):
        self.reprocessed_edit_is_orphaned({'kind': 'adjust', 'seg_id': '2', 'edge': 'out', 'delta_ms': 100})

    def test_reprocessed_pause_restore_that_no_longer_fits_is_orphaned_instead_of_blocking_open(self):
        self.reprocessed_edit_is_orphaned({'kind': 'restore_pause', 'seg_id': '2', 'edge': 'out', 'ms': 100})

    def reprocessed_edit_is_orphaned(self, edit):
        sound = self.root / 'sound.wav'
        sound.write_bytes(b'sound')
        self.ready()
        self.server.m_media_add({'paths': [str(sound)]})
        self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'place', 'asset_id': 'sound', 'track_id': 'a1',
                                   'start_frame': 184})
        self.server.m_edits_apply(edit)
        self.server.m_edits_apply({'kind': 'mark', 'seg_id': '0', 'mark': 'needs-review'})

        def measure():
            clips = self.timeline()['track_layout']['clips']
            narration = max(c['start_frame'] + c['duration_frames'] for c in clips if c['track_id'] == 'a1' and c['asset_id'] != 'sound')
            placed = next(c['start_frame'] for c in clips if c['asset_id'] == 'sound')
            return narration, placed, [(e['kind'], e['status']) for e in self.server._log_entries()]

        def reopen(tail):
            self.tail = tail
            self.fresh()
            return measure()

        fitted = [('timeline_edit', 'applied'), (edit['kind'], 'applied'), ('mark', 'applied')]
        self.assertEqual(reopen(0), (183, 184, fitted))
        self.assertEqual(reopen(1), (184, 184, fitted))
        for _ in range(2):
            self.assertEqual(reopen(2), (182, 184, [('timeline_edit', 'applied'), (edit['kind'], 'orphaned'), ('mark', 'applied')]))
            self.assertEqual([e['kind'] for e in self.server._log_entries() if e['status'] == 'orphaned'], [edit['kind']])
        history = self.server._session.history
        with self.assertRaises(RpcError):
            self.server.m_edits_apply(edit)
        self.assertEqual(load_history(self.project).ops, history.ops)
        self.assertEqual(reopen(0), (183, 184, fitted))
        reopen(2)
        self.server.m_edits_apply({'kind': 'adjust', 'seg_id': '2', 'edge': 'out', 'delta_ms': -100})
        session = measure()
        self.assertEqual(session[:2], (179, 184))
        self.assertEqual(reopen(2), session)

    def test_open_without_sequence_is_main_and_leaves_no_trace(self):
        opened, summary = self.ready()
        self.assertEqual((opened['sequence'], summary['sequence']), (MAIN, MAIN))
        self.assertEqual(self.timeline()['sequence'], MAIN)
        self.assertFalse((self.project / 'sequences.json').exists())
        self.assertEqual(self.server.m_edits_apply({'kind': 'mark', 'seg_id': '0', 'mark': 'needs-review'})['sequence'], MAIN)
        listed = self.server.m_sequences_list({})
        self.assertEqual(([(s['id'], s['name']) for s in listed['sequences']], listed['open']), ([(MAIN, 'Main')], MAIN))
        self.assertFalse((self.project / 'sequences').exists())

    def edit_everything(self):
        self.server.m_edits_apply({'kind': 'adjust', 'seg_id': '0', 'edge': 'out', 'delta_ms': -33})
        self.correct()
        self.server.m_feedback_save({'text': 'Note', 'target': {'kind': 'point', 'at': 1.0},
                                     'expected_revision': self.server._session.history.revision})
        self.server.m_review_mark({'key': 'ad-lib:1'})
        self.server._move_history(-1)
        self.server._move_history(1)

    def test_resolver_isolation_byte_for_byte_both_ways(self):
        self.ready()
        copy = self.duplicate()
        root = self.files(self.project, per_sequence)
        self.switch(copy)
        self.edit_everything()
        self.assertEqual(self.files(self.project, per_sequence), root)
        folder = self.project / 'sequences' / copy
        mine = self.files(folder)
        self.switch(MAIN)
        self.edit_everything()
        self.assertEqual(self.files(folder), mine)
        self.assertTrue(mine)
        self.assertEqual([name for name in mine if not per_sequence(name)], [])

    def test_switch_never_prepares_sources(self):
        self.ready()
        copy = self.duplicate()
        fail = AssertionError('a switch prepared the sources')
        with patch('graycut.server.build_segments', side_effect=fail), \
                patch('graycut.source.source_state', side_effect=fail), \
                patch('graycut.source.prepare_sources', side_effect=fail), \
                patch('graycut.pipeline.ingest', side_effect=fail):
            for cached in list((self.project / 'cache').rglob('*'))[:1]:
                if cached.is_file():
                    cached.unlink()
            for _ in range(3):
                for target in (copy, MAIN):
                    result = self.switch(target)
                    self.assertEqual(result['sequence'], target)
                    self.assertIsInstance(result['seconds'], float)

    def clip_edit(self, **op):
        return self.server.m_edits_apply({'kind': 'timeline_edit', **op})

    def paste_first_clip(self, at):
        snapshot = self.server.m_clipboard_copy({'clip_ids': ['segment:0'],
                                                 'expected_revision': self.server._session.history.revision})
        self.clip_edit(action='paste_clips', snapshot=snapshot, start_frame=at, mode='insert')

    def linked_pairs(self):
        links = {}
        for clip in self.timeline()['track_layout']['clips']:
            links.setdefault(clip['link_id'], []).append((clip['start_frame'], clip['kind']))
        return sorted(sorted(pair) for link, pair in links.items() if link)

    def test_paste_insert_in_a_duplicate_keeps_every_earlier_paste(self):
        self.ready()
        self.clip_edit(action='track_settings', track_id='v2', name='Screens')
        self.paste_first_clip(180)
        copy = self.duplicate()
        self.switch(copy)
        self.paste_first_clip(240)
        five = [[(at, 'audio'), (at, 'video')] for at in (0, 60, 120, 180, 240)]
        self.assertEqual(self.linked_pairs(), five)
        self.server._move_history(-1)
        self.assertEqual(self.linked_pairs(), five[:4])
        self.server._move_history(1)
        self.assertEqual(self.linked_pairs(), five)
        self.fresh(copy)
        self.assertEqual(self.linked_pairs(), five)

    def test_new_tracks_and_splits_in_a_duplicate_apply(self):
        self.ready()
        self.clip_edit(action='track_settings', track_id='v2', name='Screens')
        self.clip_edit(action='add_track', track_kind='video')
        self.clip_edit(action='split_clips', clip_ids=['segment:0'], at_frame=40)
        self.switch(self.duplicate())
        tracks = len(self.timeline()['track_layout']['tracks'])
        self.clip_edit(action='add_track', track_kind='video')
        self.clip_edit(action='split_clips', clip_ids=['segment:0'], at_frame=20)
        layout = self.timeline()['track_layout']
        self.assertEqual(len(layout['tracks']), tracks + 1)
        self.assertEqual(sorted(c['start_frame'] for c in layout['clips'] if c['kind'] == 'video'), [0, 20, 40, 60, 120])

    def two_pastes_in_main(self):
        self.ready()
        self.clip_edit(action='track_settings', track_id='v2', name='Screens')
        self.paste_first_clip(180)
        self.paste_first_clip(240)

    def legacy_duplicate(self):
        add = Server._add_sequence
        with patch.object(Server, '_add_sequence', lambda server, *a, **k: add(server, *a, **{**k, 'next_id': 1})):
            return self.duplicate()

    def test_a_legacy_copy_replays_its_saved_clashing_paste_but_refuses_a_new_one(self):
        self.two_pastes_in_main()
        copy = self.legacy_duplicate()
        self.switch(copy)
        with self.assertRaisesRegex(RpcError, 'Invalid or duplicate clip'):
            self.paste_first_clip(300)
        snapshot = self.server.m_clipboard_copy({'clip_ids': ['segment:0'],
                                                 'expected_revision': self.server._session.history.revision})
        paste = {'action': 'paste_clips', 'snapshot': snapshot, 'start_frame': 300, 'mode': 'insert'}
        history = load_history(self.project, copy)
        save_history(self.project, history.append({'kind': 'timeline_edit', **paste}), history.revision, copy)
        self.fresh(copy)
        self.assertEqual([entry['status'] for entry in self.server._last.edit_log], ['applied', 'applied'])
        self.assertEqual(self.linked_pairs(), [[(at, 'audio'), (at, 'video')] for at in (0, 60, 120, 240, 300)])

    def test_a_new_grouped_insert_whose_clip_name_clashes_in_a_legacy_copy_is_refused(self):
        self.ready()
        asset = next(iter(self.server._last.assets))
        self.clip_edit(action='track_settings', track_id='v2', name='Screens')
        steps = [{'action': 'track_settings', 'track_id': 'v2', 'name': 'Shots'},
                 {'action': 'place', 'asset_id': asset, 'track_id': 'v2', 'start_frame': 60, 'mode': 'insert'}]
        group = {'kind': 'group', 'ops': [{'kind': 'timeline_edit', 'action': 'batch', 'steps': [step]} for step in steps]}
        self.server.m_edits_apply(group)
        self.switch(self.legacy_duplicate())
        before = self.timeline()['track_layout']
        with self.assertRaisesRegex(RpcError, 'Invalid or duplicate clip'):
            self.server.m_edits_apply(group)
        self.assertEqual(self.timeline()['track_layout'], before)

    def test_a_duplicate_of_a_legacy_copy_counts_past_every_saved_sequence(self):
        self.two_pastes_in_main()
        self.switch(self.legacy_duplicate())
        self.switch(self.duplicate())
        self.paste_first_clip(300)
        self.assertEqual(self.linked_pairs(), [[(at, 'audio'), (at, 'video')] for at in (0, 60, 120, 180, 240, 300)])

    def test_undo_is_per_sequence_and_stops_at_the_opening_step(self):
        self.ready()
        copy = self.duplicate()
        self.switch(copy)
        self.assertFalse(self.server._session.history.status()['can_undo'])
        with self.assertRaisesRegex(HistoryError, 'Nothing to undo'):
            self.server._move_history(-1)
        with self.assertRaises(RpcError):
            self.server.m_edits_undo_steps({'op_ids': [1], 'expected_revision': self.server._session.history.revision})
        self.server.m_edits_apply({'kind': 'delete', 'seg_id': '1'})
        self.switch(MAIN)
        self.server.m_edits_apply({'kind': 'delete', 'seg_id': '2'})
        main_before = self.timeline()
        self.switch(copy)
        copy_before = self.timeline()
        self.server._move_history(-1)
        self.switch(MAIN)
        self.assertEqual(self.timeline(), main_before)
        self.server._move_history(-1)
        self.switch(copy)
        self.assertNotEqual(self.timeline(), copy_before)
        self.assertEqual([s['seg_id'] for s in self.timeline()['segments']], ['0', '1', '2'])

    def test_held_back_request_is_refused_between_duplicates_at_the_same_revision(self):
        self.ready()
        first, second = self.duplicate(), self.duplicate()
        self.switch(first)
        self.assertEqual(self.timeline()['sequence'], first)
        self.switch(second)
        before = (self.server._session.history, self.timeline())
        answer = self.dispatch('edits.apply', {'kind': 'delete', 'seg_id': '0', 'expected_revision': 1, 'sequence': first})
        self.assertEqual(answer['error']['code'], WRONG_SEQUENCE)
        self.assertIn('“Main copy”', answer['error']['message'])
        self.assertEqual((self.server._session.history, self.timeline()), before)
        answer = self.dispatch('edits.apply', {'kind': 'delete', 'seg_id': '0', 'expected_revision': 1})
        self.assertEqual(answer['error']['message'], 'This belongs to sequence “Main”, which is not open.')

    def change_script(self):
        self.script.write_text('# Hook\nZero sentence. First sentence. Second sentence.\n# Demo\nThird sentence.')
        self.shift = 1

    def test_script_change_with_fixes_in_both_sequences(self):
        self.ready()
        self.correct()
        short = self.short()
        self.switch(short)
        self.correct(1, 'Second words fixed.')
        self.change_script()
        _, summary = self.fresh(short)
        self.assertEqual(self.server._sequence(), short)
        pieces = [(s.seg_id, s.span_id, s.source_in_s, s.source_out_s) for s in self.server._last.segments]
        self.assertEqual(pieces, [('0', 1, 0, 2), ('1', 2, 2, 4)])
        self.assertEqual(len(summary['warnings']), 2)
        self.assertIn('The word fix “First sentence.” → “Fixed words here.”', summary['warnings'][0])
        self.assertIn('The word fix in step 2 is switched off', summary['warnings'][1])
        self.assertEqual([op['kind'] for op in self.server._session.history.ops], ['sequence_start', 'correct'])
        with self.assertRaisesRegex(HistoryError, 'The script changed after cue corrections'):
            self.fresh()

    def test_word_fix_in_another_sequence_can_be_made_undone_and_reopened(self):
        self.ready()
        short = self.short()
        self.switch(short)

        def texts():
            return [c['text'] for c in self.server.m_transcript_get({})['cues']]
        self.correct(0, 'Changed first.')
        self.assertIn('Changed first.', texts())
        self.server._move_history(-1)
        self.assertNotIn('Changed first.', texts())
        self.server._move_history(1)
        self.fresh(short)
        self.assertIn('Changed first.', texts())

    def test_replaced_take_is_left_out_and_comes_back(self):
        self.ready()
        short = self.short()
        self.sha = 'b' * 64
        _, summary = self.fresh(short)
        self.assertEqual(self.server._last.segments, [])
        self.assertIn('Take 1.mp4 changed', summary['warnings'][0])
        self.sha = 'a' * 64
        _, summary = self.fresh(short)
        self.assertEqual(len(self.server._last.segments), 2)
        self.assertEqual(summary['warnings'], [])

    def test_new_tall_sequence_is_1080_by_1920_in_reply_and_xml(self):
        self.ready()
        main_xml, tall_xml = self.root / 'main.xml', self.root / 'tall.xml'
        self.server.m_export({'out_xml': str(main_xml)})
        tall = self.server.m_sequences_create({'name': 'Tall one', 'shape': 'tall'})['sequence']
        self.assertEqual((tall['width'], tall['height']), TALL)
        self.switch(self.server.m_sequences_create({'name': 'Picked', 'width': 1080, 'height': 1920})['sequence']['id'])
        self.assertIn('tall', self.timeline())
        self.switch(MAIN)
        filled = self.short('Tall test', 3)
        self.switch(filled)
        self.assertEqual(self.timeline()['sequence_format'], {'width': 1080, 'height': 1920, 'fps': 30})
        with patch('graycut.export_tracks._verify_sources'):
            self.server.m_export({'out_xml': str(tall_xml)})
        xml = tall_xml.read_text()
        self.assertIn('<width>1080</width>', xml)
        self.assertIn('<height>1920</height>', xml)
        self.assertIn('<name>Tall test</name>', xml)
        self.switch(MAIN)
        self.assertEqual(self.timeline()['sequence_format'], {'width': 32, 'height': 32, 'fps': 30})
        self.assertIn('<name>thegraycut rough cut</name>', main_xml.read_text())
        for dims, stored in (((1440, 1080), (1920, 1080)), ((3840, 2160), (3840, 2160))):
            self.dims = dims
            self.fresh()
            wide = self.server.m_sequences_create({'name': 'Wide', 'shape': 'wide'})['sequence']
            self.assertEqual((wide['width'], wide['height']), stored)

    def test_a_size_that_fits_no_layout_is_refused_and_saves_nothing(self):
        self.ready()
        bad = ((1440, 1080), (1080, 1080), (2160, 3840), (720, 1280), (7680, 4320), (320, 180), (1296, 729), (1920, None),
               (None, None), (0, 0), (-1920, -1080), (1920.0, 1080.0), ('1920', '1080'), (True, True))
        for width, height in bad:
            with self.subTest(size=(width, height)), self.assertRaises(RpcError) as refused:
                self.server.m_sequences_create({'name': 'Odd', 'width': width, 'height': height})
            self.assertEqual((refused.exception.code, refused.exception.message), (INVALID_PARAMS, size_problem(width, height, True)))
        self.assertEqual([item['id'] for item in load_sequences(self.project)], [MAIN])

    def test_scale_limits_follow_the_picked_size_and_not_the_footage(self):
        self.dims = (3840, 2160)
        screen = self.root / 'screen.mp4'
        screen.write_bytes(b'screen')
        self.ready(media=[{'path': str(screen), 'role': 'screencast'}])
        self.fresh(self.short(size=(1920, 1080)))

        def edit(**op):
            self.server.m_edits_apply({'kind': 'timeline_edit', **op})
            return self.server._last

        last = edit(action='place', asset_id='screen', track_id='v2', start_frame=0)
        clip = next(c['id'] for c in last.layout['clips'] if c['asset_id'] == 'screen' and c['kind'] == 'video')
        motion = {'offset_x': 0, 'offset_y': 0, 'scale': .2}
        edit(action='clip_motion', clip_id=clip, motion=motion)
        edit(action='batch', steps=[{'action': 'clip_motion', 'clip_id': clip, 'motion': {**motion, 'scale': .25}}])
        snapshot = self.server.m_clipboard_copy({'clip_ids': [clip], 'expected_revision': self.server._session.history.revision})
        last = edit(action='paste_clips', snapshot=snapshot, start_frame=900)
        self.assertEqual([c['motion']['scale'] for c in last.layout['clips'] if c['asset_id'] == 'screen' and c['kind'] == 'video'],
                         [.25, .25])
        edit(kind='group', footprint=True, ops=[{'kind': 'adjust', 'seg_id': '0', 'edge': 'out', 'delta_ms': -200}])
        update = {'kind': 'screencast_update', 'run_id': 'run', 'moves': [], 'removals': [], 'effects': [], 'results': [],
                  'failed': [], 'report': {'moved': [], 'removed': [], 'out_of_footage': [], 'left': []}, 'elapsed_s': 0}
        chat._Draft(self.server, self.server._last, self.server._session).apply(action='clip_motion', clip_id=clip, motion=motion)
        history, sequence = self.server._session.history, self.server._sequence()
        artifact = result_path(self.project, 'run', sequence)
        artifact.parent.mkdir(parents=True)
        artifact.write_text(json.dumps(update))
        save_history(self.project, history.append(update), history.revision, sequence)
        self.fresh(sequence)
        self.assertEqual({entry['status'] for entry in self.server._last.edit_log}, {'applied'})
        with self.assertRaisesRegex(RpcError, 'within 1,000%'):
            edit(action='clip_motion', clip_id=clip, motion={**motion, 'scale': .3})

    def test_a_saved_batch_that_was_too_big_halfway_still_opens_the_same(self):
        screen = self.root / 'screen.mp4'
        screen.write_bytes(b'screen')
        self.ready(media=[{'path': str(screen), 'role': 'screencast'}])
        sequence = self.server.m_sequences_create({'name': 'Wide', 'shape': 'wide'})['sequence']['id']
        self.fresh(sequence)
        self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'place', 'asset_id': 'screen', 'track_id': 'v2', 'start_frame': 0})
        clip = next(c['id'] for c in self.server._last.layout['clips'] if c['asset_id'] == 'screen' and c['kind'] == 'video')
        batch = {'kind': 'timeline_edit', 'action': 'batch', 'steps': [
            {'action': 'clip_motion', 'clip_id': clip, 'motion': {'offset_x': 0, 'offset_y': 0, 'scale': scale}} for scale in (1, .2)]}
        with self.assertRaisesRegex(RpcError, 'Step 1: .*within 1,000%'):
            self.server.m_edits_apply(batch)
        history = self.server._session.history
        save_history(self.project, history.append(batch), history.revision, sequence)
        self.fresh(sequence)
        self.assertEqual({entry['status'] for entry in self.server._last.edit_log}, {'applied'})
        self.assertEqual(next(c for c in self.server._last.layout['clips'] if c['id'] == clip)['motion']['scale'], .2)

    def test_duplicate_replays_to_the_same_timeline_without_graphics(self):
        graphic, screen = self.root / 'graphic.mov', self.root / 'screen.mp4'
        graphic.write_bytes(b'graphic')
        screen.write_bytes(b'screen')
        with patch('graycut.motion_graphics.read_setup_files', return_value=[]):
            self.ready(media=[{'path': str(graphic), 'role': 'motion_graphics'}, {'path': str(screen), 'role': 'screencast'}])
        apply = self.server.m_edits_apply
        apply({'kind': 'timeline_edit', 'action': 'place', 'asset_id': 'screen', 'track_id': 'v2', 'start_frame': 0})
        placed = next(c['id'] for c in self.server._last.layout['clips'] if c['asset_id'] == 'screen' and c['kind'] == 'video')
        apply({'kind': 'timeline_edit', 'action': 'clip_opacity', 'clip_id': placed, 'video_fade_in_frames': 5})
        apply({'kind': 'timeline_edit', 'action': 'place', 'asset_id': 'graphic', 'track_id': 'v3', 'start_frame': 30,
               'policy': 'motion_graphics'})
        self.correct()
        source = self.timeline()
        words, cues = self.server.m_words_get({}), self.server.m_transcript_get({})
        copy = self.duplicate()
        self.switch(copy)
        result = self.timeline()
        self.assertFalse(self.server._session.history.status()['can_undo'])
        self.assertTrue(any(c['asset_id'] == 'graphic' for c in source['track_layout']['clips']))
        self.assertTrue(any(c['asset_id'] == 'screen' for c in result['track_layout']['clips']))
        self.assertEqual(self.without_graphics(result), self.without_graphics(source))
        self.assertEqual((self.server.m_words_get({}), self.server.m_transcript_get({})), (words, cues))

    @staticmethod
    def without_graphics(timeline):
        kept = {k: v for k, v in timeline.items() if k not in ('sequence', 'assets', 'track_layout', 'lost_files')}
        layout = timeline['track_layout']
        return kept, {**layout, 'clips': [c for c in layout['clips'] if c['asset_id'] != 'graphic']}

    def test_paste_into_another_sequence_works_or_refuses_cleanly(self):
        screen = self.root / 'screen.mp4'
        screen.write_bytes(b'screen')
        self.ready(media=[{'path': str(screen), 'role': 'screencast'}])
        self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'place', 'asset_id': 'screen', 'track_id': 'v2',
                                   'start_frame': 0})
        placed = next(c['id'] for c in self.server._last.layout['clips'] if c['asset_id'] == 'screen' and c['kind'] == 'video')
        snapshot = self.server.m_clipboard_copy({'clip_ids': [placed],
                                                 'expected_revision': self.server._session.history.revision})
        copy = self.server.m_sequences_create({'name': 'Empty', 'shape': 'wide'})['sequence']['id']
        self.switch(copy)
        revision = self.server._session.history.revision
        try:
            self.server.m_edits_apply({'kind': 'timeline_edit', 'action': 'paste_clips', 'snapshot': snapshot,
                                       'track_id': 'v2', 'start_frame': 0})
        except RpcError as exc:
            self.assertEqual(exc.code, INVALID_EDIT)
            self.assertEqual(self.server._session.history.revision, revision)
        self.fresh(copy)
        self.assertEqual(self.server._sequence(), copy)

    def test_ai_prepare_is_refused_once_a_second_sequence_exists(self):
        self.ready()
        self.server.m_sequences_create({'name': 'Second', 'shape': 'wide'})
        with self.assertRaises(RpcError) as refused:
            self.server._prepare_ai({})
        self.assertEqual((refused.exception.code, refused.exception.message),
                         (INVALID_EDIT, 'The AI edit cannot start once this project has more than one sequence.'))

    def test_feedback_notes_stay_in_their_sequence(self):
        self.ready()
        first, second = self.duplicate(), self.duplicate()
        self.switch(first)
        self.server.m_feedback_save({'text': 'Only here', 'target': {'kind': 'point', 'at': 1.0},
                                     'expected_revision': self.server._session.history.revision})
        self.assertEqual(len(self.server.m_feedback_list({})['notes']), 1)
        self.switch(second)
        self.assertEqual(self.server.m_feedback_list({})['notes'], [])

    def test_delete_refusals_and_trash(self):
        self.ready()
        copy = self.duplicate()
        with self.assertRaisesRegex(RpcError, 'The first sequence cannot be deleted.'):
            self.server.m_sequences_delete({'id': MAIN})
        self.switch(copy)
        with self.assertRaisesRegex(RpcError, 'Switch to another sequence'):
            self.server.m_sequences_delete({'id': copy})
        self.switch(MAIN)
        with self.assertRaises(RpcError) as unknown:
            self.server.m_sequences_delete({'id': 'abcdefabcdef'})
        self.assertEqual(unknown.exception.code, INVALID_PARAMS)
        folder, trash = self.project / 'sequences' / copy, self.root / 'trash'
        with patch.dict('os.environ', {'GRAYCUT_TRASH_DIR': str(trash)}):
            result = self.server.m_sequences_delete({'id': copy})
        self.assertEqual(([s['id'] for s in result['sequences']], result['warnings']), ([MAIN], []))
        self.assertFalse(folder.exists())
        self.assertEqual(set(self.server._points), {MAIN})
        self.assertTrue((trash / copy / 'edits.json').is_file())
        other = self.duplicate()
        with patch('graycut.sequences.move_to_trash', side_effect=OSError('no trash')):
            result = self.server.m_sequences_delete({'id': other})
        self.assertEqual([s['id'] for s in result['sequences']], [MAIN])
        self.assertIn('no trash', result['warnings'][0])

    def test_create_duplicate_delete_switch_refused_while_any_job_runs(self):
        self.ready()
        copy = self.duplicate()
        release = threading.Event()
        worker = threading.Thread(target=release.wait)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(release.set)

        def busy():
            self.server._busy, self.server._job = True, 'footage.map'
            return lambda: setattr(self.server, '_busy', False)

        def chatting():
            self.server._chat_worker = worker
            return lambda: setattr(self.server, '_chat_worker', None)

        def graphics():
            patcher = patch('graycut.graphics_jobs.live', return_value='A graphics job is running. Wait for it to finish.')
            patcher.start()
            return patcher.stop
        for start, name in ((busy, 'The running job'), (chatting, 'A chat answer'), (graphics, 'A graphics job')):
            stop = start()
            try:
                for call in (lambda: self.server.m_sequences_create({'name': 'X', 'shape': 'wide'}),
                             lambda: self.server.m_sequences_duplicate({'id': MAIN}),
                             lambda: self.server.m_sequences_delete({'id': copy}),
                             lambda: self.server.m_sequences_open({'id': copy})):
                    with self.assertRaises(RpcError) as refused:
                        call()
                    self.assertEqual(refused.exception.code, BUSY)
                    self.assertIn(name, refused.exception.message)
                self.server.m_sequences_rename({'id': copy, 'name': 'Renamed'})
                self.server.m_sequences_update({'id': copy, 'captions': {'on': True, 'style': 'boxed'}})
            finally:
                stop()
        self.assertEqual(load_sequences(self.project)[1]['captions'], {'on': True, 'style': 'boxed'})

    def test_sequences_open_create_duplicate_and_delete_while_screencasts_transcribe(self):
        self.ready()
        copy = self.duplicate()
        self.server._busy, self.server._job = True, 'media.prepare'
        self.addCleanup(setattr, self.server, '_busy', False)
        prepare = self.server._cancel.child()
        self.assertEqual(self.dispatch('sequences.open', {'id': copy})['result']['sequence'], copy)
        self.assertEqual(self.dispatch('sequences.open', {'id': MAIN})['result']['sequence'], MAIN)
        made = self.dispatch('sequences.create', {'name': 'X', 'shape': 'wide'})['result']['sequence']['id']
        twin = self.dispatch('sequences.duplicate', {'id': MAIN})['result']['sequence']['id']
        self.assertIn('result', self.dispatch('sequences.delete', {'id': made}))
        self.assertIn('result', self.dispatch('sequences.delete', {'id': twin}))
        self.assertEqual([item['id'] for item in load_sequences(self.project)], [MAIN, copy])
        self.server._cancel.cancel()
        self.assertTrue(prepare.cancelled())

    def test_edits_undo_captions_and_settings_work_while_screencasts_transcribe(self):
        self.ready()
        self.server._busy, self.server._job = True, 'media.prepare'
        self.addCleanup(setattr, self.server, '_busy', False)

        def state():
            history = load_history(self.project)
            return (history.revision, history.cursor, len(history.ops), self.server._last.segments[0].source_out_s,
                    next(c for c in self.timeline()['track_layout']['clips'] if c['id'] == 'audio:segment:0')['suppressed'],
                    self.server.m_transcript_get({})['cues'][0]['text'])
        self.assertEqual(state(), (0, 0, 0, 2, False, 'First sentence.'))
        self.dispatch('edits.apply', {'kind': 'adjust', 'seg_id': '0', 'edge': 'out', 'delta_ms': -500})
        self.assertEqual(state(), (1, 1, 1, 1.5, False, 'First sentence.'))
        self.dispatch('edits.undo', {})
        self.assertEqual(state(), (2, 0, 1, 2, False, 'First sentence.'))
        self.dispatch('edits.redo', {})
        self.assertEqual(state(), (3, 1, 1, 1.5, False, 'First sentence.'))
        cue = self.server.m_transcript_get({})['cues'][0]
        self.dispatch('transcript.correct', {'id': cue['id'], 'text': 'Fixed words.', 'revision': 3})
        self.assertEqual(state(), (4, 2, 2, 1.5, False, 'Fixed words.'))
        self.dispatch('edits.apply', {'kind': 'timeline_edit', 'action': 'batch', 'steps': [
            {'action': 'audio_enabled', 'clip_id': 'audio:segment:0', 'enabled': False}],
            'chat': {'question': 'q1', 'summary': 'Mute it.'}})
        self.assertEqual(state(), (5, 3, 3, 1.5, True, 'Fixed words.'))
        answer = load_history(self.project).ops[-1]['id']
        self.dispatch('edits.undo_steps', {'op_ids': [answer], 'expected_revision': 5})
        self.assertEqual(state(), (6, 2, 3, 1.5, False, 'Fixed words.'))
        self.dispatch('broll.settings.save', {'notes': 'Show the terminal.', 'selected_section_ids': []})
        self.assertEqual(load_settings(self.project), {'notes': 'Show the terminal.', 'selected_section_ids': []})

    def test_a_running_job_still_refuses_what_it_could_lose(self):
        self.ready()
        self.addCleanup(setattr, self.server, '_busy', False)
        edits = ('edits.apply', 'edits.undo', 'edits.undo_steps', 'edits.redo', 'transcript.correct', 'broll.settings.save')
        for job, methods in (('media.prepare', ('media.add', 'media.hide', 'media.enable', 'lexicon.save')),
                             ('export', edits), ('broll.run', edits)):
            self.server._busy, self.server._job = True, job
            for method in methods:
                with self.subTest(job=job, method=method):
                    self.assertEqual(self.dispatch(method, {})['error']['code'], BUSY)

    def test_a_waiting_graphics_fix_or_the_records_update_is_named_when_it_blocks_sequences(self):
        self.ready()
        copy = self.duplicate()
        self.addCleanup(graphics_jobs._busy.clear)
        self.addCleanup(graphics_jobs._jobs.clear)
        graphics_jobs._jobs['j1'] = SimpleNamespace(record={'state': 'waiting_choice'})
        for state, message in (('waiting_choice', 'A graphics fix is waiting for your answer in the chat. Answer it or stop it first.'),
                               ('running', 'A graphics job is running. Wait for it to finish.')):
            graphics_jobs._jobs['j1'].record['state'] = state
            with self.assertRaises(RpcError) as refused:
                self.switch(copy)
            self.assertEqual((refused.exception.code, refused.exception.message), (BUSY, message))
        graphics_jobs._jobs.clear()
        graphics_jobs._busy['repo'] = 'migration'
        with self.assertRaises(RpcError) as refused:
            self.server.m_sequences_create({'name': 'X', 'shape': 'wide'})
        self.assertEqual(refused.exception.message, 'The graphics records are being updated. Wait for the update to finish.')


def same_audio(test, server, sequence):
    from graycut.render import audio_filter
    long = server._last.segments
    server.m_sequences_open({'id': sequence})
    short = server._last.segments
    test.assertTrue(short)
    for a, b in zip(long, short):
        test.assertEqual((a.kind, a.source_in_s, a.source_out_s, a.timeline_speed),
                         (b.kind, b.source_in_s, b.source_out_s, b.timeline_speed))
        test.assertEqual(audio_filter(a.kind), audio_filter(b.kind))


class ScriptedAudioTests(Fixture):
    def test_short_audio_matches_the_long_cut_in_scripted_projects(self):
        self.ready()
        same_audio(self, self.server, self.short())


class DerivedScriptTests(Fixture):
    def build(self, *args, **kwargs):
        result = super().build(*args, **kwargs)
        result[0].derived_script = ('Generated copy.\n', {'markdown_sha': 'generated'})
        return result

    def test_switching_sequences_keeps_a_hand_edited_derived_script(self):
        self.server.m_project_open({'project': str(self.project), 'inputs': [str(self.take)], 'script': None})
        self.server._align()
        script, provenance = self.project / AUTOSCRIPT_MD, self.project / 'cache' / AUTOSCRIPT_PROVENANCE
        self.assertEqual(script.read_text(), 'Generated copy.\n')
        script.write_text('My manual edit.\n')
        stamp = provenance.read_bytes()
        copy = self.duplicate()
        self.switch(copy)
        self.switch(MAIN)
        self.assertEqual(script.read_text(), 'My manual edit.\n')
        self.assertEqual(provenance.read_bytes(), stamp)


class SwitchReplyTests(Fixture):
    def test_switch_reply_carries_only_what_the_app_reads(self):
        self.ready()
        copy = self.duplicate()
        for target in (copy, copy, MAIN):
            self.assertEqual(set(self.switch(target)), {'summary', 'warnings', 'seconds', 'sequence'})


class ReplayFixture(Fixture):
    def assert_equals_full_replay(self):
        last, history = self.server._last, self.server._session.history
        full = replay_edits(last.base, history.active, last.ctx)
        audit_post_edit(full.segments, last.st.spoken_by_asset, last.ctx.span_by_id, last.ctx.tokens)
        for name in ('layout', 'segments', 'media', 'overlays', 'assets', 'corrections', 'constraints', 'behind'):
            self.assertEqual(getattr(last, name), getattr(full, name), name)
        self.assertEqual(last.edit_log, full.log)
        self.assertEqual(last.checkpoint, (history, full.checkpoint))

    def replayed(self, action, *args):
        with patch('graycut.server.replay_edits', wraps=replay_edits) as replay:
            action(*args)
        self.assert_equals_full_replay()
        return [(len(call.args[1]), call.kwargs['start'] is not None) for call in replay.call_args_list
                if 'mark_every' in call.kwargs]

    def screen(self, name='screen.mp4', role='screencast'):
        path = self.root / name
        path.write_bytes(b'screen')
        return self.server.m_media_add({'paths': [str(path)], 'role': role})

    def assert_equals_fresh_open(self):
        shown, log, sequence = self.timeline(), self.server._last.edit_log, self.server._sequence()
        self.fresh(sequence)
        self.assertEqual((self.timeline(), self.server._last.edit_log), (shown, log))


class ReplaySpeedTests(ReplayFixture):
    def build(self, *args, **kwargs):
        st, base, spans, stats, forces = super().build(*args, **kwargs)
        st.assets[0].duration_s = 100
        return st, base, spans, stats, forces

    def setUp(self):
        super().setUp()
        self.script.write_text(' '.join(f'Line number {i} here.' for i in range(40)))
        ops = [self.gain(-(1 + i % 6), id=i) for i in range(1, 101)]
        save_history(self.project, EditHistory(ops, 100, 101, 1), 0)
        self.fresh()
        self.assertEqual([entry['status'] for entry in self.server._last.edit_log], ['applied'] * 100)

    def gain(self, gain_db, **fields):
        return dict(kind='timeline_edit', action='track_settings', track_id='a1', gain_db=gain_db, **fields)

    def undo_is_short(self):
        (count, resumed), = self.replayed(self.server._move_history, -1)
        self.assertTrue(resumed)
        self.assertLessEqual(count, 12)

    def test_undo_after_reopen_resumes_from_a_nearby_saved_point(self):
        before = self.timeline()
        for _ in range(10):
            self.undo_is_short()
        for _ in range(10):
            self.assertEqual(self.replayed(self.server._move_history, 1), [(0, True)])
        self.assertEqual({**self.timeline(), 'revision': 0}, {**before, 'revision': 0})
        self.server._move_history(-1)
        self.replayed(self.server.m_edits_apply, self.gain(3))
        self.assertFalse(self.server._session.history.status()['can_redo'])
        self.undo_is_short()
        self.assert_equals_fresh_open()

    def test_a_full_walk_back_stays_short_and_bounded(self):
        with patch('graycut.server.replay_edits', wraps=replay_edits) as replay:
            for _ in range(100):
                self.server._move_history(-1)
                self.assertLessEqual(len(self.server._points[MAIN][2]), 32)
        self.assertLessEqual(max(len(call.args[1]) for call in replay.call_args_list), 16)
        self.assert_equals_full_replay()

    def test_a_return_to_main_replays_nothing(self):
        short = self.short()
        for _ in range(3):
            before, log = self.timeline(), self.server._last.edit_log
            self.replayed(self.switch, short)
            self.assertEqual(self.replayed(self.switch, MAIN), [(0, True)])
            self.assertEqual((self.timeline(), self.server._last.edit_log), (before, log))
            self.undo_is_short()

    def test_a_return_sees_what_changed_while_away(self):
        self.switch(short := self.short())
        for change in (lambda history: history.move(-1), lambda history: history.append(self.gain(5))):
            history = load_history(self.project)
            save_history(self.project, change(history), history.revision)
        self.assertEqual(self.replayed(self.switch, MAIN), [(4, True)])
        self.assertEqual(self.server._last.edit_log[-1]['id'], 101)
        self.assert_equals_fresh_open()
        self.switch(short)
        self.screen()
        self.switch(MAIN)
        self.assertIn('screen', self.server._last.assets)
        self.assert_equals_full_replay()
        self.undo_is_short()
        self.assert_equals_fresh_open()

    def test_a_return_sees_an_outside_clip_replaced_or_put_back(self):
        clip = self.root / 'clip.mp4'
        clip.write_bytes(b'original')

        def probe(path, *args, **kwargs):
            asset, sha = self.asset(path, *args, **kwargs), hashlib.sha256(Path(path).read_bytes()).hexdigest()
            return replace(asset, id=f'clip-{sha}', sha256=sha) if asset.id == 'clip' else asset

        self.enterContext(patch('graycut.broll_media.ingest.external_asset', side_effect=probe))
        self.server.m_edits_apply({'kind': 'insert', 'path': str(clip), 'after_seg_id': '0'})
        first, second = self.duplicate(), self.duplicate()
        for copy, content in ((first, b'original'), (first, b'replaced'), (second, b'replaced'), (second, b'original')):
            with self.subTest(first=copy == first, content=content):
                self.switch(MAIN)
                clip.write_bytes(content)
                self.switch(copy)
                shown = any(segment.kind == 'external' for segment in self.server._last.segments)
                warned = any('changed since this sequence was made' in w for w in self.server._last.warnings)
                self.assertEqual((shown, warned), (content == b'original', content == b'replaced'))
                self.assert_equals_full_replay()

    def test_a_failed_switch_keeps_the_old_sequence_and_its_points(self):
        short, last = self.short(), self.server._last
        with patch('graycut.server.write_edited_transcript', side_effect=OSError('disk full')):
            with self.assertRaisesRegex(OSError, 'disk full'):
                self.switch(short)
        self.assertEqual(self.server._sequence(), MAIN)
        self.assertIs(self.server._last, last)
        self.undo_is_short()
        self.replayed(self.switch, short)
        self.assertEqual(self.replayed(self.switch, MAIN), [(0, True)])

    def test_build_cut_and_project_open_forget_every_point(self):
        self.switch(self.short())
        self.switch(MAIN)
        self.assertEqual(len(self.server._points), 2)
        self.assertEqual(self.replayed(self.server._align), [(100, False)])
        self.assertEqual(set(self.server._points), {MAIN})
        self.server.m_project_open({'project': str(self.project), 'inputs': [str(self.take)], 'script': str(self.script)})
        self.assertEqual(self.server._points, {})

    def test_edits_undo_and_switches_while_a_screencast_is_prepared(self):
        self.screen()
        short, started, release = self.short(), threading.Event(), threading.Event()

        def prepare(*args):
            started.set()
            self.assertTrue(release.wait(10))
            return {'id': 'screen', 'readiness': 'ready'}

        results = []
        with patch('graycut.broll_media.prepare_screencast', side_effect=prepare):
            self.server._busy, self.server._job = True, 'media.prepare'
            worker = threading.Thread(target=lambda: results.append(self.server._prepare_media({'media_ids': ['screen']})))
            worker.start()
            try:
                self.assertTrue(started.wait(10))
                self.replayed(self.server.m_edits_apply, self.gain(4))
                self.undo_is_short()
                self.replayed(self.switch, short)
                self.replayed(self.server.m_edits_apply, self.gain(2))
                self.undo_is_short()
                self.assertEqual(self.replayed(self.switch, MAIN), [(0, True)])
                self.undo_is_short()
            finally:
                release.set()
                worker.join(10)
                self.server._busy = False
        self.assertEqual(results, [{'media': [{'id': 'screen', 'readiness': 'ready'}]}])
        self.assert_equals_full_replay()
        self.undo_is_short()
        self.assert_equals_fresh_open()


class RandomReplayTests(ReplayFixture):
    def step(self, rng, number):
        server, last = self.server, self.server._last
        layout = server._track_layout(last)
        clip = rng.choice([c for c in layout['clips'] if c['kind'] == 'video'])['id']
        lane = rng.choice([t['id'] for t in layout['tracks'] if t['kind'] == 'video'])
        segment = rng.choice(last.segments)
        overlay = rng.choice(last.overlays).clip_id if last.overlays else 'none'

        def edit(**op):
            return lambda: server.m_edits_apply(op)

        def import_graphics():
            (self.root / 'render' / f'{number + 10:03}__Hook__S{number}.mov').write_bytes(b'graphic')
            server.m_motion_graphics_import({'folder': str(self.root / 'render')})

        def new_cut():
            self.tail, self.shift = rng.randrange(6), 0
            self.script.write_text(self.text)
            if rng.random() < 0.3:
                SequenceServerTests.change_script(self)
            server._align()

        def undo_then_edit():
            server._move_history(-1)
            server.m_edits_apply({'kind': 'mark', 'seg_id': segment.seg_id, 'mark': 'needs-review'})

        steps = {
            'move': edit(kind='timeline_edit', action='move', clip_id=clip, track_id=lane, start_frame=rng.randrange(300)),
            'place': edit(kind='timeline_edit', action='place', asset_id='screen', track_id=lane, start_frame=rng.randrange(300)),
            'gain': edit(kind='timeline_edit', action='track_settings', track_id='a1', gain_db=rng.randrange(-9, 0)),
            'track': edit(kind='timeline_edit', action='add_track', track_kind='video'),
            'split': edit(kind='split', seg_id=segment.seg_id, at_s=(segment.source_in_s + segment.source_out_s) / 2),
            'adjust': edit(kind='adjust', seg_id=segment.seg_id, edge=rng.choice(['in', 'out']), delta_ms=rng.choice([-200, 200])),
            'overlay': edit(kind='overlay_place', clip=asdict(OverlayClip(f'o{number}', 'screen', 0, 1, rng.randrange(60), 30, 1))),
            'opacity': edit(kind='overlay_props', clip_id=overlay, opacity=rng.choice([0.5, 1.0])),
            'cut overlay': edit(kind='overlay_delete', clip_id=overlay),
            'correct': lambda: self.correct(0, f'Fixed words {number}.'),
            'add': lambda: self.screen(rng.choice(['screen.mp4', 'extra.mp4', f'new{number}.mp4'])),
            'hide': lambda: server.m_media_hide({'media_id': rng.choice([*server._visible_media(), 'none'])}),
            'enable': lambda: server.m_media_enable({'media_id': 'screen', 'enabled': rng.random() < 0.5}),
            'graphics': import_graphics,
            'new cut': new_cut,
            'undo': lambda: server._move_history(-1),
            'redo': lambda: server._move_history(1),
            'undo, edit': undo_then_edit,
            'switch': lambda: self.switch(self.other if server._sequence() == MAIN else MAIN),
        }
        weights = {'undo': 5, 'redo': 3, 'switch': 3, 'new cut': 2, 'track': 0.5}
        name = rng.choices(list(steps), [weights.get(name, 1) for name in steps])[0]
        return name, steps[name]

    def test_random_histories_in_two_sequences_match_a_full_replay_after_every_step(self):
        self.enterContext(patch('graycut.motion_graphics._video_duration', return_value=1))
        folder, self.text, reused, continued, done = self.root, self.script.read_text(), 0, 0, set()

        def closely_marked(*args, mark_every=0, **kwargs):
            return replay_edits(*args, mark_every=min(mark_every, 3), **kwargs)

        for seed in range(10):
            rng, self.root = random.Random(seed), folder / str(seed)
            (self.root / 'render').mkdir(parents=True)
            self.shift = self.tail = 0
            self.script.write_text(self.text)
            self.fresh()
            self.screen()
            self.other = self.duplicate() if seed % 2 else self.short()
            for number in range(120):
                name, action = self.step(rng, number)
                with self.subTest(seed=seed, number=number, step=name), \
                        patch('graycut.server.replay_edits', wraps=closely_marked) as replay:
                    try:
                        action()
                        done.add(name)
                    except (RpcError, HistoryError):
                        pass
                    remaining = [len(call.args[1]) for call in replay.call_args_list
                                 if 'mark_every' in call.kwargs and call.kwargs['start'] and call.kwargs['start'].log]
                    reused += len(remaining)
                    continued += sum(map(bool, remaining))
                    self.assert_equals_full_replay()
        self.assertEqual(len(done), 19)
        self.assertGreater(reused, 200)
        self.assertGreater(continued, 20)


class AiEditSequenceTests(unittest.TestCase):
    def setUp(self):
        from test_ai_layout_replay import AILayoutReplayTests
        self.case = AILayoutReplayTests('run')
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.case.arrange(True)
        self.server = Server(io.StringIO())
        self.server.m_project_open({'project': str(self.case.project), 'inputs': [self.case.asset.path], 'script': None})
        self.server._align()

    def test_short_audio_matches_the_long_cut_in_ai_edit_projects(self):
        last = self.server._last
        op = sequence_start_op(last, last.ctx, last.assets, last.st.script_sha,
                               self.server._session.history.source_generation, keep_tracks=False)
        short = self.server._add_sequence(op, 'Short', TALL, {'on': True, 'style': 'default'})['sequence']['id']
        same_audio(self, self.server, short)

    def test_ai_edit_project_never_calls_a_provider_and_refuses_first_only_jobs(self):
        fail = AssertionError('a provider was called')
        with patch('graycut.ai_edit.run_provider', side_effect=fail), \
                patch('graycut.ai_provider.run_provider', side_effect=fail):
            made = self.server.m_sequences_create({'name': 'Empty', 'shape': 'wide'})['sequence']['id']
            copy = self.server.m_sequences_duplicate({'id': MAIN})['sequence']['id']
            self.server.m_sequences_open({'id': copy})
            self.server.m_sequences_open({'id': MAIN})
            self.server.m_sequences_open({'id': made})
            calls = {
                'ai.run': lambda: self.server._run_ai({'provider': 'fake', 'prompt': 'x'}),
                'plan.coverage': lambda: self.server._plan_coverage({}),
                'broll.keep': lambda: self.server._keep_broll({}),
                'motion_graphics.import': lambda: self.server.m_motion_graphics_import({}),
                'graphics.migrate': lambda: self.server.m_graphics_migrate({}),
                'broll.run': lambda: self.server._run_broll({'section_ids': [], 'provider': 'p', 'model': 'm',
                                                             'replan_graphics': True}),
                'project.open': lambda: self.server.m_project_open({
                    'project': str(self.case.project), 'inputs': [self.case.asset.path], 'script': None,
                    'sequence': made, 'expected_revision': 1}),
            }
            for name, call in calls.items():
                with self.subTest(name=name):
                    with self.assertRaises(RpcError) as refused:
                        call()
                    self.assertEqual(refused.exception.code, INVALID_EDIT)
                    self.assertIn('works only in the first sequence', refused.exception.message)
            self.server.m_sequences_open({'id': copy})
            summary = self.server._prepare_ai({})
            self.assertEqual(summary['sequence'], copy)


class ChatSequenceTests(test_chat.ChatCase):
    def test_chat_action_from_another_sequence_is_refused_and_named(self):
        alpha = self.result('sequences.duplicate', id=MAIN)['sequence']['id']
        beta = self.result('sequences.duplicate', id=MAIN)['sequence']['id']
        self.result('sequences.rename', id=alpha, name='Alpha')
        self.result('sequences.rename', id=beta, name='Beta')
        self.result('sequences.open', id=alpha)
        revision = self.server._session.history.revision
        reference = self.result('reference.capture', target={'kind': 'point', 'at': 1.0}, expected_revision=revision,
                                sequence=alpha)['reference']

        def model(prompt, call, options):
            call('edit', {'summary': 'Remove the first sentence.', 'steps': [{'do': 'delete', 'clip_ids': ['segment:0']}]})
            call('offer_job', {'kind': 'export_xml'})
            return {'text': 'Done.'}

        def question(prompt, call, options):
            call('ask', {'question': 'Which one?', 'choices': [{'label': 'A'}, {'label': 'B'}]})
            return {'text': 'Pick one.'}
        answer = self.ask(reply=model, sequence=alpha)
        asked = self.ask('Which?', reply=question, sequence=alpha)
        self.assertEqual((answer['edits'][0]['sequence'], answer['job']['sequence'], asked['ask']['sequence'],
                          reference['sequence']), (alpha, alpha, alpha, alpha))
        self.result('sequences.open', id=beta, sequence=beta)
        code, message = self.refused('edits.undo_steps', op_ids=[answer['edits'][0]['op_id']],
                                     expected_revision=self.server._session.history.revision, sequence=alpha)
        self.assertEqual((code, message), (WRONG_SEQUENCE, 'This belongs to sequence “Alpha”, which is not open.'))
        code, message = self.refused('chat.job', chat_id=self.history.stem, message_id=answer['id'], state='started',
                                     sequence=beta)
        self.assertEqual(message, 'This was offered in sequence “Alpha”. Open it to run it.')
        code, message = self.refused('chat.send', parts=[{'text': 'Option 1: A'}], playhead_s=0, selected_clip_ids=[],
                                     provider='claude', model='claude-haiku-5-5', sequence=beta)
        self.assertEqual(message, 'This question was asked in sequence “Alpha”. Open it to answer.')
        self.result('sequences.open', id=MAIN, sequence=beta)
        self.ask('Which?', reply=question)
        self.result('sequences.open', id=beta)
        code, message = self.refused('chat.send', parts=[{'text': 'Option 1: A'}], playhead_s=0, selected_clip_ids=[],
                                     provider='claude', model='claude-haiku-5-5', sequence=beta)
        self.assertEqual(message, 'This question was asked in sequence “Main”. Open it to answer.')
        found = self.result('reference.resolve', reference=reference, sequence=beta)
        self.assertEqual(found, {'unresolved': 'sequence', 'note': 'This was marked in sequence “Alpha”.'})
        layout, active, rejected, place = chat._replay_inputs(self.server, self.server._session)
        record = {'id': 'x', 'role': 'assistant', 'status': 'done', 'parts': [{'text': 'Old.'}],
                  'edits': [{'kind': 'timeline', 'op_id': 1, 'summary': 'An old change.'}]}
        replayed = '\n'.join(chat._replay([record], layout, active, rejected, place))
        self.assertIn('An old change. (made in sequence “Main”)', replayed)
        self.result('sequences.open', id=MAIN, sequence=beta)
        replayed = '\n'.join(chat._replay([record], *chat._replay_inputs(self.server, self.server._session)))
        self.assertNotIn('made in sequence', replayed)


    def test_chat_refuses_first_only_jobs_in_another_sequence(self):
        other = self.result('sequences.duplicate', id=MAIN)['sequence']['id']
        self.result('sequences.open', id=other)
        turn = SimpleNamespace(server=self.server)
        for call in (lambda: chat._offer(turn, None, {'kind': 'reprocess'}),
                     lambda: chat._graphics_undo(turn, None, {})):
            with self.assertRaisesRegex(ValueError, 'only in the first sequence'):
                call()

if __name__ == '__main__':
    unittest.main()
