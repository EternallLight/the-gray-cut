import hashlib
import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_broll_server as fixtures
from broll_fixtures import tiny_media
from graycut.ingest import external_asset
from graycut.models import Asset, EditSegment
from graycut.pipeline import _text_sha
from graycut.script_norm import normalize_script
from graycut.server import INVALID_PARAMS, SCRIPT_CHANGED, RpcError, Server
from graycut.words import CorrectedWord

SPOKEN = ('# Hook\nAlpha one. Alpha two.\n# Demo\nBravo one.\n'
          '# Wrap\nCharlie one. Delta one. Echo one. Foxtrot one. Golf one. Hotel one. India one.')


class MotionGraphicsBriefRpcTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / 'project'
        self.script = self.root / 'script.md'
        self.script.write_text('# Hook\nFirst sentence. Second sentence.\n# Demo\nThird sentence. Fourth sentence.')
        self.brief = self.project / 'motion-graphics-brief.md'
        self.data = self.project / 'motion-graphics-brief.json'
        self.list = self.project / 'record-this.md'
        self.server = Server(io.StringIO())

    def open(self, script=True):
        payload = {'project': str(self.project), 'inputs': []}
        if script:
            payload['script'] = str(self.script)
        with patch('graycut.server.build_segments', side_effect=AssertionError('no takes, no alignment')):
            self.server.m_project_open(payload)
            self.server._align()

    def write_plan(self, script_bytes, *more):
        self.project.mkdir(parents=True, exist_ok=True)
        (self.project / 'coverage.json').write_text(json.dumps({
            'schema_version': 1, 'script_sha256': hashlib.sha256(script_bytes).hexdigest(),
            'passages': [{'span_id': 1, 'verdict': 'motion_graphics', 'reason': 'concept'}, *more]}))

    def test_no_takes_and_no_plan_writes_an_unassessed_brief(self):
        self.open()
        self.assertEqual(self.server.m_motion_graphics_brief({}), {
            'path': str(self.brief), 'json_path': str(self.data), 'plan': 'none', 'timing': 'estimated', 'scenes': 0,
            'not_found': [], 'split': [], 'graphics': {'seconds': 0.0, 'narration_s': 2.776, 'cap': 0.3}})
        self.assertFalse(self.list.exists())
        data = json.loads(self.data.read_text())
        self.assertEqual((data['plan'], data['timing'], data['scenes'], len(data['words'])), ('none', 'estimated', [], 8))
        text = self.brief.read_text()
        self.assertTrue(text.startswith('# Motion-graphics brief'))
        self.assertIn('## Hook', text)
        self.assertIn('- **UNASSESSED**', text)
        self.assertNotIn('- **BUILD**', text)

    def test_matching_plan_is_used(self):
        self.write_plan(self.script.read_bytes())
        self.open()
        reply = self.server.m_motion_graphics_brief({})
        self.assertEqual((reply['plan'], reply['scenes'], reply['timing'], reply['json_path']),
                         ('used', 1, 'estimated', str(self.data)))
        self.assertNotIn('words_sha256', reply)
        self.assertIn('- **BUILD**', self.brief.read_text())
        self.assertEqual(json.loads(self.data.read_text())['scenes'], [
            {'id': 'SceneSecondSentence', 'section': 'Hook', 'section_title': 'Hook', 'span': 1, 'mode': 'full',
             'idea': '', 'sentence': 'Second sentence.', 'at': [2, 3], 'voiceover': 'Second sentence.'}])
        self.assertEqual((reply['graphics'], reply['record']), (
            {'seconds': 0.694, 'narration_s': 2.776, 'cap': 0.3}, {'path': str(self.list), 'items': 0, 'seconds': 0}))
        self.assertEqual(self.list.read_text(), '# Record this\n\nNothing to record.\n')

    def test_a_used_plan_with_a_request_writes_the_list_and_reports_it(self):
        record = {'kind': 'page', 'where': 'https://github.com/rtk-ai/rtk', 'what': 'Scroll the README to the install command.'}
        self.write_plan(self.script.read_bytes(), {'span_id': 2, 'verdict': 'talking_head', 'reason': 'No footage',
                                                   'record': record})
        self.open()
        self.list.write_text('An older list')
        reply = self.server.m_motion_graphics_brief({})
        self.assertEqual(reply['record'], {'path': str(self.list), 'items': 1, 'seconds': 0.694})
        self.assertIn('## Page: https://github.com/rtk-ai/rtk\n\n- [ ] Scroll the README to the install command.\n'
                      '  For "Third sentence." (Demo, 0:09), about 5 s.\n', self.list.read_text())

    def test_a_brief_for_another_folder_writes_only_the_two_brief_files_there(self):
        self.write_plan(self.script.read_bytes())
        self.open()
        dest = self.root / 'state' / 'one'
        reply = self.server._write_brief(dest)
        self.assertEqual((reply['path'], reply['json_path'], reply['scenes'], 'record' in reply),
                         (str(dest / 'motion-graphics-brief.md'), str(dest / 'motion-graphics-brief.json'), 1, False))
        self.assertEqual(sorted(path.name for path in dest.iterdir()), ['motion-graphics-brief.json', 'motion-graphics-brief.md'])
        self.assertFalse(self.brief.exists() or self.data.exists() or self.list.exists())
        self.assertEqual(json.loads((dest / 'motion-graphics-brief.json').read_text())['scenes'][0]['id'],
                         'SceneSecondSentence')

    def test_a_ref_becomes_a_frame_file_beside_the_brief(self):
        screen = tiny_media(self.root, 'screen.mp4', color='red')
        aid = external_asset(screen, 30).id
        ref = {'asset_id': aid, 'source_s': 1.0}
        self.write_plan(self.script.read_bytes())
        coverage = json.loads((self.project / 'coverage.json').read_text())
        coverage['passages'][0]['refs'] = [ref, {'asset_id': 'gone', 'source_s': 2.0}]
        (self.project / 'coverage.json').write_text(json.dumps(coverage))
        with patch('graycut.server.build_segments', side_effect=AssertionError('no takes, no alignment')):
            self.server.m_project_open({'project': str(self.project), 'inputs': [], 'script': str(self.script),
                                        'media': [{'path': screen, 'role': 'screencast'}]})
            self.server._align()
        for folder in (self.project, self.root / 'state' / 'one'):
            with self.subTest(folder=folder):
                reply = self.server._write_brief(None if folder == self.project else folder)
                [scene] = json.loads(Path(reply['json_path']).read_text())['scenes']
                path = 'motion-graphics-refs/SceneSecondSentence-1.jpg'
                self.assertEqual(scene['refs'], [{**ref, 'path': path}])
                self.assertEqual((folder / path).read_bytes()[:3], b'\xff\xd8\xff')
                self.assertIn('  - scene `SceneSecondSentence`, span 1, full screen\n'
                              f'    - ref `{path}`: `{aid}` at 1.00 s\n', Path(reply['path']).read_text())

    def test_stale_plan_is_ignored_and_reported(self):
        self.write_plan(b'an older script')
        self.open()
        self.list.write_text('An older list')
        reply = self.server.m_motion_graphics_brief({})
        self.assertEqual((reply['plan'], 'record' in reply, reply['graphics']['seconds'], reply['scenes']),
                         ('stale', False, 0.0, 0))
        self.assertEqual(self.list.read_text(), 'An older list')
        data = json.loads(self.data.read_text())
        self.assertEqual((data['plan'], data['scenes']), ('stale', []))
        text = self.brief.read_text()
        self.assertNotIn('- **BUILD**', text)
        self.assertIn('- **UNASSESSED**', text)

    def test_invalid_plan_for_this_script_is_an_error_not_a_stale_plan(self):
        self.project.mkdir(parents=True, exist_ok=True)
        (self.project / 'coverage.json').write_text(json.dumps({
            'schema_version': 1, 'script_sha256': hashlib.sha256(self.script.read_bytes()).hexdigest(),
            'passages': [{'span_id': 99, 'verdict': 'motion_graphics', 'reason': 'concept'}]}))
        self.open()
        with self.assertRaises(RpcError) as raised:
            self.server.m_motion_graphics_brief({})
        self.assertIn('unknown span_id 99', raised.exception.message)
        self.assertFalse(self.brief.exists() or self.list.exists() or self.data.exists())

    def test_without_a_script_it_refuses_and_writes_nothing(self):
        self.open(script=False)
        with self.assertRaises(RpcError) as raised:
            self.server.m_motion_graphics_brief({})
        self.assertEqual(raised.exception.message, 'Add a script first')
        self.assertFalse(self.brief.exists())

    def test_replacing_the_script_replies_with_capabilities_for_the_new_sections(self):
        self.open(script=False)
        replacement = self.root / 'replacement.md'
        replacement.write_text('# Outro\nA brand new closing line.')
        reply = self.server.m_script_replace({'path': str(replacement)})
        self.assertEqual([section['title'] for section in reply['sections']], ['Outro'])
        self.assertIsNone(reply['capabilities']['motion_graphics_brief'])
        self.assertEqual(reply['capabilities'], self.server.m_broll_sections({})['capabilities'])

    def test_replaced_script_is_the_one_briefed_and_makes_the_old_plan_stale(self):
        self.write_plan(self.script.read_bytes())
        self.open()
        replacement = self.root / 'replacement.md'
        replacement.write_text('# Outro\nA brand new closing line.')
        self.server.m_script_replace({'path': str(replacement)})
        self.assertEqual(self.server.m_motion_graphics_brief({})['plan'], 'stale')
        text = self.brief.read_text()
        self.assertIn('## Outro', text)
        self.assertNotIn('## Hook', text)

    def test_takes_project_writes_the_brief_too(self):
        take = self.root / '1.mp4'
        take.write_bytes(b'take')
        spans, tokens = normalize_script(self.script.read_text())
        asset = Asset('1', str(take.resolve()), '1.mp4', 20, '30/1', '30/1', 30, 32, 32, 48000, 1, 'a' * 64)
        st = SimpleNamespace(assets=[asset], by_id={asset.id: asset}, spoken_by_asset={asset.id: []},
                             corrected={asset.id: []}, regions_by_asset={}, tokens=tokens,
                             script_sha=_text_sha(self.script.read_text()), spans=spans, attempts=[])
        base = [EditSegment(asset.id, span.span_id, i * 2, (i + 1) * 2, 0, 0, 1, seg_id=str(span.span_id))
                for i, span in enumerate(spans)]
        with patch('graycut.server.build_segments', return_value=(st, base, {s.span_id: s for s in spans}, {}, {})):
            self.server.m_project_open({'project': str(self.project), 'inputs': [str(take)],
                                        'script': str(self.script)})
            self.server._align()
        reply = self.server.m_motion_graphics_brief({})
        self.assertEqual((reply['plan'], reply['timing']), ('none', 'recorded'))
        self.assertIn('## Demo', self.brief.read_text())
        self.assertEqual(json.loads(self.data.read_text())['words'], [])

    def test_rpc_table_routes_the_method(self):
        self.assertEqual(self.server._methods['motion_graphics.brief'][0], self.server.m_motion_graphics_brief)


