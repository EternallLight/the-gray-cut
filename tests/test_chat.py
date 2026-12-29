import hashlib
import io
import json
import re
import shutil
import tempfile
import threading
import time
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from graycut import broll_media, chat, credentials, footage_map
from graycut.ai_provider import ProviderError
from graycut.broll_run import load_settings, save_settings
from graycut.broll_timeline import OverlayClip
from graycut.models import Asset, EditSegment
from graycut.script_norm import normalize_script
from graycut.server import BUSY, INVALID_PARAMS, NO_PROJECT, NO_TIMELINE, Server
from graycut.words import CorrectedWord

SCRIPT = '# Hook\nFirst sentence. Second sentence.\n# Demo\nThird sentence.'
EMPTY_CONTEXT = {'tokens': 0, 'window': None, 'provider': None, 'model': None}
MAP_TEXT = 'A Codex tab in Plan mode scrolls through rg and sed searches'
USAGE = {'input_tokens': 10, 'cache_read_input_tokens': 200, 'cache_creation_input_tokens': 30, 'output_tokens': 7}
TIMELINE = '''Timeline length 6.0 s, revision 1.
Tracks, top first: V3 Graphics, V2 Screencasts, V1 Talking head, A1 Narration, A2 Graphics sound (gain -10 dB), A3 Source audio.
Columns: timeline seconds | track | clip id | asset id | file name | source seconds | notes
0.0-2.0 | V1 Talking head | segment:0 | 1 | 1.mp4 | source 0.0-2.0 | sound on A1 Narration, sentence 0, hidden 0 s before, 0 s after
1.0-3.0 | V2 Screencasts | overlay:overlay | screen | screen.mp4 | source 0.0-2.0 | sound on A3 Source audio, off
2.0-4.0 | V1 Talking head | segment:1 | 1 | 1.mp4 | source 2.0-4.0 | sound on A1 Narration, sentence 1, hidden 0 s before, 0 s after
4.0-6.0 | V1 Talking head | segment:2 | 1 | 1.mp4 | source 4.0-6.0 | sound on A1 Narration, sentence 2, hidden 0 s before, 14 s after'''
MEDIA = '''Columns: asset id | role | file name | length | sound | transcript | footage map | on the timeline
1 | take | 1.mp4 | 20.0 s | sound | on the timeline 3 times
screen | screencast | screen.mp4 | 4.0 s | sound | transcribed | map: partial | on the timeline 1 time
silent | screencast | silent.mp4 | 4.0 s | no sound | no speech | map: mapped | on the timeline 0 times'''


class ChatCase(unittest.TestCase):
    script_text = SCRIPT

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.take = self.root / '1.mp4'
        self.take.write_bytes(b'take')
        self.script = self.root / 'script.md'
        self.script.write_text(self.script_text)
        self.project = self.root / 'project'
        self.model = self.fine
        self.prompts, self.options, self.rid = [], [], 0
        for target, value in (('graycut.broll_media.ingest.external_asset', self.asset),
                              ('graycut.server.build_segments', self.build),
                              ('graycut.chat.run_provider', self.provider),
                              ('graycut.broll_media._audio_timing', lambda *args: '')):
            patcher = patch(target, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(footage_map, 'STRETCH_S', 2.0)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.server = self.opened()

    @staticmethod
    def fine(prompt, call, options):
        return {'text': 'Fine.'}

    def asset(self, path, timebase=30, allow_audio=False):
        stat, stem = Path(path).stat(), Path(path).stem
        return Asset(stem, str(Path(path).resolve()), Path(path).name, 1200 if stem == 'long' else 4, '30/1', '30/1',
                     timebase, 32, 32, 48000, 1, hashlib.sha256(stem.encode()).hexdigest(), is_external=True, has_audio=stem != 'silent',
                     mtime=stat.st_mtime, size=stat.st_size)

    def build(self, *args, **kwargs):
        spans, tokens = normalize_script(self.script.read_text())
        asset = replace(self.asset(str(self.take)), is_external=False, duration_s=20)
        base = [EditSegment(asset.id, span.span_id, index * 2, (index + 1) * 2, 0, 0, 1, seg_id=str(span.span_id))
                for index, span in enumerate(spans)]
        words = [CorrectedWord(token.idx, asset.id, token.sent_idx,
                               token.sent_idx * 2 + 0.2 + 1.6 * (token.idx - spans[token.sent_idx].lo)
                               / (spans[token.sent_idx].hi - spans[token.sent_idx].lo),
                               token.sent_idx * 2 + 0.2 + 1.6 * (token.idx + 1 - spans[token.sent_idx].lo)
                               / (spans[token.sent_idx].hi - spans[token.sent_idx].lo),
                               spans[token.sent_idx].text[token.char_lo:token.char_hi], token.char_lo, token.char_hi)
                 for token in tokens]
        st = SimpleNamespace(assets=[asset], by_id={asset.id: asset}, spoken_by_asset={asset.id: []},
                             corrected={asset.id: words}, regions_by_asset={}, tokens=tokens,
                             script_sha='sha', spans=spans, attempts=[])
        return st, base, {span.span_id: span for span in spans}, {}, {}

    def provider(self, name, prompt, tools, call, **options):
        self.prompts.append(prompt)
        self.options.append({'provider': name, 'tools': tools, **options})
        return self.model(prompt, call, options)

    def opened(self, project=None, align=True):
        self.out = io.StringIO()
        server = Server(self.out)
        server.m_project_open({'project': str(project or self.project), 'inputs': [str(self.take)],
                               'script': str(self.script)})
        if align:
            server._align()
        return server

    def add(self, *names):
        for name in names:
            (self.root / name).write_bytes(b'media ' + name.encode())
        self.server.m_media_add({'paths': [str(self.root / name) for name in names]})
        return [self.server._last.media[Path(name).stem] for name in names]

    def furnished(self):
        screen, silent = self.add('screen.mp4', 'silent.mp4')
        self.server.m_edits_apply({'kind': 'overlay_place', 'clip': asdict(OverlayClip('overlay', 'screen', 0, 2, 30, 60, 1))})
        session = self.server._session
        cache, identity, _ = broll_media._screencast_identity(str(self.project), screen, self.server._engine,
                                                              session.model, tuple(session.vocabulary))
        cache.mkdir(parents=True)
        (cache / 'transcript.json').write_text(json.dumps({
            'identity': identity, 'readiness': 'ready', 'regions': [],
            'words': [{'text': text, 'start': start, 'end': start + 0.4, 'confidence': 1}
                      for text, start in (('Open', 0.5), ('the', 1.0), ('schema.', 1.5), ('Done.', 3.0))]}))
        self.write_map(screen, 1)
        self.write_map(silent, 2)
        return screen, silent

    def write_map(self, entry, stretches, text=MAP_TEXT):
        path, identity = footage_map.map_path(str(self.project), entry.asset)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'identity': identity, 'duration_s': entry.asset.duration_s, 'stretches': [
            {'start_s': lo, 'end_s': hi, 'cost_usd': 0.01, 'entries': [{'start_s': lo, 'end_s': hi, 'text': f'{text} {index}'}]}
            for index, (lo, hi) in enumerate(footage_map.grid(entry.asset.duration_s)[:stretches])]}))

    def wire(self):
        return [json.loads(line) for line in self.out.getvalue().splitlines()]

    def request(self, method, **params):
        self.rid += 1
        self.server._dispatch({'id': self.rid, 'method': method, 'params': params})
        return next(message for message in self.wire() if message.get('id') == self.rid)

    def result(self, method, **params):
        reply = self.request(method, **params)
        self.assertNotIn('error', reply)
        return reply['result']

    def refused(self, method, **params):
        error = self.request(method, **params)['error']
        return error['code'], error['message']

    def events(self, turn_id=None):
        return [message['params'] for message in self.wire() if message.get('method') == 'chat.event'
                and turn_id in (None, message['params']['turn_id'])]

    def send(self, text='What is on the timeline?', **params):
        return self.result('chat.send', **{'parts': [{'text': text}], 'playhead_s': 0, 'selected_clip_ids': [],
                                           'provider': 'claude', 'model': 'claude-haiku-5-5', **params})

    def finish(self):
        self.server._chat_worker.join(10)
        self.assertFalse(self.server._chat_worker.is_alive())

    def ask(self, text='What is on the timeline?', reply=None, **params):
        self.model = reply or self.fine
        sent = self.send(text, **params)
        self.finish()
        return self.events(sent['turn_id'])[-1]['message']

    def tools(self, *calls):
        got = []

        def model(prompt, call, options):
            got.extend(call(name, arguments) for name, arguments in calls)
            return {'text': 'Done.'}

        self.assertEqual(self.ask(reply=model)['status'], 'done')
        return [(item['content'][0]['text'], item.get('isError', False)) for item in got]

    def tool(self, name, **arguments):
        return self.tools((name, arguments))[0][0]

    def walk(self, name, **arguments):
        pages, lines = [], []

        def model(prompt, call, options):
            more = {}
            while True:
                text = call(name, {**arguments, **more})['content'][0]['text']
                pages.append(text)
                trailer = re.search(r'\nLines \d+ to \d+ of \d+\. Ask again with the same inputs, offset (\d+) and list (\w+)\.$', text)
                lines.extend(text[:trailer.start() if trailer else None].split('\n'))
                if trailer is None:
                    return {'text': 'Done.'}
                more = {'offset': int(trailer[1]), 'list': trailer[2]}

        self.assertEqual(self.ask(reply=model)['status'], 'done')
        self.assertTrue(all(len(page) <= chat.RESULT_CHARS for page in pages))
        return pages, lines

    def waiting(self, text='Half an [[12', after=lambda call: None):
        gate = threading.Event()

        def model(prompt, call, options):
            options['event']({'type': 'delta', 'text': text})
            gate.wait(10)
            after(call)
            while True:
                options['cancel'].check()
                time.sleep(0.01)

        self.model = model
        sent = self.send()
        deadline = time.monotonic() + 10
        while not any(event['type'] == 'delta' for event in self.events(sent['turn_id'])):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        return sent, gate

    @property
    def history(self):
        identity = getattr(self.server._session, 'chat_id', None)
        return self.project / 'chats' / f'{identity}.json' if identity else self.project / 'chat.json'

    def stored(self, project=None):
        identity = getattr(self.server._session, 'chat_id', None) if self.server._session is not None and str(self.server._session.project) == str(project or self.project) else None
        return chat.load(project or self.project, identity)[0]

    def list_state(self):
        listed = self.result('chat.list')
        return {key: value for key, value in listed.items() if key not in ('chat_id', 'chats', 'running_chat_id')}


