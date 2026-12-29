import json
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from graycut import broll_media, footage_map
from graycut.asr import TURBO
from graycut.broll_run import (EMPHASIS_INSTRUCTIONS, INSET_INSTRUCTIONS, INSTRUCTIONS, MAP_INSTRUCTIONS,
                               PLAN_INSTRUCTIONS, RECORD_INSTRUCTIONS, STRETCH_INSTRUCTIONS, BrollRun, save_settings)
from graycut.broll_sections import ScriptSection, SectionSlot
from graycut.cancel import CancelToken
from graycut.edits import EditHistory, load_history, save_history
from test_footage_map import FootageCase, Stub, good
from test_plan_coverage_cli import SCRIPT, cli


class Stop(Exception):
    pass


class MapInPickerTests(FootageCase):
    def setUp(self):
        super().setUp()
        self.silent = self.screencast('silent.mp4', audio=False, color='red')
        self.transcribe(self.entry)

    def transcribe(self, entry):
        cache, identity, _ = broll_media._screencast_identity(self.project, entry, 'local', TURBO, ())
        cache.mkdir(parents=True)
        (cache / 'transcript.json').write_text(json.dumps({
            'identity': identity, 'readiness': 'ready', 'regions': [],
            'words': [{'text': 'schema', 'start': 0.5, 'end': 1.0, 'confidence': 1}]}))

    def run_object(self, *entries):
        media = {entry.id: entry for entry in entries or (self.entry, self.silent)}
        run = BrollRun(self.project, [ScriptSection('A', 'Demo', 0, [0])], [SectionSlot('A', 0, 60, 'Open settings.')],
                       media, [], load_history(self.project), '', CancelToken(), lambda event: None,
                       sequence=(32, 32), script='# Demo\nOpen settings.')
        run.configure_sources('local', TURBO, ())
        return run

    def prompt(self, run):
        prompts = []

        def provider(name, prompt, tools, call, **options):
            prompts.append(prompt)
            raise Stop

        with patch('graycut.broll_run.run_provider', side_effect=provider), self.assertRaises(Stop):
            run.execute('fake', model='fake')
        return prompts[0]

    def block(self, entry, *lines):
        return '\n'.join([f'## {entry.asset.id} (3.0 s)', *lines])

    def test_fill_gets_the_map_of_every_switched_on_screencast_silent_ones_included(self):
        other = self.screencast('other.mp4', color='green')
        off = self.screencast('off.mp4', audio=False, color='black')
        self.transcribe(other)
        self.map(Stub(), self.entry, self.silent, off)
        save_settings(self.project, {'notes': '', 'selected_section_ids': [], 'screencasts_off': [off.id]})
        run = self.run_object(self.entry, self.silent, other, off)
        prompt = self.prompt(run)
        lines = ['0.0-1.0 screen 0', '1.0-2.0 screen 1', '2.0-3.0 screen 2']
        footage = self.block(self.entry, *lines) + '\n\n' + self.block(self.silent, *lines)
        transcripts = '\n\n'.join([self.block(self.entry, '0.5-1.0 schema'), self.block(self.silent),
                                    self.block(other, '0.5-1.0 schema')])
        self.assertTrue(prompt.startswith(
            f'{INSTRUCTIONS} {MAP_INSTRUCTIONS} {INSET_INSTRUCTIONS} {STRETCH_INSTRUCTIONS}'
            f'\n\nScreencast transcripts:\n{transcripts}'
            f'\n\nFootage map:\n{footage}\n\nContext:\n'), prompt)
        self.assertNotIn(off.asset.id, prompt)
        context = json.loads(prompt.split('Context:\n')[1])
        self.assertEqual([label['filename'] for label in context['source_labels']],
                         ['screen.mp4', 'silent.mp4', 'other.mp4'])
        trail = json.loads((run.directory / 'events.jsonl').read_text().splitlines()[0])
        self.assertEqual(trail['footage_map'], footage)

    def test_plan_coverage_gets_the_same_map_before_the_script(self):
        (Path(self.project) / 'script.md').write_text(SCRIPT)
        (Path(self.project) / 'project.json').write_text(json.dumps({'script': 'script.md', 'vocabulary': ''}))
        save_history(self.project, EditHistory().append(
            {'kind': 'media_add', 'entries': [asdict(self.entry), asdict(self.silent)]}), 0)
        self.map(Stub(), self.entry, self.silent)
        prompts = []

        def provider(name, prompt, tools, call, **options):
            prompts.append(prompt)
            raise Stop

        argv = ['plan-coverage', '--project', self.project, '--provider', 'fake', '--model', 'fake']
        with patch('graycut.broll_run.run_provider', side_effect=provider):
            code, out, err = cli(*argv)
            dry = cli(*argv, '--dry-run')[1].splitlines()
        self.assertEqual((code, len(prompts)), (2, 2), err)
        lines = ['0.0-1.0 screen 0', '1.0-2.0 screen 1', '2.0-3.0 screen 2']
        footage = self.block(self.entry, *lines) + '\n\n' + self.block(self.silent, *lines)
        for prompt in prompts:
            self.assertTrue(prompt.startswith(f'{INSTRUCTIONS} {MAP_INSTRUCTIONS} {PLAN_INSTRUCTIONS} '
                                              'Graphics may cover at most 30% of the narration'), prompt)
            self.assertIn(f'those come first under the cap. {RECORD_INSTRUCTIONS}\n\nScript:\n{SCRIPT}\n\n'
                          'Screencast transcripts:\n', prompt)
            self.assertIn(f'\n\nFootage map:\n{footage}\n\nContext:\n', prompt)
        self.assertEqual(dry[2:5], ['screen.mp4: ready', 'silent.mp4: ready',
                                    f'Transcript: {len(self.block(self.entry, "0.5-1.0 schema") + self.block(self.silent)) + 2} '
                                    'of 180,000 characters'])
        self.assertEqual(dry[5], f'Footage map: {len(footage)} of 180,000 characters')

    def test_a_pick_from_a_silent_file_still_needs_inspected_frames(self):
        self.map(Stub(), self.silent)
        run = self.run_object()
        aid = self.silent.asset.id
        draft = {'matches': [{'asset_id': aid, 'source_in_s': 0, 'source_out_s': 2, 'start_frame': 0, 'end_frame': 60,
                              'reason': 'Shows the settings page'}], 'unmatched': [], 'excluded': []}
        verdicts = []

        def provider(name, prompt, tools, call, **options):
            if prompt.startswith(EMPHASIS_INSTRUCTIONS):
                call('emphasis_draft', {'effects': []})
                return {}
            self.assertNotIn(self.entry.asset.id, prompt.split('Footage map:\n')[1].split('Context:\n')[0])
            verdicts.append(json.loads(call('section_draft', draft)['content'][0]['text']))
            call('screencast_frames', {'asset_id': aid, 'start': 0, 'end': 2})
            verdicts.append(json.loads(call('section_draft', draft)['content'][0]['text']))
            return {}

        with patch('graycut.broll_run.run_provider', side_effect=provider):
            run.execute('fake', model='fake')
        self.assertEqual([verdict['valid'] for verdict in verdicts], [False, True])
        self.assertIn('Inspect frames covering every match', verdicts[0]['errors'][0]['error'])
        clips = load_history(self.project).ops[-1]['clips']
        self.assertEqual([(clip['asset_id'], clip['source_in_s'], clip['source_out_s']) for clip in clips], [(aid, 0, 2)])

    def test_a_silent_file_without_a_whole_map_is_not_a_source_and_no_map_means_no_map_in_the_prompt(self):
        run = self.run_object()
        self.assertEqual(list(run._sources()), [self.entry.asset.id])
        with self.assertRaisesRegex(ValueError, 'Inspect a ready screencast source'):
            run.call_tool(run.sessions['A'], 'screencast_frames', {'asset_id': self.silent.asset.id, 'start': 0, 'end': 2})
        prompt = self.prompt(run)
        head = (f'{INSTRUCTIONS} {INSET_INSTRUCTIONS} {STRETCH_INSTRUCTIONS}\n\nScreencast transcripts:\n'
                f'{self.block(self.entry, "0.5-1.0 schema")}\n\nContext:\n')
        self.assertTrue(prompt.startswith(head), prompt)
        self.assertIsInstance(json.loads(prompt.removeprefix(head)), dict)

        def fail_second(number, call, lo, hi, options):
            if number == 2:
                raise ValueError('usage limit')
            good(call, lo, hi)

        self.map(Stub(fail_second), self.silent)
        self.assertEqual(self.state(self.silent)['state'], 'partial')
        self.assertEqual(list(self.run_object()._sources()), [self.entry.asset.id])

    def test_an_oversized_map_refuses_before_any_provider_call(self):
        self.map(Stub(), self.entry)
        size = len(self.block(self.entry, '0.0-1.0 screen 0', '1.0-2.0 screen 1', '2.0-3.0 screen 2'))
        with patch('graycut.broll_run.MAX_MAP_CHARS', size - 1), \
                patch('graycut.broll_run.run_provider', side_effect=AssertionError('Provider started')):
            with self.assertRaisesRegex(ValueError, f'Footage maps total {size} characters, over the {size - 1} limit. '
                                                    'Switch off screencasts you do not need'):
                self.run_object().execute('fake', model='fake')
        self.assertEqual(load_history(self.project), EditHistory())


if __name__ == '__main__':
    unittest.main()
