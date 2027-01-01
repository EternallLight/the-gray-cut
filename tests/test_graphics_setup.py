import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from graycut import graphics_setup
from graycut.graphics_render import RemotionAdapter, node_tools
from graycut.graphics_adapter import Refused
from graycut.graphics_run import Run, stop_group
from graycut.section_script import document
from test_graphics_state import notes, until
from test_motion_graphics import aligned_server

NODE = '#!/bin/sh\necho ${FAKE_NODE:-v22.1.0}\n'
NPM = '''#!/bin/sh
echo "$@" >> "$FAKE_CALLS"
if [ "$1" = "$FAKE_FAIL" ] || [ "$2" = "$FAKE_FAIL" ]; then echo "npm error code ENOTFOUND"; exit 1; fi
if [ -n "$FAKE_SLOW" ]; then sleep 30; fi
if [ "$1" = ci ]; then mkdir -p node_modules/.bin; else echo "Getting Headless Shell - 1 Mb/2 Mb"; fi
'''
WORDS = [[0, 0.4, 'First'], [0.4, 1, 'sentence.'], [1.2, 1.6, 'Second'], [1.6, 2, 'sentence.'], [5, 5.5, 'Third'], [5.5, 6, 'sentence.']]


def planned(id, section, at, **more):
    return {'id': id, 'section': section, 'mode': 'full', 'idea': 'A card', 'sentence': f'{id} said.', 'at': at, **more}


