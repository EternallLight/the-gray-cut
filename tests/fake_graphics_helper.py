import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from graphics_fixture import CODEX_LOG, CURRENT, DETACHED, ICON_CATALOG, LOG, PROVENANCE

PNG = b'\x89PNG\r\n\x1a\n' + b'fake logo'
SESSION = 'fake-session'
INTERRUPTIBLE = '''import signal, sys, time
from pathlib import Path
signal.signal(signal.SIGINT, lambda *_: (Path(sys.argv[1]).write_text('interrupted'), sys.exit(0)))
Path(sys.argv[1]).write_text('ready')
time.sleep(600)
'''
STUBBORN = '''import os, signal, sys, time
from pathlib import Path
signal.signal(signal.SIGINT, signal.SIG_IGN)
Path(sys.argv[1]).write_text(str(os.getpid()))
time.sleep(600)
'''


def record(**entry):
    with open(os.environ['FAKE_HELPER'] + '.out', 'a') as out:
        out.write(json.dumps(entry, default=str) + '\n')


def scenario():
    return json.loads(Path(os.environ['FAKE_HELPER']).read_text())


def write(rel, text):
    path = Path(rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def delete(rel):
    Path(rel).unlink()


def commit(message='Helper commit'):
    for args in (['add', '-A'], ['commit', '-q', '--no-verify', '-m', message]):
        subprocess.run(['git', '-c', 'user.name=Helper', '-c', 'user.email=helper@example.com', '-c',
                        'commit.gpgsign=false', *args], check=True, capture_output=True)


def append_log(title):
    for rel in (LOG, CODEX_LOG):
        text = Path(rel).read_text()
        number = max(map(int, re.findall(r'^## FB-(\d+)', text, re.M)), default=0) + 1
        write(rel, f'{text}\n## FB-{number} — {title} (2026-11-19)\n\n{title}.\n')


def update_json(rel, change):
    data = json.loads(Path(rel).read_text())
    change(data)
    write(rel, json.dumps(data, indent=2) + '\n')


def add_icon(name):
    path = Path('motion-graphics/public/icons') / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(PNG)
    catalog_key(name, f'The {name} logo.')
    update_json(PROVENANCE, lambda data: data['icons'].update({f'icons/{name}': {'kind': 'official',
                                                                                  'source': 'https://logo.example'}}))


def catalog_key(key, value):
    update_json(ICON_CATALOG, lambda data: data.update({key: value}))


def captions():
    write(f'{CURRENT}/captions.json', '["regenerated"]\n')


def rewrite_existing_public():
    Path('motion-graphics/public/icons/a.png').write_bytes(PNG)


def nested_git(folder):
    Path(folder).mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q', folder], check=True)


def ignored_file(rel):
    write(rel, 'runtime output\n')


def symlink(rel, target):
    Path(rel).parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, rel)


def edit_gitignore():
    write('.gitignore', Path('.gitignore').read_text() + 'extra/\n')


def add_overlay(rel):
    write(rel, Path(rel).read_text().replace('<AbsoluteFill />', '<OverlayPlate />'))


def verifier_at(path):
    parent = subprocess.run([sys.executable, '-c', DETACHED], capture_output=True, text=True, check=True)
    pid = int(parent.stdout)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps({'pid': pid, 'pgid': os.getpgid(pid),
                                      'started': datetime.now().astimezone().isoformat()}))


def spawn_detached(name):
    verifier_at(Path('.graycut-scratch') / ('verify-studio.json' if name == 'verifier' else f'{name}.pid'))


