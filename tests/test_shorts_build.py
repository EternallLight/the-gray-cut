import hashlib
import io
import json
import tempfile
import threading
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_waveform_async import Wire
from test_shorts_server import VALID, ShortsFixture, idea, sentence_start

from graycut import server as server_module, shorts
from graycut.broll_run import BrollRun, result_path
from graycut.broll_sections import ScriptSection, whole_sequence_section
from graycut.broll_timeline import OverlayClip
from graycut.edits import load_history
from graycut.models import Asset, Attempt, EditSegment
from graycut.reconciler import _greedy_window
from graycut.script_norm import normalize_script
from graycut.sequences import FPS, MAIN, PER_SEQUENCE, load_sequences
from graycut.server import BUSY, INVALID_EDIT, INVALID_PARAMS, RpcError, Server
from graycut.words import corrected_by_asset

WORDS_CHANGED = ('The words under this idea changed since Find shorts (a script, dictionary or transcription '
                 'change). Run Find shorts again.')


def no_match(calls, cost=None):
    def run(name, prompt, tools, call, **kwargs):
        calls.append((prompt, [tool['name'] for tool in tools]))
        eligible = json.loads(prompt.split('Context:\n')[1])['eligible']
        call('section_draft', {'matches': [], 'excluded': [],
                               'unmatched': [{'start_frame': a, 'end_frame': b, 'reason': 'No match'} for a, b in eligible]})
        return {'total_cost_usd': 0.2} if cost is None else cost
    return run


def broken(*args, **kwargs):
    raise RuntimeError('picker broke')


class BuildFixture(ShortsFixture):
    sha, shift = None, 0
    moved = {}

    def build(self, *args, **kwargs):
        text = self.script.read_text()
        spans, tokens = normalize_script(text)
        asset = Asset('1', str(self.take.resolve()), '1.mp4', 120, '30/1', '30/1', 30, 1920, 1080, 48000, 1,
                      self.sha or hashlib.sha256(self.take.read_bytes()).hexdigest())
        spoken = {'1': [replace(w, start=w.start + self.moved.get(w.idx, 0)) for w in self.spoken()]}
        attempts, base = [], []
        for k, span in enumerate(spans[self.shift:]):
            window = _greedy_window(tokens[span.lo:span.hi], spoken['1'], k * 4)
            attempts.append(Attempt('1', span.span_id, k * 4, k * 4 + 4, 1, 1, selected=True,
                                    matched_idxs=window.matched_idxs, matched_pairs=window.pairs))
            base.append(EditSegment('1', span.span_id, sentence_start(k) - 0.2, sentence_start(k) + 9.7, 0, 0, 1,
                                    seg_id=str(span.span_id)))
        span_by_id = {s.span_id: s for s in spans}
        corrected = corrected_by_asset(attempts, tokens, span_by_id, spoken)
        st = SimpleNamespace(assets=[asset], by_id={'1': asset}, spoken_by_asset=spoken, corrected=corrected,
                             regions_by_asset={}, tokens=tokens, script_sha=hashlib.sha256(text.encode()).hexdigest(),
                             spans=spans, attempts=attempts)
        return st, base, span_by_id, {}, {}

    @property
    def project(self):
        return self.root / 'project'

    def reopen(self, sequence=None):
        self.server = Server(io.StringIO())
        payload = {'project': str(self.project), 'inputs': [str(self.take)], 'script': str(self.script)}
        if sequence is not None:
            payload['sequence'] = sequence
        self.server.m_project_open(payload)
        return self.server._align()

    def found(self):
        self.provider([VALID])
        self.find()
        return self.ideas_file()['ideas']

    def create(self, index=0, **params):
        return self.server.m_shorts_create({'idea_id': self.ideas_file()['ideas'][index]['id'], **params})

    def built(self, index=0):
        return self.ideas_file()['ideas'][index]['built']

    def correct(self, index, text):
        cue = self.server.m_transcript_get({})['cues'][index]
        return self.server.m_transcript_correct({'id': cue['id'], 'text': text,
                                                 'revision': self.server._session.history.revision})

    def words(self):
        return ' '.join(w['text'] for w in self.server.m_words_get({})['words'])

    def written(self):
        return {str(p.relative_to(self.project)): p.read_bytes() for p in self.project.rglob('*') if p.is_file()}

    def refused(self, call, code=INVALID_EDIT):
        before = self.written()
        with self.assertRaises(RpcError) as caught:
            call()
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.written(), before)
        return caught.exception.message

    def main_files(self):
        files = {k: v for k, v in self.written().items()
                 if k != 'edits.json' and any(k == n or k.startswith(n + '/') for n in PER_SEQUENCE)}
        history = load_history(self.project)
        return {**files, 'edits.json': (history.ops, history.cursor, history.revision)}

    def other(self):
        return self.server.m_sequences_create({'name': 'Other', 'shape': 'wide'})['sequence']['id']


