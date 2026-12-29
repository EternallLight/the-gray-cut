import io
import json
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from graycut.models import Asset, Attempt, EditSegment, SpokenToken
from graycut.reconciler import _greedy_window
from graycut.script_norm import normalize_script
from graycut.server import BUSY, INVALID_EDIT, RpcError, Server
from graycut.words import corrected_by_asset

WORDS = ('apple bread candle dragon eagle forest garden harbor island jungle kettle lemon '
         'mirror needle orange pepper quarry river silver tiger umbrella velvet walnut yellow').split()
SCRIPT = '# Hook\n{} {} {}\n# Demo\n{} {} {}'.format(
    *(' '.join(WORDS[k * 4:k * 4 + 4]).capitalize() + '.' for k in range(6)))


def sentence_start(k):
    return 1.0 + k * 10.5


class ShortsFixture(unittest.TestCase):
    continuous = ()
    loud_gaps = ()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.take = self.root / '1.mp4'
        self.take.write_bytes(b'take')
        self.script = self.root / 'script.md'
        self.script.write_text(SCRIPT)
        self.server = Server(io.StringIO())
        for target, kwargs in (('graycut.broll_media.ingest.external_asset', dict(side_effect=self.external)),
                               ('graycut.server.build_segments', dict(side_effect=self.build)),
                               ('graycut.shorts.take_envelope', dict(side_effect=self.envelope)),
                               ('graycut.shorts.run_provider', dict(side_effect=self.no_provider))):
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.open()

    def external(self, path, timebase=30):
        return Asset(Path(path).stem, str(Path(path).resolve()), Path(path).name, 4, '30/1', '30/1',
                     timebase, 1920, 1080, 48000, 1, 'b' * 64, is_external=True)

    def spoken(self):
        words = []
        for k in range(6):
            s = sentence_start(k)
            for j in range(4):
                start = s + j * 2.5
                end = start + (2.5 if k in self.continuous and j < 3 else 2.0)
                words.append(SpokenToken(len(words), '1', start, end, WORDS[k * 4 + j] + ('.' if j == 3 else ''), 1))
        return words

    def build(self, *args, **kwargs):
        spans, tokens = normalize_script(self.script.read_text())
        asset = Asset('1', str(self.take.resolve()), '1.mp4', 120, '30/1', '30/1', 30, 1920, 1080, 48000, 1, 'a' * 64)
        spoken = {'1': self.spoken()}
        attempts = []
        for k, span in enumerate(spans):
            window = _greedy_window(tokens[span.lo:span.hi], spoken['1'], k * 4)
            attempts.append(Attempt('1', span.span_id, k * 4, k * 4 + 4, 1, 1, selected=True,
                                    matched_idxs=window.matched_idxs, matched_pairs=window.pairs))
        span_by_id = {s.span_id: s for s in spans}
        corrected = corrected_by_asset(attempts, tokens, span_by_id, spoken)
        base = [EditSegment('1', span.span_id, sentence_start(k) - 0.2, sentence_start(k) + 9.7 + (0.5 if k in self.continuous else 0),
                            0, 0, 1, seg_id=str(span.span_id))
                for k, span in enumerate(spans)]
        st = SimpleNamespace(assets=[asset], by_id={'1': asset}, spoken_by_asset=spoken, corrected=corrected,
                             regions_by_asset={}, tokens=tokens, script_sha='sha', spans=spans, attempts=attempts)
        return st, base, span_by_id, {}, {}

    def envelope(self, asset, spoken):
        env = np.full(12000, -60.0)
        for w in spoken:
            env[round(w.start * 100):round(w.end * 100)] = 0.0
        for k in self.loud_gaps:
            env[round((sentence_start(k - 1) + 9.5) * 100):round(sentence_start(k) * 100)] = -20.0
        return env

    def no_provider(self, *args, **kwargs):
        raise AssertionError('the provider must not be called')

    def open(self, media=None):
        payload = {'project': str(self.root / 'project'), 'inputs': [str(self.take)], 'script': str(self.script)}
        if media is not None:
            payload['media'] = media
        self.server.m_project_open(payload)
        self.server._align()

    def edit(self, action, **values):
        return self.server.m_edits_apply({'op': dict(kind='timeline_edit', action=action, **values)})

    def seg_ids(self):
        return [s['seg_id'] for s in self.server.m_timeline_get({})['segments']]

    def provider(self, answers, result=None):
        replies = []

        def run(provider, prompt, tools, call_tool, **kwargs):
            self.prompt = prompt
            for answer in answers:
                try:
                    replies.append(json.loads(call_tool('shorts_ideas', {'ideas': answer})['content'][0]['text']))
                except ValueError as exc:
                    replies.append(str(exc))
            return result or {'model': 'fake', 'total_cost_usd': 0.12}

        patcher = patch('graycut.shorts.run_provider', side_effect=run)
        patcher.start()
        self.addCleanup(patcher.stop)
        return replies

    def find(self, **params):
        return self.server._find_shorts({'provider': 'claude', 'model': 'fake', **params})

    def ideas_file(self):
        return json.loads((self.root / 'project' / 'shorts' / 'ideas.json').read_text())