def interruptible_child(path, code=INTERRUPTIBLE):
    subprocess.Popen([sys.executable, '-c', code, path], start_new_session=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 10
    while not Path(path).exists() and time.monotonic() < deadline:
        time.sleep(0.05)


def stubborn_child(path):
    interruptible_child(path, STUBBORN)


def pid_to(path):
    Path(path).write_text(str(os.getpid()))


def copy_holder(dest):
    shutil.copyfile('motion-graphics/out/.graycut-render.holder', dest)


def hang():
    time.sleep(3600)


def wait_file(path):
    while not Path(path).exists():
        time.sleep(0.05)


ACTIONS = {function.__name__: function for function in (
    write, delete, commit, append_log, add_icon, catalog_key, captions, rewrite_existing_public, nested_git,
    ignored_file, symlink, edit_gitignore, add_overlay, spawn_detached, verifier_at, interruptible_child, stubborn_child, pid_to, copy_holder, hang, wait_file)}


def run(config, emit):
    record(helper=config, cwd=os.getcwd(), env=sorted(os.environ), npm=shutil.which('npm'))
    plan = scenario()
    scene = re.match(r'Fix the scene (\S+) of the video', config['prompt'])
    plan = plan.get('by_scene', {}).get(scene and scene[1], plan)
    denials = []
    for name, *args in plan.get('actions', []):
        emit({'type': 'status', 'line': ' '.join([name, *map(str, args[:1])])})
        if name == 'choice':
            question, options, pictures = args
            emit({'type': 'choice', 'question': question, 'options': options, 'pictures': pictures,
                  'text': 'Pick one.', 'denials': denials, 'session_id': SESSION})
            return
        if name == 'limit':
            emit({'type': 'error', 'kind': 'usage_limit', 'message': "You've hit your limit.", 'denials': denials,
                  'session_id': SESSION})
            return
        if name == 'deny':
            denials.append({'tool_name': 'Bash', 'tool_use_id': f'deny-{len(denials)}', 'tool_input': {'command': args[0]}})
            if len(args) > 1:
                emit({'type': 'error', 'kind': 'denied', 'message': 'Agent aborted: too many classifier denials',
                      'denials': denials, 'session_id': SESSION})
                return
            continue
        ACTIONS[name](*args)
    emit({'type': 'result', 'text': plan.get('text', 'Made the title amber.'), 'denials': denials,
          'session_id': SESSION})


class ClaudeSDKClient:
    def __init__(self, options):
        self.options = options
        record(options={
            'permission_mode': options.permission_mode, 'setting_sources': options.setting_sources,
            'settings': options.settings, 'strict_mcp_config': options.strict_mcp_config, 'tools': options.tools,
            'allowed_tools': options.allowed_tools, 'mcp_servers': sorted(options.mcp_servers),
            'model': options.model, 'effort': options.effort, 'system_prompt': options.system_prompt,
            'cwd': str(options.cwd), 'resume': options.resume})
        record(env=sorted(os.environ))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *error):
        record(closed=True)
        return False

    async def query(self, prompt):
        record(query=prompt)

    async def call(self, arguments):
        from mcp.types import CallToolRequest, CallToolRequestParams
        server = self.options.mcp_servers['graycut']['instance']
        answer = await server.request_handlers[CallToolRequest](CallToolRequest(
            method='tools/call', params=CallToolRequestParams(name='return_choice', arguments=arguments)))
        record(answer={'is_error': bool(answer.root.isError), 'text': answer.root.content[0].text})

    async def receive_response(self):
        from claude_agent_sdk import (AssistantMessage, RateLimitEvent, RateLimitInfo, ResultMessage, SystemMessage,
                                      TextBlock)
        for step in scenario()['sdk']:
            kind, value = next(iter(step.items()))
            record(sent=kind)
            if kind == 'init':
                yield SystemMessage('init', value)
            elif kind == 'text':
                yield AssistantMessage([TextBlock(value)], 'claude-opus-5-5', error=step.get('error'))
            elif kind == 'rate_limit':
                yield RateLimitEvent(RateLimitInfo(value), 'uuid-1', 'session-1')
            elif kind == 'call':
                await self.call(value)
            elif kind == 'result':
                error = value.get('is_error', False)
                yield ResultMessage('error_during_execution' if error else 'success', 1, 1, error, 1, 'session-1',
                                    result=value.get('result'), permission_denials=value.get('permission_denials', []),
                                    errors=value.get('errors'))
