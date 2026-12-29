import asyncio
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from graycut import graphics_helper as gh
from graycut import graphics_workspace as gw
from graycut.graphics_records import job_dir, records_dir
from graycut.graphics_render import RemotionAdapter
from graphics_fixture import CODEX_LOG, DETACHED, HOOK, ICON_CATALOG, LOG, SLUG, Checkout

TEN = ['Read', 'Write', 'Edit', 'Glob', 'Grep', 'Bash', 'Agent', 'Skill', 'WebSearch', 'WebFetch']
REPORTED = [*TEN, 'mcp__graycut__return_choice']
PNG = b'\x89PNG\r\n\x1a\n' + b'picture'
SECRETS = {'ANTHROPIC_API_KEY': 'sk-test', 'ANTHROPIC_BASE_URL': 'http://proxy', 'CODEX_HOME': '/tmp/codex',
           'CLAUDE_CODE_USE_BEDROCK': '1', 'CLAUDECODE': '1'}


def init(mode='auto', tools=REPORTED):
    return {'init': {'permissionMode': mode, 'tools': tools, 'session_id': 'session-1'}}


def gone(pid):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def detached(cwd):
    parent = subprocess.run([sys.executable, '-c', DETACHED], cwd=cwd, capture_output=True, text=True)
    return int(parent.stdout)


class HelperCase(unittest.TestCase):
    def setUp(self):
        self.c = Checkout(self)
        self.adapter = RemotionAdapter(self.c.folder)
        self.ws = self.c.base / '.graycut-workspaces' / 'ws'
        self.ws.mkdir(parents=True)
        self.job_file = job_dir(self.c.repo, 'j1') / 'job.json'
        self.job_file.parent.mkdir(parents=True)
        self.job_file.write_text(json.dumps({'job_id': 'j1', 'slug': SLUG, 'project': str(self.c.project),
                                             'started_at': datetime.now().replace(microsecond=0).isoformat(),
                                             'worker': None, 'verifier': None}))
        time.sleep(1.1)

    def start(self, scenario, seam='GRAYCUT_GRAPHICS_HELPER', resume=None, env=None):
        with patch.dict(os.environ, {**self.c.fake_helper(scenario, seam), **(env or {})}):
            worker = gh.start_worker({'workspace': str(self.ws), 'prompt': 'Make the title amber.',
                                      'instructions': 'Standing rules.', 'resume': resume}, self.job_file)
        self.addCleanup(gh.end_processes, self.job_file, self.ws)
        return worker

    def run_worker(self, scenario, **options):
        worker = self.start(scenario, **options)
        statuses = []
        deadline = time.monotonic() + 30
        message = worker.wait(statuses.append, stop=lambda: time.monotonic() > deadline)
        gh.end_processes(self.job_file, self.ws)
        return message, statuses

    def sdk(self, *steps, **options):
        return self.run_worker({'sdk': list(steps)}, seam='GRAYCUT_GRAPHICS_SDK_STUB', **options)

    def sdk_log(self, key):
        return [entry[key] for entry in self.c.helper_log() if key in entry]


