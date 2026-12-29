import copy
import hashlib
import io
import json
import multiprocessing
import tempfile
import threading
import unittest
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from graycut import asr, asr_elevenlabs, store
from graycut.models import SpokenToken


RAW = {"segments": [{"words": [{"word": " hello", "start": 0.1, "end": 0.4,
                                "probability": 0.9}]}], "_regions": [[0.0, 2.0]]}
EXPECTED = ([SpokenToken(0, "take", 0.1, 0.4, " hello", 0.9)], [[0.0, 2.0]])


@contextmanager
def fake_clients():
    with ExitStack() as stack:
        local = stack.enter_context(patch.object(asr, "_raw_transcribe", side_effect=lambda *a: copy.deepcopy(RAW)))
        hosted = stack.enter_context(patch.object(asr_elevenlabs, "transcribe_words", return_value=[
            asr_elevenlabs.Word("hello", 0.1, 0.4, 0.9)]))
        stack.enter_context(patch("graycut.credentials.get_api_key", return_value="fake-key"))
        stack.enter_context(patch.object(asr, "speech_regions", return_value=[[0.0, 2.0]]))
        yield local, hosted


def interrupted_writer(path, ready):
    def stop_before_replace(*args):
        ready.set()
        threading.Event().wait()
    store.os.replace = stop_before_replace
    store.atomic_write(path, {"segments": []})


