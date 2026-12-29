import io
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from graycut.edits import EditContext, EditHistory, load_history, replay_edits, save_history
from graycut.models import Asset, Attempt, EditSegment, SpokenToken
from graycut.reconciler import _greedy_window
from graycut.script_norm import normalize_script
from graycut.server import RpcError, Server
from graycut.transcript import cues
from graycut.trim import make_segments
from graycut.words import corrected_by_asset, output_words


def fixture(rows, script='Before now. Hello world.', regions=None, matched=None):
    spans, tokens = normalize_script(script)
    span = spans[1]
    assets = {aid: Asset(aid, f'/{aid}.mp4', f'{aid}.mp4', 30, '30/1', '30/1',
                         30, 64, 64, 16000, 1, 'a' * 64) for aid in ('old', 'alt')}
    spoken = {'alt': [SpokenToken(i, 'alt', start, end, word, 1)
                      for i, (word, start, end) in enumerate(rows)]}
    window = _greedy_window(tokens[span.lo:span.hi], spoken['alt'], 0)
    attempt = Attempt('alt', span.span_id, 0, len(rows), 1, 1,
                      matched_idxs=window.matched_idxs if matched is None else matched,
                      matched_pairs=window.pairs)
    regions = {'alt': regions} if regions is not None else {}
    before = EditSegment('old', spans[0].span_id, 20, 21, 0, 0, 1, seg_id='before')
    target = EditSegment('old', span.span_id, 22, 24, 0, 0, 1, seg_id=str(span.span_id),
                         alternates=[('alt', 0, len(rows), 1)])
    base = [before, target]
    ctx = EditContext(spoken, {s.span_id: s for s in spans}, assets,
                      regions_by_asset=regions, tokens=tokens, attempts=[attempt])
    spoken['old'] = [SpokenToken(t.idx, 'old', 20 + t.sent_idx * 2 + (t.idx - spans[t.sent_idx].lo) * .3,
                                  20.2 + t.sent_idx * 2 + (t.idx - spans[t.sent_idx].lo) * .3,
                                  t.display, 1) for t in tokens]
    old_attempts = [Attempt('old', s.span_id, s.lo, s.hi, 1, 1,
                            matched_idxs=list(range(s.lo, s.hi)),
                            matched_pairs=[(i, i, 1) for i in range(s.lo, s.hi)]) for s in spans]
    ctx.corrected = corrected_by_asset(old_attempts + [attempt], tokens, ctx.span_by_id, spoken)
    op = {'id': 1, 'kind': 'alternate', 'span_id': span.span_id, 'asset_id': 'alt',
          'spoken_lo': 0, 'spoken_hi': len(rows)}
    return base, ctx, attempt, op


def geometry(segments):
    return [(s.seg_id, s.span_id, s.asset_id, s.source_in_s, s.source_out_s) for s in segments]