class ShortsBuildTests(BuildFixture):
    def test_create_makes_a_tall_short_with_captions_on_and_marks_the_idea(self):
        idea = self.found()[0]
        revision = self.server._session.history.revision
        main = self.main_files()
        reply = self.create()
        sid = reply['sequence']['id']
        entry = load_sequences(self.project)[-1]
        self.assertEqual(entry, {'id': sid, 'name': 'First', 'width': 1080, 'height': 1920,
                                 'captions': {'on': True, 'style': 'default'}, 'shorts_layout': 'face_card', 'fps': FPS})
        self.assertEqual({**reply['sequence'], 'fps': FPS}, entry)
        self.assertEqual([s['id'] for s in reply['sequences']], [MAIN, sid])
        self.assertEqual(reply['sequences'][-1]['shorts_layout'], 'face_card')
        ops = load_history(self.project, sid).ops
        self.assertEqual([op['kind'] for op in ops], ['sequence_start'])
        op, ranges = ops[0], [r for piece in idea['pieces'] for r in piece['ranges']]
        self.assertEqual([(s['asset_id'], s['source_in_s'], s['source_out_s'], s['timeline_speed'], s['kind'], s['span_id'])
                          for s in op['segments']],
                         [(r['asset_id'], r['source_in_s'], r['source_out_s'], r['speed'], r['kind'], r['span_id'])
                          for r in ranges])
        self.assertEqual({s['source_sha256'] for s in op['segments']}, {hashlib.sha256(self.take.read_bytes()).hexdigest()})
        self.assertEqual(len({s['seg_id'] for s in op['segments']}), len(ranges))
        self.assertEqual(op['script_sha'], self.server._source.st.script_sha)
        self.assertEqual((op['corrections'], op['constraints'], op['overlays']), (idea['corrections'], [], []))
        self.assertEqual([c['origin_id'] for c in op['layout']['clips'] if c['kind'] == 'video'],
                         [s['seg_id'] for s in op['segments']])
        self.assertEqual((self.built()['sequence'], self.built()['fill']), (sid, None))
        self.assertEqual(self.server._sequence(), MAIN)
        self.assertEqual(self.server._session.history.revision, revision)
        self.assertEqual(self.main_files(), main)

    def test_create_saves_each_requested_layout(self):
        self.found()
        for layout in ('face_card', 'talking_head_below', 'wide_slice', 'headless'):
            with self.subTest(layout=layout):
                reply = self.create(layout=layout)
                entry = reply['sequence']
                self.assertEqual(entry.get('shorts_layout'), layout)
                self.assertEqual(load_sequences(self.project)[-1], {**entry, 'fps': FPS})
                self.assertEqual(reply['sequences'][-1].get('shorts_layout'), layout)
                with patch.dict('os.environ', {'GRAYCUT_TRASH_DIR': str(self.root / 'trash')}):
                    self.server.m_sequences_delete({'id': entry['id']})

    def test_invalid_layout_is_refused_without_changing_the_project(self):
        self.found()
        for layout in ('split', '', None, True, 1, [], {}):
            with self.subTest(layout=layout):
                message = self.refused(lambda: self.create(layout=layout), INVALID_PARAMS)
                self.assertIn('layout must be one of', message)

    def test_reopening_the_project_reports_the_saved_layout(self):
        self.found()
        sid = self.create(layout='wide_slice')['sequence']['id']
        self.reopen(sid)
        listed = {item['id']: item for item in self.server.m_sequences_list({})['sequences']}
        self.assertEqual(listed[sid].get('shorts_layout'), 'wide_slice')
        self.assertEqual(self.server.m_timeline_get({})['tall'].get('layout'), 'wide_slice')

    def test_built_words_equal_the_sheet_text(self):
        self.correct(0, 'Apple bread candles dragon.')
        idea = self.found()[0]
        sid = self.create()['sequence']['id']
        self.server.m_sequences_open({'id': sid})
        self.assertEqual(self.words(), ' '.join(p['text'] for p in idea['pieces']))
        self.assertIn('candles', self.words())

    def test_long_cut_edits_after_find_do_not_change_the_build(self):
        idea = self.found()[0]
        self.server.m_edits_apply({'kind': 'delete', 'seg_id': '1'})
        self.edit('move', clip_id='segment:4', start_frame=3000)
        self.correct(0, 'Apple bread candles dragon.')
        sid = self.create()['sequence']['id']
        self.server.m_sequences_open({'id': sid})
        self.assertEqual(self.words(), ' '.join(p['text'] for p in idea['pieces']))
        self.assertNotIn('candles', self.words())
        ranges = [r for piece in idea['pieces'] for r in piece['ranges']]
        self.assertEqual([(s.asset_id, s.source_in_s, s.source_out_s) for s in self.server._last.segments],
                         [(r['asset_id'], r['source_in_s'], r['source_out_s']) for r in ranges])

    def test_create_reads_no_sequence(self):
        self.server.m_edits_apply({'kind': 'delete', 'seg_id': '5'})
        self.found()
        listed = [s['id'] for s in load_sequences(self.project)]
        calls = []

        def recorder(name, real):
            def record(*args, **kwargs):
                calls.append((name, args, kwargs))
                return real(*args, **kwargs)
            return record

        import graycut.edits as edits
        import graycut.server as server
        targets = {'graycut.edits.replay_edits': edits.replay_edits, 'graycut.server.replay_edits': server.replay_edits,
                   'graycut.edits.load_history': edits.load_history, 'graycut.server.load_history': server.load_history,
                   'graycut.server.build_segments': server.build_segments}
        for target, real in targets.items():
            self.enterContext(patch(target, side_effect=recorder(target.rsplit('.', 1)[1], real)))
        self.enterContext(patch('graycut.server.change_bin',
                                side_effect=lambda *a, **k: calls.append(('change_bin', a, k)) or self.server._session.bin))
        sid = self.create()['sequence']['id']
        names = [name for name, _, _ in calls]
        self.assertNotIn('replay_edits', names)
        self.assertNotIn('build_segments', names)
        self.assertEqual(names.count('change_bin'), 1)
        for name, args, kwargs in calls:
            if name == 'load_history':
                sequence = args[1] if len(args) > 1 else kwargs.get('sequence', MAIN)
                self.assertNotIn(sequence, listed)
                self.assertEqual(sequence, sid)

    def test_refuses_a_changed_take_and_names_it(self):
        self.found()
        self.sha = 'b' * 64
        self.reopen()
        message = self.refused(self.create)
        self.assertIn('1.mp4', message)
        self.assertFalse((self.project / 'sequences').exists() and any((self.project / 'sequences').iterdir()))

    def test_refuses_a_take_replaced_on_disk_since_find(self):
        self.found()
        self.take.write_bytes(self.take.read_bytes() + b'replaced')
        message = self.refused(self.create)
        self.assertEqual(message, 'The take 1.mp4 changed since Find shorts. Run Find shorts again.')
        self.assertIsNone(self.built())

    def test_refuses_when_the_script_renumbers_the_sentences(self):
        self.found()
        self.script.write_text(self.script.read_text().replace('# Hook\n', '# Hook\nZero zero zero zero. '))
        self.shift = 1
        self.reopen()
        self.assertEqual(self.refused(self.create), WORDS_CHANGED)

    def test_refuses_when_the_source_words_changed(self):
        self.found()
        self.moved = {1: 0.3}
        self.reopen()
        self.assertEqual(self.refused(self.create), WORDS_CHANGED)

    def test_refuses_when_a_saved_fix_no_longer_matches(self):
        self.correct(0, 'Apple bread candles dragon.')
        self.found()
        other = self.other()
        self.script.write_text(self.script.read_text().replace('Apple bread candle dragon.', 'Apple bread kettle dragon.'))
        self.reopen(other)
        self.assertEqual(self.refused(self.create), WORDS_CHANGED)

    def test_script_edit_elsewhere_still_builds_with_the_new_hash(self):
        self.correct(0, 'Apple bread candles dragon.')
        self.found()
        other = self.other()
        self.script.write_text(self.script.read_text().replace('Umbrella velvet walnut yellow.', 'Umbrella velvet walnut yellows.'))
        self.reopen(other)
        new = hashlib.sha256(self.script.read_text().encode()).hexdigest()
        sid = self.create()['sequence']['id']
        op = load_history(self.project, sid).ops[0]
        self.assertEqual(op['script_sha'], new)
        self.assertEqual([c['script_sha'] for c in op['corrections']], [new])
        opened = self.server.m_sequences_open({'id': sid})
        self.assertIn('Apple bread candles dragon.', [c['text'] for c in self.server.m_transcript_get({})['cues']])
        self.assertFalse([w for w in opened['warnings'] if 'switched off' in w])

    def test_script_edit_after_build_relinks_the_short_layout(self):
        self.found()
        sid = self.create()['sequence']['id']
        self.script.write_text(self.script.read_text().replace('# Hook\n', '# Hook\nZero zero zero zero. '))
        self.shift = 1
        self.reopen(sid)
        timeline = self.server.m_timeline_get({})
        spans = {s['seg_id']: s['span_id'] for s in timeline['segments']}
        self.assertEqual(spans, {'short-1': 1, 'short-2': 2})
        self.assertEqual({c['id']: c['span_id'] for c in timeline['track_layout']['clips']},
                         {f'{kind}segment:{seg}': span for seg, span in spans.items() for kind in ('', 'audio:')})

    def test_second_short_builds_while_the_first_is_open(self):
        self.found()
        first = self.create()['sequence']['id']
        self.server.m_sequences_open({'id': first})
        self.correct(0, 'Apple bread candles dragon.')
        second = self.create(1)['sequence']['id']
        self.assertNotEqual(first, second)
        self.assertEqual(self.built(1)['sequence'], second)

    def test_idea_is_not_built_twice_until_its_short_is_deleted(self):
        self.found()
        first = self.create()['sequence']['id']
        self.assertEqual(self.refused(self.create), 'This idea is already built as “First”.')
        with patch.dict('os.environ', {'GRAYCUT_TRASH_DIR': str(self.root / 'trash')}):
            self.server.m_sequences_delete({'id': first})
        self.assertEqual([idea for idea in self.server.m_shorts_ideas({})['ideas'] if idea['built']], [])
        second = self.create()['sequence']['id']
        self.assertNotEqual(first, second)
        self.assertEqual(self.built()['sequence'], second)

    def test_find_again_drops_the_idea_of_a_deleted_short(self):
        self.found()
        first = self.create()['sequence']['id']
        second = self.create(1)['sequence']['id']
        with patch.dict('os.environ', {'GRAYCUT_TRASH_DIR': str(self.root / 'trash')}):
            self.server.m_sequences_delete({'id': first})
        kept = self.ideas_file()['ideas'][1]
        self.found()
        ideas = self.ideas_file()['ideas']
        self.assertEqual(ideas[0], kept)
        self.assertEqual([(i['title'], i['built']) for i in ideas[1:]], [('First', None), ('Second', None)])
        self.assertEqual(kept['built']['sequence'], second)

    def test_create_is_refused_while_a_job_runs(self):
        self.found()
        self.server._busy, self.server._job = True, 'broll.run'
        try:
            message = self.refused(self.create, BUSY)
        finally:
            self.server._busy = False
        self.assertIn('is running. Wait for it to finish.', message)
        self.assertIn(self.server._job_name('broll.run', None)[1:], message)
        self.refused(lambda: self.server.m_shorts_create({'idea_id': 'nope'}), INVALID_PARAMS)
        self.refused(lambda: self.server.m_shorts_create({}), INVALID_PARAMS)