class HistoryTests(ChatCase):
    def test_known_keys_stay_out_of_prompts_tools_and_history(self):
        key = 'chat-test-key-123456789'
        credentials.set_api_key('elevenlabs', key)
        self.addCleanup(credentials.clear_all)
        self.furnished()
        self.history.write_text(json.dumps({'schema_version': 1, 'messages': [
            {'id': 'old', 'at': 'then', 'role': 'user', 'parts': [{'text': key}]}]}))
        seen = []

        def model(prompt, call, options):
            with patch('graycut.chat._clip_lines', return_value=[key]):
                seen.append(call('timeline', {})['content'][0]['text'])
            return {'text': 'Answer ' + key}

        self.ask(reply=model, parts=[{'text': key[:10]}, {'text': key[10:]}])
        self.assertNotIn(key, self.prompts[-1])
        self.assertEqual(seen, [credentials.REDACTED])
        self.assertNotIn(key, self.history.read_text())
        self.assertNotIn(key, ''.join(part['text'] for part in self.stored()[-2]['parts']))
        self.assertEqual(self.stored()[-1]['parts'], [{'text': 'Answer ' + credentials.REDACTED}])

    def test_history_survives_reopening_the_project(self):
        def model(prompt, call, options):
            call('timeline', {})
            options['event']({'type': 'delta', 'text': 'It is six seconds long.'})
            return {'model': 'claude-haiku-5-5-real', 'usage': USAGE, 'total_cost_usd': 0.0053}

        first = self.ask('How long is it?', model)
        self.ask('And the script?', lambda prompt, call, options: {'text': 'Three sentences.', 'usage': {
            'inputTokens': 1200, 'cachedInputTokens': 900, 'outputTokens': 30}}, provider='codex', model='gpt-6.1-sol', effort='low')
        old = self.result('chat.list')
        self.result('chat.clear')
        self.ask('A new start?')
        before = self.result('chat.list')
        self.assertEqual([message['role'] for message in before['messages']], ['user', 'assistant'])
        self.assertEqual(first, old['messages'][1])
        self.assertEqual((first['reply_to'], first['status'], first['parts'], first['tools']),
                         (old['messages'][0]['id'], 'done', [{'text': 'It is six seconds long.'}],
                          [{'name': 'timeline', 'summary': 'everything'}]))
        self.assertEqual({key: value for key, value in first['run'].items() if key != 'elapsed_s'},
                         {'provider': 'claude', 'model': 'claude-haiku-5-5-real', 'model_id': 'claude-haiku-5-5', 'effort': None,
                          'input_tokens': 240, 'output_tokens': 7, 'cost_usd': 0.0053})
        self.assertEqual({key: value for key, value in old['messages'][3]['run'].items() if key != 'elapsed_s'},
                         {'provider': 'codex', 'model': 'gpt-6.1-sol', 'model_id': 'gpt-6.1-sol', 'effort': 'low', 'input_tokens': 1200, 'output_tokens': 30})
        self.server = self.opened(align=False)
        self.assertEqual(self.result('chat.list'), before)
        self.assertEqual(self.result('chat.list', chat_id=old['chat_id'])['messages'], old['messages'])

    def test_a_failed_answer_and_a_question_without_an_answer_survive_reopening(self):
        def failing(prompt, call, options):
            options['event']({'type': 'delta', 'text': 'It starts'})
            raise ProviderError('The model stopped')

        failed = self.ask('Why?', failing)
        self.assertEqual((failed['status'], failed['parts'], failed['error']),
                         ('failed', [{'text': 'It starts'}], {'kind': None, 'message': 'The model stopped'}))
        sent, gate = self.waiting()
        old = self.server
        self.server = self.opened(align=False)
        listed = self.result('chat.list')
        self.assertEqual([message['role'] for message in listed['messages']], ['user', 'assistant', 'user'])
        self.assertEqual((listed['messages'][1], listed['messages'][2], listed['running']), (failed, sent['message'], None))
        old._cancel_chat()
        gate.set()
        old._chat_worker.join(10)

    def test_the_501st_message_keeps_the_oldest(self):
        messages = [{'id': str(index), 'role': 'user', 'at': 'now', 'parts': [{'text': 'Hello'}]} for index in range(500)]
        self.history.write_text(json.dumps({'schema_version': 1, 'messages': messages}))
        self.ask('One more')
        self.assertEqual(len(self.stored()), 502)
        self.assertEqual(self.stored()[:500], messages)

    def test_a_file_that_is_not_a_valid_version_1_file_is_set_aside(self):
        legacy = self.project / 'chat.json'
        message = {'id': 'a', 'role': 'user', 'at': 'now', 'parts': [{'text': 'Hello'}]}
        answer = {**message, 'role': 'assistant', 'reply_to': 'a', 'status': 'done'}
        broken = ['{"schema_version": 1, "messages": [', json.dumps({'messages': []}),
                  *(json.dumps({'schema_version': version, 'messages': []}) for version in (0, '1', True, 1.0)),
                  *(json.dumps({'schema_version': 1, 'messages': value}) for value in (
                      {}, ['text'], [{**message, 'id': 1}], [{**message, 'role': 'system'}],
                      *([{**message, 'role': value}] for value in ([], {})),
                      *([{**answer, 'status': value}] for value in ([], {})),
                      [{key: value for key, value in message.items() if key != 'at'}],
                      [{**message, 'parts': [{'text': 1}]}], [{**message, 'parts': [{'text': 'Hello', 'extra': 1}]}],
                      [{**message, 'parts': [{'ref': {}}]}], [{**answer, 'status': 'running'}],
                      [{key: value for key, value in answer.items() if key != 'reply_to'}]))]
        for index, text in enumerate(broken):
            legacy.write_text(text)
            self.server = self.opened(align=False)
            self.assertEqual(self.list_state(), {'messages': [], 'running': None, 'context': EMPTY_CONTEXT, 'warning': chat.SET_ASIDE}, text)
            aside = sorted(self.project.glob('chat.json.corrupt-*'))
            self.assertEqual((len(aside), legacy.exists()), (index + 1, False), text)
            self.assertIn(text, [path.read_text() for path in aside])
        self.assertEqual(self.list_state(), {'messages': [], 'running': None, 'context': EMPTY_CONTEXT})
        good = {'schema_version': 1, 'messages': [
            message, {**answer, 'parts': [{'text': 'At '}, {'ref': {'kind': 'point'}, 'label': '3:42'}]},
            {'id': 'c', 'role': 'break', 'at': 'now'}]}
        legacy.write_text(json.dumps(good))
        self.server = self.opened(align=False)
        self.assertEqual(self.list_state(), {'messages': [], 'running': None, 'context': EMPTY_CONTEXT})
        chats = self.result('chat.list')['chats']
        self.assertEqual(self.result('chat.list', chat_id=next(item['id'] for item in chats if item['title'] == 'Hello'))['messages'], good['messages'][:2])

    def test_broken_history_is_not_replaced_if_it_cannot_be_set_aside(self):
        broken = '{broken'
        self.history.write_text(broken)
        from graycut import store
        replace_file = store.os.replace

        def replace(source, target):
            if '.corrupt-' in str(target):
                raise OSError('Could not set history aside')
            return replace_file(source, target)

        with patch('graycut.store.os.replace', side_effect=replace), patch('traceback.print_exc'):
            response = self.request('chat.clear')
        self.assertIn('error', response)
        self.assertEqual(self.history.read_text(), broken)
        self.assertFalse(list(self.project.glob('chat.json.corrupt-*')))

    def test_a_file_from_a_newer_build_is_left_untouched(self):
        text = json.dumps({'schema_version': 2, 'messages': 'something new'})
        self.history.write_text(text)
        self.assertEqual(self.list_state(), {'messages': [], 'running': None, 'unsupported': True})
        self.assertEqual(self.refused('chat.send', parts=[{'text': 'Hello'}], provider='claude', model='m'),
                         (INVALID_PARAMS, chat.NEWER))
        self.assertEqual(self.refused('chat.clear'), (INVALID_PARAMS, chat.NEWER))
        self.assertEqual(self.result('chat.cancel'), {'cancelled': False})
        self.assertEqual(((self.project / 'chat.json').read_text(), list(self.project.glob('chat.json.corrupt-*')), self.prompts), (text, [], []))

    def test_the_ai_is_sent_the_recent_chat_below_the_last_new_chat_line(self):
        def message(index, role, text, **more):
            return {'id': str(index), 'role': role, 'at': 'now', 'parts': [{'text': text}], **more}

        def answer(index, text, status):
            return message(index, 'assistant', text, reply_to=str(index - 1), status=status)

        self.history.write_text(json.dumps({'schema_version': 1, 'messages': [
            message(0, 'user', 'Before the line'), answer(1, 'An old answer', 'done'),
            {'id': '2', 'role': 'break', 'at': 'now'},
            message(3, 'user', 'Question B'), answer(4, 'A failed half', 'failed'),
            message(5, 'user', 'Question C'), answer(6, 'A stopped half', 'cancelled'),
            message(7, 'user', 'Question D'),
            {**answer(8, 'At ', 'done'), 'parts': [{'text': 'At '}, {'ref': {'kind': 'point'}, 'label': '3:42'}]}]}))
        self.ask('Question E', playhead_s=12.34, selected_clip_ids=['segment:0', 'segment:1'])
        self.assertEqual(self.prompts[-1], (
            'Conversation so far:\nUser: Question B\nAssistant: (this answer stopped before it was finished) A failed half\n'
            'User: Question C\nAssistant: (this answer stopped before it was finished) A stopped half\n'
            'User: Question D\nAssistant: At 3:42\n\n'
            'Project state now:\nTimeline length 6.0 s, revision 0. Playhead at 12.340 s. '
            'Selected clips: segment:0, segment:1. AI tool: claude.\n\nNew message from the user:\nQuestion E'))
        self.result('chat.clear')
        self.ask('Question F')
        self.assertEqual(self.prompts[-1], (
            'Project state now:\nTimeline length 6.0 s, revision 0. Playhead at 0.0 s. Selected clips: none. '
            'AI tool: claude.\n\nNew message from the user:\nQuestion F'))
        with chat._locked(self.project):
            chat._save(self.project, [message(index, 'user', f'Short {index}') for index in range(40)], self.server._session.chat_id)
        self.ask('Question G')
        self.assertIn('User: Short 0\n', self.prompts[-1])
        self.assertIn('User: Short 39\n', self.prompts[-1])
        with chat._locked(self.project):
            chat._save(self.project, [message(index, 'user', str(index) * 11_000) for index in range(1, 4)], self.server._session.chat_id)
        self.ask('Question H')
        self.assertEqual([line[:9] for line in self.prompts[-1].split('\n')[:5]],
                         ['Conversat', 'User: 111', 'User: 222', 'User: 333', ''])

    def test_a_message_the_engine_cannot_take_is_refused(self):
        good = {'parts': [{'text': 'Hello'}], 'provider': 'claude', 'model': 'claude-haiku-5-5'}
        for change, message in (
                ({'parts': [{'text': ' \n'}]}, 'Write a message first'),
                ({'parts': [{'text': 'x' * 12_001}]}, 'A chat message holds at most 12000 characters'),
                ({'parts': [{'text': 'At '}, {'ref': {'kind': 'point'}, 'label': '3:42'}]}, chat.NOT_PARTS),
                ({'parts': [{'text': 'Hello', 'bold': True}]}, chat.NOT_PARTS),
                ({'parts': 'Hello'}, chat.NOT_PARTS),
                ({'parts': [{'text': ''}] * 65}, chat.NOT_PARTS),
                ({'playhead_s': -1}, 'playhead_s is a time in seconds and selected_clip_ids is a list of clip ids'),
                ({'selected_clip_ids': [1]}, 'playhead_s is a time in seconds and selected_clip_ids is a list of clip ids'),
                ({'model': ''}, 'Choose an AI model in Settings first.'),
                ({'model': None}, 'Choose an AI model in Settings first.'),
                ({'provider': None}, 'Choose an AI model in Settings first.'),
                ({'effort': 3}, 'Choose an AI model in Settings first.')):
            self.assertEqual(self.refused('chat.send', **{**good, **change}), (INVALID_PARAMS, message))
        self.assertEqual((self.history.exists(), self.prompts, self.server._chat), (False, [], None))
        self.server = self.opened(align=False)
        self.assertEqual(self.refused('chat.send', **good)[0], NO_TIMELINE)
        self.assertEqual(self.list_state(), {'messages': [], 'running': None, 'context': EMPTY_CONTEXT})
        self.server = Server(io.StringIO())
        self.out = self.server._out
        for method in ('chat.list', 'chat.send', 'chat.clear'):
            self.assertEqual(self.refused(method, **good)[0], NO_PROJECT)

    def test_undo_and_redo_leave_the_chat_alone(self):
        self.furnished()
        self.ask('What is on screen?')
        before = self.history.read_bytes()
        for method in ('edits.undo', 'edits.redo'):
            self.result(method)
            self.assertEqual(self.history.read_bytes(), before)
        self.assertNotIn('chat', (self.project / 'edits.json').read_text().lower())