class OptionTests(HelperCase):
    def test_43_the_sdk_gets_auto_mode_project_settings_and_a_clean_environment(self):
        message, statuses = self.sdk(init(), {'text': 'Changed the title colour.\nMore detail.'},
                                     {'result': {'result': 'Done.'}}, env=SECRETS)
        self.assertEqual(message, {'type': 'result', 'text': 'Done.', 'denials': [], 'session_id': 'session-1'})
        self.assertEqual(statuses, ['Changed the title colour.'])
        options = self.sdk_log('options')[0]
        self.assertEqual(options['permission_mode'], 'auto')
        self.assertEqual(options['setting_sources'], ['project'])
        self.assertEqual(json.loads(options['settings']), {'disableAllHooks': True})
        self.assertTrue(options['strict_mcp_config'])
        self.assertEqual(options['tools'], TEN)
        self.assertEqual(options['allowed_tools'], ['mcp__graycut__return_choice'])
        self.assertEqual(options['mcp_servers'], ['graycut'])
        self.assertEqual((options['model'], options['effort']), ('claude-opus-5-5', 'high'))
        self.assertEqual(options['system_prompt'], {'type': 'preset', 'preset': 'claude_code', 'append': 'Standing rules.'})
        self.assertEqual(Path(options['cwd']).resolve(), self.ws.resolve())
        self.assertIsNone(options['resume'])
        self.assertEqual(self.sdk_log('query'), ['Make the title amber.'])
        env = self.sdk_log('env')[0]
        self.assertEqual([key for key in env if key.startswith(('ANTHROPIC_', 'CODEX_', 'CLAUDE_CODE_', 'CLAUDECODE'))], [])
        worker = json.loads(self.job_file.read_text())['worker']
        self.assertEqual(worker['pgid'], worker['pid'])
        self.assertTrue(worker['started'])

        self.sdk(init(), {'result': {'result': 'Again.'}}, resume='session-1')
        self.assertEqual(self.sdk_log('options')[0]['resume'], 'session-1')

    def test_44_another_permission_mode_fails_before_any_tool(self):
        message, _ = self.sdk(init('default'), {'text': 'Running a tool.'}, {'result': {'result': 'Done.'}})
        self.assertEqual((message['type'], message['kind'], message['message']),
                         ('error', 'auto_unavailable', 'auto mode is not available'))
        self.assertEqual(self.sdk_log('sent'), ['init'])
        self.assertEqual(self.sdk_log('closed'), [True])

    def test_missing_tools_fail_and_the_old_subagent_name_counts(self):
        message, _ = self.sdk(init(tools=[name for name in REPORTED if name != 'WebSearch']))
        self.assertEqual((message['kind'], message['message']),
                         ('tools', 'The Claude CLI does not offer these tools: WebSearch.'))
        message, _ = self.sdk(init(tools=['Task' if name == 'Agent' else name for name in REPORTED]),
                              {'result': {'result': 'Done.'}})
        self.assertEqual(message['type'], 'result')

    def test_web_fetch_held_back_behind_the_subagent_tool_still_runs(self):
        message, _ = self.sdk(init(tools=['Task' if name == 'Agent' else name for name in REPORTED
                                          if name != 'WebFetch']), {'result': {'result': 'Done.'}})
        self.assertEqual(message['type'], 'result')
        message, _ = self.sdk(init(tools=[name for name in REPORTED if name not in ('Agent', 'WebFetch')]))
        self.assertEqual((message['kind'], message['message']),
                         ('tools', 'The Claude CLI does not offer these tools: WebFetch, Agent.'))

    def test_denials_are_carried_and_a_denial_abort_is_denied(self):
        denial = {'tool_name': 'Bash', 'tool_use_id': 't1', 'tool_input': {'command': 'curl https://logo.example'}}
        message, _ = self.sdk(init(), {'result': {'result': 'No logo.', 'permission_denials': [denial]}})
        self.assertEqual(message['denials'], [denial])
        message, _ = self.sdk(init(), {'result': {'is_error': True, 'permission_denials': [denial],
                                                  'errors': ['Agent aborted: too many classifier denials in headless mode']}})
        self.assertEqual((message['kind'], message['denials']), ('denied', [denial]))

    def test_return_choice_through_the_sdk_ends_the_turn_with_a_choice(self):
        call = {'question': 'Which cat?', 'options': ['Left', 'Right'], 'pictures': ['a.png', 'b.png']}
        message, _ = self.sdk(init(), {'call': {'options': ['Only one']}}, {'call': call},
                              {'result': {'result': 'Waiting for the creator.'}})
        self.assertEqual(message, {'type': 'choice', **call, 'text': 'Waiting for the creator.', 'denials': [],
                                   'session_id': 'session-1'})
        answers = self.sdk_log('answer')
        self.assertTrue(answers[0]['is_error'])
        self.assertEqual(answers[1], {'is_error': False, 'text': 'The creator sees the choice. Stop now and wait.'})


class PictureTests(HelperCase):
    def picture(self, rel, content=PNG):
        path = self.ws / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def test_45_only_real_pictures_inside_the_workspace_are_copied(self):
        self.picture('.graycut-scratch/good.png')
        os.symlink(self.picture('.graycut-scratch/target.png'), self.ws / 'link.png')
        outside = self.c.base / 'outside.png'
        outside.write_bytes(PNG)
        os.symlink(self.c.base, self.ws / 'out')
        with open(self.picture('big.png'), 'ab') as big:
            big.truncate(8 * 1024 * 1024 + 1)
        self.picture('text.png', b'just text')
        cases = {'link.png': 'is a symbolic link', str(outside): 'is outside the workspace',
                 'out/outside.png': 'is outside the workspace', 'big.png': 'is over 8 MB',
                 'text.png': 'is not a PNG or JPEG picture', 'missing.png': 'is not a file in the workspace'}
        for rel, reason in cases.items():
            with self.subTest(rel):
                options, refused = gh.choice_options(self.c.project, self.ws, {'options': ['A', 'B'],
                                                                              'pictures': [rel]})
                self.assertEqual(options, [{'label': 'A', 'picture': None}, {'label': 'B', 'picture': None}])
                self.assertEqual(refused, [f'{rel} {reason}.'])
        self.assertFalse((self.c.project / 'chats/pictures').exists())

        message, _ = self.run_worker({'actions': [['choice', 'Which cat?', ['Good', 'Text'],
                                                   ['.graycut-scratch/good.png', 'text.png']]]})
        options, refused = gh.choice_options(self.c.project, self.ws, message)
        part = options[0]['picture']
        self.assertEqual((self.c.project / 'chats/pictures' / f"{part['picture']}{part['suffix']}").read_bytes(), PNG)
        self.assertEqual(options[1], {'label': 'Text', 'picture': None})
        self.assertEqual(refused, ['text.png is not a PNG or JPEG picture.'])