def idea(*pieces, title='Title'):
    return {'title': title, 'hook': 'A hook.', 'reason': 'A reason.',
            'pieces': [{'first': a, 'last': b} for a, b in pieces]}


VALID = [idea((1, 2), title='First'), idea((4, 5), title='Second')]


class ShortsServerTests(ShortsFixture):
    def files(self):
        return {p: p.read_bytes() for p in (self.root / 'project').rglob('*')
                if p.is_file() and 'shorts' not in p.parts}

    def test_find_saves_ideas_with_everything_build_needs(self):
        revision = self.server._session.history.revision
        before = self.files()
        replies = self.provider([VALID])
        reply = self.find()
        self.assertEqual(replies, [{'valid': True, 'errors': []}])
        self.assertEqual([i['title'] for i in reply['ideas']], ['First', 'Second'])
        first = reply['ideas'][0]
        self.assertFalse(first['older'])
        self.assertTrue(15 <= first['seconds'] <= 21)
        self.assertEqual(first['pieces'][0]['text'], 'Apple bread candle dragon. Eagle forest garden harbor.')
        self.assertEqual(reply['last_run']['cost'], {'usd': 0.12})
        data = self.ideas_file()
        saved = data['ideas'][0]
        self.assertEqual([r['kind'] for r in saved['pieces'][0]['ranges']], ['speech', 'speech'])
        self.assertEqual([r['span_id'] for r in saved['pieces'][0]['ranges']], [0, 1])
        self.assertEqual(saved['takes'], {'1': 'a' * 64})
        self.assertRegex(saved['digest'], '^[0-9a-f]{64}$')
        self.assertEqual(saved['source'], {'sequence': 'main', 'revision': revision})
        self.assertEqual(saved['script_sha'], 'sha')
        self.assertEqual(saved['corrections'], [])
        self.assertIsNone(saved['built'])
        self.assertEqual((data['runs'][0]['cost'], data['runs'][0]['attempts']), ({'usd': 0.12}, 1))
        self.assertEqual(self.server._session.history.revision, revision)
        self.assertEqual(self.files(), before)

    def test_saved_corrections_are_the_fixes_under_the_ranges(self):
        cue = self.server.m_transcript_get({})['cues'][0]
        self.server.m_transcript_correct({'id': cue['id'], 'text': 'Apple bread candles dragon.',
                                          'revision': self.server._session.history.revision})
        far = self.server.m_transcript_get({})['cues'][5]
        self.server.m_transcript_correct({'id': far['id'], 'text': 'Umbrellas velvet walnut yellow.',
                                          'revision': self.server._session.history.revision})
        self.provider([VALID])
        self.find()
        first, second = self.ideas_file()['ideas']
        self.assertEqual([c['text'] for c in first['corrections']], ['Apple bread candles dragon.'])
        self.assertEqual(second['corrections'], [])
        self.assertEqual(self.server.m_shorts_ideas({})['ideas'][0]['pieces'][0]['text'],
                         'Apple bread candles dragon. Eagle forest garden harbor.')

    def test_rejected_submission_is_answered_again_until_valid(self):
        self.loud_gaps = (3,)
        self.open()
        replies = self.provider([[idea((1, 3), (2, 4))], [idea((2, 3))], [idea((1, 1))], [idea((1, 2)), idea((5, 6))]])
        self.find()
        self.assertEqual([r['valid'] for r in replies], [False, False, False, True])
        self.assertIn('before piece 1 ends at sentence 3', replies[0]['errors'][0]['error'])
        self.assertIn('Sentence 3 cannot end a piece', replies[1]['errors'][0]['error'])
        self.assertIn('The nearest sentences that can end one are 2 and 4.', replies[1]['errors'][0]['error'])
        self.assertIn('a short must be 15 to 180 s', replies[2]['errors'][0]['error'])
        self.assertEqual(self.ideas_file()['runs'][0]['attempts'], 4)

    def test_session_without_a_valid_list_fails_and_writes_nothing(self):
        self.provider([[idea((3, 4), (2, 5))]])
        with self.assertRaises(RpcError) as caught:
            self.find()
        self.assertEqual((caught.exception.code, caught.exception.message),
                         (INVALID_EDIT, 'The AI ended without a valid list of ideas.'))
        self.assertFalse((self.root / 'project' / 'shorts').exists())
        replies = self.provider([[idea((3, 4), (2, 5))]] * 9)
        with self.assertRaises(RpcError):
            self.find()
        self.assertEqual(replies[8], 'Too many attempts. Stop now.')
        self.assertTrue(all(r['valid'] is False for r in replies[:8]))

    def test_find_refuses_tall_sequence_external_narration_and_no_takes(self):
        def refusal():
            with self.assertRaises(RpcError) as caught:
                self.find()
            self.assertEqual(caught.exception.code, INVALID_EDIT)
            return caught.exception.message

        tall = self.server.m_sequences_create({'name': 'Tall', 'shape': 'tall'})['sequence']['id']
        empty = self.server.m_sequences_create({'name': 'Empty', 'shape': 'wide'})['sequence']['id']
        self.server.m_sequences_open({'id': tall})
        self.assertEqual(refusal(), 'Find shorts works on a wide sequence.')
        self.server.m_sequences_open({'id': empty})
        self.assertEqual(refusal(), 'This sequence has no talking-head pieces.')
        self.server.m_sequences_open({'id': 'main'})
        clip = self.root / 'voice.mp4'
        clip.write_bytes(b'voice')
        self.server.m_edits_apply({'kind': 'insert', 'after_seg_id': self.seg_ids()[1], 'path': str(clip)})
        self.assertEqual(refusal(), 'Part of the narration comes from voice.mp4, not from a take. '
                                    'Find shorts reads only talking-head takes.')

    def test_older_label_after_an_edit(self):
        self.provider([VALID])
        self.find()
        saved = self.ideas_file()['ideas']
        self.assertEqual([i['older'] for i in self.server.m_shorts_ideas({})['ideas']], [False, False])
        self.server.m_edits_apply({'kind': 'delete', 'seg_id': self.seg_ids()[5]})
        self.assertEqual([i['older'] for i in self.server.m_shorts_ideas({})['ideas']], [True, True])
        self.server._move_history(-1)
        self.assertEqual([i['older'] for i in self.server.m_shorts_ideas({})['ideas']], [True, True])
        self.assertEqual(self.ideas_file()['ideas'], saved)

    def test_codex_cost_is_tokens(self):
        self.provider([VALID], {'model': 'fake', 'usage': {'inputTokens': 50000, 'outputTokens': 2000}})
        reply = self.find(provider='codex')
        tokens = {'input_tokens': 50000, 'output_tokens': 2000}
        self.assertEqual(self.ideas_file()['runs'][0]['cost'], tokens)
        self.assertEqual(reply['last_run']['cost'], tokens)

    def test_find_blocks_timeline_edits_and_names_itself(self):
        entered, release = threading.Event(), threading.Event()

        def run(provider, prompt, tools, call_tool, **kwargs):
            call_tool('shorts_ideas', {'ideas': VALID})
            entered.set()
            release.wait(10)
            return {'total_cost_usd': 0.1}

        other = self.server.m_sequences_create({'name': 'Other', 'shape': 'wide'})['sequence']['id']
        out = io.StringIO()
        self.server._out = out
        with patch('graycut.shorts.run_provider', side_effect=run):
            self.server._dispatch({'jsonrpc': '2.0', 'id': 1, 'method': 'shorts.find',
                                   'params': {'provider': 'claude', 'model': 'fake'}})
            self.assertTrue(entered.wait(10))
            self.server._dispatch({'jsonrpc': '2.0', 'id': 2, 'method': 'edits.apply',
                                   'params': {'kind': 'delete', 'seg_id': self.seg_ids()[5]}})
            self.assertEqual(self.server._timeline_job, 'Find shorts')
            with self.assertRaisesRegex(RpcError, 'Find shorts is running'):
                self.server.m_sequences_open({'id': other})
            release.set()
            self.server._worker.join(10)
        replies = {r['id']: r for r in map(json.loads, out.getvalue().splitlines()) if 'id' in r}
        self.assertEqual(replies[2]['error']['code'], BUSY)
        self.assertIn('ideas', replies[1]['result'])
        self.server.m_edits_apply({'kind': 'delete', 'seg_id': self.seg_ids()[5]})
        self.server.m_sequences_open({'id': other})

    def test_offered_sentences_match_the_transcript_words(self):
        self.edit('audio_enabled', clip_id=f'audio:segment:{self.seg_ids()[2]}', enabled=False)
        replies = self.provider([VALID])
        self.find()
        words = self.server.m_words_get({})['words']
        lines = [line for line in self.prompt.split('"sentences": "')[1].split('", "screencasts"')[0].split('\\n')
                 if not line.startswith('--')]
        self.assertEqual(len(lines), 5)
        snap = self.server._shorts_inputs()
        for s in snap.sentences:
            self.assertEqual(s.text, ' '.join(w['text'] for w in words if s.start_ms <= w['start_ms'] < s.end_ms))
        self.assertNotIn('Island jungle kettle lemon.', self.prompt)
        self.assertIn('Island jungle kettle lemon.', [c['text'] for c in self.server.m_transcript_get({})['cues']])
        self.assertEqual(replies[0]['valid'], True)


if __name__ == '__main__':
    unittest.main()