class BriefFromTheCutTests(unittest.TestCase):
    asset = fixtures.BrollServerTests.asset
    open = fixtures.BrollServerTests.open

    def setUp(self):
        fixtures.BrollServerTests.setUp(self)
        self.write_script(SPOKEN)
        self.project = self.root / 'project'
        self.brief, self.data = (self.project / f'motion-graphics-brief.{kind}' for kind in ('md', 'json'))

    def write_script(self, text):
        with open(self.script, 'w', newline='') as file:
            file.write(text)

    def build(self, *args, **kwargs):
        st, base, spans, stats, forces = fixtures.BrollServerTests.build(self, *args, **kwargs)
        words = []
        for i, span in enumerate(st.spans):
            for j, token in enumerate(span.text.split()):
                start = i * 2 + .7 + j * .5
                words.append(CorrectedWord(len(words), '1', span.span_id, start, start + .4, token, -1, -1))
        st.corrected, st.script_sha = {'1': words}, _text_sha(self.script.read_text())
        return st, base, spans, stats, forces

    def ready(self):
        self.open()
        self.server._align()

    def plan(self, script, *span_ids):
        self.project.mkdir(parents=True, exist_ok=True)
        (self.project / 'coverage.json').write_text(json.dumps({
            'schema_version': 1, 'script_sha256': hashlib.sha256(script.encode()).hexdigest(),
            'passages': [{'span_id': i, 'verdict': 'motion_graphics', 'reason': 'concept', 'idea': f'Idea {i}'}
                         for i in span_ids]}))

    def exported(self, **flags):
        out = self.root / 'words.srt'
        self.server.m_export({'out_srt': str(out), **flags})
        stamps = re.findall(r'(\d+):(\d+):(\d+),(\d+) --> (\d+):(\d+):(\d+),(\d+)\n(.+)', out.read_text())
        seconds = lambda h, m, s, ms: (int(h) * 3600000 + int(m) * 60000 + int(s) * 1000 + int(ms)) / 1000
        return out.read_bytes(), [[seconds(*found[:4]), seconds(*found[4:8]), found[8]] for found in stamps]

    def test_with_a_cut_the_data_file_holds_the_words_the_export_writes(self):
        self.plan(SPOKEN, 1, 2)
        self.ready()
        reply = self.server.m_motion_graphics_brief({})
        srt, words = self.exported()
        data = json.loads(self.data.read_text())
        self.assertEqual((data['timing'], data['plan'], data['not_found'], data['split']), ('recorded', 'used', [], []))
        self.assertEqual(data['words'], words)
        self.assertEqual([text for _, _, text in words],
                         [token for line in SPOKEN.splitlines() if not line.startswith('#') for token in line.split()])
        self.assertEqual(words[:2], [[0.7, 1.1, 'Alpha'], [1.2, 1.6, 'one.']])
        self.assertEqual([(scene['id'], scene['at'], scene['voiceover'], scene['idea']) for scene in data['scenes']],
                         [('SceneAlphaTwo', [2, 3], 'Alpha two.', 'Idea 1'), ('SceneBravoOne', [4, 5], 'Bravo one.', 'Idea 2')])
        self.assertEqual(reply, {
            'path': str(self.brief), 'json_path': str(self.data), 'plan': 'used', 'timing': 'recorded', 'scenes': 2,
            'not_found': [], 'split': [], 'graphics': reply['graphics'], 'record': reply['record'],
            'words_sha256': hashlib.sha256(srt).hexdigest()})
        self.assertIn('  - scene `SceneBravoOne`, span 2, full screen', self.brief.read_text())
        self.assertEqual(self.exported(graphics=True)[0], srt)

    def test_a_deleted_sentence_is_not_found_and_a_moved_one_is_placed_where_it_is_said(self):
        self.plan(SPOKEN, 1, 2)
        self.ready()
        self.server.m_edits_apply({'kind': 'delete', 'seg_id': '1'})
        for op in (dict(action='unlink', clip_id='audio:segment:2'),
                   dict(action='move', clip_id='audio:segment:2', track_id='a1', start_frame=660)):
            self.server.m_edits_apply({'op': dict(kind='timeline_edit', **op)})
        reply = self.server.m_motion_graphics_brief({})
        srt, words = self.exported()
        data = json.loads(self.data.read_text())
        self.assertEqual((reply['scenes'], reply['not_found'], data['not_found']), (1, ['SceneAlphaTwo'], ['SceneAlphaTwo']))
        self.assertEqual(data['words'], words)
        self.assertEqual((len(words), words[-2:]), (18, [[22.7, 23.1, 'Bravo'], [23.2, 23.6, 'one.']]))
        self.assertEqual([(scene['id'], scene['at'], scene['voiceover']) for scene in data['scenes']],
                         [('SceneBravoOne', [16, 17], 'Bravo one.')])
        self.assertEqual(reply['words_sha256'], hashlib.sha256(srt).hexdigest())

    def test_a_script_changed_after_the_cut_was_built_is_refused_and_nothing_is_written(self):
        self.ready()
        changed = SPOKEN.replace('# Demo\n', '# Demo\nA new line. ')
        self.write_script(changed)
        self.plan(changed, 3)
        with self.assertRaises(RpcError) as raised:
            self.server.m_motion_graphics_brief({})
        self.assertEqual(raised.exception.message, SCRIPT_CHANGED)
        self.assertEqual(SCRIPT_CHANGED, 'The script changed since the cut was built. Open the project again, '
                                         'then write the brief.')
        self.assertFalse(self.brief.exists() or self.data.exists())
        self.write_script(SPOKEN)
        self.assertEqual(self.server.m_motion_graphics_brief({})['plan'], 'stale')

    def test_a_script_with_windows_line_ends_is_the_script_the_cut_was_built_from(self):
        script = SPOKEN.replace('\n', '\r\n')
        self.write_script(script)
        self.assertIn(b'\r\n', self.script.read_bytes())
        self.plan(script, 2)
        self.ready()
        reply = self.server.m_motion_graphics_brief({})
        self.assertEqual((reply['plan'], reply['timing'], reply['scenes']), ('used', 'recorded', 1))

    def test_in_a_replaced_script_a_sentence_is_found_under_its_new_number(self):
        self.ready()
        replacement = ('# New hook\nA brand new line. Alpha one. Alpha two.\n'
                       '# Finish\nCharlie one. Delta one. Echo one. Foxtrot one. Golf one. Hotel one. India one.\n'
                       '# Extra\nAnother explanation for everyone watching this comparison carefully and learning every detail along the way.')
        path = self.root / 'replacement.md'
        path.write_text(replacement)
        self.server.m_script_replace({'path': str(path)})
        self.plan(replacement, 0, 2)
        reply = self.server.m_motion_graphics_brief({})
        data = json.loads(self.data.read_text())
        self.assertEqual((reply['plan'], reply['timing'], reply['not_found']), ('used', 'recorded', ['SceneABrandNewLine']))
        self.assertEqual([(scene['id'], scene['span'], scene['at'], scene['voiceover']) for scene in data['scenes']],
                         [('SceneAlphaTwo', 2, [2, 3], 'Alpha two.')])
        self.assertEqual(data['words'], self.exported()[1])
        self.assertEqual(self.exported(graphics=True), self.exported())


