import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from graycut.graphics_records import records_dir

SLUG = 'demo-video'
CURRENT = 'motion-graphics/src/videos/current-video'
COMPOSITIONS = f'{CURRENT}/compositions'
SHARED = f'{COMPOSITIONS}/_shared'
WORDS, TIMING = f'{SHARED}/words.json', f'{SHARED}/scene-timing.json'
HOOK, DEMO = f'{COMPOSITIONS}/Hook', f'{COMPOSITIONS}/Demo'
CURRENT_VIDEO = f'{CURRENT}/CurrentVideo.tsx'
LOG = '.claude/skills/video-style-guide/references/feedback-log.md'
CODEX_LOG = '.codex/skills/video-style-guide/references/feedback-log.md'
ICON_CATALOG = 'motion-graphics/src/shared/data/icon-catalog.json'
GRAYCAT_CATALOG = 'motion-graphics/src/shared/data/graycat-icon-catalog.json'
PROVENANCE = 'motion-graphics/icon-provenance.json'
NAMES = ['001__gap.mov', '002__Hook__SceneA.mov', '003__Hook__SceneB.mp4']
DETACHED = ('import subprocess\nchild = subprocess.Popen(["/bin/sleep", "120"], start_new_session=True, '
            'stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\nprint(child.pid)')
FAKE_HELPER = Path(__file__).resolve().with_name('fake_graphics_helper.py')

RECORD = '''import json, os, sys
def record(tool, **more):
    with open(os.environ['FAKE_CALLS'], 'a') as calls:
        calls.write(json.dumps({'tool': tool, 'args': sys.argv[1:], 'cwd': os.getcwd(), **more}) + '\\n')
'''

FAKE_TIMING = '#!' + sys.executable + '\n' + RECORD + '''
import argparse
from pathlib import Path
ap = argparse.ArgumentParser()
ap.add_argument('slug')
ap.add_argument('--srt')
ap.add_argument('--plan')
ap.add_argument('--complete', action='store_true')
ap.add_argument('--out-root')
ap.add_argument('--print', action='store_true', dest='show')
args = ap.parse_args()
record('timing')
if os.environ.get('FAKE_FAIL') == 'timing':
    raise SystemExit('voiceover not found after token 7: version one brings rules')
words = Path(args.srt).read_text() if args.srt else 'brief words'
brief = json.loads(Path(args.plan).read_text()) if args.show and args.plan else {}
timing = {}
if 'scenes' in brief and 'words' in brief:
    if not brief['scenes']:
        raise SystemExit('the plan holds no motion graphics')
    words, scenes = brief['words'], brief['scenes']
    rows = [[s['section'], s['id'], words[s['at'][0]][0], words[s['at'][1]][1]] for s in scenes]
    for i, row in enumerate(rows):
        nxt = rows[i + 1][2] if i + 1 < len(rows) else None
        row[3] += min(0.35, nxt - row[3]) if nxt else 0.35
        if nxt and 0 < nxt - row[3] < 1.0:
            row[3] = nxt
        if i == len(rows) - 1 and scenes[-1]['at'][1] == len(words) - 1:
            row[3] += 20
    for section, sid, a, b in rows:
        timing.setdefault(section, []).append({'id': sid, 'in': f'{int(a // 60)}:{a % 60:06.3f}',
                                               'out': f'{int(b // 60)}:{b % 60:06.3f}'})
if args.show:
    print(json.dumps({'plan': 'motion-graphics-brief.json', 'words': [words], 'timing': timing,
                      'troubles': {'lost': [], 'extra': [], 'blocked': {}, 'missing': []}}))
    raise SystemExit(0)
if args.out_root and (Path(__file__).resolve().parents[2] / 'videos' / args.slug / 'visual-plan.md').is_file():
    raise SystemExit(f'--out-root needs motion-graphics-brief.json; {args.slug} still has visual-plan.md')
root = Path(args.out_root) if args.out_root else Path(__file__).resolve().parents[1]
shared = root / 'src/videos/current-video/compositions/_shared'
shared.mkdir(parents=True, exist_ok=True)
(shared / 'words.json').write_text(json.dumps([words]) + '\\n')
(shared / 'scene-timing.json').write_text(json.dumps({'timed from': words}) + '\\n')
print('Hook         0:00.060  2 scenes')
'''

