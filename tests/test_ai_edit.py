import hashlib
import json
import tempfile
import time
import unittest
import wave
from pathlib import Path
from dataclasses import asdict, replace
from unittest.mock import patch

from graycut.ai_edit import EditRun
from graycut.cancel import Cancelled, CancelToken
from graycut.edits import EditHistory, HistoryError, load_history, save_history, snapshot_path
from graycut.feedback import listing, save_note
from graycut.models import Asset, SpokenToken
from graycut.references import capture
from graycut.source import save_generation
from graycut.store import atomic_write


class AIRunTests(unittest.TestCase):
    def test_validated_commit_failed_run_cancellation_and_stale_revision(self):
        with tempfile.TemporaryDirectory() as project:
            path = Path(project) / "audio.wav"
            with wave.open(str(path), "wb") as output:
                output.setnchannels(1)
                output.setsampwidth(2)
                output.setframerate(16000)
                output.writeframes(bytes(16000 * 2 * 3))
            asset = Asset("take", str(path), path.name, 3, "30/1", "30/1", 30, 64, 64,
                          16000, 1, hashlib.sha256(path.read_bytes()).hexdigest())
            words = {"take": [SpokenToken(0, "take", 0.5, 0.9, "Hello.", 0.9)]}
            generation = save_generation(project, [asset], words, {"take": [(0.5, 0.9)]}, "test", "test", [])
            save_history(project, EditHistory(revision=1, source_generation=generation), 0)

            def provider(name, prompt, tools, call, **kwargs):
                call("source_page", {"asset_id": "take", "page": 0})
                call("draft", {"intervals": [{"asset_id": "take", "start": 0, "end": 3,
                                              "reason": "Retain the complete sentence"}],
                               "corrections": [], "keep": [], "summary": "Retained the complete sentence"})
                call("validate", {})
                return {"model": "test", "text": "Complete", "effort": kwargs.get("effort")}

            run = EditRun(project, "Keep the complete sentence")
            self.assertFalse(run.validate()["valid"])
            with patch("graycut.ai_edit.run_provider", side_effect=provider):
                result = run.execute("test", effort="max")
            self.assertEqual(result["provider"]["effort"], "max")
            history = load_history(project)
            self.assertEqual(history.cursor, 1)
            self.assertEqual(result["revision"], history.revision)
            with patch("graycut.ai_edit.run_provider", side_effect=RuntimeError("provider disconnected")):
                with self.assertRaisesRegex(RuntimeError, "disconnected"):
                    EditRun(project, "Try again").execute("test")
            self.assertEqual(load_history(project), history)
            followup = EditRun(project, 'Preserve my manual edit')
            followup.pages.add(('take', 0))
            followup.current = [replace(followup.base[0], source_in_s=2, seg_id='last', markers=['reviewed']),
                                replace(followup.base[0], source_out_s=2, seg_id='first')]
            followup._stage({'intervals': [{'asset_id': s.asset_id, 'start': s.source_in_s, 'end': s.source_out_s,
                                           'seg_id': s.seg_id, 'reason': 'Preserve manual order'} for s in followup.current],
                             'corrections': [], 'keep': [], 'summary': 'Kept manual work'})
            self.assertEqual(followup.draft['segments'][0]['markers'], ['reviewed'])
            self.assertNotIn('reordered_sources', [e['kind'] for e in followup.validate()['errors']])
            followup.draft['segments'].reverse()
            self.assertIn('reordered_sources', [e['kind'] for e in followup.validate()['errors']])
            carried = EditRun(project, 'Carry verified handles')
            carried.pages.add(('take', 0))
            carried.current = [replace(carried.base[0], source_out_s=1, seg_id='head', quiet_out_s=1),
                               replace(carried.base[0], source_in_s=2, seg_id='tail', quiet_in_s=2)]
            carried._stage({'intervals': [{'asset_id': 'take', 'start': 0, 'end': 1, 'seg_id': 'head', 'reason': 'Keep'},
                                          {'asset_id': 'take', 'start': 2, 'end': 2.5, 'reason': 'Shorten the tail'}],
                            'corrections': [], 'keep': [], 'summary': 'Shortened the tail'})
            self.assertTrue(carried.validate()['valid'])
            self.assertEqual(carried.draft['segments'][1]['quiet_in_s'], 2)
            followup.current[0] = replace(followup.current[0], source_in_s=2.5)
            followup.current[1] = replace(followup.current[1], source_out_s=1)
            followup.draft['segments'] = [asdict(followup.current[0]),
                                          asdict(replace(followup.base[0], source_in_s=1.5,
                                                         source_out_s=2, seg_id='restored')),
                                          asdict(followup.current[1])]
            self.assertIn('reordered_sources', [e['kind'] for e in followup.validate()['errors']])
            followup.current = [replace(followup.base[0], seg_id='first'),
                                replace(followup.base[0], seg_id='repeated')]
            followup.draft['segments'] = [asdict(s) for s in followup.current]
            self.assertNotIn('repeated_speech', [e['kind'] for e in followup.validate()['errors']])
            followup.draft['segments'].append(asdict(replace(followup.base[0], seg_id='extra')))
            self.assertIn('repeated_speech', [e['kind'] for e in followup.validate()['errors']])
            followup.current = [replace(followup.base[0], source_out_s=0.3, seg_id='a'),
                                replace(followup.base[0], source_in_s=0.3, source_out_s=2, seg_id='b'),
                                replace(followup.base[0], source_in_s=2, seg_id='c')]
            followup.draft['segments'] = [asdict(followup.current[-1])]
            removed = next(e['ranges'] for e in followup.validate()['errors'] if e['kind'] == 'uninspected_removals')
            self.assertEqual([(r['start'], r['end']) for r in removed], [(0.9, 2)])
            followup.inspected = [{'asset_id': 'take', 'time': t, 'crop': None} for t in (0.9, 1.9)]
            self.assertNotIn('uninspected_removals', [e['kind'] for e in followup.validate()['errors']])
            def blocked_tool(*args, **kwargs):
                while True:
                    time.sleep(0.01)
                    kwargs['cancel'].check()

            with patch('graycut.ai_edit.run_provider', side_effect=blocked_tool):
                with self.assertRaisesRegex(TimeoutError, 'deadline'):
                    EditRun(project, 'Deadline').execute('test', timeout=0.05)
            self.assertEqual(load_history(project), history)
            token = CancelToken()

            def cancelled(*args, **kwargs):
                result = provider(*args, **kwargs)
                token.cancel()
                return result

            cancelled_run = EditRun(project, "Cancelled", token)
            with patch("graycut.ai_edit.run_provider", side_effect=cancelled):
                with self.assertRaises(Cancelled):
                    cancelled_run.execute("test")
            failure = json.loads((cancelled_run.directory / 'failure.json').read_text())
            self.assertEqual(failure['error_type'], 'Cancelled')
            self.assertEqual(failure['error'], 'Cancelled')
            self.assertEqual(load_history(project), history)

            def concurrent(*args, **kwargs):
                result = provider(*args, **kwargs)
                save_history(project, history.move(-1), history.revision)
                return result

            with patch("graycut.ai_edit.run_provider", side_effect=concurrent):
                with self.assertRaisesRegex(HistoryError, "changed"):
                    EditRun(project, "Stale run").execute("test")
            self.assertEqual(load_history(project).cursor, 0)
            undone = load_history(project)
            restored = undone.move(1)
            save_history(project, restored, undone.revision)
            manual = restored.append({'kind': 'split', 'seg_id': 'source:0', 'at_s': 1.5})
            save_history(project, manual, restored.revision)
            inspected = EditRun(project, 'Inspect my split')
            current = inspected.current
            note = save_note(project, manual, 'Keep this intentional split',
                             reference=capture(inspected.layout, dict(kind='cut', clip_id='segment:source:0', edge='out')))
            batch = EditRun(project, 'Apply feedback only')

            def feedback_provider(name, prompt, tools, call, **kwargs):
                call('source_page', {'asset_id': 'take', 'page': 0})
                call('draft', {'intervals': [{'asset_id': s.asset_id, 'start': s.source_in_s,
                                             'end': s.source_out_s, 'seg_id': s.seg_id, 'reason': 'Kept intentional split'}
                                            for s in batch.current],
                               'corrections': [], 'keep': [], 'summary': 'Preserved manual split',
                               'feedback_outcomes': [{'id': note['id'], 'version': note['version'],
                                                      'status': 'applied', 'reason': 'Kept intentional split'}]})
                call('validate', {})
                return {'model': 'test', 'text': 'Complete'}

            with patch('graycut.ai_edit.run_provider', side_effect=feedback_provider):
                batch.execute('test')
            completed = load_history(project)
            reopened = EditRun(project, 'Reopen')
            after = reopened.current
            geometry = lambda segments: [(s.seg_id, s.source_in_s, s.source_out_s) for s in segments]
            self.assertEqual(geometry(after), geometry(current))
            self.assertEqual(listing(project, completed, reopened.layout)[0]['outcome']['status'], 'applied')
            self.assertIsNone(listing(project, completed.move(-1), inspected.layout)[0]['outcome'])

            def validated_then(failure):
                def run(name, prompt, tools, call, **kwargs):
                    provider(name, prompt, tools, call, **kwargs)
                    call('draft', {'intervals': [{'asset_id': 'take', 'start': 0, 'end': 0.4, 'reason': 'Unchecked'}],
                                   'corrections': [], 'keep': [], 'summary': 'Unvalidated polish'})
                    call('validate', {})
                    failure(kwargs['cancel'])
                return run

            def disconnect(_):
                raise RuntimeError('provider disconnected')

            def keep_polishing(cancel):
                while True:
                    time.sleep(0.01)
                    cancel.check()

            def slow_shutdown(_):
                time.sleep(1.2)

            for failure, timeout in ((disconnect, 60), (keep_polishing, 1), (slow_shutdown, 1)):
                before = load_history(project)
                fallback = EditRun(project, 'Keep the last valid draft')
                with patch('graycut.ai_edit.run_provider', side_effect=validated_then(failure)):
                    result = fallback.execute('test', timeout=timeout)
                self.assertTrue(json.loads((fallback.directory / 'validation.json').read_text())['valid'])
                committed = load_history(project)
                self.assertEqual(committed.revision, result['revision'])
                self.assertGreater(committed.revision, before.revision)
                self.assertIn('last validated draft', result['summary'])
                self.assertEqual(committed.active[-1]['summary'], result['summary'])
                self.assertIn('Retained the complete sentence', result['summary'])
            stop = CancelToken()

            def user_stop(cancel):
                stop.cancel()
                time.sleep(1.2)
                cancel.check()

            with patch('graycut.ai_edit.run_provider', side_effect=validated_then(user_stop)):
                with self.assertRaises(Cancelled):
                    EditRun(project, 'Stop', stop).execute('test', timeout=1)
            self.assertEqual(load_history(project), committed)