class TurnTests(ChatCase):
    def test_an_answer_arrives_as_it_is_written_with_markers_as_words(self):
        self.furnished()
        pieces = ['It starts at [[2', '22.0', ']] and runs [[222.0-229.5]]. See [[clip overlay:overlay]], ',
                  '[[source screen 61 - 125]], [[3:42]], [[1:02:03.5]], [[clip nope]], [[source nope 1-2]] and [[what]].']
        words = ('It starts at 3:42 and runs 3:42–3:49.5. See clip on V2 Screencasts at 0:01, screen.mp4 1:01–2:05, '
                 '3:42, 1:02:03.5, clip nope, nope 0:01–0:02 and [[what]].')

        def model(prompt, call, options):
            options['event']({'type': 'ready', 'model': 'real-model', 'tools': []})
            options['event']({'type': 'tool', 'name': 'go_to', 'arguments': {'time': 2}})
            call('go_to', {'time': 2})
            call('select_clips', {'clip_ids': ['overlay:overlay', 'segment:0', 'overlay:overlay']})
            for piece in pieces:
                options['event']({'type': 'delta', 'text': piece})
            options['event']({'type': 'message', 'text': ''.join(pieces)})
            return {'model': 'real-model', 'text': ''.join(pieces)}

        self.model = model
        sent = self.send()
        self.finish()
        events = self.events(sent['turn_id'])
        self.assertEqual([event['type'] for event in events],
                         ['ready', 'tool', 'action', 'tool', 'action', 'delta', 'delta', 'delta', 'done'])
        self.assertTrue(all(item['chat_id'] == sent['chat_id'] for item in events))
        self.assertEqual([{key: value for key, value in item.items() if key != 'chat_id'} for item in events[:5]], [
            {'turn_id': sent['turn_id'], 'type': 'ready', 'model': 'real-model'},
            {'turn_id': sent['turn_id'], 'type': 'tool', 'name': 'go_to', 'summary': '2.0'},
            {'turn_id': sent['turn_id'], 'type': 'action', 'seek_s': 2},
            {'turn_id': sent['turn_id'], 'type': 'tool', 'name': 'select_clips', 'summary': 'clips'},
            {'turn_id': sent['turn_id'], 'type': 'action', 'select_clip_ids': ['overlay:overlay', 'segment:0']}])
        shown = ''.join(event['text'] for event in events if event['type'] == 'delta')
        parts = events[-1]['message']['parts']
        self.assertEqual((shown, ''.join(part.get('text', part.get('label')) for part in parts)), (words, words))
        self.assertEqual([part['label'] for part in parts if 'ref' in part], ['clip on V2 Screencasts at 0:01'])
        self.assertFalse(any('[[2' in event['text'] or ']]' in event['text'].replace('[[what]]', '')
                             for event in events if event['type'] == 'delta'))
        lines = self.wire()
        reply = next(index for index, line in enumerate(lines) if line.get('id') == self.rid)
        self.assertLess(reply, min(index for index, line in enumerate(lines) if line.get('method') == 'chat.event'))
        self.assertEqual(self.stored()[-1], events[-1]['message'])
        self.assertEqual((self.options[-1]['instructions'], self.options[-1]['stream'], self.options[-1]['timeout'],
                          [tool['name'] for tool in self.options[-1]['tools']]),
                         (chat.INSTRUCTIONS, True, 1800,
                          ['timeline', 'transcript', 'reads', 'script', 'media', 'footage_map', 'frames', 'look', 'picture',
                           'go_to', 'select_clips', 'play', 'stop', 'fit_view', 'edit', 'history', 'fix_word',
                           'lexicon', 'set_lexicon', 'ask', 'offer_job']))
        self.assertIn(chat.SEEING, chat.INSTRUCTIONS)
        self.assertIn(chat.LOOKING, chat.INSTRUCTIONS)
        self.assertIn('call play last, after every edit', self.options[-1]['instructions'])
        self.assertIn(chat.SEEING, chat.INSTRUCTIONS)

    def test_text_that_is_not_streamed_and_markers_that_never_close(self):
        def blocks(prompt, call, options):
            options['event']({'type': 'message', 'text': 'First block.'})
            options['event']({'type': 'delta', 'text': 'Second '})
            options['event']({'type': 'delta', 'text': 'block.'})
            options['event']({'type': 'message', 'text': 'Second block.'})
            options['event']({'type': 'message', 'text': 'Third [[12'})
            return {'text': 'ignored'}

        self.assertEqual(self.ask(reply=blocks)['parts'], [{'text': 'First block.\n\nSecond block.\n\nThird [[12'}])
        self.assertEqual(self.ask(reply=lambda prompt, call, options: {'text': 'Only a result at [[61]].'})['parts'],
                         [{'text': 'Only a result at 1:01.'}])
        self.assertEqual(self.ask(reply=lambda prompt, call, options: {'text': ''})['parts'], [])
        long = 'Open [[' + 'x' * 250 + ' then [[5]] and a lone [ bracket [' + '[' + '7]]'

        def unclosed(prompt, call, options):
            for index in range(0, len(long), 7):
                options['event']({'type': 'delta', 'text': long[index:index + 7]})
            return {}

        parts = self.ask(reply=unclosed)['parts']
        self.assertEqual((parts[0], parts[1]['label'], parts[2:]),
                         ({'text': 'Open [[' + 'x' * 250 + ' then '}, '0:05', [{'text': ' and a lone [ bracket 0:07'}]))
        self.assertEqual(self.ask(reply=lambda prompt, call, options: {'text': 'y' * 13_000})['parts'], [{'text': 'y' * 12_000}])

    def test_stop_ends_only_the_chat_and_nothing_gets_in_front_of_its_last_write(self):
        sent, gate = self.waiting()
        gate.set()
        self.assertEqual(self.result('chat.list')['running'], sent['turn_id'])
        self.assertEqual(self.result('cancel'), {'cancelled': True})
        time.sleep(0.1)
        self.assertTrue(self.server._chat_worker.is_alive())
        good = {'parts': [{'text': 'Hello'}], 'provider': 'claude', 'model': 'claude-haiku-5-5'}
        self.assertEqual(self.refused('chat.send', **good), (BUSY, 'The chat is still answering'))
        self.assertNotEqual(self.result('chat.clear')['chat_id'], self.server._chat.chat_id)
        self.assertEqual(self.result('chat.cancel'), {'cancelled': True})
        self.finish()
        done = self.events(sent['turn_id'])[-1]
        self.assertEqual((done['type'], done['message']['status'], done['message']['parts'], 'error' in done['message']),
                         ('done', 'cancelled', [{'text': 'Half an [[12'}], False))
        self.assertEqual([message['role'] for message in self.result('chat.list', chat_id=done['chat_id'])['messages']], ['user', 'assistant'])
        self.assertEqual(self.result('chat.cancel'), {'cancelled': False})
        self.result('chat.clear')
        self.ask()
        self.assertEqual([message['role'] for message in self.stored()], ['user', 'assistant'])
        self.assertNotIn('Half an', self.prompts[-1])

    def test_opening_another_project_ends_the_turn_in_the_project_it_started_in(self):
        for recover in (False, True):
            seen = []
            if not recover:
                self.furnished()
            sent, gate = self.waiting(after=lambda call: seen.append(call('media', {})['content'][0]['text']))
            other = self.root / 'other'
            if recover:
                with patch('traceback.print_exc'):
                    self.request('history.recover', project=str(self.project), revision=10_000)
            else:
                self.server._dispatch({'id': 900, 'method': 'project.open', 'params': {
                    'project': str(other), 'inputs': [str(self.take)], 'script': str(self.script)}})
                self.server._align()
            good = {'parts': [{'text': 'Hello'}], 'provider': 'claude', 'model': 'claude-haiku-5-5'}
            if not recover:
                self.assertEqual(self.refused('chat.send', **good), (BUSY, 'The chat is still answering'))
                self.assertEqual(self.list_state(), {'messages': [], 'running': None, 'context': EMPTY_CONTEXT})
            gate.set()
            self.finish()
            answer = self.events(sent['turn_id'])[-1]['message']
            self.assertEqual((seen, answer['status'], answer['parts']), ([chat.CLOSED], 'cancelled', [{'text': 'Half an [[12'}]))
            self.assertEqual(self.stored()[-2:], [sent['message'], answer])
            if not recover:
                self.assertFalse((other / 'chat.json').exists())
                self.ask()
                self.assertEqual([message['role'] for message in self.stored(other)], ['user', 'assistant'])
                self.server = self.opened()

    def test_a_project_folder_that_is_gone_is_not_made_again(self):
        sent, gate = self.waiting()
        self.server.m_project_open({'project': str(self.root / 'other'), 'inputs': [str(self.take)],
                                    'script': str(self.script)})
        shutil.rmtree(self.project)
        gate.set()
        self.finish()
        self.assertEqual((self.project.exists(), self.events(sent['turn_id'])[-1]['message']['status'], self.server._chat),
                         (False, 'cancelled', None))

    def test_shutdown_stops_a_turn(self):
        sent, gate = self.waiting()
        gate.set()
        self.assertEqual(self.server.run(io.StringIO(json.dumps({'id': 99, 'method': 'shutdown'}) + '\n')), 0)
        self.assertFalse(self.server._chat_worker.is_alive())
        self.assertEqual(self.stored()[-1]['status'], 'cancelled')

    def test_each_kind_of_failure_is_stored_with_its_kind(self):
        cases = [(ProviderError('claude is not installed', 'not_installed'), {'kind': 'not_installed', 'message': 'claude is not installed'}),
                 (ProviderError('Limit reached', 'usage_limit', 1790000000),
                  {'kind': 'usage_limit', 'message': 'Limit reached', 'resets_at': 1790000000}),
                 (ProviderError('Please run /login', 'signed_out'), {'kind': 'signed_out', 'message': 'Please run /login'}),
                 (TimeoutError('AI provider deadline exceeded; the edit was not committed'),
                  {'kind': 'timeout', 'message': 'The AI took longer than 30 minutes.'}),
                 (ProviderError('Claude exposed unexpected tools; this CLI is unsupported'),
                  {'kind': None, 'message': 'Claude exposed unexpected tools; this CLI is unsupported'}),
                 (ValueError('Unknown AI provider'), {'kind': None, 'message': 'ValueError: Unknown AI provider'})]
        for raised, error in cases:
            def model(prompt, call, options, raised=raised):
                options['event']({'type': 'delta', 'text': 'So far'})
                raise raised

            with patch('traceback.print_exc'):
                answer = self.ask(reply=model)
            self.assertEqual((answer['status'], answer['error'], answer['parts']), ('failed', error, [{'text': 'So far'}]))
            self.assertEqual((self.stored()[-1], self.server._chat), (answer, None))

    def test_an_error_inside_a_tool_does_not_end_the_turn(self):
        (self.project / 'section-script.json').write_text('{')
        results = self.tools(('script', {}), ('timeline', {}))
        self.assertEqual((results[0][1], results[1][1], results[1][0].split('\n')[0]),
                         (True, False, 'Timeline length 6.0 s, revision 0.'))
        self.assertIn('Expecting', results[0][0])

    def test_the_151st_look_up_is_refused(self):
        results = self.tools(*[('media', {})] * 152)
        self.assertEqual(results[:150], [(results[0][0], False)] * 150)
        self.assertEqual([text for text, _ in results[150:]], [chat.BUDGET_USED, chat.BUDGET_USED])
        self.assertEqual(len(self.stored()[-1]['tools']), 150)

    def test_a_last_write_that_fails_still_ends_the_turn(self):
        failing = patch('graycut.chat.atomic_write', side_effect=OSError('The drive is gone'))

        def model(prompt, call, options):
            failing.start()
            return {'text': 'An answer.'}

        self.model = model
        with patch('traceback.print_exc'):
            sent = self.send()
            self.finish()
        failing.stop()
        done = self.events(sent['turn_id'])[-1]
        self.assertEqual((done['type'], done['message']['status'], done['message']['parts']),
                         ('done', 'done', [{'text': 'An answer.'}]))
        self.assertEqual(([message['role'] for message in self.stored()], self.server._chat), (['user'], None))
        self.assertEqual(self.ask(reply=lambda prompt, call, options: {'text': 'Fine.'})['status'], 'done')

    def test_a_turn_whose_answer_cannot_be_built_ends_with_a_plain_failure(self):
        self.model = lambda prompt, call, options: {'text': 'An answer.'}
        with patch('graycut.chat.Turn._ask', side_effect=RuntimeError('broken')), patch('traceback.print_exc'):
            sent = self.send()
            self.finish()
        answer = self.events(sent['turn_id'])[-1]['message']
        self.assertEqual((answer['status'], answer['error'], self.stored()[-1], self.server._chat),
                         ('failed', {'kind': None, 'message': chat.NO_ANSWER}, answer, None))
        with patch('graycut.chat.threading.Thread', side_effect=RuntimeError('no thread')), patch('traceback.print_exc'):
            self.assertEqual(self.request('chat.send', parts=[{'text': 'Hello'}], provider='claude',
                                          model='claude-haiku-5-5')['error']['message'], 'RuntimeError: no thread')
        self.assertEqual((self.server._chat, self.ask()['status']), (None, 'done'))


