import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from claude_agent_sdk import AssistantMessage, RateLimitEvent, ResultMessage, StreamEvent, SystemMessage, TextBlock
from claude_agent_sdk.types import RateLimitInfo

from graycut.ai_provider import INSTRUCTIONS, ProviderError, _claude, _codex, _failure, run_provider

OLD_SENTENCE = 'You edit videos using the provided media tools.'
CONFIG = {'executable': 'tool', 'model': 'chosen', 'effort': None, 'tools': [], 'action': 'run', 'prompt': 'Go'}
CHAT = {'instructions': 'Answer questions.', 'stream': True}


def text_delta(text):
    return StreamEvent('u', 's', {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': text}})


def claude(config, *messages, context=None):
    client = AsyncMock()
    client.__aenter__.return_value = client
    if isinstance(context, Exception):
        client.get_context_usage.side_effect = context
    else:
        client.get_context_usage.return_value = context

    async def receive():
        yield SystemMessage('init', {'model': 'claude-test', 'tools': []})
        for message in messages:
            yield message

    client.receive_response = receive
    with patch('claude_agent_sdk.ClaudeSDKClient', return_value=client) as factory, \
            patch('graycut.ai_provider._emit') as emit:
        try:
            outcome = asyncio.run(_claude(config, None))
        except ProviderError as exc:
            outcome = exc
    return outcome, factory.call_args.args[0], [call.args[0] for call in emit.call_args_list]


def codex(config, *notifications, models=()):
    async def exercise():
        queue, sent, proc = asyncio.Queue(), [], AsyncMock()
        proc.returncode = 0

        def write(line):
            message = json.loads(line)
            sent.append(message)
            if 'id' not in message:
                return
            method = message['method']
            if method == 'config/read':
                features = {value.split('.', 1)[1].split('=', 1)[0]: False for value in process.call_args.args
                            if value.startswith('features.') and value.endswith('=false')}
                result = {'config': {'agents': {'enabled': False}, 'features': features}}
            elif method == 'model/list':
                result = {'data': models, 'nextCursor': None}
            else:
                result = {'model': 'chosen', 'thread': {'id': 'thread'}} if method == 'thread/start' else {}
            queue.put_nowait(json.dumps({'id': message['id'], 'result': result}).encode())
            if method == 'turn/start':
                for notification in notifications:
                    queue.put_nowait(json.dumps(notification).encode())

        proc.stdin.write = write
        proc.stdout.readline.side_effect = queue.get
        with patch('graycut.ai_provider._check_codex_protocol', new_callable=AsyncMock), \
                patch('asyncio.create_subprocess_exec', return_value=proc) as process, \
                patch('graycut.ai_provider._emit') as emit:
            try:
                outcome = await _codex(config, None)
            except ProviderError as exc:
                outcome = exc
        start = next(message['params'] for message in sent if message['method'] == 'thread/start')
        requests = {message['method']: message.get('params') for message in sent if 'method' in message}
        return outcome, start, [call.args[0] for call in emit.call_args_list], requests, process.call_args.args

    return asyncio.run(exercise())


def worker(*lines):
    script = 'import json,sys; config = json.loads(sys.stdin.readline())\n' + '\n'.join(
        f'print(json.dumps({line}), flush=True)' for line in lines)
    popen = subprocess.Popen

    def start(command, **kwargs):
        return popen([sys.executable, '-c', script] if command[1:] == ['-m', 'graycut.ai_provider'] else command, **kwargs)

    return (patch('graycut.ai_provider.detect', return_value={'installed': True, 'path': 'x', 'version': '1'}),
            patch('graycut.ai_provider.subprocess.Popen', side_effect=start))


DONE = ResultMessage('success', 1, 1, False, 1, 'session')
COMPLETED = {'method': 'turn/completed', 'params': {'turn': {'status': 'completed'}}}
DELTA = {'method': 'item/agentMessage/delta', 'params': {'threadId': 't', 'turnId': 'u', 'itemId': 'i', 'delta': 'Hel'}}


class RunnerDefaultTests(unittest.TestCase):
    def test_without_the_new_arguments_the_worker_is_asked_for_what_it_was_asked_before(self):
        self.assertEqual(INSTRUCTIONS, OLD_SENTENCE)
        detect, popen = worker("{'type': 'result', 'result': {'config': config}}")
        with detect, popen:
            plain = run_provider('claude', 'Go', [], None, model='chosen')['config']
            chat = run_provider('claude', 'Go', [], None, model='chosen', instructions='Answer questions.', stream=True)['config']
        self.assertEqual(plain, {'provider': 'claude', 'executable': 'x', 'version': '1', 'model': 'chosen', 'prompt': 'Go',
                                 'tools': [], 'action': 'run', 'effort': None, 'instructions': None, 'stream': False})
        self.assertEqual(chat, {**plain, **CHAT})

    def test_claude_keeps_the_old_sentence_and_whole_blocks_unless_asked(self):
        messages = (text_delta('Hel'), AssistantMessage([TextBlock('Hello')], 'claude-test'), DONE)
        for config in (CONFIG, {**CONFIG, 'instructions': None, 'stream': False}):
            result, options, emitted = claude(config, *messages)
            self.assertEqual((options.system_prompt, options.include_partial_messages), (OLD_SENTENCE, False))
            self.assertEqual((result['text'], [message['type'] for message in emitted]), ('Hello', ['ready', 'message']))
        result, options, emitted = claude({**CONFIG, **CHAT}, *messages)
        self.assertEqual((options.system_prompt, options.include_partial_messages), ('Answer questions.', True))
        self.assertEqual(emitted[1:], [{'type': 'delta', 'text': 'Hel'}, {'type': 'message', 'text': 'Hello'}])
        other = StreamEvent('u', 's', {'type': 'content_block_delta', 'delta': {'type': 'input_json_delta', 'partial_json': '{'}})
        self.assertEqual([message['type'] for message in claude({**CONFIG, **CHAT}, other, DONE)[2]], ['ready'])

    def test_claude_finishes_multiple_streamed_blocks_once(self):
        blocks = AssistantMessage([TextBlock('First.'), TextBlock('Second.')], 'claude-test')
        messages = (text_delta('First.'), text_delta('Second.'), blocks, DONE)
        result, _, emitted = claude({**CONFIG, **CHAT}, *messages)
        self.assertEqual(result['text'], 'First.\nSecond.')
        self.assertEqual(emitted[1:], [
            {'type': 'delta', 'text': 'First.'}, {'type': 'delta', 'text': 'Second.'},
            {'type': 'message', 'text': 'First.\nSecond.'}])
        self.assertEqual(claude(CONFIG, blocks, DONE)[2][1:], [
            {'type': 'message', 'text': 'First.'}, {'type': 'message', 'text': 'Second.'}])

    def test_codex_keeps_the_old_sentence_and_whole_messages_unless_asked(self):
        item = {'method': 'item/completed', 'params': {'item': {'type': 'agentMessage', 'text': 'Hello'}}}
        for config in (CONFIG, {**CONFIG, 'instructions': None, 'stream': False}):
            result, start, emitted, _, _ = codex(config, DELTA, item, COMPLETED)
            self.assertEqual((start['baseInstructions'], result['text']), (OLD_SENTENCE, 'Hello'))
            self.assertEqual(emitted, [{'type': 'ready', 'model': 'chosen'}, {'type': 'message', 'text': 'Hello'}])
        result, start, emitted, _, _ = codex({**CONFIG, **CHAT}, DELTA, item, COMPLETED)
        self.assertEqual((start['baseInstructions'], emitted[1:]),
                         ('Answer questions.', [{'type': 'delta', 'text': 'Hel'}, {'type': 'message', 'text': 'Hello'}]))

    @unittest.skipUnless(sys.platform == 'darwin', 'Codex app-server isolation uses the macOS sandbox')
    def test_codex_launch_blocks_global_instructions_but_can_read_other_files(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            codex_home = home / '.codex'
            codex_home.mkdir()
            global_instructions = codex_home / 'AGENTS.md'
            global_instructions.write_text('Global instructions')
            override_target = home / 'preferences'
            override_target.write_text('Override instructions')
            override = codex_home / 'AGENTS.override.md'
            override.symlink_to(override_target)
            auth = codex_home / 'auth.json'
            auth.write_text('Synthetic login')
            with patch('graycut.ai_provider.Path.home', return_value=home):
                *_, command = codex(CONFIG, COMPLETED)
            self.assertIn('project_doc_max_bytes=0', command)
            self.assertIn('developer_instructions=""', command)
            self.assertIn('include_environment_context=false', command)
            sandbox = command[:command.index('tool')]
            for file in (global_instructions, override):
                with self.subTest(file=file.name):
                    self.assertNotEqual(subprocess.run([*sandbox, '/bin/cat', file], capture_output=True).returncode, 0)
            self.assertEqual(subprocess.check_output([*sandbox, '/bin/cat', auth], text=True), 'Synthetic login')

    def test_codex_compaction_uses_the_lowest_effort_from_its_own_catalog(self):
        available = {'model': 'chosen', 'supportedReasoningEfforts': [
            {'reasoningEffort': 'low'}, {'reasoningEffort': 'medium'}, {'reasoningEffort': 'high'}]}
        result, _, _, requests, _ = codex({**CONFIG, 'action': 'compact'}, COMPLETED, models=[available])
        self.assertEqual(result['model'], 'chosen')
        self.assertEqual(requests['turn/start']['effort'], 'low')

    def test_claude_streams_each_calls_input_including_the_cache(self):
        messages = (AssistantMessage([], 'claude-test', usage={
            'input_tokens': 2, 'cache_creation_input_tokens': 1127, 'cache_read_input_tokens': 0}),
                    AssistantMessage([], 'claude-test', usage={
            'input_tokens': 2, 'cache_creation_input_tokens': 95, 'cache_read_input_tokens': 1127}), DONE)
        for context, window in (({'rawMaxTokens': 1000000}, 1000000),
                                (RuntimeError('Context is unavailable'), None), ({'rawMaxTokens': True}, None)):
            with self.subTest(context=context):
                _, _, emitted = claude({**CONFIG, **CHAT}, *messages, context=context)
                self.assertEqual(emitted[1:], [{'type': 'usage', 'input': tokens, 'window': window}
                                               for tokens in (1129, 1224)])
        self.assertEqual([event['type'] for event in claude(CONFIG, *messages)[2]], ['ready'])

    def test_codex_streams_each_calls_input_and_keeps_the_total(self):
        def notification(tokens, cached, total):
            return {'method': 'thread/tokenUsage/updated', 'params': {'tokenUsage': {
                'last': {'inputTokens': tokens, 'cachedInputTokens': cached, 'outputTokens': 16},
                'total': total, 'modelContextWindow': 475000}}}

        total = {'inputTokens': 39334, 'cachedInputTokens': 19456, 'outputTokens': 32}
        messages = (notification(19647, 0, {'inputTokens': 19647, 'cachedInputTokens': 0, 'outputTokens': 16}),
                    notification(19687, 19456, total), COMPLETED)
        result, _, emitted, _, _ = codex({**CONFIG, **CHAT}, *messages)
        self.assertEqual(emitted[1:], [{'type': 'usage', 'input': tokens, 'window': 475000}
                                       for tokens in (19647, 19687)])
        self.assertEqual(result['usage'], total)
        result, _, emitted, _, _ = codex(CONFIG, *messages)
        self.assertEqual([event['type'] for event in emitted], ['ready'])
        self.assertEqual(result['usage'], total)


class ErrorKindTests(unittest.TestCase):
    def test_claude_names_a_usage_limit_and_a_sign_out(self):
        failed = ResultMessage('error_during_execution', 1, 1, True, 1, 'session', result='It stopped')

        def limit(status):
            return RateLimitEvent(RateLimitInfo(status, resets_at=1790000000), 'u', 's')

        for messages, kind, resets_at in (
                ((AssistantMessage([], 'claude-test', error='rate_limit'), failed), 'usage_limit', None),
                ((AssistantMessage([], 'claude-test', error='billing_error'), failed), 'usage_limit', None),
                ((AssistantMessage([], 'claude-test', error='authentication_failed'), failed), 'signed_out', None),
                ((limit('rejected'), failed), 'usage_limit', 1790000000),
                ((limit('allowed_warning'), failed), None, None),
                ((AssistantMessage([], 'claude-test', error='server_error'), failed), None, None),
                ((AssistantMessage([TextBlock('Hello')], 'claude-test'), failed), None, None)):
            error = claude(CONFIG, *messages)[0]
            self.assertEqual((type(error), str(error), error.kind, error.resets_at),
                             (ProviderError, 'It stopped', kind, resets_at))
        self.assertEqual(claude(CONFIG, AssistantMessage([], 'claude-test', error='rate_limit'), DONE)[0]['text'], '')

    def test_codex_names_a_usage_limit_and_a_sign_out(self):
        def error(info, **more):
            return {'method': 'error', 'params': {'error': {'message': 'It stopped', 'codexErrorInfo': info}, **more}}

        for info, kind in (('usageLimitExceeded', 'usage_limit'), ('rateLimitExceeded', 'usage_limit'),
                           ('unauthorized', 'signed_out'), ('serverOverloaded', None), (None, None),
                           ({'httpConnectionFailed': {'httpStatusCode': 500}}, None)):
            raised = codex(CONFIG, error(info))[0]
            self.assertEqual((type(raised), str(raised), raised.kind), (ProviderError, 'It stopped', kind))
            turn = {'method': 'turn/completed', 'params': {'turn': {'status': 'failed', 'error': error(info)['params']['error']}}}
            raised = codex(CONFIG, turn)[0]
            self.assertEqual((str(raised), raised.kind), ('It stopped', kind))
        self.assertEqual(codex(CONFIG, error('usageLimitExceeded', willRetry=True), COMPLETED)[0]['text'], '')
        failed = {'method': 'turn/completed', 'params': {'turn': {'status': 'interrupted'}}}
        self.assertEqual(str(codex(CONFIG, failed)[0]), 'interrupted')

    def test_the_kind_crosses_from_the_worker_to_the_caller(self):
        self.assertEqual(_failure(ProviderError('Limit', 'usage_limit', 5)),
                         {'type': 'error', 'message': 'Limit', 'kind': 'usage_limit', 'resets_at': 5})
        self.assertEqual(_failure(ProviderError('Plain')), {'type': 'error', 'message': 'Plain'})
        self.assertEqual(_failure(ValueError('Plain')), {'type': 'error', 'message': 'Plain'})
        for line, kind, resets_at in (("{'type': 'error', 'message': 'Limit', 'kind': 'usage_limit', 'resets_at': 5}", 'usage_limit', 5),
                                      ("{'type': 'error', 'message': 'Limit'}", None, None)):
            detect, popen = worker(line)
            with detect, popen, self.assertRaises(ProviderError) as raised:
                run_provider('claude', 'Go', [], None)
            self.assertEqual((str(raised.exception), raised.exception.kind, raised.exception.resets_at), ('Limit', kind, resets_at))

    def test_only_a_tool_that_is_not_there_is_called_not_installed(self):
        for found, kind, message in (
                ({'installed': False, 'path': None, 'version': None}, 'not_installed', 'claude is not installed'),
                ({'installed': True, 'path': 'x', 'version': None, 'error': 'Executable did not report a version'},
                 None, 'Executable did not report a version')):
            with patch('graycut.ai_provider.detect', return_value=found), self.assertRaises(ProviderError) as raised:
                run_provider('claude', 'Go', [], None)
            self.assertEqual((str(raised.exception), raised.exception.kind), (message, kind))


if __name__ == '__main__':
    unittest.main()