class ShortFillTests(BuildFixture):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.enterContext(patch('graycut.broll_run.screencast_status', side_effect=self.status))

    def external(self, path, timebase=30):
        return replace(super().external(path, timebase), duration_s=40)

    def status(self, project, entry, *args, **kwargs):
        word = {'text': f'{entry.asset.id}word', 'asset_id': entry.asset.id, 'start': 1.0, 'end': 2.0, 'confidence': 1.0}
        return {'readiness': 'ready', 'words': [word]}

    def screencasts(self):
        ids = {}
        for name in ('tango', 'hotel', 'oscar'):
            path = self.root / f'{name}.mp4'
            path.write_bytes(name.encode())
            self.server.m_media_add({'paths': [str(path)], 'role': 'screencast'})
            ids[name] = next(m['id'] for m in self.server.m_media_list({})['media'] if m['asset']['filename'] == path.name)
        self.server.m_media_hide({'media_id': ids['hotel']})
        self.server.m_media_enable({'media_id': ids['oscar'], 'enabled': False})
        return ids

    def short(self):
        sid = self.create()['sequence']['id']
        self.server.m_sequences_open({'id': sid})
        return sid

    def fill(self, sid, fake):
        self.server._cancel.reset()
        with patch('graycut.broll_run.run_provider', side_effect=fake):
            return self.server._run_broll({'section_ids': [f'sequence:{sid}'], 'provider': 'fake', 'model': 'fake'})

    def test_short_fill_gets_one_whole_section_and_explicit_screencasts(self):
        self.found()
        ids = self.screencasts()
        sid = self.short()
        sections = self.server.m_broll_sections({})['sections']
        self.assertEqual([(s['id'], s['title']) for s in sections], [(f'sequence:{sid}', 'First')])
        slots = sections[0]['slots']
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0]['start_frame'], 0)
        self.assertEqual(slots[0]['end_frame'], self.narration_end())
        reply = self.fill(sid, no_match(self.calls))
        prompt, tools = self.calls[0]
        self.assertIn('tangoword', prompt)
        self.assertNotIn('hotelword', prompt)
        self.assertNotIn('oscarword', prompt)
        self.assertNotIn('emphasis_draft', [name for _, names in self.calls for name in names])
        capture = json.loads((result_path(self.project, reply['broll']['run_id'], sid).parent / 'capture.json').read_text())
        self.assertEqual(len(capture['sections']), 1)
        self.server.m_media_hide({'media_id': ids['tango']})
        with self.assertRaises(RpcError) as caught:
            self.fill(sid, no_match(self.calls))
        self.assertEqual(caught.exception.message, 'No visible, switched-on screencast to pick from.')
        fill = self.built()['fill']
        self.assertEqual((fill['status'], fill['clips'], fill['error'], fill['cost']),
                         ('failed', 0, 'No visible, switched-on screencast to pick from.', {}))

    def test_caption_change_waits_for_the_fill_publication(self):
        self.found()
        self.screencasts()
        sid = self.short()
        wire = self.server._out = Wire()
        entered, release = threading.Event(), threading.Event()
        test_thread = threading.current_thread()
        real = server_module.write_edited_transcript

        def held(*args, **kwargs):
            if threading.current_thread() is not test_thread:
                entered.set()
                release.wait(5)
            return real(*args, **kwargs)

        self.enterContext(patch('graycut.broll_run.run_provider', side_effect=no_match(self.calls)))
        self.enterContext(patch('graycut.server.write_edited_transcript', side_effect=held))
        self.server._dispatch({'id': 1, 'method': 'broll.run', 'params': {
            'section_ids': [f'sequence:{sid}'], 'provider': 'fake', 'model': 'fake', 'sequence': sid}})
        self.assertTrue(entered.wait(5))
        caption = threading.Thread(target=self.server._dispatch, args=({'id': 2, 'method': 'sequences.update', 'params': {
            'id': sid, 'captions': {'on': True, 'style': 'boxed'}, 'sequence': sid}},))
        caption.start()
        replies = {}

        def collect(timeout):
            message = wire.responses.get(timeout=timeout)
            replies[message.get('id')] = message

        with self.assertRaises(Exception):
            while 2 not in replies:
                collect(0.3)
        release.set()
        while not {1, 2} <= replies.keys():
            collect(5)
        caption.join(5)
        self.assertIn('result', replies[1], replies[1])
        timeline = replies[2]['result']['timeline']
        self.assertEqual(timeline, json.loads(json.dumps(self.server.m_timeline_get({}))))
        layout = timeline['track_layout']
        self.assertTrue(all(clip['asset_id'] in timeline['assets'] for clip in layout['clips']))

    def narration_end(self):
        timeline = self.server.m_timeline_get({})
        return max((s['timeline_start']['num'] + s['duration']['num']) * 30 // s['duration']['den']
                   for s in timeline['segments'])

    def test_picker_failure_keeps_a_face_only_short_and_says_why(self):
        self.found()
        self.screencasts()
        sid = self.short()
        revision = self.server._session.history.revision
        with self.assertRaises(Exception) as caught:
            self.fill(sid, broken)
        self.assertIn('picker broke', str(caught.exception))
        self.assertIn(sid, [s['id'] for s in self.server.m_sequences_list({})['sequences']])
        self.assertEqual(self.server._last.overlays, [])
        self.assertEqual(self.server._session.history.revision, revision)
        fill = self.built()['fill']
        self.assertEqual((fill['status'], fill['clips'], fill['cost']), ('failed', 0, {}))
        self.assertIn('picker broke', fill['error'])
        reply = self.fill(sid, no_match(self.calls))
        self.assertEqual(reply['broll']['cost'], {'usd': 0.2})
        fill = self.built()['fill']
        self.assertEqual((fill['status'], fill['clips'], fill['cost'], fill['error']), ('nothing', 0, {'usd': 0.2}, None))
        self.assertRegex(fill['at'], r'^\d{4}-\d\d-\d\dT')

    def test_saving_fill_settings_in_a_short_keeps_the_first_sequence_ticks(self):
        self.found()
        self.server.m_broll_settings_save({'notes': 'n', 'selected_section_ids': ['section:1']})
        self.short()
        self.server.m_broll_settings_save({'notes': 'm', 'selected_section_ids': []})
        self.server.m_sequences_open({'id': MAIN})
        self.assertEqual(self.server.m_broll_settings_get({}), {'notes': 'm', 'selected_section_ids': ['section:1']})

    def test_fill_in_main_writes_nothing_to_ideas(self):
        self.found()
        self.screencasts()
        before = (self.project / 'shorts' / 'ideas.json').read_bytes()
        self.assertEqual([s['id'] for s in self.server.m_broll_sections({})['sections']], ['section:0', 'section:1'])
        self.server._cancel.reset()
        with patch('graycut.broll_run.run_provider', side_effect=no_match(self.calls)):
            reply = self.server._run_broll({'section_ids': ['section:0'], 'provider': 'fake', 'model': 'fake'})
        self.assertEqual(reply['broll']['cost'], {'usd': 0.2})
        self.assertEqual((self.project / 'shorts' / 'ideas.json').read_bytes(), before)