class ASRCacheTests(unittest.TestCase):
    def test_invalid_cache_is_preserved_rebuilt_once_and_then_reused(self):
        invalid = [b'{"segments":', b'not json', b'\xff', b'null', b'[]', b'{}',
                   b'{"segments": null}', b'{"segments": {}}', b'{"segments": [null]}',
                   b'{"segments": [{}]}', b'{"segments": [{"words": null}]}',
                   b'{"segments": [{"words": {}}]}', b'{"segments": [{"words": [null]}]}']
        for field, values in {"word": [None, 42], "start": [None, True, "bad", -1, float('nan'),
                                                                 float('inf'), 10 ** 400],
                              "end": [None, [], -1, float('-inf')],
                              "probability": [None, {}, float('nan'), float('inf')]}.items():
            for value in values:
                raw = copy.deepcopy(RAW)
                raw["segments"][0]["words"][0][field] = value
                invalid.append(json.dumps(raw).encode())
        for field in ("word", "start", "end"):
            raw = copy.deepcopy(RAW)
            del raw["segments"][0]["words"][0][field]
            invalid.append(json.dumps(raw).encode())
        for value in (None, {}, [None], [[0]], [[0, 1, 2]], [["0", 2]], [[True, 2]],
                      [[-1, 2]], [[2, 1]], [[0, float('nan')]], [[0, float('inf')]]):
            invalid.append(json.dumps({**RAW, "_regions": value}).encode())
        for engine in ("local", "elevenlabs"):
            for content in invalid:
                with self.subTest(engine=engine, content=content), tempfile.TemporaryDirectory() as d, fake_clients() as clients:
                    root = Path(d)
                    cache = asr.asr_cache_path(root, "sha", engine)
                    cache.parent.mkdir(parents=True)
                    cache.write_bytes(content)
                    self.assertEqual(asr.transcribe("take", "unused", "sha", "", root, engine=engine), EXPECTED)
                    self.assertEqual(asr.transcribe("take", "unused", "sha", "", root, engine=engine), EXPECTED)
                    self.assertEqual([p.read_bytes() for p in cache.parent.glob(cache.name + '.corrupt-*')], [content])
                    self.assertEqual(json.loads(cache.read_text()), RAW)
                    self.assertEqual([c.call_count for c in clients], [1, 0] if engine == "local" else [0, 1])

    def test_valid_cache_is_unchanged_and_uses_no_provider_or_vad(self):
        for engine in ("local", "elevenlabs"):
            for full_source in (False, True):
                with self.subTest(engine=engine, full_source=full_source), tempfile.TemporaryDirectory() as d, fake_clients() as clients:
                    root = Path(d)
                    cache = asr.asr_cache_path(root / "full-source" if full_source else root,
                                               "sha", engine, vocab=["hello"])
                    cache.parent.mkdir(parents=True)
                    content = json.dumps(RAW, indent=4).encode()
                    cache.write_bytes(content)
                    before = cache.stat()
                    with patch.object(asr, "speech_regions", side_effect=AssertionError("cache hit ran VAD")):
                        result = asr.transcribe("take", "unused", "sha", "", root, engine=engine,
                                                vocab=["hello"], full_source=full_source)
                    self.assertEqual(result, EXPECTED)
                    self.assertEqual(cache.read_bytes(), content)
                    self.assertEqual(cache.stat().st_mtime_ns, before.st_mtime_ns)
                    self.assertEqual([c.call_count for c in clients], [0, 0])

    def test_hosted_reply_is_shared_between_build_cut_and_ai_edit(self):
        words = [asr_elevenlabs.Word(word, start, start + .25, .98) for word, start
                 in zip("This is my first take. Quiet.".split(), [.1, .4, .7, 1, 1.4, 2.6])]
        for order in ((False, False, True, True), (True, True, False, False)):
            with self.subTest(order=order), tempfile.TemporaryDirectory() as d, \
                    patch.object(asr, "speech_regions", return_value=[[0, 1.8]]), \
                    patch("graycut.credentials.get_api_key", return_value="fake-key"), \
                    patch.object(asr_elevenlabs, "transcribe_words", return_value=words) as hosted:
                root, calls, heard = Path(d), [], {}
                for full_source in order:
                    spoken, _ = asr.transcribe("take", "unused", "sha", "", root, engine="elevenlabs",
                                               full_source=full_source)
                    calls.append(hosted.call_count)
                    heard[full_source] = [token.text.strip() for token in spoken]
                self.assertEqual(calls, [1, 1, 1, 1])
                self.assertEqual(heard[False], ["This", "is", "my", "first", "take."])
                self.assertEqual(heard[True], ["This", "is", "my", "first", "take.", "Quiet."])
                regular = asr.asr_cache_path(root, "sha", "elevenlabs")
                full = asr.asr_cache_path(root / "full-source", "sha", "elevenlabs")
                self.assertEqual(json.loads(regular.read_text()), json.loads(full.read_text()))
                asr.transcribe("take", "unused", "sha", "", root, engine="elevenlabs",
                               vocab=["Quiet"], full_source=not order[-1])
                self.assertEqual(hosted.call_count, 2)

    def test_legacy_empty_caches_and_word_processing_remain_valid(self):
        cases = [({"segments": []}, []), ({"segments": [{"words": []}]}, []),
                 ({"segments": [{"words": [
                     {"word": " zero", "start": 0.5, "end": 0.5},
                     {"word": " reversed", "start": 0.6, "end": 0.4},
                     {"word": " long", "start": "0.6", "end": "9"},
                     {"word": " ghost", "start": 7, "end": 7.3}]}], "_regions": [[0, 2]]},
                  [SpokenToken(0, "take", 0.6, 2.1, " long", 0.0)])]
        with tempfile.TemporaryDirectory() as d, fake_clients() as clients:
            root = Path(d)
            cache = asr.asr_cache_path(root, "sha")
            cache.parent.mkdir(parents=True)
            for raw, expected in cases:
                cache.write_text(json.dumps(raw))
                self.assertEqual(asr.transcribe("take", "unused", "sha", "", root)[0], expected)
            self.assertEqual([c.call_count for c in clients], [0, 0])

    def test_failed_rebuild_leaves_diagnosis_and_next_retry_succeeds(self):
        with tempfile.TemporaryDirectory() as d, fake_clients() as clients:
            root = Path(d)
            cache = asr.asr_cache_path(root, "sha")
            cache.parent.mkdir(parents=True)
            cache.write_text('{"segments":')
            clients[0].side_effect = asr.EngineFailure("provider unavailable")
            with self.assertRaises(asr.EngineFailure):
                asr.transcribe("take", "unused", "sha", "", root)
            self.assertFalse(cache.exists())
            self.assertEqual(len(list(cache.parent.glob(cache.name + '.corrupt-*'))), 1)
            clients[0].side_effect = lambda *a: copy.deepcopy(RAW)
            self.assertEqual(asr.transcribe("take", "unused", "sha", "", root), EXPECTED)
            self.assertEqual(asr.transcribe("take", "unused", "sha", "", root), EXPECTED)
            self.assertEqual(clients[0].call_count, 2)

    def test_repeated_corruptions_in_one_second_keep_both_inputs(self):
        with tempfile.TemporaryDirectory() as d, fake_clients() as clients:
            root = Path(d)
            cache = asr.asr_cache_path(root, "sha")
            cache.parent.mkdir(parents=True)
            contents = ['{"segments":', '{"segments": null}']
            with patch.object(store.time, "strftime", return_value="20261018-120000"):
                for content in contents:
                    cache.write_text(content)
                    self.assertEqual(asr.transcribe("take", "unused", "sha", "", root), EXPECTED)
            self.assertEqual(sorted(p.read_text() for p in cache.parent.glob(cache.name + '.corrupt-*')),
                             sorted(contents))
            self.assertEqual(clients[0].call_count, 2)

    def test_invalid_provider_result_is_not_published(self):
        with tempfile.TemporaryDirectory() as d, fake_clients() as clients:
            root = Path(d)
            raw = copy.deepcopy(RAW)
            raw["segments"][0]["words"][0]["probability"] = float('nan')
            clients[0].side_effect = lambda *a: copy.deepcopy(raw)
            with self.assertRaises(ValueError):
                asr.transcribe("take", "unused", "sha", "", root)
            self.assertFalse(asr.asr_cache_path(root, "sha").exists())

    def test_io_and_programming_errors_are_not_cache_misses(self):
        for failure in (PermissionError("denied"), OSError("read failed"), RuntimeError("bug")):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as d, fake_clients() as clients:
                root = Path(d)
                cache = asr.asr_cache_path(root, "sha")
                cache.parent.mkdir(parents=True)
                cache.write_text(json.dumps(RAW))
                with patch.object(Path, "read_text", side_effect=failure), self.assertRaises(type(failure)):
                    asr.transcribe("take", "unused", "sha", "", root)
                self.assertEqual([c.call_count for c in clients], [0, 0])
                self.assertEqual(json.loads(cache.read_text()), RAW)

    def test_quarantine_failure_stops_before_provider_call(self):
        with tempfile.TemporaryDirectory() as d, fake_clients() as clients:
            root = Path(d)
            cache = asr.asr_cache_path(root, "sha")
            cache.parent.mkdir(parents=True)
            cache.write_text('{"segments":')
            with patch.object(store.os, "replace", side_effect=PermissionError("denied")), self.assertRaises(PermissionError):
                asr.transcribe("take", "unused", "sha", "", root)
            self.assertEqual([c.call_count for c in clients], [0, 0])
            self.assertEqual(cache.read_text(), '{"segments":')

    def test_qa_rejects_invalid_source_caches_without_transcribing(self):
        from graycut import cli
        for engine in ("local", "elevenlabs"):
            for content in ('{"segments":', '{"segments": null}', json.dumps(RAW)):
                with self.subTest(engine=engine, content=content), tempfile.TemporaryDirectory() as d, fake_clients() as clients:
                    root = Path(d)
                    take = root / "take.mp4"
                    take.write_bytes(b"fake media")
                    sha = hashlib.sha256(take.read_bytes()).hexdigest()
                    cache = asr.asr_cache_path(root / "cache", sha, engine)
                    cache.parent.mkdir(parents=True)
                    cache.write_text(content)
                    before = cache.stat()

                    def build_segments(**kwargs):
                        self.assertEqual(asr.transcribe("take", str(take), sha, "", root / "cache",
                                                        engine=engine), EXPECTED)
                        return SimpleNamespace(spans=[]), [], {}, {}, {}

                    error = io.StringIO()
                    with patch("graycut.pipeline.build_segments", side_effect=build_segments) as build, \
                            patch("graycut.ingest._probe", return_value={'audio_timing': ''}), \
                            patch("graycut.pipeline.apply_project_edits", return_value=([], None, {}, None)), \
                            patch("graycut.qa.run_qa", return_value={}), \
                            redirect_stderr(error), redirect_stdout(io.StringIO()):
                        code = cli.main(["qa", "--script", "unused", "--inputs", str(take),
                                         "--mp4", "unused", "--project", str(root), "--engine", engine])
                    if content == json.dumps(RAW):
                        self.assertEqual(code, 0)
                        self.assertEqual(build.call_count, 1)
                        self.assertEqual(cache.read_text(), content)
                        self.assertEqual(cache.stat().st_mtime_ns, before.st_mtime_ns)
                    else:
                        self.assertEqual(code, 2)
                        self.assertIn("graycut align", error.getvalue())
                        self.assertIn("never transcribes source takes", error.getvalue())
                        build.assert_not_called()
                        self.assertFalse(cache.exists())
                        self.assertEqual([p.read_text() for p in cache.parent.glob(cache.name + '.corrupt-*')], [content])
                    self.assertEqual([c.call_count for c in clients], [0, 0])

    def test_failed_cache_publish_can_retry(self):
        with tempfile.TemporaryDirectory() as d, fake_clients() as clients:
            root = Path(d)
            cache = asr.asr_cache_path(root, "sha")
            with patch.object(store.os, "replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
                asr.transcribe("take", "unused", "sha", "", root)
            self.assertFalse(cache.exists())
            self.assertEqual(asr.transcribe("take", "unused", "sha", "", root), EXPECTED)
            self.assertEqual(asr.transcribe("take", "unused", "sha", "", root), EXPECTED)
            self.assertEqual(clients[0].call_count, 2)

    def test_killed_atomic_writer_preserves_valid_cache(self):
        with tempfile.TemporaryDirectory() as d, fake_clients() as clients:
            root = Path(d)
            cache = asr.asr_cache_path(root, "sha")
            cache.parent.mkdir(parents=True)
            content = json.dumps(RAW).encode()
            cache.write_bytes(content)
            context = multiprocessing.get_context("spawn")
            ready = context.Event()
            writer = context.Process(target=interrupted_writer, args=(cache, ready))
            writer.start()
            try:
                self.assertTrue(ready.wait(10), "writer did not reach atomic replace")
                writer.kill()
                writer.join(10)
                self.assertFalse(writer.is_alive())
                self.assertEqual(cache.read_bytes(), content)
                self.assertEqual(asr.transcribe("take", "unused", "sha", "", root), EXPECTED)
                self.assertEqual([c.call_count for c in clients], [0, 0])
            finally:
                if writer.is_alive():
                    writer.kill()
                    writer.join(10)
                writer.close()


if __name__ == "__main__":
    unittest.main()