FAKE_NPM = '#!' + sys.executable + '\n' + RECORD + '''
record('npm')
print('> demo@1.0.0 ' + sys.argv[2])
if os.environ.get('FAKE_FAIL') == sys.argv[2]:
    print('  x Hook/SceneA: cue past the end [duration 12]', file=sys.stderr)
    sys.exit(1)
print('clean')
'''

FAKE_TSX = '#!' + sys.executable + '\n' + RECORD + '''
import shutil, subprocess, time
from pathlib import Path
script, args = Path(sys.argv[1]), sys.argv[2:]
root = script.resolve().parents[1]
def option(name):
    return args[args.index(name) + 1] if name in args else None
if script.name == 'frozen-copy.ts':
    record('frozen-copy')
    src, dest = Path(args[0]), Path(args[1])
    if dest.is_dir() and any(dest.iterdir()) and not (dest / '.frozen-copy').exists():
        print(f'✗ {dest} is not empty and not a frozen copy', file=sys.stderr)
        sys.exit(1)
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    (dest / '.frozen-copy').write_text('copying')
    for entry in src.iterdir():
        if entry.name not in {'out', '3d', '.verify', 'build', 'design-update', 'node_modules', 'sound-src', '.frozen-copy'}:
            subprocess.run(['/bin/cp', '-cRp', str(entry), str(dest)], check=True)
    for name in ('node_modules', 'sound-src'):
        if (src / name).exists():
            (dest / name).symlink_to((src / name).resolve())
    (dest / '.frozen-copy').write_text('frozen')
    print('frozen in 1 ms')
elif script.name == 'list-state.ts':
    record('list-state')
    if os.environ.get('FAKE_FAIL') == 'list-state':
        sys.exit('TypeError: the listing broke')
    print((root / 'fake-state.json').read_text())
elif script.name == 'migrate-manifest.ts':
    holder = root / 'out/.graycut-render.holder'
    record('migrate-manifest', holder=json.loads(holder.read_text()) if holder.exists() else None)
    while os.environ.get('FAKE_WAIT') and not Path(os.environ['FAKE_WAIT']).exists():
        time.sleep(0.05)
    if os.environ.get('FAKE_REFUSE'):
        print('✗ ' + os.environ['FAKE_REFUSE'], file=sys.stderr)
        sys.exit(2)
    print('0 of 0 scenes re-stamped; stale: none')
elif script.name == 'render-timeline.ts':
    if '--frozen' in args and not ((root / '.frozen-copy').is_file() and (root / '.frozen-copy').read_text() == 'frozen'):
        print('✗ --frozen runs only inside a frozen copy made by scripts/frozen-copy.ts', file=sys.stderr)
        sys.exit(2)
    shared = Path.cwd() / 'src/videos/current-video/compositions/_shared'
    holder = Path(__file__).resolve().parents[2] / 'out/.graycut-render.holder'
    record('render-timeline', timing=(shared / 'scene-timing.json').read_text(),
           holder=json.loads(holder.read_text()) if holder.exists() else None)
    if os.environ.get('FAKE_REFUSE'):
        print('✗ ' + os.environ['FAKE_REFUSE'], file=sys.stderr)
        sys.exit(2)
    names = ''' + repr(NAMES) + '''
    out = Path(option('--out'))
    out.mkdir(parents=True, exist_ok=True)
    print(f'2 to render, 1 reused, {len(names)} segments', flush=True)
    for number, name in enumerate(names, 1):
        if os.environ.get('FAKE_VIDEOS'):
            __import__('shutil').copyfile(Path(os.environ['FAKE_VIDEOS']) / name, out / name)
        else:
            (out / name).write_text(name)
        print(f'  ✓ [{number}/{len(names)}] frames 0-9 → {name}', flush=True)
    (out / '.timeline-manifest.json').write_text(json.dumps({'version': 2, 'slug': ''' + repr(SLUG) + ''', 'folded': [],
        'segments': [{'file': name, 'size': (out / name).stat().st_size} for name in names]}))
    print('Done. 2 clips → ' + str(out))
else:
    sys.exit('fake tsx does not know ' + script.name)
'''