class ShortTimingTests(BuildFixture):
    def test_a_trimmed_sped_up_edge_keeps_a_valid_layout(self):
        self.edit('speed', clip_id='segment:0', speed=2.0)
        self.provider([[idea((1, 3), title='Trimmed')]])
        self.find()
        self.server.m_sequences_open({'id': self.create()['sequence']['id']})
        self.edit('track_settings', track_id='a1', muted=True)
        self.server.m_export({'out_xml': str(self.root / 'short.xml'), 'track_export': True})

    def test_sped_up_pieces_keep_words_wire_and_fill_on_the_picture(self):
        self.edit('speed', clip_id='segment:0', speed=1.5)
        self.edit('speed', clip_id='segment:1', speed=2.0)
        self.provider([[idea((1, 3), title='Fast')]])
        self.find()
        frames = self.ideas_file()['ideas'][0]['frames']
        self.server.m_sequences_open({'id': self.create()['sequence']['id']})
        timeline = self.server.m_timeline_get({})
        videos = sorted((c for c in timeline['track_layout']['clips'] if c['kind'] == 'video'), key=lambda c: c['start_frame'])
        self.assertEqual([round(c['speed'], 1) for c in videos], [1.5, 2.0, 1.0])
        end = videos[-1]['start_frame'] + videos[-1]['duration_frames']
        self.assertEqual(frames, end)
        self.assertEqual([(s['timeline_start']['num'], s['duration']['num']) for s in timeline['segments']],
                         [(c['start_frame'], c['duration_frames']) for c in videos])
        words = self.server.m_words_get({})['words']
        for clip in videos:
            own = [w for w in words if w['seg_id'] == clip['origin_id']]
            self.assertTrue(own)
            self.assertGreaterEqual(own[0]['start_ms'], clip['start_frame'] * 1000 / 30 - 1)
            self.assertLessEqual(own[-1]['end_ms'], (clip['start_frame'] + clip['duration_frames']) * 1000 / 30 + 1)
        self.assertLessEqual(timeline['captions']['cues'][-1]['end_ms'], end * 1000 / 30 + 1)
        self.assertEqual(self.server.m_broll_sections({})['sections'][0]['slots'][0]['end_frame'], end)
        self.edit('track_settings', track_id='a1', muted=True)
        self.server.m_export({'out_xml': str(self.root / 'short.xml'), 'track_export': True})

    def test_fill_window_follows_narration_moved_past_the_picture(self):
        self.provider([[idea((1, 3), title='Moved')]])
        self.find()
        self.server.m_sequences_open({'id': self.create()['sequence']['id']})
        self.edit('unlink', clip_id='segment:short-3')
        clips = {c['id']: c for c in self.server.m_timeline_get({})['track_layout']['clips']}
        audio = clips['audio:segment:short-3']
        self.edit('move', clip_id=audio['id'], start_frame=audio['start_frame'] + 300)
        end = audio['start_frame'] + 300 + audio['duration_frames']
        self.assertGreater(end, clips['segment:short-3']['start_frame'] + clips['segment:short-3']['duration_frames'])
        self.assertEqual(self.server.m_broll_sections({})['sections'][0]['slots'][0]['end_frame'], end)