class ToolTests(ChatCase):
    def test_a_point_reads_narration_thirty_seconds_before_and_after(self):
        cues = [{'span_id': None, 'start_ms': start * 1000, 'end_ms': (start + 1) * 1000, 'text': f'Cue {start}.'}
                for start in (29, 30, 60, 89, 90)]
        with patch.object(self.server, '_transcript', return_value=SimpleNamespace(cues=cues)):
            self.assertEqual(self.tools(('transcript', {'start': 60, 'end': 60})),
                             [('30.0-31.0 Cue 30.\n60.0-61.0 Cue 60.\n89.0-90.0 Cue 89.', False)])

    def test_a_narrow_timeline_window_reads_neighbouring_clips(self):
        self.add('long.mp4')
        for at in (28, 30, 60, 90, 91):
            self.result('edits.apply', kind='timeline_edit', action='place', asset_id='long', track_id='v2',
                        start_frame=at * 30, source_in_s=0, source_out_s=1)
        lines = self.tool('timeline', start=60, end=61).splitlines()
        self.assertEqual([line.split(' | ')[0] for line in lines[3:]], ['30.0-31.0', '60.0-61.0', '90.0-91.0'])

    def test_a_screencast_transcript_reads_context_in_source_seconds(self):
        self.add('long.mp4')
        self.result('edits.apply', kind='timeline_edit', action='place', asset_id='long', track_id='v2',
                    start_frame=6000, source_in_s=60, source_out_s=61)
        words = [{'start': start, 'end': start + 1, 'text': f'Cue {start}.'} for start in (29, 30, 60, 90, 91)]
        with patch('graycut.chat.screencast_status', return_value={'readiness': 'ready', 'words': words}):
            self.assertEqual(self.tools(('transcript', {'asset_id': 'long', 'start': 60, 'end': 61})),
                             [('30.0-31.0 Cue 30.\n60.0-61.0 Cue 60.\n90.0-91.0 Cue 90.', False)])

    def test_a_footage_map_reads_context_in_source_seconds(self):
        long, = self.add('long.mp4')
        self.write_map(long, 600)
        self.assertEqual(self.tool('footage_map', asset_id='long', start=60, end=61).splitlines(),
                         ['## long (1200.0 s)',
                          *[f'{index * 2:.1f}-{index * 2 + 2:.1f} {MAP_TEXT} {index}' for index in range(15, 46)]])

    def test_read_summaries_show_the_widened_window_and_clamp_at_zero(self):
        self.tools(('timeline', {'start': 26.795, 'end': 26.795}),
                   ('transcript', {'start': 26.795, 'end': 26.795}),
                   ('timeline', {'start': 60}), ('timeline', {'end': 0}), ('timeline', {}))
        self.assertEqual([event['summary'] for event in self.events() if event['type'] == 'tool'],
                         ['0.0 to 56.8', '0.0 to 56.8', '30.0 to the end', '0.0 to 30.0', 'everything'])
        self.assertEqual(chat._window({'start': 26.795, 'end': 26.795}), (0, 56.795))
        self.assertEqual(chat._window({'end': 0}), (0, 30))

    def test_timeline_names_each_file_next_to_its_asset_id(self):
        self.furnished()
        lines = self.tool('timeline').splitlines()
        self.assertIn(' | asset id | file name | ', lines[2])
        self.assertEqual([line.split(' | ')[3:5] for line in lines[3:]],
                         [['1', '1.mp4'], ['screen', 'screen.mp4'], ['1', '1.mp4'], ['1', '1.mp4']])

    def test_narration_times_enclose_the_spoken_cues(self):
        cues = [{'span_id': None, 'start_ms': 1270, 'end_ms': 1870, 'text': 'First.'},
                {'span_id': None, 'start_ms': 2230, 'end_ms': 2970, 'text': 'Next.'}]
        with patch.object(self.server, '_transcript', return_value=SimpleNamespace(cues=cues)):
            self.assertEqual(self.tool('transcript'), '1.2-1.9 First.\n2.2-3.0 Next.')

    def test_screencast_times_enclose_the_spoken_cues(self):
        self.furnished()
        words = [{'start': 1.27, 'end': 1.87, 'text': 'First.'},
                 {'start': 2.23, 'end': 2.97, 'text': 'Next.'}]
        with patch('graycut.chat.screencast_status', return_value={'readiness': 'ready', 'words': words}):
            self.assertEqual(self.tool('transcript', asset_id='screen'), '1.2-1.9 First.\n2.2-3.0 Next.')

    def test_a_gap_between_printed_cues_reads_the_nearby_speech(self):
        self.furnished()
        cues = [{'span_id': None, 'start_ms': 1270, 'end_ms': 1830, 'text': 'First.'},
                {'span_id': None, 'start_ms': 2270, 'end_ms': 2970, 'text': 'Next.'}]
        words = [{'start': cue['start_ms'] / 1000, 'end': cue['end_ms'] / 1000, 'text': cue['text']}
                 for cue in cues]
        with patch.object(self.server, '_transcript', return_value=SimpleNamespace(cues=cues)), \
                patch('graycut.chat.screencast_status', return_value={'readiness': 'ready', 'words': words}):
            for arguments in ({}, {'asset_id': 'screen'}):
                with self.subTest(arguments=arguments):
                    lines = self.tool('transcript', **arguments).splitlines()
                    start = float(lines[0].split()[0].split('-')[1])
                    end = float(lines[1].split()[0].split('-')[0])
                    self.assertEqual(self.tool('transcript', start=start, end=end, **arguments), '\n'.join(lines))

    def test_transcript_edges_remain_outward_next_to_a_tenth(self):
        self.furnished()
        words = [{'start': 0.8999999999999999, 'end': 1.7000000000000002, 'text': 'Boundary.'}]
        with patch('graycut.chat.screencast_status', return_value={'readiness': 'ready', 'words': words}):
            self.assertEqual(self.tool('transcript', asset_id='screen'), '0.8-1.8 Boundary.')

    def test_timeline_times_enclose_the_clip_and_its_source(self):
        self.furnished()
        self.result('edits.apply', kind='overlay_place',
                    clip=asdict(OverlayClip('fraction', 'screen', 1.27, 1.87, 31, 18, 1)))
        row = next(line for line in self.tool('timeline').splitlines() if ' | overlay:fraction | ' in line)
        self.assertTrue(row.startswith('1.0-1.7 | V2 Screencasts | overlay:fraction | '), row)
        self.assertIn(' | source 1.2-1.9 | ', row)

    def test_script_times_enclose_the_spoken_words_and_sections(self):
        words = [{'span_id': self.server._last.st.spans[0].span_id, 'start_ms': 1270, 'end_ms': 1870}]
        sections = {'sections': [{'id': 'section:0', 'title': 'Hook', 'span_ids': [0],
                                 'spoken_ranges': [{'start_frame': 32, 'end_frame': 58}]}]}
        with patch.object(self.server, '_broll_words', return_value=words), \
                patch.object(self.server, '_section_result', return_value=sections):
            self.assertEqual(self.tool('script', section_id='section:0'),
                             '1.2-1.9 First sentence.\nnot on the timeline: Second sentence.')
            self.assertIn('section:0 | Hook | 1.0-2.0 | 1', self.tool('script'))

    def test_footage_map_times_enclose_each_entry(self):
        _, silent = self.furnished()
        path, _ = footage_map.map_path(str(self.project), silent.asset)
        data = json.loads(path.read_text())
        data['stretches'][0]['entries'] = [{'start_s': 0, 'end_s': 1.27, 'text': 'First view.'},
                                          {'start_s': 1.27, 'end_s': 2, 'text': 'Next view.'}]
        path.write_text(json.dumps(data))
        self.assertEqual(self.tool('footage_map', asset_id='silent').splitlines()[1:3],
                         ['0.0-1.3 First view.', '1.2-2.0 Next view.'])

    def test_markers_keep_the_exact_range_and_fractional_edges(self):
        self.furnished()
        text = ('Quiet [[source screen 1.9-2.2]]. View [[source screen 252-304]]. '
                'Timeline [[222.07-229.57]]. Later [[1:02:03.000007]].')
        reply = lambda prompt, call, options: {'text': text}
        partial = self.ask(reply=reply)
        self.assertFalse(any('ref' in part for part in partial['parts']))
        self.result('edits.apply', kind='timeline_edit', action='trim', clip_id='overlay:overlay',
                    source_in_s=0, source_out_s=3)
        answer = self.ask(reply=reply)
        self.assertEqual(''.join(part.get('text', part.get('label')) for part in answer['parts']),
                         'Quiet screen.mp4 0:01.9–0:02.2. View screen.mp4 4:12–5:04. Timeline 3:42.07–3:49.57. '
                         'Later 1:02:03.000007.')
        self.assertEqual([part['label'] for part in answer['parts'] if 'ref' in part], ['screen.mp4 0:01.9–0:02.2'])

    def test_a_question_about_silent_footage_is_answered_from_the_map(self):
        screen, silent = self.furnished()
        answer = []

        def model(prompt, call, options):
            files = call('media', {})['content'][0]['text']
            row = next(line for line in files.split('\n') if ' | no sound | ' in line).split(' | ')
            speech = call('transcript', {'asset_id': row[0]})['content'][0]['text']
            seen = call('footage_map', {'asset_id': row[0]})['content'][0]['text']
            answer.extend([row, speech, seen])
            return {'text': f'Nobody talks there. {seen.split(chr(10))[1]}'}

        stored = self.ask('Where in the screencasts is there footage with nobody talking?', model)
        self.assertEqual(answer, [
            ['silent', 'screencast', 'silent.mp4', '4.0 s', 'no sound', 'no speech', 'map: mapped', 'on the timeline 0 times'],
            'This file has no sound.',
            f'## silent (4.0 s)\n0.0-2.0 {MAP_TEXT} 0\n2.0-4.0 {MAP_TEXT} 1'])
        self.assertEqual((stored['status'], stored['parts'], [tool['summary'] for tool in stored['tools']]),
                         ('done', [{'text': f'Nobody talks there. 0.0-2.0 {MAP_TEXT} 0'}], ['the files', 'silent.mp4', 'silent.mp4']))

    def test_each_tool_prints_the_project_as_it_is(self):
        screen, silent = self.furnished()
        results = self.tools(
            ('timeline', {}), ('timeline', {'start': 2.5, 'end': 4}), ('transcript', {}), ('transcript', {'start': 2.1, 'end': 3}),
            ('transcript', {'asset_id': 'screen'}), ('transcript', {'asset_id': 'screen', 'start': 2}),
            ('script', {}), ('script', {'section_id': 'section:0'}), ('media', {}), ('media', {'role': 'take'}),
            ('footage_map', {'asset_id': 'silent', 'start': 2}), ('footage_map', {'asset_id': 'screen'}),
            ('go_to', {'time': 6}), ('select_clips', {'clip_ids': ['segment:1']}))
        self.assertEqual([error for _, error in results], [False] * 14)
        self.assertEqual([text for text, _ in results], [
            TIMELINE,
            TIMELINE,
            '0.2-1.8 First sentence.\n2.2-3.8 Second sentence.\n4.2-5.8 Third sentence.',
            '0.2-1.8 First sentence.\n2.2-3.8 Second sentence.\n4.2-5.8 Third sentence.',
            '0.5-1.9 Open the schema.\n3.0-3.4 Done.',
            '0.5-1.9 Open the schema.\n3.0-3.4 Done.',
            'Script: script.md\nColumns: section id | title | spoken at, timeline seconds | sentences\n'
            'section:0 | Hook | 0.0-4.0 | 2\nsection:1 | Demo | 4.0-6.0 | 1',
            '0.2-1.8 First sentence.\n2.2-3.8 Second sentence.',
            MEDIA,
            '\n'.join(MEDIA.split('\n')[:2]),
            f'## silent (4.0 s)\n0.0-2.0 {MAP_TEXT} 0\n2.0-4.0 {MAP_TEXT} 1',
            chat.NO_MAP,
            'Playhead is at 6.0.',
            'Selected 1 clip.'])
        settings = load_settings(str(self.project))
        save_settings(str(self.project), {**settings, 'screencasts_off': [silent.id, screen.id]})
        self.assertEqual(self.tools(('media', {'role': 'screencast'}), ('transcript', {'asset_id': 'screen'}),
                                    ('footage_map', {'asset_id': 'silent'}), ('transcript', {'asset_id': '1'}),
                                    ('footage_map', {'asset_id': '1'}), ('transcript', {'start': 50})), [
            (MEDIA.split('\n')[0] + '\nscreen | screencast | screen.mp4 | 4.0 s | switched off\n'
             'silent | screencast | silent.mp4 | 4.0 s | switched off', False),
            (chat.SWITCHED_OFF, False), (chat.SWITCHED_OFF, False),
            ('This file is not a screencast. Leave asset_id out for the narration.', False),
            (chat.NOT_A_SCREENCAST, False), (chat.NOT_SPOKEN, False)])

    def test_a_script_without_sections_lists_its_sentences(self):
        self.script.write_text('First sentence. Second sentence.')
        self.server = self.opened(self.root / 'plain')
        self.assertEqual(self.tool('script'), 'Script: script.md. It has no sections.\n'
                                              '0.2-1.8 First sentence.\n2.2-3.8 Second sentence.')

    def test_a_sound_clip_is_folded_only_when_it_sits_exactly_under_its_picture(self):
        self.add('screen.mp4')
        def clip(identity, kind, track, **more):
            return {'id': identity, 'kind': kind, 'track_id': track, 'asset_id': 'screen', 'start_frame': 30,
                    'duration_frames': 60, 'source_in_s': 0.0, 'source_out_s': 4.0, 'speed': 2.0, 'visible': True,
                    'suppressed': False, 'link_id': 'overlay:a', 'opacity': 1, 'origin_kind': 'overlay',
                    'policy': 'screencast', 'talking_head': True, **more}

        tracks = [dict(id=identity, kind=kind, name=name, muted=muted, visible=visible, locked=locked)
                  for identity, kind, name, muted, visible, locked in (
                      ('v1', 'video', 'Talking head', False, True, True), ('v2', 'video', 'Screencasts', False, False, False),
                      ('a1', 'audio', 'Narration', True, True, False))]
        picture = clip('overlay:a', 'video', 'v2', visible=False)
        header = ['Timeline length 3.0 s, revision 7.',
                  'Tracks, top first: V2 Screencasts (hidden), V1 Talking head (locked), A1 Narration (muted).',
                  'Columns: timeline seconds | track | clip id | asset id | file name | source seconds | notes']
        row = '1.0-3.0 | V2 Screencasts | overlay:a | screen | screen.mp4 | source 0.0-4.0 | speed 2, hidden'
        for sound, lines in (
                (clip('audio:overlay:a', 'audio', 'a1'), [row + ', sound on A1 Narration']),
                (clip('audio:overlay:a', 'audio', 'a1', start_frame=31),
                 [row, '1.0-3.1 | A1 Narration | audio:overlay:a | screen | screen.mp4 | source 0.0-4.0 | speed 2']),
                (clip('audio:overlay:a', 'audio', 'a1', source_out_s=3.0, suppressed=True),
                 [row, '1.0-3.0 | A1 Narration | audio:overlay:a | screen | screen.mp4 | source 0.0-3.0 | speed 2, sound off']),
                (clip('audio:overlay:a', 'audio', 'a1', link_id=None),
                 [row, '1.0-3.0 | A1 Narration | audio:overlay:a | screen | screen.mp4 | source 0.0-4.0 | speed 2']),
                (clip('audio:overlay:b', 'audio', 'a1', link_id='overlay:b'),
                 [row, '1.0-3.0 | A1 Narration | audio:overlay:b | screen | screen.mp4 | source 0.0-4.0 | speed 2'])):
            length = '3.1' if sound['start_frame'] == 31 else '3.0'
            self.assertEqual(chat._clip_lines({'tracks': tracks, 'clips': [sound, picture]}, 7, 0, 100,
                                             self.server._last.assets, chat._size(self.server._last), self.server._last.segments),
                             [f'Timeline length {length} s, revision 7.', *header[1:], *lines])

    def test_the_read_tools_change_nothing_whatever_they_are_given(self):
        self.furnished()
        huge = 'x' * 10_000_000

        def files():
            return {str(path.relative_to(self.root)): path.read_bytes() for path in sorted(self.root.rglob('*'))
                    if path.is_file() and path.name not in ('chat.lock', 'chat-answer.lock') and 'chats' not in path.parts}

        before, revision = files(), self.server._session.history.revision
        good = [('timeline', {}), ('transcript', {}), ('transcript', {'asset_id': 'screen'}), ('script', {}),
                ('script', {'section_id': 'section:1'}), ('media', {}), ('footage_map', {'asset_id': 'silent'}),
                ('go_to', {'time': 1.5}), ('select_clips', {'clip_ids': ['segment:0']})]
        self.assertEqual([error for _, error in self.tools(*good)], [False] * 9)
        hostile = [
            ('transcript', {'asset_id': '../../etc/passwd'}, chat.UNKNOWN_FILE),
            ('footage_map', {'asset_id': '/etc/passwd'}, chat.UNKNOWN_FILE),
            ('footage_map', {'asset_id': huge}, chat.UNKNOWN_FILE),
            ('footage_map', {}, 'asset_id is needed. Use an asset id from the media tool.'),
            ('footage_map', {'asset_id': ['silent']}, 'asset_id must be text'),
            ('script', {'section_id': huge}, 'Unknown section. Use an id from the script tool.'),
            ('media', {'role': 5}, 'role must be text'),
            ('media', {'role': 'folder'}, 'role is one of take, screencast, intro, motion_graphics, audio'),
            ('timeline', {'start': -5}, 'start is a number of seconds, zero or more'),
            ('timeline', {'start': 'x'}, 'start is a number of seconds, zero or more'),
            ('timeline', {'end': float('nan')}, 'end is a number of seconds, zero or more'),
            ('timeline', {'start': 4, 'end': 2}, 'end must be after start'),
            ('timeline', {'offset': -1}, 'offset is a line number, zero or more'),
            ('timeline', {'offset': 'x'}, 'offset is a line number, zero or more'),
            ('timeline', {'offset': 2}, 'Pass the list id from the last line together with offset'),
            ('timeline', None, 'Tool inputs must be an object'),
            ('go_to', {'time': -1}, 'time is a timeline second between 0 and 6.0'),
            ('go_to', {'time': 6.1}, 'time is a timeline second between 0 and 6.0'),
            ('go_to', {'time': True}, 'time is a timeline second between 0 and 6.0'),
            ('go_to', {'time': float('nan')}, 'time is a timeline second between 0 and 6.0'),
            ('select_clips', {'clip_ids': [f'segment:{index % 3}' for index in range(51)]}, 'clip_ids is a list of 1 to 50 clip ids'),
            ('select_clips', {'clip_ids': []}, 'clip_ids is a list of 1 to 50 clip ids'),
            ('select_clips', {'clip_ids': 'segment:0'}, 'clip_ids is a list of 1 to 50 clip ids'),
            ('select_clips', {'clip_ids': ['segment:0', huge]}, 'Not on the timeline now: ' + 'x' * 80)]
        results = self.tools(*[(name, arguments) for name, arguments, _ in hostile[:12]])
        results += self.tools(*[(name, arguments) for name, arguments, _ in hostile[12:]])
        self.assertEqual([text for text, _ in results], [text for _, _, text in hostile])
        self.assertEqual([error for _, error in results], [True] * len(hostile))
        self.assertEqual(self.tools(('timeline', {'offset': 2, 'list': huge})), [(chat.LIST_CHANGED, False)])
        self.assertEqual((files(), self.server._session.history.revision), (before, revision))
        actions = [event for event in self.events() if event['type'] == 'action']
        self.assertEqual([{key: value for key, value in event.items() if key not in ('turn_id', 'chat_id', 'type')} for event in actions],
                         [{'seek_s': 1.5}, {'select_clip_ids': ['segment:0']}])
        self.assertTrue(all(len(json.dumps(event)) < 2000 for event in self.events() if event['type'] == 'tool'))

    def test_an_edit_waits_for_the_locked_part_of_a_look_up_and_not_for_its_disk_part(self):
        screen, silent = self.furnished()
        move = {'kind': 'timeline_edit', 'action': 'move', 'clip_id': 'overlay:overlay', 'start_frame': 90}
        for target, tool, arguments in (('graycut.chat._clip_lines', 'timeline', {}),
                                        ('graycut.chat.load_maps', 'footage_map', {'asset_id': 'silent'})):
            entered, release, order, got = threading.Event(), threading.Event(), [], []
            real = getattr(chat, target.rsplit('.', 1)[1])

            def held(*args, **kwargs):
                entered.set()
                release.wait(10)
                order.append('look-up')
                return real(*args, **kwargs)

            def model(prompt, call, options):
                got.append(call(tool, arguments)['content'][0]['text'])
                return {'text': 'Done.'}

            self.model = model
            with patch(target, side_effect=held):
                self.send()
                self.assertTrue(entered.wait(10))
                if tool == 'timeline':
                    threading.Timer(0.3, release.set).start()
                self.result('edits.apply', **move)
                order.append('edit')
                release.set()
                self.finish()
            if tool == 'timeline':
                self.assertEqual((order, got), (['look-up', 'edit'], [TIMELINE]))
                self.assertIn('3.0-5.0 | V2 Screencasts | overlay:overlay', self.tool('timeline'))
                self.result('edits.undo')
            else:
                self.assertEqual((order, got), (['edit', 'look-up'], [f'## silent (4.0 s)\n0.0-2.0 {MAP_TEXT} 0\n2.0-4.0 {MAP_TEXT} 1']))

    def test_nothing_is_read_while_a_job_rebuilds_the_timeline(self):
        self.assertEqual({method for method, (_, is_async) in self.server._methods.items() if is_async},
                         Server._CHAT_SAFE_JOBS | set(Server._TIMELINE_JOBS))
        self.assertFalse(Server._CHAT_SAFE_JOBS & set(Server._TIMELINE_JOBS))
        good = {'parts': [{'text': 'Hello'}], 'provider': 'claude', 'model': 'claude-haiku-5-5'}
        for method, name in (('broll.run', 'Plan Coverage'), ('plan.coverage', 'Plan Coverage'), ('align', 'Build cut'),
                             ('ai.run', 'the AI edit'), ('motion_graphics.import', 'the graphics import'),
                             ('brand.new', 'the running job'), ('media.prepare', None), ('export', None)):
            started, release, seen = threading.Event(), threading.Event(), []

            def job(params):
                started.set()
                release.wait(10)
                return {'ok': True}

            self.server._methods[method] = (job, True)
            sent, gate = self.waiting(text='Reading', after=lambda call: seen.append(call('timeline', {})['content'][0]['text']))
            self.server._dispatch({'id': 500, 'method': method})
            self.assertTrue(started.wait(10))
            self.assertEqual(self.server._timeline_job, name)
            gate.set()
            deadline = time.monotonic() + 10
            while not seen:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)
            self.result('chat.cancel')
            self.finish()
            self.assertEqual(self.stored()[-1]['status'], 'cancelled')
            if name is None:
                self.assertEqual(seen[0].split('\n')[0], 'Timeline length 6.0 s, revision 0.')
                self.assertEqual(self.ask()['status'], 'done')
            else:
                self.assertEqual(seen, [chat.JOB_RUNNING])
                self.assertEqual(self.refused('chat.send', **good), (BUSY, f'The chat waits until {name} is done'))
            release.set()
            self.server._worker.join(10)
            self.assertEqual((self.server._timeline_job, self.server._busy, self.ask()['status']), (None, False, 'done'))