WRAP = '\n# Wrap\n' + ' '.join(f'The {name} line goes on for a while longer.' for name in (
    'charlie', 'delta', 'echo', 'foxtrot', 'golf', 'hotel', 'india', 'juliet', 'kilo', 'lima', 'mike', 'november'))


class AddedScriptBriefTests(unittest.TestCase):
    asset = fixtures.BrollServerTests.asset
    setUp, write_script, plan = BriefFromTheCutTests.setUp, BriefFromTheCutTests.write_script, BriefFromTheCutTests.plan

    def build(self, *args, **kwargs):
        st, base, spans, stats, forces = fixtures.BrollServerTests.build(self, *args, **kwargs)
        tokens = [(i, j, span, token) for i, span in enumerate(st.spans) for j, token in enumerate(span.text.split())]
        st.corrected = {'1': [CorrectedWord(n, '1', span.span_id, i * 2 + .1 + j * .25, i * 2 + .3 + j * .25, token, -1, -1)
                              for n, (i, j, span, token) in enumerate(tokens)]}
        return st, base, spans, stats, forces

    def added(self, text):
        text += WRAP
        self.write_script('# S\nMax gets you $100 a month. Bravo one.' + WRAP)
        self.server.m_project_open({'project': str(self.project), 'inputs': [str(self.take)]})
        self.server._align()
        path = self.root / 'added.md'
        path.write_text(text)
        self.server.m_script_replace({'path': str(path)})
        return text

    def test_spelled_money_in_the_added_script_finds_the_digits_in_the_cut(self):
        self.plan(self.added('# S\nMax gets you a hundred dollars a month. Bravo one.'), 0)
        reply = self.server.m_motion_graphics_brief({})
        data = json.loads(self.data.read_text())
        self.assertEqual((reply['plan'], reply['not_found']), ('used', []))
        self.assertEqual([scene['voiceover'] for scene in data['scenes']],
                         ['Max gets you a hundred dollars a month. Bravo one.'])

    def test_a_sentence_the_takes_never_say_is_not_found(self):
        self.plan(self.added('# S\nMax gets you a hundred dollars a month. Never said line.'), 0, 1)
        reply = self.server.m_motion_graphics_brief({})
        data = json.loads(self.data.read_text())
        self.assertEqual(reply['not_found'], ['SceneNeverSaidLine'])
        self.assertEqual([scene['id'] for scene in data['scenes']], ['SceneMaxGetsYouAHundred'])