FAKE_RECORD = '#!' + sys.executable + '\n' + RECORD + '''
from pathlib import Path
calls = Path(os.environ['FAKE_CALLS'])
earlier = sum(json.loads(line)['tool'] == 'scene-record' for line in calls.read_text().splitlines()) if calls.exists() else 0
record('scene-record')
work = Path(__file__).resolve().parents[2] / 'fake-work.json'
entries = json.loads(work.read_text()) if work.exists() else [{'lines': ['nothing to do: 3 of 3 scenes are built and recorded']}]
entry = entries[min(earlier, len(entries) - 1)]
if 'stop' in entry:
    sys.exit(entry['stop'])
print('\\n'.join(entry['lines']))
'''

INDEX = '''import type React from "react";
{imports}

export const SCENES: Record<string, React.FC> = {{
{names}
}};
'''


def index(*scenes):
    return INDEX.format(imports='\n'.join(f'import {{ {s} }} from "./{s}";' for s in scenes),
                        names='\n'.join(f'  {s},' for s in scenes))


def current_video(*sections, quote='', suffix=''):
    return ('import React from "react";\n'
            + ''.join(f'import {{ SCENES as Scenes{s} }} from "./compositions/{s}{suffix}";\n' for s in sections)
            + '\nconst SCENES_BY_SECTION: Record<string, Record<string, React.FC>> = {\n'
            + ''.join(f'  {quote}{s}{quote}: Scenes{s},\n' for s in sections)
            + '};\n\nconst scenesOf = (section: string) => SCENES_BY_SECTION[section] ?? {};\n')


def scene(name, body='<AbsoluteFill />'):
    return f'export const {name} = () => (\n  {body}\n);\n'


def feedback_log(*numbers):
    return '# Feedback Log\n' + ''.join(f'\n## FB-{n} — Rule {n} (2026-11-0{n})\n\nKeep rule {n}.\n' for n in numbers)


FILES = {
    '.gitignore': 'out/\nbuild/\nnode_modules/\n',
    '.claude/settings.json': json.dumps({'permissions': {'allow': [], 'deny': []}, 'plansDirectory': './plans'}, indent=2) + '\n',
    LOG: feedback_log(1, 2),
    CODEX_LOG: feedback_log(1, 2),
    'CLAUDE.md': '# Repo guide\n',
    'STYLE-GUIDE.md': '# Style\n',
    'CREATOR-PROFILE.md': '# Creator\n',
    f'videos/{SLUG}/script.md': '# Hook\nFirst sentence. Second sentence.\n# Demo\nThird sentence.\n',
    f'{CURRENT}/timing.ts': f'import SCENE_TIMING from "./compositions/_shared/scene-timing.json";\n\nexport const VIDEO_SLUG = "{SLUG}";\n',
    WORDS: 'old words\n',
    TIMING: 'old timing\n',
    f'{HOOK}/index.tsx': index('SceneA', 'SceneB'),
    f'{HOOK}/SceneA.tsx': scene('SceneA'),
    f'{HOOK}/SceneB.tsx': scene('SceneB'),
    f'{DEMO}/index.tsx': index('SceneC'),
    f'{DEMO}/SceneC.tsx': scene('SceneC', '<OverlayPlate />'),
    CURRENT_VIDEO: current_video('Hook', 'Demo'),
    ICON_CATALOG: json.dumps({'a.png': 'An A logo.'}, indent=2) + '\n',
    GRAYCAT_CATALOG: json.dumps({'graycat-a.png': 'A gray cat.'}, indent=2) + '\n',
    PROVENANCE: json.dumps({'version': 1, 'icons': {'icons/a.png': {'kind': 'official'}}}, indent=2) + '\n',
    'motion-graphics/public/icons/a.png': 'png bytes',
    'motion-graphics/sound-src/click.wav': 'wav bytes',
    '.claude/skills/video-builder/SKILL.md': '# Video builder\n',
    'motion-graphics/scripts/scene-timing.py': FAKE_TIMING,
    'motion-graphics/scripts/scene-record.py': FAKE_RECORD,
    'motion-graphics/scripts/render-timeline.ts': 'const frozen = toggle("--frozen");\nconst draft = toggle("--draft");\nconst staged = flag("--out");\n',
    'motion-graphics/scripts/frozen-copy.ts': 'export const freeze = () => {};\n',
    'motion-graphics/scripts/list-state.ts': 'main();\n',
    'motion-graphics/scripts/migrate-manifest.ts': 'main();\n',
    'motion-graphics/node_modules/.bin/tsx': FAKE_TSX,
}


