import array
import hashlib
import io
import os
import shutil
import tempfile
import unittest
import wave
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from graycut import asr, ingest
from graycut.edits import EditContext, EditHistory, constraint_id, load_history, replay_edits, save_history, snapshot_path
from graycut.export_srt import transcript_cues
from graycut.models import Asset, EditSegment, SpokenToken
from graycut.pipeline import summarize
from graycut.source import load_generation, save_generation, source_state
from graycut.store import atomic_write
from graycut.words import output_words, source_words


class SourceEditingTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg not found')
    def test_reopened_source_rebuilds_waveform_after_cache_deletion(self):
        from graycut.server import Server
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'project'
            media = root / 'take.wav'
            samples = array.array('h', [0] * 16000 + [1000, -1000] * 16000)
            with wave.open(str(media), 'wb') as output:
                output.setnchannels(1)
                output.setsampwidth(2)
                output.setframerate(16000)
                output.writeframes(samples.tobytes())
            wav = project / 'cache' / 'audio' / 'analysis.wav'
            wav.parent.mkdir(parents=True)
            shutil.copyfile(media, wav)
            asset = Asset('take', str(media), media.name, 3, '30/1', '30/1', 30,
                          32, 32, 16000, 1, hashlib.sha256(media.read_bytes()).hexdigest(),
                          wav_path=str(wav))
            words = {'take': [SpokenToken(0, 'take', 1, 2, 'Hello', 1)]}
            generation = save_generation(project, [asset], words, {'take': [[1, 2]]}, 'local', None, [])
            history = EditHistory(source_generation=generation, revision=1)
            save_history(project, history, 0)
            snapshot = project / 'sources' / f'{generation}.json'
            saved = snapshot.read_bytes()
            shutil.rmtree(project / 'cache')
            server = Server(io.StringIO())
            self.addCleanup(server._waveform_pool.shutdown)
            server.m_project_open({'project': str(project), 'inputs': [str(media)]})
            self.assertEqual(server._align()['segments'], 1)
            result = server.m_waveform_get({'asset_id': 'take'})
            self.assertEqual(result, {'rate': 20, 'peaks': [0.0] * 20 + [1.0] * 40,
                                      'regions': [[1, 2]]})
            self.assertTrue((project / 'cache' / 'waveform' / f'{asset.sha256[:16]}.source-v3.json').is_file())
            with patch('graycut.waveform.decode_peaks', side_effect=AssertionError('must reuse cache')):
                self.assertEqual(server.m_waveform_get({'asset_id': 'take'}), result)
            self.assertEqual(snapshot.read_bytes(), saved)
            self.assertEqual(load_history(project), history)
            self.assertFalse(wav.exists())

    def test_source_review_uses_clip_identity_and_actual_repeat_times(self):
        from graycut.review import assemble
        from graycut.trim import audit_post_edit
        words = {'take': [SpokenToken(i, 'take', at, at + 0.2, word, 1)
                          for i, (at, word) in enumerate([(1, 'This'), (2, 'is'), (3, 'useful.'),
                                                         (40, 'This'), (41, 'is'), (42, 'useful.')])]}
        segment = EditSegment('take', None, 0, 60, 0, 0, 1, seg_id='first', kind='source')
        self.assertEqual(audit_post_edit([segment], words, {}, []), 0)
        repeated = [replace(segment, source_out_s=4, markers=[], reasons=[]),
                    replace(segment, source_out_s=4, seg_id='second', markers=[], reasons=[])]
        self.assertEqual(audit_post_edit(repeated, words, {}, []), 2)
        wire = [{'span_id': s.span_id, 'seg_id': s.seg_id, 'asset_id': s.asset_id,
                 'markers': s.markers, 'reasons': s.reasons, 'confidence': s.confidence,
                 'timeline_start': {'num': index * 120, 'den': 30}}
                for index, s in enumerate(repeated)]
        items = assemble(wire, [], [], {'possible-repeat:first'})['items']
        self.assertEqual([item['key'] for item in items], ['possible-repeat:first', 'possible-repeat:second'])
        self.assertEqual([item['reviewed'] for item in items], [True, False])
        self.assertEqual([item['at_s'] for item in items], [0, 4])

    def test_preparation_can_be_cancelled_before_transcription_finishes(self):
        import multiprocessing
        from graycut.cancel import CancelToken, Cancelled
        from graycut.source import prepare_sources
        token = CancelToken()
        before = {child.pid for child in multiprocessing.active_children()}
        with tempfile.TemporaryDirectory() as project:
            with self.assertRaises(Cancelled):
                prepare_sources(['/missing/test.mp4'], project, 'local', None, [],
                                lambda _: token.cancel(), token)
            self.assertFalse((Path(project) / 'edits.json').exists())
        self.assertEqual({child.pid for child in multiprocessing.active_children()}, before)

    def test_verified_restore_reuses_unchanged_media_check_and_refuses_changed_media(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(ingest, 'FACTS_DIR', Path(directory) / 'facts'), patch.object(ingest, 'SETTLE_NS', 0):
            root = Path(directory)
            takes = [root / 'one.mp4', root / 'two.mp4']
            for take in takes:
                take.write_bytes(take.name.encode() * 100)
            assets = [Asset(take.stem, str(take), take.name, 1, '30/1', '30/1', 30, 32, 32, 48000, 1,
                            hashlib.sha256(take.read_bytes()).hexdigest()) for take in takes]
            empty = {asset.id: [] for asset in assets}
            generation = save_generation(root, assets, empty, empty, 'local', None, [])
            saved = (root / 'sources' / f'{generation}.json').read_bytes()
            with patch.object(ingest, '_sha256', wraps=ingest._sha256) as hashed:
                load_generation(root, generation, verify_media=True)
                self.assertEqual(hashed.call_count, 2)
                self.assertEqual(load_generation(root, generation, verify_media=True)[1], assets)
                self.assertEqual(hashed.call_count, 2)
                before = takes[0].stat()
                takes[0].write_bytes(b'ONE.mp4' + takes[0].read_bytes()[7:])
                os.utime(takes[0], ns=(before.st_atime_ns, before.st_mtime_ns))
                self.assertEqual((takes[0].stat().st_size, takes[0].stat().st_mtime_ns),
                                 (before.st_size, before.st_mtime_ns))
                with self.assertRaisesRegex(ValueError, 'Source media changed: one.mp4'):
                    load_generation(root, generation, verify_media=True)
                self.assertEqual(hashed.call_count, 3)
            self.assertEqual((root / 'sources' / f'{generation}.json').read_bytes(), saved)

    def test_source_transcription_keeps_words_outside_vad_and_uses_its_own_cache(self):
        raw = {"segments": [{"words": [{"word": "Quiet", "start": 1.0, "end": 1.4},
                                       {"word": "ending.", "start": 8.0, "end": 8.5}]}]}
        with tempfile.TemporaryDirectory() as project:
            with patch("graycut.asr.speech_regions", return_value=[(0.5, 2.0)]), \
                    patch.object(asr.LocalWhisperEngine, "raw_transcribe", return_value=raw) as transcribe:
                regular, _ = asr.transcribe("take", "unused.wav", "a" * 64, "", Path(project))
                full, _ = asr.transcribe("take", "unused.wav", "a" * 64, "", Path(project), full_source=True)
                self.assertEqual([w.text for w in regular], ["Quiet"])
                self.assertEqual([w.text for w in full], ["Quiet", "ending."])
                self.assertEqual(transcribe.call_count, 2)
                self.assertIsNone(transcribe.call_args.kwargs["trim_to"])

    def test_dictionary_change_preserves_committed_source_and_accepted_edits(self):
        from graycut.server import Server
        with tempfile.TemporaryDirectory() as project:
            media = Path(project) / 'take.mp4'
            media.write_bytes(b'fixture')
            asset = Asset('take', str(media), media.name, 3, '30/1', '30/1', 30,
                          32, 32, 16000, 1, hashlib.sha256(media.read_bytes()).hexdigest())
            words = {'take': [SpokenToken(0, 'take', 1, 2, 'Old', .9)]}
            generation = save_generation(project, [asset], words, {'take': [[1, 2]]}, 'local', None, ['Old'])
            initial = EditHistory(source_generation=generation, revision=1)
            save_history(project, initial, 0)
            history = initial.append({'kind': 'delete', 'seg_id': 'source:0'})
            save_history(project, history, initial.revision)
            server = Server(io.StringIO())
            opened = server.m_project_open({'project': project, 'inputs': [str(media)], 'vocabulary': 'New'})
            with patch('graycut.source.prepare_sources', side_effect=AssertionError('must retain accepted source')):
                server._prepare_ai({})
            self.assertEqual(load_history(project), history)
            self.assertEqual(server._session.history.source_generation, generation)
            self.assertEqual(server._last.segments, [])
            self.assertTrue(any('saved talking-head transcript' in warning for warning in opened['warnings']))
            self.assertEqual(server._session.vocabulary, ('New',))

    def test_snapshot_corrections_keep_ranges_undo_reopen_and_manual_delete(self):
        with tempfile.TemporaryDirectory() as project:
            media = Path(project) / "take.mp4"
            media.write_bytes(b"test-source")
            asset = Asset("take", str(media), media.name, 10.0, "30/1", "30/1", 30,
                          1920, 1080, 48000, 2, hashlib.sha256(media.read_bytes()).hexdigest())
            spoken = {"take": [SpokenToken(i, "take", start, end, text, 0.9)
                               for i, (start, end, text) in enumerate([
                                   (1.0, 1.5, "Hello."), (3.0, 3.5, "cloud"),
                                   (3.6, 4.0, "code."), (6.0, 6.5, "Goodbye.")])]}
            generation = save_generation(project, [asset], spoken, {"take": [(1.0, 6.5)]},
                                         "test", "test", [])
            st, base = source_state(project, generation, verify_media=True)
            self.assertEqual(len(st.spoken_by_asset["take"]), 4)
            self.assertEqual(summarize(st, base, {}, {}, 0)["label_counts"], {"uncertain": 4})
            self.assertEqual(len(transcript_cues(base, st.corrected)), 3)
            ctx = EditContext(spoken, {}, st.by_id, source_generation=generation)
            history = EditHistory(source_generation=generation, revision=1)
            save_history(project, history, 0)
            from graycut.server import Server
            server = Server(io.StringIO())
            server.m_project_open({'project': project, 'inputs': [str(media)]})
            self.assertEqual(server._align()['segments'], 1)
            self.assertEqual(len(server.m_transcript_get({})['cues']), 3)
            correction = {"asset_id": "take", "word_lo": 1, "word_hi": 3,
                          "original": "cloud code.", "text": "Claude Code.", "reason": "Name correction"}
            snapshot = {"kind": "snapshot", "run_id": "test-run", "source_generation": generation,
                        "segments": [asdict(replace(base[0], source_out_s=4.5)),
                                     asdict(replace(base[0], seg_id="demo", source_in_s=8.0, source_out_s=9.0))],
                        "corrections": [correction],
                        "constraints": [{"asset_id": "take", "start": 8.0, "end": 9.0}]}
            atomic_write(snapshot_path(project, snapshot["run_id"]), snapshot)
            committed = history.append(snapshot)
            save_history(project, committed, history.revision)
            restored = load_history(project)
            state = replay_edits(base, restored.active, ctx)
            corrected = source_words(spoken, state.corrections)
            self.assertEqual([cue[2] for cue in transcript_cues(state.segments, corrected)],
                             ["Hello.", "Claude Code."])
            self.assertFalse(output_words(state.segments, corrected, 30)[1]["precise"])
            partial = [replace(state.segments[0], source_in_s=3.5)]
            self.assertEqual([w["text"] for w in output_words(partial, corrected, 30)], ["code."])
            deleted = restored.append({"kind": "delete", "seg_id": base[0].seg_id})
            state = replay_edits(base, deleted.active, ctx)
            self.assertEqual(transcript_cues(state.segments, corrected), [])
            self.assertEqual(len(spoken["take"]), 4)
            undone = restored.move(-1)
            save_history(project, undone, restored.revision)
            state = replay_edits(base, load_history(project).active, ctx)
            self.assertEqual(state.segments, base)
            self.assertEqual(state.corrections, [])
            self.assertEqual(state.constraints, [])
            redone = load_history(project).move(1)
            save_history(project, redone, undone.revision)
            state = replay_edits(base, redone.active, ctx)
            self.assertEqual(state.corrections, [correction])
            released = redone.append({'kind': 'unkeep', 'constraint_id': constraint_id(snapshot['constraints'][0])})
            self.assertEqual(replay_edits(base, released.active, ctx).constraints, [])
            self.assertEqual(replay_edits(base, released.move(-1).active, ctx).constraints, snapshot['constraints'])
            with self.assertRaisesRegex(ValueError, "protected"):
                replay_edits(base, [{**snapshot, "id": 3, "segments": snapshot["segments"][:1]}], ctx)
            snapshot_path(project, snapshot["run_id"]).unlink()
            with self.assertRaises(ValueError):
                load_history(project)
            media.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "changed"):
                load_generation(project, generation, verify_media=True)


if __name__ == "__main__":
    unittest.main()