class FeedbackRunTests(unittest.TestCase):
    def setUp(self):
        self.project = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(self.project) / "audio.wav"
        with wave.open(str(path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(16000)
            output.writeframes(bytes(16000 * 2 * 6))
        asset = Asset("take", str(path), path.name, 6, "30/1", "30/1", 30, 64, 64,
                      16000, 1, hashlib.sha256(path.read_bytes()).hexdigest())
        words = {"take": [SpokenToken(0, "take", 0.5, 0.9, "Hello.", 0.9)]}
        self.generation = save_generation(self.project, [asset], words, {"take": [(0.5, 0.9)]}, "test", "test", [])
        save_history(self.project, EditHistory(revision=1, source_generation=self.generation), 0)

    def apply(self, op):
        history = load_history(self.project)
        save_history(self.project, history.append(op), history.revision)

    def note(self, text, target, layout=None):
        layout = layout or EditRun(self.project, 'Look').layout
        return save_note(self.project, load_history(self.project), text, reference=capture(layout, target))

    def keep(self, run, outcomes):
        run.pages.add(('take', 0))
        return run._stage({'intervals': [{'asset_id': s.asset_id, 'start': s.source_in_s, 'end': s.source_out_s,
                                          'seg_id': s.seg_id, 'reason': 'Keep'} for s in run.current],
                           'corrections': [], 'keep': [], 'summary': 'Kept',
                           'feedback_outcomes': [{'id': n['id'], 'version': n['version'], 'status': status,
                                                  'reason': 'Checked'} for n, status in outcomes]})

    def test_the_run_gets_only_notes_on_talking_head_clips_with_the_clips_it_can_change(self):
        self.apply(dict(kind='timeline_edit', action='place', asset_id='take', track_id='v2', start_frame=0))
        layout = EditRun(self.project, 'Look').layout
        self.assertEqual([c['id'] for c in layout['clips']],
                         ['segment:source:0', 'audio:segment:source:0', 'placed:1', 'audio:placed:1'])
        head = self.note('Tighten the start', dict(kind='point', at=1.0), layout)
        mixed = self.note('Both of these', dict(kind='range', clip_ids=['segment:source:0', 'placed:1']), layout)
        self.note('The clip above', dict(kind='clip', clip_id='placed:1'), layout)
        self.note('The voice', dict(kind='clip', clip_id='audio:segment:source:0'), layout)
        lost = {'id': 'lost', 'version': 1, 'text': 'Old note', 'kind': 'point', 'revision': 1,
                'source_generation': self.generation, 'timeline_start': 62.0, 'timeline_end': None, 'dismissed': False,
                'anchors': [{'seg_id': 'source:0', 'asset_id': 'removed', 'start': 4.0, 'end': 4.0}]}
        path = Path(self.project) / 'ai' / 'feedback.json'
        path.write_text(json.dumps({'schema_version': 2, 'notes': [*json.loads(path.read_text())['notes'], lost]}))
        self.assertEqual([n['ai_edit'] for n in listing(self.project, load_history(self.project), layout)],
                         [True, True, False, False, True])
        run = EditRun(self.project, 'Apply feedback')
        sent = json.loads(run.call('source_overview', {})['content'][0]['text'])['feedback']
        self.assertEqual(sent, run.feedback)
        self.assertEqual(sent, json.loads((run.directory / 'capture.json').read_text())['feedback'])
        self.assertEqual(sent, [
            {'id': head['id'], 'version': 1, 'text': 'Tighten the start', 'kind': 'point', 'unresolved': None,
             'timeline_start': 1.0, 'timeline_end': 1.0,
             'targets': [{'seg_id': 'source:0', 'asset_id': 'take', 'start': 1.0, 'end': 1.0}]},
            {'id': mixed['id'], 'version': 1, 'text': 'Both of these', 'kind': 'range', 'unresolved': None,
             'timeline_start': 0.0, 'timeline_end': 6.0,
             'targets': [{'seg_id': 'source:0', 'asset_id': 'take', 'start': 0.0, 'end': 6.0}]},
            {'id': 'lost', 'version': 1, 'text': 'Old note', 'kind': 'point',
             'unresolved': 'This moment is no longer on the timeline. It was at 1:02.',
             'timeline_start': None, 'timeline_end': None, 'targets': []}])
        own = {s.seg_id for s in run.current}
        self.assertTrue(all(t['seg_id'] in own for n in sent for t in n['targets']))
        with self.assertRaisesRegex(ValueError, 'must remain unresolved'):
            self.keep(run, [(head, 'applied'), (mixed, 'skipped'), (lost, 'applied')])
        with self.assertRaisesRegex(ValueError, 'identify each captured note once'):
            self.keep(run, [(head, 'applied'), (mixed, 'skipped'), (lost, 'unresolved'),
                            (listing(self.project, run.history, layout)[2], 'skipped')])
        self.assertTrue(self.keep(run, [(head, 'applied'), (mixed, 'skipped'), (lost, 'unresolved')])['staged'])

    def test_a_note_made_before_a_run_renamed_its_clip_arrives_with_the_new_clip(self):
        note = self.note('Tighten the start', dict(kind='point', at=1.0))
        self.assertEqual(note['anchors'][0]['clip_id'], 'segment:source:0')

        earlier = EditRun(self.project, 'Earlier run')
        draft = {**earlier.draft, 'segments': [{**earlier.draft['segments'][0], 'seg_id': 'ai:earlier:0', 'source_out_s': 5.0}],
                 'feedback_outcomes': [{'id': note['id'], 'version': 1, 'status': 'skipped', 'reason': 'Left for later'}]}
        atomic_write(snapshot_path(self.project, earlier.run_id), draft)
        self.apply(draft)
        renamed = 'ai:earlier:0'
        save_note(self.project, load_history(self.project), 'Tighten the start', identity=note['id'])
        second = EditRun(self.project, 'Apply feedback')
        self.assertEqual([s.seg_id for s in second.current], [renamed])
        self.assertEqual(second.feedback, [
            {'id': note['id'], 'version': 2, 'text': 'Tighten the start', 'kind': 'point', 'unresolved': None,
             'timeline_start': 1.0, 'timeline_end': 1.0,
             'targets': [{'seg_id': renamed, 'asset_id': 'take', 'start': 1.0, 'end': 1.0}]}])
        self.assertIn("Each note's targets name the footage it points at now", self.instruction(second))

    def instruction(self, run):
        seen = []

        def provider(name, prompt, tools, call, **kwargs):
            seen.append(prompt)
            raise RuntimeError('stop here')

        with patch('graycut.ai_edit.run_provider', side_effect=provider), self.assertRaises(RuntimeError):
            run.execute('test')
        return seen[0]


class DraftSafetyTests(unittest.TestCase):
    def setUp(self):
        self.project = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(self.project) / "audio.wav"
        with wave.open(str(path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(16000)
            output.writeframes(bytes(159840 * 2))
        asset = Asset("take", str(path), path.name, 9.99, "30/1", "30/1", 30, 64, 64,
                      16000, 1, hashlib.sha256(path.read_bytes()).hexdigest())
        words = {"take": [SpokenToken(0, "take", 0.5, 0.9, " Hello.", 0.9)]}
        generation = save_generation(self.project, [asset], words, {"take": [(0.5, 0.9)]}, "test", "test", [])
        save_history(self.project, EditHistory(revision=1, source_generation=generation), 0)
        self.run = EditRun(self.project, "Edit")
        self.run.pages.add(("take", 0))

    def draft(self, start, end, keep=(), corrections=()):
        return {"intervals": [{"asset_id": "take", "start": start, "end": end, "reason": "Keep"}],
                "corrections": list(corrections), "summary": "Draft",
                "keep": [{"asset_id": "take", "start": a, "end": b, "reason": "Asked"} for a, b in keep]}

    def test_validate_requires_a_staged_draft(self):
        self.assertIn("no_staged_draft", [e["kind"] for e in self.run.validate()["errors"]])

    def test_failed_draft_after_a_validated_one_is_not_committed(self):
        def provider(name, prompt, tools, call, **kwargs):
            call("draft", self.draft(0, 9.99))
            self.assertTrue(json.loads(call("validate", {})["content"][0]["text"])["valid"])
            with self.assertRaises(ValueError):
                call("draft", self.draft(0, 20))
            self.assertFalse(json.loads(call("validate", {})["content"][0]["text"])["valid"])
            return {"model": "test", "text": "Applied the second draft"}

        history = load_history(self.project)
        with patch("graycut.ai_edit.run_provider", side_effect=provider):
            with self.assertRaisesRegex(ValueError, "without a validated draft"):
                self.run.execute("test")
        self.assertEqual(load_history(self.project), history)

    def test_keeps_snap_like_intervals(self):
        self.run._stage(self.draft(4.21, 9.87, keep=[(4.21, 9.87)]))
        self.run._stage(self.draft(0, 9.99, keep=[(0, 9.99)]))
        self.assertEqual(self.run.draft["constraints"][-1]["end"], 299 / 30)
        with self.assertRaisesRegex(ValueError, "finite"):
            self.run._stage(self.draft(0, 9.99, keep=[("1", 2)]))

    def test_words_are_sent_without_asr_spacing(self):
        self.assertEqual(self.run._call("source_page", {"asset_id": "take", "page": 0})["words"][0]["text"], "Hello.")
        self.assertEqual(self.run._call("boundary", {"asset_id": "take", "time": 1.0})["words"][0]["text"], "Hello.")
        correction = {"asset_id": "take", "word_lo": 0, "word_hi": 1, "original": "Hullo.",
                      "text": "Hello!", "reason": "Recognition"}
        with self.assertRaisesRegex(HistoryError, "expected 'Hello.'"):
            self.run._stage(self.draft(0, 9.99, corrections=[correction]))


if __name__ == "__main__":
    unittest.main()
