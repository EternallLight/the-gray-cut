import json
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from graphics_fixture import CURRENT, CURRENT_VIDEO, DEMO, HOOK, SLUG, Checkout, current_video, index, scene
from test_graphics_render import Helper, alive

from graycut import graphics_workspace as gw
from graycut.graphics_adapter import BUSY
from graycut.graphics_build import RESUME
from graycut.graphics_render import RemotionAdapter

TIMING_FILE = f'{CURRENT}/timing.ts'
HOLDER = 'motion-graphics/out/.graycut-render.holder'
PLANNED = {'version': 1, 'scenes': [{'id': 'SceneA', 'section': 'Hook'}, {'id': 'SceneB', 'section': 'Hook'},
                                    {'id': 'SceneC', 'section': 'Demo'}], 'not_found': []}
NOTHING = 'nothing to do: 3 of 3 scenes are built and recorded'
EMPTY = f'current-video is empty: run python3 scripts/prepare-workspace.py {SLUG}, then run this again'
OTHER = f'current-video holds old-video, not {SLUG}: run python3 scripts/prepare-workspace.py {SLUG}, then run this again'
OWNER = 'not found in the cut, the owner decides: Gone/SceneGone'
FIX_RUNNING = 'A graphics fix is running or waiting for your answer in the chat. Generate when it ends.'
NOT_FINISHED = 'The build did not finish. Generate again continues it.'
VERIFIED = 'Done.\nBUILD RESULT: verified'


