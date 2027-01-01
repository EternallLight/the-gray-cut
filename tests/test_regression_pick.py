import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'regression.sh'
ENGINE_CHECKS = ['--blank-selfcheck', '--screen-text-selfcheck', '--broll-selfcheck', '--chat-selfcheck', '--sequence-selfcheck',
                 '--setup-checklist-selfcheck']


class RegressionPickTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.repo, self.bin, self.log = self.root / 'repo', self.root / 'bin', self.root / 'log'
        self.bin.mkdir()
        for tool in ('swift', 'uv', 'lockf'):
            (self.bin / tool).write_text(f'#!/bin/sh\necho "{tool} $*" >> "{self.log}"\n')
            (self.bin / tool).chmod(0o755)
        for path in ('app/Sources/a.swift', 'src/graycut/a.py', 'docs/a.md', 'tests/test_plain.py'):
            self.write(path)
        self.write('tests/test_app.py', "RUN = 'app/.build/debug/thegraycut'")
        (self.repo / 'scripts').mkdir()
        shutil.copy(SCRIPT, self.repo / 'scripts')
        self.git('init', '-q')
        self.commit()
        self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')

    def write(self, path, text='changed'):
        (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / path).write_text(text)

    def git(self, *words):
        subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *words], cwd=self.repo, check=True)

    def commit(self):
        self.git('add', '-A')
        self.git('commit', '-qm', 'x')

    def run_suite(self, *flags):
        self.log.write_text('')
        result = subprocess.run(['bash', 'scripts/regression.sh', *flags], cwd=self.repo, capture_output=True, text=True,
                                env={**os.environ, 'PATH': f'{self.bin}:/usr/bin:/bin'})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = self.log.read_text()
        checks = [word for line in calls.splitlines() if line.startswith('lockf') for word in line.split() if word.endswith('-selfcheck')]
        picked = ('test_plain.py' in calls, 'test_app.py' in calls, 'graycut.store' in calls, checks)
        return picked, result.stdout.splitlines()

    def assert_full(self, *flags):
        (plain, app, modules, checks), lines = self.run_suite(*flags)
        self.assertTrue(plain and app and modules)
        self.assertEqual(len(checks), SCRIPT.read_text().count('\nselfcheck --') + SCRIPT.read_text().count('\neditor_selfcheck --'))
        self.assertIn('ALL GREEN', lines[-1])
        self.assertFalse([line for line in lines if line.startswith('SKIPPED')])

    def assert_partial(self, lines, skipped):
        self.assertTrue(lines[-1].startswith('PARTIAL RUN'), lines[-1])
        self.assertEqual(len([line for line in lines if line.startswith('SKIPPED')]), skipped)

    def test_docs_only_runs_nothing(self):
        self.write('docs/a.md', 'new')
        self.write('README.md')
        _, lines = self.run_suite()
        self.assertEqual(self.log.read_text(), '')
        self.assert_partial(lines, 2)

    def test_app_only_runs_native_checks_and_tests_that_use_the_app(self):
        self.write('app/Sources/a.swift', 'new')
        self.commit()
        (plain, app, modules, checks), lines = self.run_suite()
        self.assertEqual((plain, app, modules), (False, True, False))
        self.assertGreaterEqual(len(checks), 20)
        self.assert_partial(lines, 1)

    def test_engine_only_runs_python_and_checks_that_start_the_engine(self):
        for path in ('src/graycut/a.py', 'tests/test_plain.py', 'fixtures/new.json', 'src/graycut/prompt.md'):
            with self.subTest(path):
                self.write(path, path)
                (plain, app, modules, checks), lines = self.run_suite()
                self.assertTrue(plain and app and modules)
                self.assertCountEqual(checks, ENGINE_CHECKS)
                self.assert_partial(lines, 1)
                self.commit()
                self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')

    def test_app_and_engine_run_everything(self):
        self.write('app/Sources/a.swift', 'new')
        self.write('src/graycut/b.py')
        self.assert_full()

    def test_a_file_moved_out_of_the_engine_counts_as_an_engine_change(self):
        self.git('mv', 'src/graycut/a.py', 'docs/a.py')
        (plain, _, _, _), _ = self.run_suite()
        self.assertTrue(plain)

    def test_when_in_doubt_everything_runs(self):
        self.assert_full()
        for path in ('scripts/new.sh', 'app/Package.swift', 'pyproject.toml', 'assets/new.png', 'surprise.bin'):
            with self.subTest(path):
                self.write(path)
                self.assert_full()
                (self.repo / path).unlink()
        self.write('docs/a.md', 'new')
        self.assert_full('--all')
        self.git('update-ref', '-d', 'refs/remotes/origin/main')
        self.assert_full()

    def test_the_native_part_and_the_ending_run_alone(self):
        for start, end in (('== native app self-checks', '^# Score the auto-cut'), ('^# Score the auto-cut', '^never$')):
            part = subprocess.run(['sed', '-n', f'/{start}/,/{end}/p', str(SCRIPT)], capture_output=True, text=True, check=True).stdout
            (self.repo / 'scripts' / 'regression.sh').write_text('set -euo pipefail\ncd "$(dirname "$0")/.."\nFAILED=""\n' + part)
            (_, _, _, checks), lines = self.run_suite()
            if 'native' in start:
                self.assertGreaterEqual(len(checks), 20)
            else:
                self.assertIn('ALL GREEN', lines[-1])


if __name__ == '__main__':
    unittest.main()