def scene(name, plate='Stage'):
    return (f'import {{ {plate}, TitleCard }} from "../../../../scenes";\n\n'
            f'export const {name} = () => (\n  <{plate}>\n    <TitleCard title="Hi" />\n  </{plate}>\n);\n')


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='graphics-setup-')).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.project = self.root / 'My Video №1.thegraycut'
        self.project.mkdir()
        (self.project / 'script.md').write_text('# Hook\nHello.')
        self.target = self.root / 'My Video №1 Graphics'
        self.calls = self.root / 'calls.txt'
        (self.root / 'bin').mkdir()
        for name, text in (('node', NODE), ('npm', NPM)):
            (self.root / 'bin' / name).write_text(text)
            (self.root / 'bin' / name).chmod(0o755)
        environment = patch.dict(os.environ, {'PATH': f"{self.root / 'bin'}:/usr/bin:/bin", 'SHELL': '/usr/bin/false',
                                              'FAKE_CALLS': str(self.calls), 'FAKE_FAIL': '', 'FAKE_NODE': '', 'FAKE_SLOW': ''})
        environment.start()
        self.addCleanup(environment.stop)

    def set_up(self, linked=None, run=None):
        sent = []
        graphics_setup.set_up(self.project, linked, lambda method, params: sent.append((method, params)), run or Run())
        self.assertEqual([method for method, _ in sent[:-1]], ['graphics.progress'] * (len(sent) - 1))
        self.assertEqual((sent[-1][0], sent[-1][1]['operation']), ('graphics.operation', 'setup'))
        self.lines = [params['line'] for _, params in sent[:-1]]
        return sent[-1][1]

    def npm(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def left(self):
        return sorted(path.name for path in self.root.iterdir() if 'Graphics' in path.name)

    def test_the_starter_becomes_a_linked_project_of_its_own_video(self):
        done = self.set_up()
        folder = self.target / 'videos/my-video-1'
        self.assertEqual((done['ok'], done['folder']), (True, str(folder)), done)
        self.assertEqual(self.npm(), ['ci --no-audit --no-fund', 'run browser'])
        self.assertIn('Getting Headless Shell - 1 Mb/2 Mb', self.lines)
        self.assertEqual((folder / 'script.md').read_text(), '# Hook\nHello.')
        self.assertEqual(self.left(), [self.target.name])
        adapter = RemotionAdapter(folder)
        self.assertEqual((adapter.check().state, adapter.check().slug), ('this', 'my-video-1'))
        adapter.prepare_render(True)
        self.assertTrue(adapter.frozen and adapter.drafts)

    def test_a_second_press_links_the_finished_project_and_changes_nothing(self):
        self.set_up()
        theme = self.target / 'motion-graphics/src/theme.ts'
        theme.write_text('mine')
        again = self.set_up()
        self.assertEqual((again['ok'], theme.read_text(), len(self.npm())), (True, 'mine', 2))

    def test_an_existing_folder_is_never_touched(self):
        self.target.mkdir()
        (self.target / 'note.txt').write_text('mine')
        done = self.set_up()
        self.assertEqual((done['ok'], self.npm()), (False, []))
        self.assertIn('already exists next to this project', done['message'])
        self.assertEqual([path.name for path in self.target.iterdir()], ['note.txt'])

    def test_a_setup_deletes_only_its_own_copy(self):
        other = self.root / f'.{self.target.name}.setup'
        other.mkdir()
        (other / 'note.txt').write_text('mine')
        self.assertTrue(self.set_up()['ok'])
        with patch.dict(os.environ, {'FAKE_FAIL': 'ci'}):
            shutil.rmtree(self.target)
            self.assertFalse(self.set_up()['ok'])
        self.assertEqual((other / 'note.txt').read_text(), 'mine')
        self.assertEqual(self.left(), [other.name])

    def test_a_working_link_or_a_missing_folder_is_refused(self):
        self.set_up()
        linked = str(self.target / 'videos/my-video-1')
        self.project = self.root / 'Other.thegraycut'
        self.assertIn('already linked', self.set_up(linked)['message'])
        self.assertIn('Connect its drive', self.set_up(str(self.root / 'gone'))['message'])
        self.assertEqual(self.left(), [self.target.name])

    def test_a_plain_linked_folder_keeps_its_script_and_dictionary(self):
        plain = self.root / 'plain'
        plain.mkdir()
        (plain / 'script.md').write_text('newer')
        (plain / 'transcription-dictionary.txt').write_text('Gray Cut')
        folder = Path(self.set_up(str(plain))['folder'])
        self.assertEqual([(folder / name).read_text() for name in graphics_setup.FOLDER_FILES], ['newer', 'Gray Cut'])

    def test_a_script_replaced_after_the_cut_is_the_one_copied(self):
        (self.project / 'section-script.json').write_text(json.dumps(document('new.md', '# Hook\nHello again.\n')))
        self.assertEqual((Path(self.set_up()['folder']) / 'script.md').read_text(), '# Hook\nHello again.\n')
        self.project = self.root / 'Linked.thegraycut'
        shutil.copytree(self.root / 'My Video №1.thegraycut', self.project)
        plain = self.root / 'plain'
        plain.mkdir()
        (plain / 'script.md').write_text('from the folder')
        self.assertEqual((Path(self.set_up(str(plain))['folder']) / 'script.md').read_text(), 'from the folder')

    def test_a_failed_step_says_why_leaves_nothing_and_can_be_tried_again(self):
        for step, message in (('ci', 'The packages could not be installed.'), ('browser', 'could not be downloaded.')):
            with self.subTest(step), patch.dict(os.environ, {'FAKE_FAIL': step}):
                done = self.set_up()
                self.assertFalse(done['ok'])
                self.assertIn(message, done['message'])
                self.assertIn('Check the internet connection', done['message'])
                self.assertTrue(done['message'].endswith('npm error code ENOTFOUND'), done['message'])
                self.assertEqual(self.left(), [])
        self.assertTrue(self.set_up()['ok'])

    def test_a_stopped_setup_leaves_nothing(self):
        run = Run()
        run.stopping = True
        self.assertEqual(self.set_up(run=run), {'operation': 'setup', 'ok': False, 'message': 'The setup was stopped.'})
        self.assertEqual(self.left(), [])

    def test_names_that_remotion_cannot_open_are_changed_or_refused(self):
        self.project = self.root / 'Ready? Part 2: go!.thegraycut'
        self.project.mkdir()
        self.assertEqual(self.set_up()['folder'], str(self.root / 'Ready_ Part 2_ go_ Graphics/videos/ready-part-2-go'))
        self.project = self.root / 'Wow!' / 'One.thegraycut'
        self.project.mkdir(parents=True)
        self.assertIn('cannot work in a folder with “!” in its name', self.set_up()['message'])
        self.assertEqual([path.name for path in self.project.parent.iterdir()], ['One.thegraycut'])

    def test_stopping_a_program_that_just_ended_is_not_an_error(self):
        ended = subprocess.Popen(['/usr/bin/true'], start_new_session=True)
        self.addCleanup(ended.wait)
        until(self, lambda: 'Z' in subprocess.run(['ps', '-o', 'stat=', '-p', str(ended.pid)], capture_output=True, text=True).stdout)
        stop_group(ended)

    def test_missing_or_old_node_says_how_to_get_it(self):
        with patch.dict(os.environ, {'FAKE_NODE': 'v18.20.1'}):
            old = self.set_up()['message']
        self.assertIn('Node.js v18.20.1', old)
        self.assertIn('need version 22 or newer', old)
        for tool in ('npm', 'node'):
            (self.root / 'bin' / tool).unlink()
            missing = self.set_up()['message']
            self.assertTrue(missing.startswith(f'{tool} was not found. Install Node.js from nodejs.org'), missing)
        self.assertEqual(self.left(), [])

    def test_tools_outside_the_short_path_come_from_the_login_shell(self):
        shell = self.root / 'shell'
        shell.write_text(f"#!/bin/sh\nprintf 'GRAYCUT_PATH={self.root / 'bin'}'\n")
        shell.chmod(0o755)
        from graycut.ai_provider import adopt_login_shell_path
        adopt_login_shell_path.cache_clear()
        self.addCleanup(adopt_login_shell_path.cache_clear)
        with patch.dict(os.environ, {'PATH': '/usr/bin:/bin', 'SHELL': str(shell)}):
            self.assertEqual(node_tools()[:2], (str(self.root / 'bin/node'), str(self.root / 'bin/npm')))

    def test_the_server_runs_one_setup_at_a_time_and_reports_it(self):
        with aligned_server() as server:
            self.assertEqual(server.m_graphics_setup({}), {'started': True})
            done = until(self, lambda: notes(server, 'graphics.operation'))[0]
            project = Path(server._session.project)
            self.assertEqual(done['folder'], str(project.parent / 'project Graphics/videos/project'))
            until(self, lambda: not server._setup[1].is_alive())
            self.assertEqual(server.m_graphics_setup({}), {'started': True})

    def test_a_sequence_switch_keeps_the_setup_and_leaving_the_project_stops_it(self):
        with aligned_server() as server, patch.dict(os.environ, {'FAKE_SLOW': '1'}):
            server.m_graphics_setup({})
            run, thread = server._setup
            until(self, lambda: run.proc is not None)
            server._close_graphics()
            self.assertEqual((run.stopping, thread.is_alive()), (False, True))
            server._stop_setup()
            self.assertEqual((thread.is_alive(), notes(server, 'graphics.operation')[0]['message']), (False, 'The setup was stopped.'))
            self.assertEqual([path.name for path in Path(server._session.project).parent.iterdir() if 'Graphics' in path.name], [])


class StarterScriptTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp(prefix='graphics-starter-')).resolve()
        self.addCleanup(shutil.rmtree, self.repo, True)
        shutil.copytree(graphics_setup.starter(), self.repo, ignore=graphics_setup.LEFT_OUT, dirs_exist_ok=True)
        timing = self.repo / 'motion-graphics/src/videos/current-video/timing.ts'
        timing.write_text(timing.read_text().replace('VIDEO_SLUG = ""', 'VIDEO_SLUG = "demo"'))
        self.scenes = self.repo / 'motion-graphics/src/videos/current-video/compositions'
        self.folder = self.repo / 'videos/demo'
        self.folder.mkdir(parents=True)
        self.adapter = RemotionAdapter(self.folder)

    def brief(self, *scenes, **more):
        path = self.folder / 'motion-graphics-brief.json'
        path.write_text(json.dumps({'version': 1, 'plan': 'used', 'timing': 'recorded', 'scenes': scenes, 'not_found': [],
                                    'split': [], 'words': WORDS, **more}))
        return path

    def write(self, section, name, text=None):
        path = self.scenes / section / f'{name}.tsx'
        path.parent.mkdir(exist_ok=True)
        path.write_text(text or scene(name))

    def script(self, name, *args):
        return subprocess.run([sys.executable, str(self.repo / 'motion-graphics/scripts' / name), *args],
                              capture_output=True, text=True)

    def test_scene_times_follow_the_words_and_close_short_gaps(self):
        brief = self.brief(planned('SceneA', 'Hook', [0, 1]), planned('SceneB', 'Hook', [2, 3]), planned('SceneC', 'Demo', [4, 5]))
        self.assertEqual(self.adapter.timed(brief), {
            'Hook': [{'id': 'SceneA', 'in': '0:00.000', 'out': '0:01.200'}, {'id': 'SceneB', 'in': '0:01.200', 'out': '0:02.350'}],
            'Demo': [{'id': 'SceneC', 'in': '0:05.000', 'out': '0:06.350'}]})

    def test_building_recording_and_changing_a_scene(self):
        brief = self.brief(planned('SceneA', 'Hook', [0, 1]), planned('SceneB', '2Demo', [4, 5]))
        self.assertEqual(self.adapter.work_list().lines, ['build: Hook/SceneA, 2Demo/SceneB'])
        self.assertEqual(self.adapter.unbuilt(brief), ['Hook/SceneA', '2Demo/SceneB'])
        self.write('Hook', 'SceneA')
        self.write('2Demo', 'SceneB', scene('SceneB', 'OverlayPlate'))
        self.assertEqual(self.adapter.work_list().lines, ['check, no record: Hook/SceneA, 2Demo/SceneB'])
        self.assertEqual(self.script('scene-record.py', '--built', 'SceneA', 'SceneB').returncode, 0)
        self.assertEqual(self.adapter.work_list().lines, ['nothing to do: every planned scene is built and recorded'])
        self.assertEqual(self.adapter.unbuilt(brief), [])
        facts = self.adapter.tree_facts(self.repo).scenes
        self.assertEqual([facts[id].overlay for id in ('Hook__SceneA', '2Demo__SceneB')], [False, True])
        self.brief(planned('SceneA', 'Hook', [0, 1], idea='Another card'), planned('SceneB', '2Demo', [4, 5]))
        self.assertEqual(self.adapter.work_list().lines, ['build again: Hook/SceneA'])
        self.brief(planned('SceneB', '2Demo', [4, 5]), not_found=['SceneA'])
        self.assertEqual(self.adapter.work_list().lines, ['not found in the cut, the owner decides: Hook/SceneA'])
        self.brief(planned('SceneB', '2Demo', [4, 5]))
        self.assertEqual(self.adapter.work_list().lines, ['delete: Hook/SceneA'])
        (self.scenes / 'Hook/SceneA.tsx').unlink()
        self.assertEqual(self.script('scene-record.py', '--built').returncode, 0)
        self.assertNotIn('Hook', (self.scenes.parent / 'CurrentVideo.tsx').read_text())
        self.assertFalse((self.scenes / 'Hook/index.tsx').exists())

    def test_a_render_stops_when_the_scenes_do_not_match_the_plan(self):
        plan = str(self.brief(planned('SceneA', 'Hook', [0, 1])))
        out = self.repo / 'clone/motion-graphics'
        args = ('demo', '--srt', 'words.srt', '--plan', plan, '--complete', '--out-root', str(out))
        refused = self.script('scene-timing.py', *args)
        self.assertEqual((refused.returncode, refused.stderr.strip()), (1, 'Hook/SceneA: not built yet; build it first'))
        target = out / 'src/videos/current-video/compositions/Hook/SceneA.tsx'
        target.parent.mkdir(parents=True)
        target.write_text(scene('SceneA'))
        self.assertEqual(self.script('scene-timing.py', *args).returncode, 0)
        self.assertEqual(json.loads((target.parents[1] / '_shared/words.json').read_text()), WORDS)
        self.assertEqual(json.loads((self.scenes / '_shared/scene-timing.json').read_text()), {})

    def test_the_npm_scripts_run_a_python_whose_path_has_spaces(self):
        self.brief(planned('SceneA', 'Hook', [0, 1]))
        python = self.repo / 'The App.app/python3'
        python.parent.mkdir()
        python.symlink_to(sys.executable)
        scripts = json.loads((self.repo / 'motion-graphics/package.json').read_text())['scripts']
        for name, said in (('scene:list', 'build: Hook/SceneA'), ('scene:timing', 'Hook: from 0:00.000 to 0:01.350, scenes: 1')):
            done = subprocess.run(['sh', '-c', scripts[name]], cwd=self.repo / 'motion-graphics', capture_output=True, text=True,
                                  env={**os.environ, 'GRAYCUT_PYTHON': str(python)})
            self.assertEqual((done.returncode, done.stdout.strip()), (0, said), done.stderr)

    def test_another_video_and_a_missing_plan_are_named(self):
        self.assertIn('no brief: motion-graphics-brief.json', self.adapter.work_list().stop)
        self.brief(plan='none')
        self.assertIn('plan coverage again', self.adapter.work_list().stop)
        self.assertIn('belongs to the video demo', self.script('scene-record.py', 'other').stderr)

    def test_the_starter_offers_its_looks_and_a_copied_file_is_a_new_choice(self):
        self.assertEqual(self.adapter.looks(), {'looks': ['night', 'paper', 'pop'], 'look': 'night'})
        looks = self.repo / 'motion-graphics/src/looks'
        shutil.copyfile(looks / 'paper.ts', looks / 'my-look.ts')
        self.adapter.pick_look('my-look')
        self.assertEqual(self.adapter.looks(), {'looks': ['my-look', 'night', 'paper', 'pop'], 'look': 'my-look'})
        picked = looks.parent / 'look.ts'
        picked.write_text("// from \"./looks/night\"\nexport { look } from './looks/paper';\n")
        self.assertEqual(self.adapter.looks()['look'], 'paper')
        self.adapter.pick_look('pop')
        self.assertEqual(picked.read_text(), '// from "./looks/night"\nexport { look } from "./looks/pop";\n')
        (self.repo / 'videos/other').mkdir()
        self.assertEqual(RemotionAdapter(self.repo / 'videos/other').looks(), {})
        timing = self.repo / 'motion-graphics/src/videos/current-video/timing.ts'
        timing.write_text(timing.read_text().replace(f'"{self.adapter.folder.name}"', '""'))
        self.assertEqual(RemotionAdapter(self.repo / 'videos/other').looks()['look'], 'pop')

    def test_the_look_check_lists_fixed_colors_and_fonts(self):
        script = json.loads((self.repo / 'motion-graphics/package.json').read_text())['scripts']['check:look']

        def listed():
            done = subprocess.run(['sh', '-c', script], cwd=self.repo / 'motion-graphics', capture_output=True, text=True)
            self.assertEqual((bool(done.stdout), done.stderr), (bool(done.returncode), ''))
            return done.stdout.splitlines()

        self.write('Hook', 'SceneA', scene('SceneA').replace(
            'title="Hi"', 'title="Take the red pill" style={{ color: theme.color.text, fontFamily: theme.font.family }}'))
        self.assertEqual(listed(), [])
        for fixed in ('color: on ? "#fff" : theme.color.muted', 'color: "white"', 'border: `${u(5)} solid #ccc`', 'fontFamily: "Inter"',
                      'font: "800 40px Georgia"', 'filter: "drop-shadow(0 4px 12px black)"', 'background: "oklch(0.7 0.1 200)"'):
            with self.subTest(fixed):
                self.write('Hook', 'SceneA', scene('SceneA').replace('title="Hi"', f'title="Hi" style={{{{ {fixed} }}}}'))
                self.assertEqual(len(listed()), 1)
        self.write('Hook', 'SceneA')
        (self.repo / 'motion-graphics/src/scenes/palette.ts').write_text('export const INK = "#1d1a1633";\n')
        self.assertEqual(listed(), ['src/scenes/palette.ts:1:export const INK = "#1d1a1633";'])

    def test_the_starter_has_one_place_for_looks_and_no_private_files(self):
        source = graphics_setup.starter()
        tracked = subprocess.run(['git', 'ls-files', '-co', '--exclude-standard', '.'], cwd=source, capture_output=True, text=True,
                                 check=True).stdout.split()
        self.assertEqual({Path(name).suffix for name in tracked}, {'', '.json', '.md', '.py', '.ts', '.tsx'})
        for name in tracked:
            if name.endswith(('.ts', '.tsx')) and '/looks/' not in name:
                self.assertNotRegex((source / name).read_text(), r'#[0-9a-fA-F]{6}', name)


if __name__ == '__main__':
    unittest.main()
