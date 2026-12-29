import json
import shutil
import unittest
from dataclasses import replace

from graycut.edits import save_history
from graycut.models import Asset, SpokenToken
from graycut.server import LOST_SCRIPT_WARNING, RpcError
from graycut.source import save_generation

from test_adding_takes import ProjectSteps


class OpenWithoutScriptTests(ProjectSteps, unittest.TestCase):
    def setUp(self):
        self.start(lambda: Asset('1', str((self.root / '1.mp4').resolve()), '1.mp4', 20, '30/1', '30/1', 30,
                                 1920, 1080, 48000, 1, 'b' * 64))
        (self.root / '1.mp4').write_bytes(b'take')
        self.open()
        self.open(takes=True)
        self.first_cut = self.project / 'broll' / 'first-cut.json'

    def build(self, script, *args, **kwargs):
        built = super().build(script, *args, **kwargs)
        if script is None:
            built[0].derived_script = ('Open settings.', {})
        return built

    def edit_once(self):
        self.server.m_edits_apply({'kind': 'mark', 'span_id': 0, 'mark': 'needs-review'})

    def reopen(self, **params):
        return self.server.m_project_open({'project': str(self.project), 'inputs': [str(self.root / '1.mp4')], **params})

    def files(self):
        return {str(path): path.stat().st_mtime_ns for path in self.project.rglob('*')}

    def test_scripted_cut_with_edits_refuses_to_open_without_its_script_and_writes_nothing(self):
        self.edit_once()
        before = self.files()
        with self.assertRaisesRegex(RpcError, '^This project was cut with a script, but it is opening without one'):
            self.reopen()
        self.assertEqual(self.files(), before)
        self.assertEqual(self.reopen(script=str(self.script))['edits'], 1)

    def test_scripted_cut_without_edits_opens_without_a_script(self):
        self.assertEqual(self.reopen()['edits'], 0)

    def test_scripted_cut_with_every_edit_undone_opens_without_a_script(self):
        self.edit_once()
        self.server._move_history(-1)
        self.assertEqual(self.reopen()['edits'], 0)

    def test_cut_opened_without_its_script_before_any_edit_still_opens_after_an_edit(self):
        self.reopen()
        self.server._align()
        self.edit_once()
        self.assertEqual(self.reopen()['edits'], 1)

    def test_cut_opened_without_its_script_still_opens_after_its_derived_script_is_deleted(self):
        self.reopen()
        self.server._align()
        self.edit_once()
        (self.project / 'script.auto.md').unlink()
        self.assertEqual(self.reopen()['edits'], 1)

    def test_cut_opened_without_its_script_still_opens_after_its_cache_is_cleared(self):
        self.reopen()
        self.server._align()
        self.edit_once()
        shutil.rmtree(self.project / 'cache')
        self.assertEqual(self.reopen()['edits'], 1)

    def test_cut_opened_again_without_its_script_warns_that_clips_can_sit_on_the_wrong_words(self):
        self.reopen()
        self.server._align()
        self.edit_once()
        self.assertEqual(self.reopen()['warnings'], [LOST_SCRIPT_WARNING])
        self.assertEqual(self.reopen(script=str(self.script))['warnings'], [])
        self.first_cut.write_text(json.dumps({**json.loads(self.first_cut.read_text()), 'script_sha256': None}))
        self.assertEqual(self.reopen()['warnings'], [])

    def test_scripted_cut_with_edits_opens_without_a_script_when_no_takes_are_opened(self):
        self.edit_once()
        self.assertEqual(self.reopen(inputs=[])['edits'], 1)

    def test_cut_built_without_a_script_opens_without_one(self):
        self.edit_once()
        self.first_cut.write_text(json.dumps({**json.loads(self.first_cut.read_text()), 'script_sha256': None}))
        self.assertEqual(self.reopen()['edits'], 1)
        self.first_cut.unlink()
        self.assertEqual(self.reopen()['edits'], 1)

    def test_cut_built_from_a_saved_transcript_opens_without_a_script(self):
        take, history = self.take(), self.server._session.history
        generation = save_generation(self.project, [take], {take.id: [SpokenToken(0, take.id, 1, 2, 'Open', 1)]},
                                     {take.id: [[1, 2]]}, 'local', None, [])
        started = replace(history, source_generation=generation, revision=history.revision + 1)
        save_history(self.project, started, history.revision)
        save_history(self.project, started.append({'kind': 'mark', 'span_id': 0, 'mark': 'needs-review'}),
                     started.revision)
        self.assertEqual(self.reopen()['edits'], 1)
        (self.project / 'script.auto.md').write_text('Open settings.')
        self.assertEqual(self.reopen()['warnings'], [])


if __name__ == '__main__':
    unittest.main()
