import json
import subprocess
import sys
from pathlib import Path

from graycut.graphics_adapter import (Active, CheckoutLock, PreviewSpec, Refused, Scene, SceneList, TreeFacts,
                                      WorkspaceSpec, WriteSet)

PREVIEW = Path(__file__).resolve().parent / 'fixtures' / 'fake-preview'


class Adapter:
    name = 'Fake'
    drafts = True

    def __init__(self, video_folder):
        self.folder = Path(video_folder)
        self.repo = self.folder.parent.parent
        self.config = json.loads((self.repo / 'fake-engine.json').read_text())
        self.published = self.repo / 'out' / f'{self.folder.name}-timeline'
        self.lock_file = self.repo / 'out' / '.fake-render.lock'

    def check(self):
        slug = self.config.get('active')
        if not slug:
            return Active('none', None)
        return Active('this' if slug == self.folder.name else 'other', slug)

    def looks(self):
        return {}

    def prepare_render(self, uses_brief):
        if self.config.get('refuse'):
            raise Refused(self.config['refuse'])

    def render(self, request, staging, steps):
        segments = self.config['segments']
        steps.run('render', [sys.executable, '-c', f"print('rendering'); raise SystemExit({int(bool(self.config.get('fail')))})"],
                  cwd=self.repo, failure='The fake render failed.')
        steps.plan(sum('__gap.' not in name for name, _ in segments), 0, len(segments))
        staging.mkdir()
        for number, (name, source) in enumerate(segments, 1):
            subprocess.run(['/bin/cp', '-c', '-p', source, str(staging / name)], check=True)
            steps.segment(number, name)
        listed = [{'file': name, 'size': (staging / name).stat().st_size} for name, _ in segments]
        extra = self.config.get('manifest_extra')
        (staging / '.timeline-manifest.json').write_text(json.dumps(
            {'version': 1, 'segments': listed + ([extra] if extra else []), 'folded': self.config.get('folded', [])}))

    def scenes(self, brief, cache):
        return SceneList(self.folder.name, self.config.get('active') or None, [],
                         [Scene(**scene) for scene in self.config.get('scenes', [])])

    def tree_facts(self, root, overrides=None):
        return TreeFacts(self.config.get('active') or None, {})

    def validate(self, base, now, target):
        return []

    def workspace_spec(self):
        return WorkspaceSpec(lambda slug, sections: WriteSet([f'src/{section}/' for section in sections], [], {}), {},
                             self.repo / 'out' / '.fake-catalog.lock',
                             lambda workspace, slug, brief: [sys.executable, '-c', 'pass'],
                             {'src/': None}, [], [], [], ['src/'], lambda *job: 'Fix the scene.', lambda ws: {}, {})

    def lock(self, kind, run):
        return CheckoutLock(self.lock_file, kind, run)

    def preview_spec(self):
        return PreviewSpec(lambda port: [sys.executable, '-m', 'http.server', '--bind', '127.0.0.1', str(port)],
                           PREVIEW, [], self.config.get('preview_missing'))

    def migrate(self, brief, steps):
        steps.run('migration', [sys.executable, '-c', "print('migrated')"], cwd=self.repo,
                  failure='The fake migration failed.')