class StopTests(HelperCase):
    def test_46_stop_ends_the_worker_and_the_recorded_verifier_only(self):
        worker = self.start({'actions': [['spawn_detached', 'verifier'], ['hang']]})
        statuses = []
        worker.wait(statuses.append, stop=lambda: len(statuses) == 2)
        verifier = json.loads((self.ws / '.graycut-scratch/verify-studio.json').read_text())
        self.assertNotEqual(verifier['pgid'], json.loads(self.job_file.read_text())['worker']['pid'])
        creator = detached(self.ws)
        checkout = detached(self.c.repo)
        for pid in (creator, checkout):
            self.addCleanup(lambda pid=pid: gone(pid) or os.kill(pid, signal.SIGKILL))
        left = gh.end_processes(self.job_file, self.ws)
        job = json.loads(self.job_file.read_text())
        self.assertEqual(job['verifier'], verifier)
        self.assertTrue(gone(job['worker']['pid']))
        self.assertTrue(gone(verifier['pid']))
        os.kill(creator, 0)
        os.kill(checkout, 0)
        self.assertEqual([entry['pid'] for entry in left], [creator])

    def test_46_a_worker_left_by_a_killed_engine_is_ended_before_the_next_job(self):
        worker = self.start({'actions': [['hang']]})
        worker.wait(lambda line: None, stop=lambda: True)
        pid = json.loads(self.job_file.read_text())['worker']['pid']
        os.kill(pid, 0)
        gw.end_leftovers(json.loads(self.job_file.read_text()), self.ws)
        self.assertTrue(gone(pid))


class LimitTests(HelperCase):
    def test_47_a_usage_limit_ends_the_job_failed(self):
        message, _ = self.sdk(init(), {'text': 'Working.'}, {'rate_limit': 'rejected'},
                              {'result': {'is_error': True, 'result': 'You have hit your limit.'}})
        self.assertEqual((message['type'], message['kind'], message['message']),
                         ('error', 'usage_limit', 'You have hit your limit.'))
        message, _ = self.sdk(init(), {'text': 'Working.', 'error': 'rate_limit'},
                              {'result': {'is_error': True, 'result': 'API Error: 429'}})
        self.assertEqual(message['kind'], 'usage_limit')

    def test_47_a_usage_limit_mid_job_leaves_the_checkout_untouched(self):
        before = self.c.read(f'{HOOK}/SceneA.tsx')
        message, statuses = self.run_worker({'actions': [['write', f'{HOOK}/SceneA.tsx', 'export const SceneA = 1;\n'],
                                                         ['limit']]})
        self.assertEqual((message['type'], message['kind']), ('error', 'usage_limit'))
        self.assertEqual((self.ws / HOOK / 'SceneA.tsx').read_text(), 'export const SceneA = 1;\n')
        self.assertEqual(self.c.read(f'{HOOK}/SceneA.tsx'), before)
        self.assertEqual(list(records_dir(self.c.repo).glob('**/journal.json')), [])
        self.assertEqual(statuses, [f'write {HOOK}/SceneA.tsx', 'limit'])


