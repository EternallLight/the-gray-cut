import io
import json
import os
import tempfile
import shutil
import unittest
from pathlib import Path
from dataclasses import replace
from unittest.mock import patch

from graycut import asr, broll_media, ingest
from graycut.server import Server, RpcError
from broll_fixtures import tiny_media


class LexiconSheetTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.take = tiny_media(self.root, 'take.mp4')
        self.script = self.root / 'script.md'
        self.script.write_text('Claude Code makes an edit.')
        self.meta = {'name': 'Fixture', 'inputs': [self.take], 'script': 'script.md',
                     'vocabulary': 'Claude Code, Orca', 'videoFolder': '/keep-this'}
        (self.root / 'project.json').write_text(json.dumps(self.meta))
        (self.root / 'lexicon.json').write_text(json.dumps({'claude code': ['cloud code'], 'RTK': ['are tee kay']}))
        self.server = Server(io.StringIO())
        self.server.m_project_open({'project': str(self.root), 'inputs': [self.take],
                                    'script': str(self.script), 'vocabulary': self.meta['vocabulary']})

    def test_load_includes_dictionary_and_spoken_forms(self):
        result = self.server.m_lexicon_get({})
        self.assertEqual(result.get('vocabulary'), ['Claude Code', 'Orca'])
        self.assertEqual(result['lexicon']['claude code'], ['cloud code'])

    def test_first_save_keeps_drafted_spoken_forms_and_respects_removals(self):
        from graycut.lexicon import build_lexicon
        from graycut.script_norm import normalize_script

        path = self.root / 'lexicon.json'
        path.unlink()
        script = 'Use CLAUDE.md, CLI and cmux for the edit.'
        self.script.write_text(script)
        with patch('graycut.lexicon._llm_variants', side_effect=AssertionError('AI draft')):
            draft = self.server.m_lexicon_get({})
        self.assertFalse(path.exists())
        self.assertIn('CLAUDE dot em dee', draft['lexicon'].get('claudemd', []))
        self.assertIn('c l i', draft['lexicon']['cli'])
        self.assertIn('see mux', draft['lexicon']['cmux'])
        edited = {**draft['lexicon'], 'Orca': ['or ka']}
        del edited['cmux']
        self.server.m_lexicon_save({'lexicon': edited, 'base_hash': draft['hash']})
        _, tokens = normalize_script(script)
        self.assertEqual(build_lexicon(tokens, path), edited)
        self.assertEqual(self.server.m_lexicon_get({})['lexicon'], edited)
        self.server.m_lexicon_save({'lexicon': {}})
        self.assertEqual(self.server.m_lexicon_get({})['lexicon'], {})
        self.assertEqual(build_lexicon(tokens, path), {})

    def test_missing_script_refuses_an_unsaved_draft(self):
        path = self.root / 'lexicon.json'
        path.unlink()
        self.script.write_text('Use CLI.')
        draft = self.server.m_lexicon_get({})
        self.script.unlink()
        with self.assertRaisesRegex(RpcError, 'Could not read the script'):
            self.server.m_lexicon_get({})
        with self.assertRaisesRegex(RpcError, 'Could not read the script'):
            self.server.m_lexicon_save({'lexicon': draft['lexicon'], 'base_hash': draft['hash']})
        self.assertFalse(path.exists())
        path.write_text('{}')
        self.assertEqual(self.server.m_lexicon_get({})['lexicon'], {})

    def test_save_keeps_empty_words_and_other_metadata_without_running(self):
        with patch('graycut.asr.transcribe', side_effect=AssertionError('Save must not transcribe')):
            self.server.m_lexicon_save({'lexicon': {'Orca': [], 'RTK': []}, 'vocabulary': 'Orca, Codex'})
        saved = json.loads((self.root / 'project.json').read_text())
        self.assertEqual(saved, {**self.meta, 'vocabulary': 'Orca, Codex'})
        self.assertEqual(json.loads((self.root / 'lexicon.json').read_text()), {'Orca': [], 'RTK': []})
        self.assertEqual(self.server._session.vocabulary, ('Claude Code', 'Orca'))
        self.assertEqual(self.server.m_lexicon_get({})['vocabulary'], ['Orca', 'Codex'])

    def test_invalid_save_leaves_both_files_unchanged(self):
        before = [(self.root / name).read_bytes() for name in ('project.json', 'lexicon.json')]
        for params in ({'lexicon': {'X': 'wrong'}, 'vocabulary': 'New'},
                       {'lexicon': {'X': [3]}, 'vocabulary': 'New'},
                       {'lexicon': {'': []}, 'vocabulary': 'New'},
                       {'lexicon': {}, 'vocabulary': ['New']}):
            with self.subTest(params=params), self.assertRaises(RpcError):
                self.server.m_lexicon_save(params)
        self.assertEqual(before, [(self.root / name).read_bytes() for name in ('project.json', 'lexicon.json')])

    def test_spoken_forms_keep_both_cache_keys_dictionary_changes_both(self):
        entry = broll_media.register_media([tiny_media(self.root, 'screen.mp4')], 'screencast', {}, 30)[0]
        def keys():
            words = self.server.m_lexicon_get({})['vocabulary']
            return (asr.asr_cache_path(self.root / 'cache', 'take-sha', vocab=words),
                    broll_media.screencast_status(str(self.root), entry, 'local', None, words)['cache_key'])
        before = keys()
        self.server.m_lexicon_save({'lexicon': {'Orca': ['or kah']}})
        self.assertEqual(keys(), before)
        self.server.m_lexicon_save({'lexicon': {'Orca': []}, 'vocabulary': 'Orca'})
        after = keys()
        self.assertNotEqual(before[0], after[0])
        self.assertNotEqual(before[1], after[1])

    def test_preview_counts_only_files_the_next_run_transcribes(self):
        screen = tiny_media(self.root, 'screen.mp4')
        silent = tiny_media(self.root, 'silent.mp4', False)
        intro = tiny_media(self.root, 'intro.mp4')
        entries = broll_media.register_media([screen, silent], 'screencast', {}, 30)
        entries += broll_media.register_media([intro], 'intro', {}, 30)
        self.server._session.bin = broll_media.Bin({e.id: e for e in entries}, frozenset())
        preview = self.server.m_lexicon_get({'vocabulary': 'New', 'engine': 'elevenlabs'}).get('transcription')
        self.assertEqual(preview, {'engine': 'elevenlabs', 'talking_head': 1, 'screencasts': 1,
                                   'saved_talking_head': 0})
        self.server._session.history = replace(self.server._session.history, source_generation='saved')
        from graycut.broll_run import save_settings
        save_settings(str(self.root), {'notes': '', 'selected_section_ids': [], 'screencasts_off': [entries[0].id]})
        preview = self.server.m_lexicon_get({'vocabulary': 'New', 'engine': 'local'})['transcription']
        self.assertEqual(preview, {'engine': 'local', 'talking_head': 0, 'screencasts': 0,
                                   'saved_talking_head': 1})

    def test_preview_reuses_valid_target_dictionary_cache(self):
        asset = broll_media.ingest.external_asset(self.take)
        cache = asr.asr_cache_path(self.root / 'cache', asset.sha256, vocab=['New'],
                                   audio_timing=broll_media.ingest._probe(Path(self.take))['audio_timing'])
        cache.parent.mkdir(parents=True)
        cache.write_text(json.dumps({'segments': [], '_regions': []}))
        preview = self.server.m_lexicon_get({'vocabulary': 'New'})['transcription']
        self.assertEqual(preview['talking_head'], 0)

    def test_preview_reuses_a_hosted_reply_saved_by_ai_edit(self):
        asset = broll_media.ingest.external_asset(self.take)
        timing = broll_media.ingest._probe(Path(self.take))['audio_timing']
        for engine in ('elevenlabs', 'local'):
            cache = asr.asr_cache_path(self.root / 'cache' / 'full-source', asset.sha256, engine,
                                       vocab=['New'], audio_timing=timing)
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps({'segments': [], '_regions': []}))
        counts = [self.server.m_lexicon_get({'vocabulary': 'New', 'engine': engine})['transcription']['talking_head']
                  for engine in ('elevenlabs', 'local')]
        self.assertEqual(counts, [0, 1])

    def test_typing_reuses_audio_timing_until_a_take_changes(self):
        for index in range(19):
            path = self.root / f'take{index}.mp4'
            shutil.copyfile(self.take, path)
            self.server._session.inputs.append(str(path))
        self.server.m_lexicon_get({})
        with patch('graycut.ingest._probe', wraps=ingest._probe) as probe:
            for index in range(10):
                result = self.server.m_lexicon_get({'vocabulary': 'Orca' + 'x' * index})
                self.assertEqual(result['transcription']['talking_head'], 1)
            self.assertEqual(probe.call_count, 0)
            stat = Path(self.take).stat()
            os.utime(self.take, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
            changed = self.server.m_lexicon_get({'vocabulary': 'Changed'})
            self.assertEqual(changed['transcription']['talking_head'], 1)
            self.assertGreater(probe.call_count, 0)
            probe.reset_mock()
            self.server.m_lexicon_get({'vocabulary': 'Changed again'})
            self.assertEqual(probe.call_count, 0)

    def test_identical_recordings_share_one_transcription(self):
        other = self.root / 'other.mp4'
        shutil.copyfile(self.take, other)
        self.server._session.inputs.append(str(other))
        result = self.server.m_lexicon_get({'vocabulary': 'New'})
        self.assertEqual(result['transcription']['talking_head'], 1)

    def test_missing_footage_keeps_words_editable_but_refuses_a_cost_guess(self):
        Path(self.take).unlink()
        result = self.server.m_lexicon_get({})
        self.assertEqual(result['vocabulary'], ['Claude Code', 'Orca'])
        self.assertIsNone(result['transcription'])
        self.assertIn('not a readable file', result['transcription_error'])

    def test_failed_metadata_write_does_not_save_forms(self):
        original = (self.root / 'lexicon.json').read_bytes()
        from graycut.store import atomic_write
        def write(path, data):
            if Path(path).name == 'project.json':
                raise OSError('fixture disk full')
            atomic_write(path, data)
        with patch('graycut.server.atomic_write', side_effect=write), self.assertRaises(OSError):
            self.server.m_lexicon_save({'lexicon': {'New': []}, 'vocabulary': 'New'})
        self.assertEqual((self.root / 'lexicon.json').read_bytes(), original)


if __name__ == '__main__':
    unittest.main()