class AlternateCleanupTests(unittest.TestCase):
    def test_long_pause_matches_automatic_with_and_without_vad(self):
        rows = [('Hello', 1, 1.3), ('world.', 6, 6.3)]
        for regions in (None, [(1, 1.3), (6, 6.3)]):
            with self.subTest(regions=regions):
                base, ctx, attempt, op = fixture(rows, script='Before now. Hello world.\n\nBye now.', regions=regions)
                auto = make_segments([attempt], ctx.spoken_by_asset, [ctx.span_by_id[1]],
                                     ctx.assets, ctx.regions_by_asset, ctx.tokens)
                state = replay_edits(base, [op], ctx)
                self.assertEqual(state.log[0]['status'], 'applied')
                self.assertEqual(state.segments[0], base[0])
                parts = state.segments[1:]
                self.assertEqual(geometry(parts), geometry(auto))
                self.assertEqual([s.seg_id for s in parts], ['1', '1:p0'])
                self.assertLess(sum(s.source_out_s - s.source_in_s for s in parts), 1.7)
                self.assertEqual(parts[0].alternates, base[1].alternates)
                self.assertEqual(parts[1].alternates, [])
                self.assertEqual([w['text'] for w in output_words(parts, ctx.corrected, 30)],
                                 ['Hello', 'world.'])
                self.assertEqual([c['text'] for c in cues(parts, ctx.corrected)], ['Hello', 'world.'])

    def test_single_word_redo_uses_original_attempt_matches(self):
        rows = [('Immediately.', 1, 1.3), ('Immediately.', 1.8, 2.1), ('round.', 2.2, 2.5)]
        base, ctx, attempt, op = fixture(rows, script='Before now. Immediately round.', matched=[0, 2])
        auto = make_segments([attempt], ctx.spoken_by_asset, [ctx.span_by_id[1]],
                             ctx.assets, ctx.regions_by_asset, ctx.tokens)
        state = replay_edits(base, [op], ctx)
        self.assertEqual(geometry(state.segments[1:]), geometry(auto))
        self.assertEqual(len(state.segments), 3)
        self.assertFalse(any(s.source_in_s < 1.95 < s.source_out_s for s in state.segments[1:]))
        self.assertIn('retake-trimmed', state.segments[-1].markers)

    def test_missing_attempt_metadata_reuses_bounded_script_matching(self):
        base, ctx, _, op = fixture([('Immediately.', 1, 1.3), ('Immediately.', 1.8, 2.1),
                                    ('round.', 2.2, 2.5)], script='Before now. Immediately round.')
        expected = replay_edits(base, [op], ctx)
        self.assertEqual(replay_edits(base, [op], replace(ctx, attempts=[])).segments,
                         expected.segments)

    def test_audio_head_shave_matches_automatic(self):
        import numpy as np
        from graycut.scorer import ScoringContext

        base, ctx, attempt, op = fixture([('Hello', 1, 1.3), ('world.', 1.4, 1.7)],
                                         regions=[(.5, 1.7)])
        samples = np.zeros(32000, dtype=np.float32)
        samples[15040:27200] = .2
        audio = ScoringContext(ctx.spoken_by_asset, ctx.tokens, ctx.span_by_id, ctx.assets,
                               _audio={'alt': (samples, 16000)}, _take_rms={'alt': .2})
        ctx.trim_context = audio
        auto = make_segments([attempt], ctx.spoken_by_asset, [ctx.span_by_id[1]],
                             ctx.assets, ctx.regions_by_asset, ctx.tokens, ctx=audio)
        state = replay_edits(base, [op], ctx)
        self.assertEqual(geometry(state.segments[1:]), geometry(auto))
        self.assertGreater(state.segments[-1].source_in_s, .8)

    def test_false_start_is_removed_and_scripted_repeat_survives(self):
        for script, rows, expected in [
            ('Before now. Hello there world.', [('Hello', 1, 1.3), ('there', 1.4, 1.7),
                                                ('Hello', 6, 6.3), ('there', 6.4, 6.7), ('world.', 6.8, 7.1)], 1),
            ('Before now. Very very good.', [('Very', 1, 1.3), ('very', 1.8, 2.1), ('good.', 2.2, 2.5)], 1),
        ]:
            with self.subTest(script=script):
                base, ctx, attempt, op = fixture(rows, script=script)
                state = replay_edits(base, [op], ctx)
                auto = make_segments([attempt], ctx.spoken_by_asset, [ctx.span_by_id[1]],
                                     ctx.assets, ctx.regions_by_asset, ctx.tokens)
                self.assertEqual(geometry(state.segments[1:]), geometry(auto))
                self.assertEqual(len(state.segments[1:]), expected)
                if 'Hello' in script:
                    self.assertGreater(state.segments[-1].source_in_s, 5)
                    self.assertIn('trimmed-restart', state.segments[-1].markers)
                else:
                    self.assertLess(state.segments[-1].source_in_s, 1)
                    self.assertGreater(state.segments[-1].source_out_s, 2.5)

    def test_interior_neighbor_conflict_is_rejected_without_mutation(self):
        rows = [('Immediately.', 1, 1.3), ('Immediately.', 1.8, 2.1), ('round.', 2.2, 2.5)]
        base, ctx, _, op = fixture(rows, script='Before now. Immediately round.', matched=[0, 2])
        left = replace(base[0], asset_id='alt', source_in_s=0.5, source_out_s=0.9, seg_id='left')
        middle = replace(base[0], asset_id='alt', source_in_s=1.8, source_out_s=2.1, seg_id='middle')
        right = replace(base[0], asset_id='alt', source_in_s=2.6, source_out_s=3, seg_id='right')
        base = [left, base[1], middle, right]
        state = replay_edits(base, [op], ctx)
        self.assertEqual(state.log[0]['status'], 'rejected')
        self.assertIn('overlaps words', state.log[0]['note'])
        self.assertEqual(state.segments, base)

    def test_shared_boundary_words_cede_to_multiple_unchanged_neighbors(self):
        rows = [('Hello', 1, 1.3), ('there', 1.4, 1.7), ('dear', 6, 6.3), ('world.', 6.4, 6.7)]
        for first, last in ((1, 4), (0, 3), (1, 3)):
            with self.subTest(first=first, last=last):
                base, ctx, _, op = fixture(rows, script='Before now. Hello there dear world.')
                neighbors = [replace(base[0], asset_id='alt', source_in_s=.5, source_out_s=.9, seg_id='pad')]
                if first:
                    neighbors.append(replace(base[0], asset_id='alt', source_in_s=1,
                                             source_out_s=1.3, seg_id='left'))
                if last < 4:
                    neighbors.append(replace(base[0], asset_id='alt', source_in_s=6.4,
                                             source_out_s=7, seg_id='right'))
                base = [*neighbors[:2], base[1], *neighbors[2:]]
                state = replay_edits(base, [op], ctx)
                self.assertEqual(state.log[0]['status'], 'applied')
                self.assertEqual([s for s in state.segments if s.span_id != 1], neighbors)
                parts = [s for s in state.segments if s.span_id == 1]
                self.assertEqual([s.seg_id for s in parts], ['1', '1:p0'])
                retained = [i for i, w in enumerate(ctx.spoken_by_asset['alt']) if any(
                    s.source_in_s <= (w.start + w.end) / 2 < s.source_out_s for s in parts)]
                self.assertEqual(retained, list(range(first, last)))
                self.assertEqual(replay_edits(base, [], ctx).segments, base)

    def test_neighbor_edge_inside_unclaimed_word_never_replays_ceded_words(self):
        rows = [('Hello', 1, 1.3), ('world.', 1.4, 1.7)]
        for start, end, expected in ((.9, 1.42, [1]), (1.29, 1.8, [0])):
            with self.subTest(start=start, end=end):
                base, ctx, _, op = fixture(rows)
                neighbor = replace(base[0], asset_id='alt', source_in_s=start, source_out_s=end, seg_id='edge')
                state = replay_edits([neighbor, base[1]], [op], ctx)
                self.assertEqual(state.log[0]['status'], 'applied')
                parts = [s for s in state.segments if s.span_id == 1]
                records = output_words(parts, ctx.corrected, 30)
                self.assertEqual([w['text'] for w in records], [rows[i][0] for i in expected])
                self.assertEqual(len(output_words(state.segments, ctx.corrected, 30)), 2)
                self.assertEqual(state.segments[0], neighbor)

    def test_fully_claimed_range_is_rejected(self):
        base, ctx, _, op = fixture([('Hello', 1, 1.3), ('world.', 6, 6.3)])
        base.insert(0, replace(base[0], asset_id='alt', source_in_s=1, source_out_s=6.3, seg_id='claimed'))
        state = replay_edits(base, [op], ctx)
        self.assertEqual(state.log[0]['status'], 'rejected')
        self.assertIn('already play', state.log[0]['note'])
        self.assertEqual(state.segments, base)

    def test_invalid_cleanup_rejects_before_changing_timeline(self):
        base, ctx, _, op = fixture([('Hello', 1, 1.3), ('world.', 1.4, 1.7)])
        neighbor = replace(base[0], asset_id='alt', source_in_s=.9, source_out_s=1.42, seg_id='edge')
        expanded = replace(base[1], asset_id='alt', source_in_s=1, source_out_s=1.3)
        with patch('graycut.trim.clean_segment', return_value=[expanded]):
            state = replay_edits([neighbor, base[1]], [op], ctx)
        self.assertEqual(state.log[0]['status'], 'rejected')
        self.assertIn('cannot keep its words', state.log[0]['note'])
        self.assertEqual(state.segments, [neighbor, base[1]])

    def test_neighbor_ownership_uses_snapped_inclusive_start_and_exclusive_end(self):
        rows = [('Hello', 1, 1.4), ('world.', 6, 6.4)]
        for start, end, claimed in ((1.2, 1.6, True), (.8, 1.2, False), (1.19, 1.6, True)):
            with self.subTest(start=start, end=end):
                base, ctx, _, op = fixture(rows)
                neighbor = replace(base[0], asset_id='alt', source_in_s=start, source_out_s=end, seg_id='edge')
                state = replay_edits([neighbor, base[1]], [op], ctx)
                self.assertEqual(state.log[0]['status'], 'applied')
                parts = [s for s in state.segments if s.span_id == 1]
                self.assertEqual(any(s.source_in_s <= 1.2 < s.source_out_s for s in parts), not claimed)
                self.assertEqual(state.segments[0], neighbor)

    def test_multipart_history_reopen_undo_redo_and_later_piece_edit(self):
        base, ctx, _, op = fixture([('Hello', 1, 1.3), ('world.', 6, 6.3)])
        base.insert(2, replace(base[1], source_in_s=24, source_out_s=25, seg_id='1:old'))
        with tempfile.TemporaryDirectory() as project:
            history = EditHistory().append(op)
            save_history(project, history, 0)
            chosen = replay_edits(base, load_history(project).active, ctx)
            self.assertEqual([s.seg_id for s in chosen.segments], ['before', '1', '1:p0'])
            adjusted = history.append({'kind': 'adjust', 'seg_id': '1:p0', 'edge': 'in', 'delta_ms': -100})
            post = replay_edits(base, adjusted.active, ctx)
            self.assertEqual(post.log[-1]['status'], 'applied')
            self.assertAlmostEqual(post.segments[-1].source_in_s, chosen.segments[-1].source_in_s - 0.1)
            undone = history.move(-1)
            save_history(project, undone, history.revision)
            self.assertEqual(replay_edits(base, load_history(project).active, ctx).segments, base)
            redone = load_history(project).move(1)
            save_history(project, redone, undone.revision)
            self.assertEqual(replay_edits(base, load_history(project).active, ctx).segments, chosen.segments)
            self.assertEqual(replay_edits(base, redone.active, ctx).segments, chosen.segments)

    def test_unavailable_unknown_and_malformed_alternates_do_not_mutate(self):
        base, ctx, _, op = fixture([('Hello', 1, 1.3), ('world.', 6, 6.3)])
        for change in ({'span_id': None}, {'span_id': 99}, {'spoken_hi': 99}, {'spoken_lo': 'bad'}):
            state = replay_edits(base, [{**op, **change}], ctx)
            self.assertIn(state.log[0]['status'], ('rejected', 'orphaned'))
            self.assertEqual(state.segments, base)
        for unavailable in (replace(ctx, assets={}), replace(ctx, spoken_by_asset={}),
                            replace(ctx, span_by_id={})):
            state = replay_edits(base, [op], unavailable)
            self.assertEqual(state.log[0]['status'], 'rejected')
            self.assertEqual(state.segments, base)

    def test_rpc_apply_undo_redo_and_rejected_edit_history(self):
        base, ctx, _, op = fixture([('Hello', 1, 1.3), ('world.', 6, 6.3)])
        with tempfile.TemporaryDirectory() as project:
            server = Server(io.StringIO())
            server._session = SimpleNamespace(project=project, history=EditHistory(), initial_media={}, script=None, vocabulary=())
            st = SimpleNamespace(by_id=ctx.assets, assets=list(ctx.assets.values()),
                                 spans=list(ctx.span_by_id.values()), tokens=ctx.tokens,
                                 spoken_by_asset=ctx.spoken_by_asset, corrected=ctx.corrected, attempts=ctx.attempts)
            server._last = SimpleNamespace(st=st, base=base, ctx=ctx, segments=base, assets=ctx.assets,
                                           summary={}, span_by_id=ctx.span_by_id, mfa_stats={}, forces={},
                                           media={}, overlays=[], corrections=[], constraints=[], edit_log=[])
            result = server.m_edits_apply({'op': op})
            self.assertEqual([s['seg_id'] for s in result['timeline']['segments']], ['before', '1', '1:p0'])
            self.assertEqual([c['text'] for c in result['cues']], ['Before now.', 'Hello', 'world.'])
            self.assertEqual([s['seg_id'] for s in server._move_history(-1)['timeline']['segments']], ['before', '1'])
            self.assertEqual(server._move_history(1)['timeline'], result['timeline'])
            before = (Path(project) / 'edits.json').read_bytes()
            with self.assertRaises(RpcError):
                server.m_edits_apply({'op': {**op, 'spoken_hi': 99}})
            self.assertEqual((Path(project) / 'edits.json').read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