class LongListTests(ChatCase):
    script_text = '# Long\nShort start. ' + ('w' * 1100 + ' ') * 40 + 'end.\n# Next\nLast one.'

    def test_long_lists_come_in_whole_lines_and_every_line_comes_once(self):
        long, *others = self.add('long.mp4', *[f'file{index:03d}.mp4' for index in range(300)])
        self.write_map(long, 600, 'On screen: ' + ' '.join(['a settings page with many fields'] * 6))
        full = footage_map.map_text(footage_map.load_maps(str(self.project), {long.id: long}), {'long': long.asset})
        self.assertGreater(len(full), 120_000)
        pages, lines = self.walk('footage_map', asset_id='long')
        self.assertEqual((lines, len(pages)), (full.split('\n'), 6))
        pages, lines = self.walk('media')
        self.assertEqual((len(lines), len(set(lines)), lines[-1].split(' | ')[0]), (303, 303, 'file299'))
        pages, lines = self.walk('script', section_id='section:0')
        sentence = self.server._last.st.spans[1].text
        self.assertEqual((len(sentence) > 40_000, len(pages), lines[0], max(map(len, lines))),
                         (True, 2, '0.2-1.8 Short start.', 2000))
        self.assertEqual(lines[1] + ''.join(line.removeprefix('(continued) ') for line in lines[2:]),
                         f'{lines[1][:8]}{sentence}')
        self.assertTrue(all(line.startswith('(continued) ') for line in lines[2:]))
        clips = [{'id': f'overlay:{index:03d}', 'kind': 'video', 'track_id': 'v2', 'asset_id': 'long',
                  'start_frame': 0 if index % 10 == 0 else 30 * (index // 100), 'duration_frames': 36_000 if index % 10 == 0 else 45,
                  'source_in_s': 0.0, 'source_out_s': 1.5, 'speed': 1.0, 'visible': True, 'suppressed': False,
                  'link_id': f'overlay:{index:03d}', 'opacity': 1, 'origin_kind': 'overlay',
                  'policy': 'screencast', 'talking_head': True} for index in range(600)]
        layout = self.server._track_layout(self.server._last)
        self.server._track_layout = lambda last: {**layout, 'clips': clips}
        pages, lines = self.walk('timeline')
        self.assertEqual((len(lines), len(set(lines)), len(pages) > 1), (603, 603, True))
        self.assertEqual(sorted(line.split(' | ')[2] for line in lines[3:]), [clip['id'] for clip in clips])
        pages, lines = self.walk('timeline', start=2, end=2.5)
        self.assertEqual(len(lines), 603)

    def test_a_list_that_changed_cannot_be_continued(self):
        self.add('screen.mp4')
        self.server.m_edits_apply({'kind': 'overlay_place', 'clip': asdict(OverlayClip('overlay', 'screen', 0, 2, 30, 60, 1))})

        def more(text):
            trailer = re.search(r'offset (\d+) and list (\w+)\.$', text)
            return {'offset': int(trailer[1]), 'list': trailer[2]}

        with patch.object(chat, 'RESULT_CHARS', 500):
            first = self.tool('timeline')
            self.assertEqual(first.split('\n')[-1][:17], 'Lines 0 to 2 of 7')
            self.assertEqual(self.tool('timeline', **more(first)).split('\n')[0][:25], '0.0-2.0 | V1 Talking head')
            self.result('edits.apply', kind='timeline_edit', action='move', clip_id='overlay:overlay', start_frame=90)
            self.assertEqual(self.tools(('timeline', more(first))), [(chat.LIST_CHANGED, False)])
            sections = self.tool('script')
            revision = self.server._session.history.revision
            replacement = self.root / 'new.md'
            replacement.write_text('# Other\nShort start.\n# Next\nLast one.')
            self.result('script.replace', path=str(replacement))
            self.assertEqual(self.server._session.history.revision, revision)
            self.assertEqual(self.tools(('script', {'offset': 1, 'list': hashlib.sha256(sections.encode()).hexdigest()[:8]})), [(chat.LIST_CHANGED, False)])
            self.assertEqual(self.tools(('script', {'offset': 1})),
                             [('Pass the list id from the last line together with offset', True)])


if __name__ == '__main__':
    unittest.main()