class PureTests(unittest.TestCase):
    def test_emphasis_is_skipped_only_when_asked(self):
        clip = asdict(OverlayClip('c1', 'screen', 0, 1, 0, 30, 1, 'sequence:x', 'run'))
        called = []

        def fake(*args, **kwargs):
            called.append(True)
            return {}

        def run(emphasis):
            owner = SimpleNamespace(plan=False, emphasis=emphasis, redo=None, sequence=(1080, 1920), placed_protected=[],
                                    settings={}, source_labels={}, notes='', emphasis_shared='', clicks={}, _narration=lambda sid: '',
                                    _log=lambda entry: None, _emit=lambda *a: None, call=lambda *a: None,
                                    cancel=SimpleNamespace(child=lambda: None, check=lambda: None))
            session = SimpleNamespace(section=ScriptSection('sequence:x', 'Short', 0, []), validated={'clips': [clip]},
                                      emphasis=None)
            BrollRun._emphasize(owner, session, 'fake', {}, float('inf'))
            return session.emphasis.status

        with patch('graycut.broll_run.run_provider', side_effect=AssertionError('no provider')):
            self.assertEqual(run(False), 'skipped')
        with patch('graycut.broll_run.run_provider', side_effect=fake):
            run(True)
        self.assertEqual(called, [True])

    def test_combine_costs(self):
        self.assertEqual(shorts.combine_costs([{'usd': 0.2}, {'usd': 0.3}]), {'usd': 0.5})
        self.assertEqual(shorts.combine_costs([{'input_tokens': 10, 'output_tokens': 2}, {'input_tokens': 5, 'output_tokens': 1}]),
                         {'input_tokens': 15, 'output_tokens': 3})
        self.assertEqual(shorts.combine_costs([{'input_tokens': 10, 'output_tokens': None}, {'input_tokens': 5, 'output_tokens': 1}]),
                         {'input_tokens': 15, 'output_tokens': None})
        self.assertEqual(shorts.combine_costs([{'usd': 0.2}, {'input_tokens': 5, 'output_tokens': 1}]), {})
        self.assertEqual(shorts.combine_costs([]), {})

    def test_a_broken_built_value_is_refused_and_preserved(self):
        with tempfile.TemporaryDirectory() as project:
            path = Path(project) / 'shorts' / 'ideas.json'
            path.parent.mkdir()
            idea = {'id': 'i1', 'run': 'r1', 'title': 't', 'hook': 'h', 'frames': 600,
                    'pieces': [{'text': 't', 'ranges': [{}]}], 'source': {}, 'digest': 'd'}
            good = {'sequence': 'abcdefabcdef', 'at': 'now', 'fill': {'status': 'placed', 'clips': 2, 'cost': {}, 'error': None, 'at': 'now'}}
            for built in (good, {**good, 'sequence': 'S1'}, {**good, 'fill': {**good['fill'], 'status': 'odd'}}):
                path.write_text(json.dumps({'schema_version': 1, 'runs': [], 'ideas': [{**idea, 'built': built}]}))
                if built is good:
                    self.assertEqual(shorts.load_ideas(project)['ideas'][0]['built'], good)
                    continue
                before = path.read_bytes()
                with self.assertRaisesRegex(ValueError, 'Cannot load shorts/ideas.json; the file was preserved'):
                    shorts.load_ideas(project)
                self.assertEqual(path.read_bytes(), before)

    def test_whole_sequence_section_is_pure(self):
        a = replace(EditSegment('1', 3, 0, 1, 0, 0, 1, seg_id='a'))
        b = replace(EditSegment('1', 4, 5, 6, 0, 0, 1, seg_id='b'))
        a.timeline_start_frame, a.timeline_duration_frames = 0, 30
        b.timeline_start_frame, b.timeline_duration_frames = 90, 30
        clip = EditSegment('x', None, 0, 1, 0, 0, 1, seg_id='x', kind='external')
        clip.timeline_start_frame, clip.timeline_duration_frames = 120, 60
        words = [{'text': 'Hello', 'span_id': 3}, {'text': 'there.', 'span_id': 3}, {'text': 'Bye.', 'span_id': 4},
                 {'text': 'loose', 'span_id': None}]
        sections, slots = whole_sequence_section('sequence:s', 'Short', [a, b, clip], 30, words)
        self.assertEqual([(s.id, s.title, s.heading_index, s.span_ids) for s in sections], [('sequence:s', 'Short', 0, [3, 4])])
        self.assertEqual([(s.section_id, s.start_frame, s.end_frame, s.text) for s in slots],
                         [('sequence:s', 0, 120, 'Hello there. Bye. loose')])
        self.assertEqual(whole_sequence_section('sequence:s', 'Short', [clip], 30, []), ([], []))


class OlderLabelTests(BuildFixture):
    def test_older_label_compares_only_with_the_open_sequence(self):
        self.found()
        sid = self.create()['sequence']['id']
        self.server.m_edits_apply({'kind': 'delete', 'seg_id': '5'})
        self.assertEqual([i['older'] for i in self.server.m_shorts_ideas({})['ideas']], [True, True])
        self.server.m_sequences_open({'id': sid})
        self.assertEqual([i['older'] for i in self.server.m_shorts_ideas({})['ideas']], [False, False])


if __name__ == '__main__':
    unittest.main()
