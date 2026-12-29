import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from graycut.broll_media import MediaEntry
from graycut.broll_sections import ScriptSection, intro_operation
from graycut.edits import EditContext, EditHistory, HistoryError, load_history, replay_edits, save_history
from graycut.edits import snapshot_path
from graycut.models import Asset, EditSegment, SpokenToken
from graycut.source import load_generation, save_generation
from graycut.edits import recover_history, recovery_options


class EditHistoryTests(unittest.TestCase):
    def test_malformed_feedback_outcomes_fail_even_in_undone_snapshots(self):
        valid = {'id': 'note', 'version': 1, 'status': 'applied', 'reason': 'Adjusted the cut'}
        with tempfile.TemporaryDirectory() as project:
            path = Path(project) / 'edits.json'
            for outcomes in ({}, [None], [{**valid, 'version': True}], [{**valid, 'status': 'done'}],
                             [{**valid, 'reason': ''}], [valid, valid]):
                path.write_text(json.dumps({'ops': [{'id': 1, 'kind': 'snapshot', 'feedback_outcomes': outcomes}],
                                            'cursor': 0, 'next_id': 2, 'revision': 2}))
                before = path.read_bytes()
                with self.assertRaisesRegex(HistoryError, '[Ff]eedback'):
                    load_history(project)
                self.assertEqual(path.read_bytes(), before)

    def test_corrupt_document_recovery_preserves_original_and_monotonic_ids(self):
        with tempfile.TemporaryDirectory() as project:
            save_history(project, EditHistory(), 0)
            first = EditHistory().append({"kind": "delete", "seg_id": "first"})
            save_history(project, first, 0)
            second = first.append({"kind": "delete", "seg_id": "second"})
            save_history(project, second, first.revision)
            path = Path(project) / "edits.json"
            damaged = b'\xffbroken'
            path.write_bytes(damaged)
            self.assertEqual(recovery_options(project)[0]["revision"], 1)
            recovered = recover_history(project, 1)
            self.assertEqual(recovered.active, first.active)
            self.assertEqual(load_history(project), recovered)
            self.assertGreater(recovered.revision, second.revision)
            self.assertGreaterEqual(recovered.next_id, second.next_id)
            preserved = list((Path(project) / "history").glob("damaged-*.json"))
            self.assertEqual(preserved[0].read_bytes(), damaged)

    def test_migration_undo_reopen_branch_and_failed_commit(self):
        with tempfile.TemporaryDirectory() as project:
            path = Path(project) / "edits.json"
            first = {"id": 4, "kind": "delete", "seg_id": "first"}
            path.write_text(json.dumps({"ops": [first], "next_id": 8}))
            history = load_history(project)
            self.assertEqual(history.cursor, 1)
            save_history(project, history, history.revision)
            second = history.append({"kind": "delete", "seg_id": "second"})
            save_history(project, second, history.revision)
            undone = second.move(-1)
            save_history(project, undone, second.revision)
            reopened = load_history(project)
            self.assertEqual(reopened.active, [first])
            self.assertTrue(reopened.status()["can_redo"])
            self.assertEqual(reopened.move(1).ops[-1]["id"], 8)
            branched = reopened.append({"kind": "delete", "seg_id": "third"})
            self.assertEqual(branched.ops[-1]["id"], 9)
            self.assertFalse(branched.status()["can_redo"])
            before = path.read_bytes()
            with patch("graycut.edits.atomic_write", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    save_history(project, branched, reopened.revision)
            self.assertEqual(path.read_bytes(), before)
            save_history(project, branched, reopened.revision)
            with self.assertRaisesRegex(HistoryError, "changed"):
                save_history(project, reopened.move(1), reopened.revision)
            self.assertEqual(load_history(project), branched)

    def test_a_stored_edit_changed_in_place_still_blocks_the_next_append(self):
        with tempfile.TemporaryDirectory() as project:
            first = EditHistory().append({"kind": "delete", "seg_id": "first"})
            save_history(project, first, 0)
            path = Path(project) / "edits.json"
            data = json.loads(path.read_text())
            data["ops"][0]["seg_id"] = "other"
            path.write_text(json.dumps(data))
            with self.assertRaisesRegex(HistoryError, "Existing history operations are immutable"):
                save_history(project, first.append({"kind": "delete", "seg_id": "second"}), first.revision)
            self.assertEqual(json.loads(path.read_text()), data)

    def test_a_save_loads_each_source_once_and_still_refuses_a_tampered_run(self):
        take = Asset('take', '/take.mov', 'take.mov', 20, '30/1', '30/1', 30, 160, 90, 48000, 2, 'a' * 64)
        with tempfile.TemporaryDirectory() as project:
            generation = save_generation(project, [take], {'take': [SpokenToken(0, 'take', 1.0, 1.5, 'Hello', 1)]},
                                         {'take': []}, 'local', None, [])
            snapshot = dict(kind='snapshot', run_id='run', source_generation=generation)
            run = snapshot_path(project, 'run')
            run.parent.mkdir(parents=True)
            run.write_text(json.dumps(snapshot))
            first = EditHistory(source_generation=generation).append(snapshot)
            save_history(project, first, 0)
            second = first.append({"kind": "delete", "seg_id": "second"})
            with patch("graycut.source.load_generation", wraps=load_generation) as loads, \
                 patch.object(Path, "read_text", autospec=True, side_effect=Path.read_text) as reads:
                save_history(project, second, first.revision)
            self.assertEqual(loads.call_count, 1)
            self.assertEqual(sum(call.args[0] == run for call in reads.call_args_list), 1)
            self.assertEqual(load_history(project), second)
            run.write_text(json.dumps({**snapshot, 'source_generation': 'f' * 64}))
            saved = (Path(project) / "edits.json").read_bytes()
            with self.assertRaisesRegex(HistoryError, "AI run artifact"):
                save_history(project, second.append({"kind": "delete", "seg_id": "third"}), second.revision)
            self.assertEqual((Path(project) / "edits.json").read_bytes(), saved)

    def test_missing_corrupt_and_unknown_history_are_never_empty(self):
        with tempfile.TemporaryDirectory() as project:
            save_history(project, EditHistory(), 0)
            path = Path(project) / "edits.json"
            path.unlink()
            with self.assertRaisesRegex(HistoryError, "missing"):
                load_history(project)
            for content in ["{", '{"schema_version": 999}',
                            '{"ops":[{"id":1,"kind":"future_operation"}]}']:
                path.write_text(content)
                with self.assertRaises(HistoryError):
                    load_history(project)
                self.assertEqual(path.read_text(), content)

    def test_one_undo_removes_a_place_insert_or_a_late_intro_and_everything_they_pushed(self):
        take = Asset('take', '/take.mov', 'take.mov', 20, '30/1', '30/1', 30, 160, 90, 48000, 2, 'a' * 64)
        intro = MediaEntry('intro', 'intro', replace(take, id='intro', path='/intro.mov', filename='intro.mov',
                                                     duration_s=5, is_external=True))
        segments = [EditSegment('take', i, i * 2, i * 2 + 2, 0, 0, 1, seg_id=str(i)) for i in range(3)]

        def timeline(history):
            state = replay_edits(segments, history.active, EditContext({}, {}, {'take': take}, initial_media={'intro': intro}))
            self.assertEqual([entry['status'] for entry in state.log], ['applied'] * len(history.active))
            return [(s.seg_id, s.timeline_start_frame) for s in state.segments], state.layout['clips']

        trimmed = EditHistory().append({'kind': 'timeline_edit', 'action': 'trim', 'clip_id': 'segment:2',
                                        'source_in_s': 4.0, 'source_out_s': 5.5})
        trimmed = trimmed.append({'kind': 'timeline_edit', 'action': 'place', 'asset_id': 'take', 'track_id': 'v2',
                                  'start_frame': 150, 'source_in_s': 0, 'source_out_s': 1})
        before = timeline(trimmed)
        late = intro_operation(intro, [ScriptSection('section:0', 'Hook', 0, [0, 1])], segments, trimmed.next_id)
        inserted = {'kind': 'timeline_edit', 'action': 'place', 'asset_id': 'take', 'track_id': 'v1',
                    'start_frame': 60, 'source_in_s': 0, 'source_out_s': 1, 'mode': 'insert'}
        for op, pushed in ((late, 150), (inserted, 30)):
            with self.subTest(op=op['kind']):
                done = trimmed.append(op)
                starts = {c['id']: c['start_frame'] for c in timeline(done)[1]}
                self.assertEqual((starts['segment:2'], starts['placed:2']), (120 + pushed, 150 + pushed))
                self.assertEqual(timeline(done.move(-1)), before)


if __name__ == "__main__":
    unittest.main()