class Checkout:
    def __init__(self, test):
        self.base = Path(tempfile.mkdtemp(prefix='graphics-checkout-', dir=os.environ.get('GRAYCUT_TEST_CHECKOUT_DIR'))).resolve()
        self.project = Path(tempfile.mkdtemp(prefix='graphics-project-')).resolve()
        test.addCleanup(shutil.rmtree, self.base, True)
        test.addCleanup(shutil.rmtree, self.project, True)
        self.repo = self.base / 'repo'
        self.mg = self.repo / 'motion-graphics'
        self.folder = self.repo / 'videos' / SLUG
        self.published = self.mg / 'out' / f'{SLUG}-timeline'
        self.staging = self.mg / 'out' / f'{SLUG}-timeline.staging'
        self.lock_file = self.mg / 'out' / '.graycut-render.lock'
        self.records = records_dir(self.repo)
        self.clone = self.records / 'frozen-app' / 'motion-graphics'
        self.calls = self.base / 'calls.txt'
        self.srt = self.project / 'cache/graphics/words.srt'
        self.log = self.project / 'cache/graphics/render.log'
        self.brief = self.project / 'motion-graphics-brief.json'
        for rel, text in FILES.items():
            self.write(rel, text)
        for rel in ('motion-graphics/scripts/scene-timing.py', 'motion-graphics/scripts/scene-record.py',
                    'motion-graphics/node_modules/.bin/tsx'):
            (self.repo / rel).chmod(0o755)
        for path, text in ((self.base / 'bin/npm', FAKE_NPM), (self.base / 'bin/node', '#!/bin/sh\n'),
                           (self.srt, 'new words'), (self.brief, '{"version": 1}')):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            path.chmod(0o755)
        self.env = {**os.environ, 'PATH': f"{self.base / 'bin'}:/usr/bin:/bin", 'SHELL': '/usr/bin/false', 'FAKE_CALLS': str(self.calls)}
        self.env.pop('GRAYCUT_GRAPHICS_SCALE', None)
        self.env.pop('GRAYCUT_GRAPHICS_ADAPTER', None)

    def write(self, rel, text):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def read(self, rel):
        path = self.repo / rel
        return path.read_text() if path.exists() else None

    def ran(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def state(self, scenes, problems=(), active=SLUG):
        (self.mg / 'fake-state.json').write_text(json.dumps(
            {'slug': SLUG, 'active': active, 'problems': list(problems), 'scenes': list(scenes)}))

    def fake_helper(self, scenario, seam='GRAYCUT_GRAPHICS_HELPER'):
        path = self.base / 'helper.json'
        path.write_text(json.dumps(scenario))
        Path(f'{path}.out').unlink(missing_ok=True)
        return {seam: str(FAKE_HELPER), 'FAKE_HELPER': str(path)}

    def helper_log(self):
        out = Path(f"{self.base / 'helper.json'}.out")
        return [json.loads(line) for line in out.read_text().splitlines()] if out.exists() else []