SAID = ("# S\nMax gets you $100 a month. With Ultra, it's 200. I get that every month, and whatever leave there just "
        "expires. If you've got one that's working for you, come and tell me about it in Discord. Nobody wrote this down.")
ADDED = ('# S\nMax gets you a hundred dollars a month. With Ultra, it’s two hundred. I get that every month, and whatever '
         'I leave there just expires. If you’ve got one that’s working for you, come tell me about it in Discord. '
         'Somebody wrote another line.')


class AddedScriptWordsTests(unittest.TestCase):
    asset = fixtures.BrollServerTests.asset
    write_script, exported = BriefFromTheCutTests.write_script, BriefFromTheCutTests.exported

    def setUp(self):
        BriefFromTheCutTests.setUp(self)
        self.write_script(SAID)
        self.server.m_project_open({'project': str(self.project), 'inputs': [str(self.take)]})
        self.server._align()
        path = self.root / 'added.md'
        path.write_text(ADDED)
        self.server.m_script_replace({'path': str(path)})

    def build(self, *args, **kwargs):
        st, _, spans, stats, forces = fixtures.BrollServerTests.build(self, *args, **kwargs)
        base = [EditSegment('1', span.span_id, i * 5, (i + 1) * 5, 0, 0, 1, seg_id=str(span.span_id))
                for i, span in enumerate(st.spans)]
        tokens = [(i, j, span, token) for i, span in enumerate(st.spans) for j, token in enumerate(span.text.split())]
        st.corrected = {'1': [CorrectedWord(n, '1', span.span_id, i * 5 + .1 + j * .3, i * 5 + .35 + j * .3, token, -1, -1)
                              for n, (i, j, span, token) in enumerate(tokens)]}
        return st, base, spans, stats, forces

    def sentences(self, words):
        return [[word for word in words if i * 5 <= word[0] < (i + 1) * 5] for i in range(5)]

    def test_matched_sentences_give_graphics_the_script_words(self):
        reply = self.server.m_motion_graphics_brief({})
        words = json.loads(self.data.read_text())['words']
        srt, exported = self.exported(graphics=True)
        self.assertEqual(exported, words)
        self.assertEqual(reply['words_sha256'], hashlib.sha256(srt).hexdigest())
        self.assertEqual([[text for *_, text in sentence] for sentence in self.sentences(words)],
                         [sentence.split() for sentence in (
                             'Max gets you a hundred dollars a month.', 'With Ultra, it’s two hundred.',
                             'I get that every month, and whatever I leave there just expires.',
                             'If you’ve got one that’s working for you, come tell me about it in Discord.',
                             'Nobody wrote this down.')])

    def test_script_words_stay_in_order_inside_their_spoken_sentence(self):
        self.server.m_motion_graphics_brief({})
        graphics = self.sentences(json.loads(self.data.read_text())['words'])
        spoken = self.sentences(self.exported()[1])
        for said, written in zip(spoken, graphics):
            with self.subTest(written[0][2]):
                self.assertTrue(said[0][0] <= written[0][0] and written[-1][1] <= said[-1][1])
                self.assertTrue(all(start <= end for start, end, _ in written))
                self.assertTrue(all(a[1] <= b[0] for a, b in zip(written, written[1:])))
        self.assertEqual(graphics[0][3:6], [[1.0, 1.083, 'a'], [1.083, 1.166, 'hundred'], [1.166, 1.25, 'dollars']])
        self.assertEqual(graphics[2][7:9], [[12.15, 12.15, 'I'], [12.2, 12.45, 'leave']])
        self.assertEqual(graphics[4], spoken[4])

    def test_graphics_words_outside_the_first_sequence_are_the_spoken_words(self):
        copy = self.server.m_sequences_duplicate({'id': 'main', 'name': 'Copy'})['sequence']['id']
        self.server.m_sequences_open({'id': copy})
        self.assertEqual(self.exported(graphics=True), self.exported())

    def test_graphics_words_fall_back_to_the_spoken_words_when_the_brief_is_refused(self):
        with patch.object(self.server, '_brief_inputs', side_effect=RpcError(INVALID_PARAMS, 'refused')):
            self.assertEqual(self.exported(graphics=True), self.exported())

    def test_the_cut_and_its_subtitles_keep_the_spoken_words(self):
        self.server.m_motion_graphics_brief({})
        self.assertEqual([text for *_, text in self.exported()[1]],
                         [token for line in SAID.splitlines()[1:] for token in line.split()])
        out = self.root / 'cues.srt'
        self.server.m_export({'out_transcript_srt': str(out), 'graphics': True})
        text = ' '.join(out.read_text().split())
        self.assertIn('$100', text)
        self.assertIn('come and tell me', text)
        self.assertNotIn('hundred', text)


if __name__ == '__main__':
    unittest.main()
