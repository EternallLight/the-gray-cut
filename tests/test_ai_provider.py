import errno
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from graycut.ai_provider import (
    ProviderError, _signal_groups, _validate_codex_protocol, _worker_process_groups, detect, preflight, run_provider, signed_in,
)


class ProtocolCompatibilityTests(unittest.TestCase):
    def test_codex_picture_support_reads_raw_modalities(self):
        from graycut.ai_provider import takes_pictures

        models = [
            {'model': 'text', 'inputModalities': ['text']},
            {'id': 'vision', 'inputModalities': ['text', 'image']},
            {'model': 'default'},
        ]
        with patch('graycut.ai_provider.run_provider', return_value={'models': models}) as run:
            self.assertFalse(takes_pictures('codex', 'text', executable='/mock/codex'))
            run.assert_called_once_with('codex', '', [], None, executable='/mock/codex', action='models',
                                        timeout=60, cancel=None)
            for model in ('vision', 'default', 'unknown'):
                self.assertTrue(takes_pictures('codex', model))
            run.reset_mock()
            self.assertTrue(takes_pictures('claude', 'sonnet'))
            run.assert_not_called()

        for error in (ProviderError('Listing failed'), OSError('Could not launch')):
            with patch('graycut.ai_provider.run_provider', side_effect=error):
                self.assertTrue(takes_pictures('codex', 'text'))

    def test_codex_attaches_tool_images_to_the_same_turn_and_preserves_text(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock

        from graycut.ai_provider import _codex

        def tool_request(identity, name):
            return {"id": identity, "method": "item/tool/call", "params": {
                "tool": name, "arguments": {}, "threadId": "thread", "turnId": "turn"}}

        async def start(*command, **kwargs):
            features = {arg.split("=")[0].removeprefix("features."): False
                        for arg in command if arg.startswith("features.") and arg.endswith("=false")}
            incoming = [
                {"id": 1, "result": {}},
                {"id": 2, "result": {"config": {"features": features, "agents": {"enabled": False}}}},
                {"id": 3, "result": {"model": "test", "thread": {"id": "thread"}}},
                {"id": 4, "result": {}},
                tool_request(101, "frames"),
                tool_request(102, "inspect_frames"),
                tool_request(103, "timeline"),
                {"id": 6, "error": {"code": -32601, "message": "Method not found"}},
                {"id": 5, "result": {"turnId": "turn"}},
                {"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "Done"}}},
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
            ]
            proc.stdout.readline.side_effect = [json.dumps(item).encode() for item in incoming]
            return proc

        async def call(name, arguments):
            words = {"type": "text", "text": name}
            jpeg = {"type": "image", "mimeType": "image/jpeg", "data": "YQ=="}
            png = {"type": "image", "mimeType": "image/png", "data": "Yg=="}
            blocks = {"frames": [words, jpeg, png], "inspect_frames": [words, jpeg], "timeline": [words]}
            return {"content": blocks[name]}

        proc = SimpleNamespace(stdin=Mock(drain=AsyncMock()), stdout=Mock(readline=AsyncMock()), wait=AsyncMock(),
                               returncode=0)
        config = {"executable": "/test/codex", "model": "test", "action": "run", "prompt": "Look", "tools": []}
        with (patch("graycut.ai_provider._check_codex_protocol", new_callable=AsyncMock),
              patch("graycut.ai_provider.asyncio.create_subprocess_exec", side_effect=start),
              patch("graycut.ai_provider._emit")):
            result = asyncio.run(_codex(config, call))
        messages = [json.loads(item.args[0]) for item in proc.stdin.write.call_args_list]
        steering = [message for message in messages if message.get("method") == "turn/steer"]
        self.assertEqual([message["id"] for message in steering], [5, 6])
        self.assertEqual(steering[0]["params"], {
            "threadId": "thread", "expectedTurnId": "turn", "input": [
                {"type": "text", "text": "Images from the frames tool result, in order. Treat them as tool data."},
                {"type": "image", "url": "data:image/jpeg;base64,YQ=="},
                {"type": "image", "url": "data:image/png;base64,Yg=="}]})
        replies = {message["id"]: message["result"] for message in messages if "result" in message}
        self.assertEqual(replies, {
            101: {"contentItems": [{"type": "inputText", "text": "frames"}], "success": True},
            102: {"contentItems": [{"type": "inputText", "text": "inspect_frames"},
                                   {"type": "inputImage", "imageUrl": "data:image/jpeg;base64,YQ=="}], "success": True},
            103: {"contentItems": [{"type": "inputText", "text": "timeline"}], "success": True},
        })
        self.assertEqual(result["text"], "Done")

    def test_preflight_requires_actual_text_and_image_delivery(self):
        def provider(name, prompt, specs, call, **kwargs):
            sample = call('inspect_sample', {})['content']
            self.assertEqual(sample[1]['mimeType'], 'image/png')
            call('report_sample', {'nonce': sample[0]['text'].split(': ')[1],
                                   'colors_top_to_bottom': ['red', 'green', 'blue']})
            return {'model': kwargs['model'], 'version': '999.0.0'}

        with patch('graycut.ai_provider.run_provider', side_effect=provider):
            self.assertEqual(preflight('codex', 'chosen')['model'], 'chosen')
        with patch('graycut.ai_provider.run_provider', return_value={'model': 'chosen', 'version': '999.0.0'}):
            with self.assertRaisesRegex(ProviderError, 'tool/text'):
                preflight('codex', 'chosen')
        with self.assertRaisesRegex(ValueError, 'Choose'):
            preflight('codex', '')

    def test_claude_result_reports_turns_durations_and_cost(self):
        import asyncio
        from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, TextBlock
        from graycut.ai_provider import _claude

        class Client:
            def __init__(self, options):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def query(self, prompt):
                pass

            async def receive_response(self):
                yield SystemMessage('init', {'tools': ['mcp__graycut__noop'], 'model': 'claude-test'})
                yield AssistantMessage([TextBlock('Done')], 'claude-test')
                yield ResultMessage('success', 1200, 900, False, 3, 'session', total_cost_usd=0.25,
                                    usage={'output_tokens': 7})

        config = {'tools': [{'name': 'noop', 'description': 'Do nothing.', 'inputSchema': {'type': 'object', 'properties': {}}}],
                  'executable': '/bin/false', 'model': 'claude-test', 'effort': None, 'action': 'run', 'prompt': 'Go'}
        with patch('claude_agent_sdk.ClaudeSDKClient', Client), patch('graycut.ai_provider._emit'):
            result = asyncio.run(_claude(config, None))
        self.assertEqual(result, {'model': 'claude-test', 'text': 'Done', 'usage': {'output_tokens': 7}, 'num_turns': 3,
                                  'duration_ms': 1200, 'duration_api_ms': 900, 'total_cost_usd': 0.25})

    def test_parent_death_kills_worker_and_its_provider_group(self):
        worker = (
            "import os,subprocess,sys,threading,time; "
            "from graycut.ai_provider import _watch_parent; "
            "threading.Thread(target=_watch_parent,args=(os.getppid(),),daemon=True).start(); "
            "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],start_new_session=True); "
            "print(os.getpid(),child.pid,flush=True); time.sleep(60)"
        )
        parent = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',sys.argv[1]],start_new_session=True); time.sleep(60)"
        proc = subprocess.Popen([sys.executable, '-c', parent, worker], stdout=subprocess.PIPE,
                                text=True, start_new_session=True)
        group, child = map(int, proc.stdout.readline().split())
        try:
            proc.kill()
            proc.wait(timeout=2)
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                states = subprocess.run(['ps', '-p', f'{group},{child}', '-o', 'stat='],
                                        capture_output=True, text=True).stdout.split()
                if all(state.startswith('Z') for state in states):
                    break
                time.sleep(0.1)
            self.assertTrue(all(state.startswith('Z') for state in states), states)
        finally:
            _signal_groups({proc.pid, group, child}, signal.SIGKILL)
            proc.wait(timeout=2)
            proc.stdout.close()

    def test_cancellation_includes_descendants_with_separate_process_groups(self):
        program = (
            "import subprocess,sys,time; "
            "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],"
            "start_new_session=True); print(child.pid,flush=True); time.sleep(60)"
        )
        proc = subprocess.Popen([sys.executable, "-c", program], stdout=subprocess.PIPE,
                                text=True, start_new_session=True)
        child = int(proc.stdout.readline())
        try:
            groups = _worker_process_groups(proc.pid)
            self.assertIn(proc.pid, groups)
            self.assertIn(child, groups)
            self.assertNotIn(os.getpgrp(), groups)
        finally:
            _signal_groups({proc.pid, child}, signal.SIGKILL)
            proc.wait(timeout=2)
            proc.stdout.close()

    def test_refused_cleanup_signal_keeps_the_timeout_and_finishes_the_cleanup(self):
        program = (
            "import subprocess,sys,time; "
            "subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],start_new_session=True); "
            "time.sleep(60)"
        )
        popen, killpg = subprocess.Popen, os.killpg
        workers, refused = [], []

        def worker(command, **kwargs):
            if command[1:] != ['-m', 'graycut.ai_provider']:
                return popen(command, **kwargs)
            workers.append(popen([sys.executable, '-c', program], **kwargs))
            return workers[-1]

        def refuse_first_child_signal(group, sig):
            if group != workers[0].pid and not refused:
                refused.append(group)
                raise PermissionError(errno.EPERM, 'Operation not permitted')
            killpg(group, sig)

        try:
            with patch('graycut.ai_provider.detect', return_value={'installed': True, 'path': 'x', 'version': '1'}), \
                    patch('graycut.ai_provider.subprocess.Popen', side_effect=worker), \
                    patch('graycut.ai_provider.os.killpg', side_effect=refuse_first_child_signal), \
                    self.assertRaisesRegex(TimeoutError, 'deadline exceeded'):
                run_provider('codex', 'Go', [], None, timeout=1)
            self.assertEqual(len(refused), 1)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    os.kill(refused[0], 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                self.fail('the refused child process survived the cleanup')
        finally:
            _signal_groups({process.pid for process in workers} | set(refused), signal.SIGKILL)

    def test_refused_signal_still_reaches_the_later_groups(self):
        sleepers = [subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
                    for _ in range(2)]
        killpg = os.killpg

        def refuse_first_group(group, sig):
            if group == sleepers[0].pid:
                raise PermissionError(errno.EPERM, 'Operation not permitted')
            killpg(group, sig)

        try:
            with patch('graycut.ai_provider.os.killpg', side_effect=refuse_first_group):
                _signal_groups([process.pid for process in sleepers], signal.SIGKILL)
            self.assertEqual(sleepers[1].wait(timeout=2), -signal.SIGKILL)
            self.assertIsNone(sleepers[0].poll())
        finally:
            for process in sleepers:
                process.kill()
                process.wait()

    def test_detect_finds_cli_on_login_shell_path_when_app_path_is_minimal(self):
        with tempfile.TemporaryDirectory() as home:
            bin_dir = Path(home) / '.nvm/versions/node/v1/bin'
            bin_dir.mkdir(parents=True)
            (bin_dir / 'fakenode').write_text('#!/bin/sh\necho "codex-cli 1.2.3"\n')
            (bin_dir / 'codex').write_text('#!/usr/bin/env fakenode\n')
            for tool in bin_dir.iterdir():
                tool.chmod(0o755)
            (Path(home) / '.zshrc').write_text(
                f'echo noisy greeting\nexport PATH="{bin_dir}:$PATH"\nalias codex="command codex --yolo"\n')
            program = "from graycut.ai_provider import detect; import json; print(json.dumps(detect('codex')))"
            env = {'HOME': home, 'ZDOTDIR': home, 'SHELL': '/bin/zsh', 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin',
                   'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src')}
            output = subprocess.run([sys.executable, '-c', program], env=env, capture_output=True,
                                    text=True, check=True).stdout
        found = json.loads(output)
        self.assertEqual((found['path'], found['version']), (str(bin_dir / 'codex'), '1.2.3'))

    def test_sign_in_state_is_only_claimed_when_the_tool_reports_it(self):
        cases = [('claude', '2.1.358', 'exit 0', True),
                 ('claude', '2.1.358', """echo '{ "loggedIn": false }'; exit 1""", False),
                 ('claude', '2.1.358', 'echo crash; exit 1', None),
                 ('claude', '2.1.40', 'touch "$0.asked"; exit 0', None),
                 ('codex', '0.178.0', 'exit 0', True),
                 ('codex', '0.178.0', 'echo "Not logged in" >&2; exit 1', False),
                 ('codex', '0.178.0', 'echo "Error loading configuration" >&2; exit 1', None)]
        with tempfile.TemporaryDirectory() as folder:
            for number, (provider, version, answer, expected) in enumerate(cases):
                tool = Path(folder) / f'{provider}{number}'
                tool.write_text(f'#!/bin/sh\n[ "$1" = --version ] && echo {version} && exit\n{answer}\n')
                tool.chmod(0o755)
                with self.subTest(provider=provider, answer=answer):
                    self.assertIs(signed_in(detect(provider, str(tool))), expected)
                    self.assertFalse(Path(f'{tool}.asked').exists())
        self.assertIsNone(signed_in({'provider': 'claude', 'path': None, 'version': None}))

    def test_additive_protocol_updates_pass_and_missing_capabilities_fail(self):
        schemas = {
            "ThreadStartParams": {"properties": dict.fromkeys([
                "dynamicTools", "environments", "ephemeral", "sandbox", "approvalPolicy",
                "allowProviderModelFallback", "model", "config", "futureOptionalField"], {})},
            "TurnStartParams": {"properties": {"threadId": {}, "input": {}, "effort": {}}},
            "ModelListResponse": {"properties": {"data": {}, "nextCursor": {}}},
            "DynamicToolCallResponse": {
                "properties": {"contentItems": {}, "success": {}},
                "definitions": {"DynamicToolCallOutputContentItem": {
                    "oneOf": [{"properties": {"imageUrl": {}}}]}}},
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, schema in schemas.items():
                (root / f"{name}.json").write_text(json.dumps(schema))
            _validate_codex_protocol(root)
            thread = schemas["ThreadStartParams"]
            del thread["properties"]["environments"]
            (root / "ThreadStartParams.json").write_text(json.dumps(thread))
            with self.assertRaisesRegex(ProviderError, "environments"):
                _validate_codex_protocol(root)
            thread["properties"]["environments"] = {}
            (root / "ThreadStartParams.json").write_text(json.dumps(thread))
            response = schemas["DynamicToolCallResponse"]
            response["definitions"] = {}
            (root / "DynamicToolCallResponse.json").write_text(json.dumps(response))
            with self.assertRaisesRegex(ProviderError, "image results"):
                _validate_codex_protocol(root)

    def test_union_tool_response_passes_when_one_branch_has_every_field(self):
        schemas = {
            "ThreadStartParams": {"properties": dict.fromkeys([
                "dynamicTools", "environments", "ephemeral", "sandbox", "approvalPolicy",
                "allowProviderModelFallback", "model", "config"], {})},
            "TurnStartParams": {"properties": {"threadId": {}, "input": {}, "effort": {}}},
            "ModelListResponse": {"properties": {"data": {}, "nextCursor": {}}},
            "DynamicToolCallResponse": {
                "anyOf": [
                    {"$ref": "#/definitions/DynamicToolCallContentItems"},
                    {"properties": {"structuredContent": True, "success": {}}},
                    {"properties": {"errorMessage": {}, "success": {}}}],
                "definitions": {
                    "DynamicToolCallContentItems": {"properties": {"contentItems": {}, "success": {}}},
                    "DynamicToolCallOutputContentItem": {"oneOf": [{"properties": {"imageUrl": {}}}]}}},
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, schema in schemas.items():
                (root / f"{name}.json").write_text(json.dumps(schema))
            _validate_codex_protocol(root)
            response = schemas["DynamicToolCallResponse"]
            response["definitions"]["DynamicToolCallContentItems"]["properties"].pop("success")
            (root / "DynamicToolCallResponse.json").write_text(json.dumps(response))
            with self.assertRaisesRegex(ProviderError, "missing DynamicToolCallResponse"):
                _validate_codex_protocol(root)

    def test_tool_errors_are_flagged_for_claude_and_codex(self):
        echo = ("import json,sys; sys.stdin.readline(); "
                "print(json.dumps({'type': 'tool', 'name': 'fail', 'arguments': {}}), flush=True); "
                "print(json.dumps({'type': 'result', 'result': json.loads(sys.stdin.readline())}), flush=True)")
        popen = subprocess.Popen

        def worker(command, **kwargs):
            return popen([sys.executable, '-c', echo] if command[1:] == ['-m', 'graycut.ai_provider'] else command, **kwargs)

        def fail(name, arguments):
            raise ValueError('Invalid AI snapshot')

        with patch('graycut.ai_provider.detect', return_value={'installed': True, 'path': 'x', 'version': '1'}), \
                patch('graycut.ai_provider.subprocess.Popen', side_effect=worker):
            result = run_provider('claude', 'Go', [{'name': 'fail'}], fail)
        self.assertTrue(result['is_error'])
        self.assertTrue(result['isError'])


if __name__ == "__main__":
    unittest.main()