class ResultTests(HelperCase):
    def test_the_result_lists_what_the_creator_must_know(self):
        denial = {'tool_name': 'Bash', 'tool_use_id': 't1', 'tool_input': {'command': 'curl https://logo.example'}}
        with patch.object(gh, 'redact', lambda text: text.replace('sk-secret', '[redacted]')):
            result = gh.compose_result(
                'Made the title amber. Verification degraded: no Studio. Key sk-secret.',
                changed=['Hook__SceneA'], keys_added={ICON_CATALOG: ['b.png']}, denials=[denial],
                generated_changed=['motion-graphics/src/videos/current-video/captions.json'],
                checks={'scene_fit': (True, None), 'backgrounds': (False, 'x Hook/SceneA: dark edge')},
                left_running=[{'pid': 42, 'command': 'npm run dev'}], logs_changed=True, dropped=['A dropped key.'])
        text = result['text']
        for expected in ('Changed scenes: Hook__SceneA.', f'Keys added to {ICON_CATALOG}: b.png.', 'A dropped key.',
                         'Auto mode denied: Bash curl https://logo.example.', 'captions.json',
                         'the next render rebuilds them', 'check:scene-fit passed.',
                         'check:backgrounds failed: x Hook/SceneA: dark edge', 'Verification degraded.',
                         '42 npm run dev', 'Both feedback logs now differ from the Codex parity lock.',
                         'Made the title amber.', '[redacted]'):
            self.assertIn(expected, text)
        self.assertNotIn('sk-secret', json.dumps(result))
        self.assertEqual(result['checks'], {'scene_fit': True, 'backgrounds': False})
        self.assertEqual(result['denials'], [denial])
        self.assertEqual(len(gh.compose_result('x' * 9000, changed=[], keys_added={}, denials=[], generated_changed=[],
                                               checks={}, left_running=[], logs_changed=False)['text']), 4000)

    def test_checks_run_in_the_workspace_with_the_first_failing_line(self):
        gw.mirror(self.adapter.workspace_spec(), self.c.repo, self.ws, SLUG)
        with patch.dict(os.environ, {'PATH': self.c.env['PATH'], 'FAKE_CALLS': str(self.c.calls),
                                     'FAKE_FAIL': 'check:backgrounds'}):
            checks = gh.run_checks(self.adapter.workspace_spec(), self.ws)
        self.assertEqual(checks, {'scene_fit': (True, None),
                                  'backgrounds': (False, 'x Hook/SceneA: cue past the end [duration 12]')})
        self.assertEqual({Path(call['cwd']).resolve() for call in self.c.ran()},
                         {(self.ws / 'motion-graphics').resolve()})

    def test_a_stop_ends_a_running_check_and_its_children(self):
        pid_file = self.c.base / 'child.pid'
        script = ('import subprocess, sys, time; child = subprocess.Popen(["sleep", "60"]); '
                  'open(sys.argv[1], "w").write(str(child.pid)); time.sleep(60)')
        spec = SimpleNamespace(checks=lambda ws: {'slow': ([sys.executable, '-c', script, str(pid_file)], ws)})
        begun = time.monotonic()
        checks = gh.run_checks(spec, self.ws, stop=lambda: pid_file.exists() and bool(pid_file.read_text()))
        self.assertLess(time.monotonic() - begun, 10)
        self.assertIsNone(checks['slow'][0])
        self.assertTrue(gone(int(pid_file.read_text())))

    def test_a_stop_launches_no_later_check(self):
        marker = self.c.base / 'second.ran'
        spec = SimpleNamespace(checks=lambda ws: {
            'first': ([sys.executable, '-c', 'import time; time.sleep(60)'], ws),
            'second': ([sys.executable, '-c', f'open({str(marker)!r}, "w")'], ws)})
        begun = time.monotonic()
        checks = gh.run_checks(spec, self.ws, stop=lambda: time.monotonic() - begun > 0.5)
        self.assertEqual(checks, {'first': (None, 'The check was stopped.'), 'second': (None, 'The check was stopped.')})
        self.assertFalse(marker.exists())

    def test_the_standing_instructions_carry_the_rules(self):
        scratch = self.ws / '.graycut-scratch'
        text = self.adapter.workspace_spec().instructions(SLUG, 'Hook__SceneA', ['Hook', 'Demo'], scratch, 4321)
        spec = self.adapter.workspace_spec().write_set(SLUG, ['Hook', 'Demo'])
        for expected in (*spec.folders, *spec.add_only, *spec.merge, LOG, CODEX_LOG, 'Hook__SceneA',
                         f'port=4321 no-browser pid-file={scratch}/verify-studio.json', 'verification degraded',
                         'CaptureImage', 'OVERLAY_BACKGROUND', 'scene-record.py', 'render-timeline.ts',
                         'sound-src', f'codex exec --sandbox workspace-write --skip-git-repo-check -C {scratch}/',
                         'return_choice', 'official', 'placeholder-logo',
                         '## Code Comments — READ THIS TWICE',
                         '**THE DEFAULT NUMBER OF COMMENTS IS ZERO. EVERY COMMENT YOU WRITE IS A DEFECT UNTIL PROVEN\n'
                         'OTHERWISE.**',
                         'this up after you. There is no safety net. Write no comments.',
                         'End with a short result'):
            self.assertIn(expected, text)
        self.assertTrue(text.startswith('1. '))

    def test_the_choice_tool_checks_its_shape(self):
        chosen = {}
        handler = gh.choice_tool(chosen).handler
        self.assertTrue(asyncio.run(handler({'question': 'Q', 'options': ['One']}))['is_error'])
        self.assertTrue(asyncio.run(handler({'question': 'Q', 'options': ['A', 'B'], 'pictures': ['a', 'b', 'c']}))['is_error'])
        self.assertEqual(chosen, {})
        answer = asyncio.run(handler({'question': 'Q', 'options': ['A', 'B']}))
        self.assertEqual(answer['content'][0]['text'], 'The creator sees the choice. Stop now and wait.')
        self.assertEqual(chosen, {'question': 'Q', 'options': ['A', 'B'], 'pictures': []})


if __name__ == '__main__':
    unittest.main()