def gone(pid, within=10):
    deadline = time.monotonic() + within
    while alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    return not alive(pid)


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.c = Checkout(self)
        self.root = self.c.base
        self.work = self.c.project / 'cache/graphics'
        self.mark = self.work / 'build-unfinished'
        self.session()
        for path in (self.c.brief, self.c.folder / self.c.brief.name):
            path.write_text(json.dumps(PLANNED))

    def session(self, *actions, text=VERIFIED):
        self.env = {**self.c.env, **self.c.fake_helper({'actions': [list(action) for action in actions], 'text': text})}

    def work_list(self, *entries):
        (self.c.repo / 'fake-work.json').write_text(json.dumps(list(entries)))

    def build(self, *args, **env):
        return Helper(self, '--video-folder', str(self.c.folder), '--srt', str(self.c.srt), '--log', str(self.c.log),
                      '--plan', str(self.c.brief), '--build', str(self.work), *args, **env)

    def preflight(self, *args):
        return Helper(self, '--video-folder', str(self.c.folder), '--preflight', '--plan', str(self.c.brief), *args).end()

    def sessions(self):
        return [entry for entry in self.c.helper_log() if 'helper' in entry]

    def calls(self, tool):
        return [call for call in self.c.ran() if call['tool'] == tool]

    def files(self):
        return {str(path.relative_to(self.c.repo)): path.read_bytes() for path in sorted(self.c.repo.rglob('*'))
                if path.is_file() and not path.is_relative_to(self.c.mg / 'out')}

    def refused(self, helper):
        code, last = helper.end()
        self.assertEqual((code, last['event'], last['kind']), (2, 'error', 'refused'), last)
        return last['message']

    def failed(self, helper):
        code, last = helper.end()
        self.assertEqual((code, last['event'], last['kind'], last['step']), (1, 'error', 'failed', 'build'), last)
        return last['message']

    def staged(self, helper):
        helper.until('staged')
        helper.send('discard')
        self.assertEqual(helper.end(), (0, {'event': 'discarded'}))
        return helper.events

    def wait_for_status(self, helper, line):
        while helper.until('status')['line'] != line:
            pass

    def test_an_empty_current_video_is_built_by_one_session_then_rendered(self):
        self.c.write(TIMING_FILE, 'export const VIDEO_SLUG = "";\n')
        built = {f'{HOOK}/SceneA.tsx': scene('SceneA'), f'{HOOK}/SceneB.tsx': scene('SceneB'),
                 f'{DEMO}/SceneC.tsx': scene('SceneC'), f'{HOOK}/index.tsx': index('SceneA', 'SceneB'),
                 f'{DEMO}/index.tsx': index('SceneC'), CURRENT_VIDEO: current_video('Hook', 'Demo')}
        for rel in built:
            (self.c.repo / rel).unlink()
        self.work_list({'stop': EMPTY}, {'lines': [NOTHING]})
        copied = self.root / 'holder-during-build.json'
        self.session(['write', TIMING_FILE, f'export const VIDEO_SLUG = "{SLUG}";\n'],
                     *(['write', rel, text] for rel, text in built.items()), ['copy_holder', str(copied)])
        events = self.staged(self.build())
        names = [f"step {e['step']}" if e['event'] == 'step' else e['event'] for e in events
                 if e['event'] not in ('build', 'status')]
        self.assertEqual(names, ['step build', 'built', 'step freeze', 'step timing', 'step scene-fit',
                                 'step backgrounds', 'step render', 'plan', 'segment', 'segment', 'segment', 'staged',
                                 'discarded'])
        self.assertIn({'event': 'built', 'result': 'verified'}, events)
        self.assertIn('status', [e['event'] for e in events])
        [session] = self.sessions()
        self.assertEqual((session['cwd'], session['helper']['workspace'], session['helper']['prompt']),
                         (str(self.c.repo), str(self.c.repo), f'/video-builder {SLUG}'))
        self.assertIn('CLAUDE_CODE_DISABLE_BACKGROUND_TASKS', session['env'])
        rules = session['helper']['instructions']
        self.assertRegex(rules, rf'port=\d+ no-browser pid-file={self.work}/build-scratch/verify-studio.json')
        for text in ('Never run open', 'render-timeline.ts', '--sandbox workspace-write', 'No person is watching',
                     'BUILD RESULT'):
            self.assertIn(text, rules)
        self.assertNotIn('This run:', rules)
        self.assertEqual(json.loads(copied.read_text())['kind'], 'build')
        self.assertEqual(self.calls('render-timeline')[0]['holder']['kind'], 'render')
        self.assertFalse(self.mark.exists())
        self.assertFalse((self.c.repo / HOLDER).exists())

    def test_another_video_without_the_archive_answer_is_refused_before_anything_runs(self):
        self.c.write(TIMING_FILE, 'export const VIDEO_SLUG = "old-video";\n')
        before = self.files()
        self.assertIn('“old-video”', self.refused(self.build()))
        self.assertEqual((self.calls('scene-record'), self.sessions(), self.files()), ([], [], before))

    def test_another_video_is_built_only_with_its_own_slug_as_the_archive_answer(self):
        self.c.write(TIMING_FILE, 'export const VIDEO_SLUG = "old-video";\n')
        self.assertIn('“old-video”', self.refused(self.build('--archive', 'wrong-video')))
        self.assertEqual(self.sessions(), [])
        self.work_list({'stop': OTHER}, {'lines': [NOTHING]})
        self.session(['write', TIMING_FILE, f'export const VIDEO_SLUG = "{SLUG}";\n'])
        self.staged(self.build('--archive', 'old-video'))
        self.assertEqual(len(self.sessions()), 1)

    def test_nothing_to_do_skips_the_session_and_renders(self):
        events = self.staged(self.build())
        self.assertEqual(self.sessions(), [])
        self.assertIn({'event': 'built', 'result': 'skipped'}, events)
        self.assertNotIn('build', [e.get('step') for e in events])
        self.assertFalse(self.mark.exists())

    def test_a_stopped_build_ends_its_processes_and_the_next_run_continues_it(self):
        (self.c.repo / f'{HOOK}/SceneA.tsx').unlink()
        self.work_list({'lines': ['build: Hook/SceneA']}, {'lines': [NOTHING]})
        pid_file, verifier = self.root / 'session.pid', self.work / 'build-scratch/verify-studio.json'
        child, stubborn = self.root / 'child.txt', self.root / 'stubborn.txt'
        self.session(['write', f'{HOOK}/SceneA.tsx', scene('SceneA')], ['pid_to', str(pid_file)],
                     ['verifier_at', str(verifier)], ['interruptible_child', str(child)], ['stubborn_child', str(stubborn)],
                     ['hang'])
        helper = self.build()
        self.wait_for_status(helper, 'hang')
        plain = Helper(self, '--video-folder', str(self.c.folder), '--srt', str(self.c.srt), '--plan', str(self.c.brief))
        self.assertEqual(plain.end(), (2, {'event': 'error', 'kind': 'refused', 'message': BUSY['build']}))
        session_pid, verifier_pid = int(pid_file.read_text()), json.loads(verifier.read_text())['pid']
        helper.proc.terminate()
        code, last = helper.end()
        self.assertEqual((code, last['kind']), (130, 'cancelled'))
        self.assertTrue(gone(session_pid))
        self.assertTrue(gone(verifier_pid))
        self.assertEqual(child.read_text(), 'interrupted')
        stubborn_pid = int(stubborn.read_text())
        self.addCleanup(subprocess.run, ['kill', '-9', str(stubborn_pid)], capture_output=True)
        self.assertTrue(gone(stubborn_pid))
        self.assertTrue(self.mark.exists())
        self.assertEqual(self.c.read(f'{HOOK}/SceneA.tsx'), scene('SceneA'))
        self.session()
        self.staged(self.build())
        [session] = self.sessions()
        self.assertTrue(session['helper']['instructions'].endswith(f'This run:\n\n{RESUME}'))
        self.assertFalse(self.mark.exists())
        self.assertIn('build: session started (continuing an earlier run: yes)', self.c.log.read_text())

    def test_a_scene_missing_from_its_section_index_forces_a_session_and_then_refuses(self):
        self.c.write(f'{HOOK}/index.tsx', index('SceneA'))
        self.assertEqual(self.refused(self.build()), '1 scene is not built: Hook/SceneB.')
        [session] = self.sessions()
        self.assertIn(RESUME, session['helper']['instructions'])
        self.assertEqual(self.calls('render-timeline'), [])

    def test_a_section_missing_from_current_video_forces_a_session_and_then_refuses(self):
        self.c.write(CURRENT_VIDEO, current_video('Hook'))
        self.assertEqual(self.refused(self.build()), '1 scene is not built: Demo/SceneC.')
        self.assertEqual(len(self.sessions()), 1)
        self.assertEqual(self.calls('render-timeline'), [])

    def test_an_owner_decision_alone_is_refused_without_a_session(self):
        self.work_list({'lines': [OWNER]})
        self.assertIn(OWNER, self.refused(self.build()))
        self.assertEqual(self.sessions(), [])
        self.assertFalse(self.mark.exists())

    def test_an_owner_decision_next_to_work_builds_first_and_then_refuses(self):
        self.work_list({'lines': ['build: Hook/SceneB', OWNER]}, {'lines': [OWNER]})
        self.assertEqual(self.refused(self.build()), OWNER)
        self.assertEqual(len(self.sessions()), 1)
        self.assertEqual(self.calls('render-timeline'), [])
        self.work_list({'lines': [OWNER]})
        self.assertIn(OWNER, self.refused(self.build()))
        self.assertEqual(len(self.sessions()), 1)

    def test_a_reserved_fix_workspace_refuses_the_build(self):
        held = gw.reserve(RemotionAdapter(self.c.folder), SLUG, 'chat-1', 'job-1', str(self.c.project), 'Fix the hook')
        self.addCleanup(held.release)
        self.assertEqual(self.refused(self.build()), FIX_RUNNING)
        self.assertEqual(self.sessions(), [])
        self.assertFalse((self.c.repo / HOLDER).exists())

    def test_findings_end_the_build_and_the_render_continues(self):
        self.work_list({'lines': ['build: Hook/SceneB']}, {'lines': [NOTHING]})
        text = 'Hook/SceneB: the title overlaps the chip.\nBUILD RESULT: findings'
        self.session(text=text)
        events = self.staged(self.build())
        self.assertIn({'event': 'built', 'result': 'findings', 'report': text}, events)
        self.assertFalse(self.mark.exists())

    def test_a_stopped_result_or_no_result_line_fails_and_keeps_the_mark(self):
        self.work_list({'lines': ['build: Hook/SceneB']})
        for text in ('npm install failed.\nBUILD RESULT: stopped', 'I built two scenes.'):
            with self.subTest(text):
                self.session(text=text)
                self.assertEqual(self.failed(self.build()), NOT_FINISHED)
                self.assertTrue(self.mark.exists())
        self.assertEqual(self.calls('render-timeline'), [])

    def test_a_usage_limit_fails_and_keeps_the_mark(self):
        self.work_list({'lines': ['build: Hook/SceneB']})
        self.session(['limit'])
        self.assertEqual(self.failed(self.build()),
                         'The build stopped at a usage limit. The scenes built so far are kept; Generate again continues.')
        self.assertTrue(self.mark.exists())

    def test_the_time_limit_ends_the_session(self):
        self.work_list({'lines': ['build: Hook/SceneB']})
        pid_file = self.root / 'session.pid'
        self.session(['pid_to', str(pid_file)], ['hang'])
        message = self.failed(self.build(GRAYCUT_BUILD_LIMIT_S='2'))
        self.assertTrue(message.startswith('The build ran for more than 3 hours.'), message)
        self.assertTrue(gone(int(pid_file.read_text())))
        self.assertTrue(self.mark.exists())

    def test_another_record_stop_is_refused_without_a_session(self):
        stop = 'the coverage plan is missing or out of date; plan coverage again in The Gray Cut'
        self.work_list({'stop': stop})
        self.assertEqual(self.refused(self.build()), stop)
        self.assertEqual(self.sessions(), [])

    def test_the_preflight_with_build_names_the_active_video_instead_of_refusing(self):
        self.c.write(TIMING_FILE, 'export const VIDEO_SLUG = "";\n')
        self.assertEqual(self.preflight('--build', str(self.work)), (0, {'event': 'ok', 'active': None}))
        self.c.write(TIMING_FILE, 'export const VIDEO_SLUG = "old-video";\n')
        self.assertEqual(self.preflight('--build', str(self.work)), (0, {'event': 'ok', 'active': 'old-video'}))
        code, last = self.preflight()
        self.assertEqual((code, last['kind']), (2, 'refused'))
        self.assertIn('“old-video”', last['message'])
        self.assertEqual(self.calls('scene-record'), [])

    def test_a_folder_brief_that_differs_from_the_plan_is_refused(self):
        (self.c.folder / self.c.brief.name).write_text('{"version": 1, "scenes": []}')
        self.assertEqual(self.refused(self.build()),
                         "The brief in the video folder differs from the project's brief. Press Generate again.")
        self.assertEqual(self.sessions(), [])

    def test_a_note_forces_a_session_and_reaches_its_instructions(self):
        self.staged(self.build('--build-note', 'Refit Hook/SceneA.'))
        [session] = self.sessions()
        rules = session['helper']['instructions']
        self.assertTrue(rules.endswith('This run:\n\nRefit Hook/SceneA.'), rules[-200:])
        self.assertNotIn(RESUME, rules)

    def test_build_refuses_only_all_and_a_missing_plan_on_the_command_line(self):
        base = [sys.executable, '-m', 'graycut.cli', 'graphics-render', '--video-folder', str(self.c.folder),
                '--srt', str(self.c.srt), '--build', str(self.work)]
        for extra in (['--plan', str(self.c.brief), '--only', 'Hook__SceneA'], ['--plan', str(self.c.brief), '--all'], []):
            with self.subTest(extra):
                done = subprocess.run(base + extra, env=self.env, capture_output=True, text=True,
                                      stdin=subprocess.DEVNULL, timeout=60)
                self.assertEqual(done.returncode, 2)
                self.assertIn('--build needs --plan and cannot be used with --only or --all', done.stderr)
        self.assertEqual(self.c.ran(), [])


if __name__ == '__main__':
    unittest.main()
