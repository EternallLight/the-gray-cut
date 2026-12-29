import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from graycut.cli import main

DEFAULT = '<!-- Clip times without a file name are from "studio.mp4". -->\n'
HOOK, BILL = 'section:0', 'section:1'
SKIPPED = ('unchecked: studio.mp4 | Clip notes that name no file mark single paragraphs, the outside check skips them')


def script(hook='', bill='', head=DEFAULT):
    return f'{head}# Hook\n\n{hook}\nOpen the page.\n\n# Bill\n\n{bill}\nHere is the price.\n'


def shot(clip_id, lo, hi, section=BILL, asset='studio', **more):
    return {'clip_id': clip_id, 'asset_id': asset, 'source_in_s': lo, 'source_out_s': hi, 'owner_section_id': section,
            'kind': 'screencast', 'visible': True, 'opacity': 1.0, **more}


def entries(*names):
    return json.dumps({'entries': [{'id': name, 'role': 'screencast', 'asset': {'filename': f'{name}.mp4', 'duration_s': 90}}
                                   for name in names]})


def fill(*clips, sections=(HOOK, BILL)):
    return {'kind': 'broll_replace', 'section_ids': list(sections), 'clips': list(clips)}


def edit(action, **step):
    return {'kind': 'timeline_edit', 'action': action, **step}


class ClipNotesTest(unittest.TestCase):
    def run_check(self, text, *ops, retold=None, cursor=None, media=('studio', 'pricing'), added=()):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'script.md').write_text(text)
            if retold:
                (root / 'script.retold.md').write_text(retold)
            (root / 'project.json').write_text(json.dumps({'script': 'script.md', 'retell': bool(retold)}))
            (root / 'media.json').write_text(entries(*media))
            if added:
                (root / 'bin.json').write_text(entries(*media, *added))
            (root / 'edits.json').write_text(json.dumps({
                'ops': [{'id': index, **op} for index, op in enumerate(ops, 1)],
                'cursor': len(ops) if cursor is None else cursor}))
            before = {path.name: path.read_bytes() for path in root.iterdir()}
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(['check-clip-notes', '--project', directory])
            self.assertEqual({path.name: path.read_bytes() for path in root.iterdir()}, before)
            self.err = err.getvalue()
            return code, out.getvalue().splitlines()

    def test_reports_banned_and_outside_seconds(self):
        text = script(bill='<!-- Clip: "pricing.mp4", 0:11-0:26, muted. Do not use 0:00-0:10 or 0:26-1:00, old price. -->\n'
                           '<!-- Clip: the same pricing recording, 1:00–1:02 -->')
        code, lines = self.run_check(text, fill(shot('a', 6.3, 9.9, asset='pricing'), shot('b', 52.5, 62.8, asset='pricing'),
                                                shot('c', 1, 3), shot('d', 11, 26.03, asset='pricing')))
        allowed = 'outside "Clip: 0:11-0:26, 1:00-1:02"'
        self.assertEqual(lines, [
            'clash: script.md:9 | Bill | pricing.mp4 | uses 0:06.3-0:09.9 | inside "Do not use 0:00-0:10"',
            f'clash: script.md:9,10 | Bill | pricing.mp4 | uses 0:06.3-0:09.9 | {allowed}',
            'clash: script.md:9 | Bill | pricing.mp4 | uses 0:52.5-1:02.8 | 0:52.5-1:00.0 | inside "Do not use 0:26-1:00"',
            f'clash: script.md:9,10 | Bill | pricing.mp4 | uses 0:52.5-1:02.8 | 0:52.5-1:00.0 | {allowed}',
            f'clash: script.md:9,10 | Bill | pricing.mp4 | uses 0:52.5-1:02.8 | 1:02.0-1:02.8 | {allowed}',
            '5 clashes, 0 unparsed notes, 0 unchecked'])
        self.assertEqual(code, 1)

    def test_clip_note_without_a_file_name_allows_everything_else(self):
        text = script(hook='<!-- Zoom: 2x -->', bill='<!-- Clip: 5:46-7:36, now sped up, note this, then 7:46-7:56 "Yes, not bad" -->\n'
                                                     '<!-- Clip: "pricing.mp4", 0:11-0:26 -->')
        code, lines = self.run_check(text, fill(shot('a', 1, 3), shot('b', 12, 20, asset='pricing'),
                                                shot('c', 1, 3, HOOK, asset='pricing')))
        self.assertEqual((code, lines), (0, [SKIPPED, '0 clashes, 0 unparsed notes, 1 unchecked']))

    def test_clip_note_without_a_file_name_widens_a_named_one(self):
        text = script(bill='<!-- Clip: "studio.mp4", 0:20-0:30 -->\n<!-- Clip: 0:40-0:50 -->')
        code, lines = self.run_check(text, fill(shot('a', 41, 49), shot('b', 1, 3)))
        self.assertEqual((code, lines), (1, [
            'clash: script.md:9,10 | Bill | studio.mp4 | uses 0:01.0-0:03.0 | outside "Clip: 0:20-0:30, 0:40-0:50"',
            SKIPPED, '1 clashes, 0 unparsed notes, 1 unchecked']))

    def test_ban_fires_in_every_section(self):
        text = script(hook='<!-- Clip: 0:20-0:30. Do not use 0:00-0:10. -->', bill='<!-- Clip: remake 0:44-0:56 -->')
        code, lines = self.run_check(text, fill(shot('a', 5, 15), shot('b', 1, 3, HOOK), shot('c', 1, 3, asset='pricing')))
        rule = 'inside "Do not use 0:00-0:10"'
        self.assertEqual(lines[:2] + lines[3:], [
            f'clash: script.md:4 | Bill | studio.mp4 | uses 0:05.0-0:15.0 | 0:05.0-0:10.0 | {rule}',
            f'clash: script.md:4 | Hook | studio.mp4 | uses 0:01.0-0:03.0 | {rule}',
            SKIPPED, '2 clashes, 1 unparsed notes, 1 unchecked'])
        self.assertEqual(code, 1)

    def test_ban_fires_on_hand_placed_clips(self):
        text = script(hook='<!-- Clip: "pricing.mp4", 0:20-0:30 -->', bill='<!-- Do not use 0:00-0:10 -->')
        place = {'action': 'place', 'policy': 'screencast', 'asset_id': 'studio'}
        steps = [{**place, 'source_in_s': 4, 'source_out_s': 5}, {**place, 'source_in_s': 40, 'source_out_s': 50},
                 {**place, 'source_in_s': 1, 'source_out_s': 2}, {**place, 'source_in_s': 2, 'source_out_s': 3},
                 {**place, 'asset_id': 'pricing', 'source_in_s': 1, 'source_out_s': 2}]
        code, lines = self.run_check(
            text, edit('batch', steps=steps), edit('place', **{key: place[key] for key in ('policy', 'asset_id')}),
            edit('audio_enabled', clip_id='audio:placed:1.0', enabled=True),
            edit('delete_clips', clip_ids=['audio:placed:1.2', 'placed:1.2']),
            edit('trim', clip_id='placed:1.3', source_in_s=60, source_out_s=70),
            edit('place', **{**{key: place[key] for key in ('policy', 'asset_id')}, 'source_in_s': 3, 'source_out_s': 6}),
            edit('delete', clip_id='placed:6'))
        rule = 'inside "Do not use 0:00-0:10"'
        self.assertEqual(lines, [
            f'clash: script.md:9 | placed by hand | studio.mp4 | uses 0:04.0-0:05.0 | {rule}',
            f'clash: script.md:9 | placed by hand | studio.mp4 | uses 0:00.0-1:30.0 | 0:00.0-0:10.0 | {rule}',
            'unchecked: placed by hand | studio.mp4 | 0:02.0-0:03.0 | changed later by trim in edit 5',
            'unchecked: placed by hand | pricing.mp4 | 0:01.0-0:02.0 | section unknown, Clip range not checked',
            '2 clashes, 0 unparsed notes, 2 unchecked'])
        self.assertEqual(code, 1)

    def test_checks_files_added_after_the_project_was_created(self):
        text = script(bill='<!-- Clip: "pricing.mp4", 0:11-0:26. Do not use 0:00-0:10. -->')
        code, lines = self.run_check(text, fill(shot('a', 2, 8, asset='pricing'), shot('b', 2, 8, asset='lost')),
                                     media=['studio'], added=['pricing'])
        self.assertEqual(lines, [
            'clash: script.md:9 | Bill | pricing.mp4 | uses 0:02.0-0:08.0 | inside "Do not use 0:00-0:10"',
            'clash: script.md:9 | Bill | pricing.mp4 | uses 0:02.0-0:08.0 | outside "Clip: 0:11-0:26"',
            'unchecked: Bill | lost | its file is not in this project',
            '2 clashes, 0 unparsed notes, 1 unchecked'])
        self.assertEqual(code, 1)

    def test_lower_case_ban_inside_a_clip_note(self):
        text = script(bill='<!-- Clip: "pricing.mp4", 0:11-0:26, muted, do not use 0:00-0:10. -->')
        code, lines = self.run_check(text, fill(shot('a', 2, 8, asset='pricing')))
        self.assertEqual(lines, [
            'clash: script.md:9 | Bill | pricing.mp4 | uses 0:02.0-0:08.0 | inside "Do not use 0:00-0:10"',
            'clash: script.md:9 | Bill | pricing.mp4 | uses 0:02.0-0:08.0 | outside "Clip: 0:11-0:26"',
            '2 clashes, 0 unparsed notes, 0 unchecked'])
        self.assertEqual(code, 1)

    def test_script_without_notes(self):
        self.assertEqual(self.run_check(script(hook='<!-- Zoom: 2x -->'), fill(shot('a', 1, 3))), (0, ['no notes found']))

    def test_unparsed_clip_note_turns_off_only_the_outside_check(self):
        text = script(bill='<!-- Clip: remake 0:44-0:56 -->\n<!-- Clip: "studio.mp4", 0:20-0:30 -->\n<!-- Do not use 0:00-0:10. -->')
        code, lines = self.run_check(text, fill(shot('a', 5, 15)))
        self.assertEqual(lines, [
            'clash: script.md:11 | Bill | studio.mp4 | uses 0:05.0-0:15.0 | 0:05.0-0:10.0 | inside "Do not use 0:00-0:10"',
            'unparsed: script.md:9 | Clip: remake 0:44-0:56 | the words before the time are not a quoted file name',
            'unchecked: Bill | an unparsed Clip note turns off the outside check for this section',
            '1 clashes, 1 unparsed notes, 1 unchecked'])
        self.assertEqual(code, 1)

    def test_notes_it_cannot_read_are_listed_with_a_reason(self):
        for note, head, reasons in (
                ('Clip: 0:01-0:02', '', ['no file named']),
                ('Clip: the same recording, 0:01-0:02', DEFAULT, ['no file named']),
                ('Clip: a few seconds of music', DEFAULT, ['no time range']),
                ('Clip: 0:09-0:02', DEFAULT, ['a time range ends before it starts']),
                ('Clip: "typo.mp4", 0:01-0:02', DEFAULT, ['"typo.mp4" is not in this project']),
                ('Clip: "pricing.mp4", 0:11-0:26. Not the banner at 0:00-0:10', DEFAULT, ['a later time range may be a ban']),
                ('Clip: 0:11-0:26, 0:30-0:40, but don’t show 0:50-0:55. Do not use 1:00-1:10', DEFAULT, ['a later time range may be a ban']),
                ('Do not use the first part, 0:01-0:02', DEFAULT, ['no time range right after "Do not use"']),
                ('Clip: remake 0:01-0:02. Do not use 0:03-0:04', DEFAULT,
                 ['the words before the time are not a quoted file name', 'the file of its Clip note is unknown'])):
            with self.subTest(note):
                code, lines = self.run_check(script(bill=f'<!-- {note} -->', head=head), fill(shot('a', 1, 9)))
                self.assertEqual([line.split(' | ')[-1] for line in lines if line.startswith('unparsed:')], reasons)
                self.assertEqual(code, 0)

    def test_later_edits_remove_change_or_hide_fill_clips(self):
        text = script(bill='<!-- Clip: "studio.mp4", 1:00-2:00 -->')
        names = ('gone', 'removed', 'rippled', 'hidden', 'zoomed', 'trimmed', 'halved', 'recut', 'widened', 'dropped', 'undone')
        ops = [fill(shot('old', 1, 3)), fill(*(shot(name, 1, 9) for name in names)),
               edit('batch', steps=[{'action': 'delete_clips', 'clip_ids': ['overlay:gone', 'audio:overlay:gone']},
                                    {'action': 'ripple_delete', 'clip_id': 'overlay:rippled', 'source_in_s': 1, 'source_out_s': 9},
                                    {'action': 'ripple_delete', 'clip_id': 'overlay:halved', 'source_in_s': 1, 'source_out_s': 4}]),
               {'kind': 'group', 'ops': [edit('batch', steps=[
                   {'action': 'clip_props', 'clip_id': 'overlay:hidden', 'visible': False}])]},
               {'kind': 'overlay_effect', 'clip_id': 'zoomed', 'effect_id': 'z', 'enabled': False},
               edit('trim', clip_id='overlay:trimmed', source_in_s=60, source_out_s=70),
               edit('batch', steps=[{'action': 'trim', 'clip_id': 'overlay:widened', 'source_in_s': 0, 'source_out_s': 9},
                                    {'action': 'ripple_delete', 'clip_id': 'overlay:widened', 'source_in_s': 1, 'source_out_s': 9},
                                    {'action': 'trim', 'clip_id': 'overlay:dropped', 'source_in_s': 0, 'source_out_s': 9},
                                    {'action': 'delete_clips', 'clip_ids': ['overlay:dropped']}]),
               {'kind': 'media_add', 'entries': [], 'remove_clip_ids': ['removed', 'recut'], 'clips': [shot('recut', 1, 5)]},
               edit('delete', clip_id='overlay:undone')]
        code, lines = self.run_check(text, *ops, cursor=len(ops) - 1)
        self.assertEqual(lines, [
            'clash: script.md:9 | Bill | studio.mp4 | uses 0:01.0-0:09.0 | outside "Clip: 1:00-2:00"',
            'clash: script.md:9 | Bill | studio.mp4 | uses 0:01.0-0:09.0 | outside "Clip: 1:00-2:00"',
            'clash: script.md:9 | Bill | studio.mp4 | uses 0:01.0-0:05.0 | outside "Clip: 1:00-2:00"',
            'unchecked: Bill | studio.mp4 | 0:01.0-0:09.0 | changed later by trim in edit 6',
            'unchecked: Bill | studio.mp4 | 0:01.0-0:09.0 | changed later by ripple_delete in edit 3.2',
            'unchecked: Bill | studio.mp4 | 0:01.0-0:09.0 | changed later by ripple_delete in edit 7.1',
            '3 clashes, 0 unparsed notes, 3 unchecked'])
        self.assertEqual(code, 1)

    def test_later_range_in_a_ban_is_listed(self):
        text = script(bill='<!-- Do not use 0:00-0:10; 0:20-0:30. -->')
        code, lines = self.run_check(text, fill(shot('a', 2, 8), shot('b', 22, 25)))
        self.assertEqual((code, lines), (1, [
            'clash: script.md:9 | Bill | studio.mp4 | uses 0:02.0-0:08.0 | inside "Do not use 0:00-0:10"',
            'unparsed: script.md:9 | Do not use 0:00-0:10; 0:20-0:30. | a later time range may be a ban too',
            '1 clashes, 1 unparsed notes, 0 unchecked']))

    def test_clips_that_may_still_show_are_not_dropped(self):
        code, lines = self.run_check(
            script(bill='<!-- Do not use 0:00-0:10. -->'), fill(shot('halved', 1, 9), shot('keyed', 1, 9, HOOK)),
            edit('split_clips', clip_ids=['overlay:halved'], at_frame=100),
            edit('clip_props', clip_id='overlay:halved', visible=False),
            edit('clip_opacity', clip_id='overlay:keyed', opacity=0),
            edit('clip_keyframes', clip_id='overlay:keyed', setting='opacity', keys=[[1, 0], [2, 1]]))
        self.assertEqual((code, lines), (1, [
            'clash: script.md:9 | Hook | studio.mp4 | uses 0:01.0-0:09.0 | inside "Do not use 0:00-0:10"',
            'unchecked: Bill | studio.mp4 | 0:01.0-0:09.0 | changed later by split_clips in edit 2',
            '1 clashes, 0 unparsed notes, 1 unchecked']))

    def test_opacity_keys_decide_whether_a_clip_shows(self):
        def keys(name, *points):
            return edit('clip_keyframes', clip_id=f'overlay:{name}', setting='opacity', keys=[list(point) for point in points])

        def dim(name):
            return edit('clip_opacity', clip_id=f'overlay:{name}', opacity=0)
        code, lines = self.run_check(
            script(bill='<!-- Do not use 0:00-0:10. -->'),
            fill(shot('zero', 1, 2), shot('cleared', 3, 4), shot('restored', 5, 6)),
            dim('zero'), keys('zero', (1, 0), (2, 0)),
            keys('cleared', (3, 1), (4, 1)), keys('cleared'), dim('cleared'),
            dim('restored'), keys('restored', (5, 1), (6, 0)), keys('restored'))
        self.assertEqual((code, lines), (1, [
            'clash: script.md:9 | Bill | studio.mp4 | uses 0:05.0-0:06.0 | inside "Do not use 0:00-0:10"',
            '1 clashes, 0 unparsed notes, 0 unchecked']))

    def test_copied_screencast_clips_are_listed(self):
        def paste(policy):
            return edit('paste_clips', start_frame=900, snapshot={'version': 1, 'clips': [
                {'id': 'audio:placed:1', 'kind': 'audio', 'policy': policy}, {'id': 'placed:1', 'kind': 'video', 'policy': policy}]})
        code, lines = self.run_check(
            script(bill='<!-- Do not use 0:00-0:10. -->'),
            edit('place', policy='screencast', asset_id='studio', source_in_s=2, source_out_s=8),
            edit('clone_clips', clip_ids=['placed:1', 'audio:placed:1'], delta_frames=900),
            edit('clone_clips', clip_ids=['segment:s1'], delta_frames=900),
            edit('delete_clips', clip_ids=['placed:1']), paste('screencast'), paste('source'))
        self.assertEqual((code, lines), (0, [
            'unchecked: edit 2 | it copied screencast clips, the copies are not checked',
            'unchecked: edit 5 | it copied screencast clips, the copies are not checked',
            '0 clashes, 0 unparsed notes, 2 unchecked']))

    def test_retold_cut_takes_notes_from_the_written_script(self):
        written = script(hook='<!-- Clip: "studio.mp4", 0:20-0:30 -->')
        code, lines = self.run_check(written, fill(shot('a', 1, 3, HOOK)), retold='# Hook\nI open it.\n\n# Bill\n')
        self.assertEqual((code, self.err), (1, ''))
        self.assertEqual(lines[0], 'clash: script.md:4 | Hook | studio.mp4 | uses 0:01.0-0:03.0 | outside "Clip: 0:20-0:30"')
        code, lines = self.run_check(written, fill(), retold='# Hook\n\nI open it.\n')
        self.assertEqual((code, lines), (2, []))
        self.assertIn('script.md and script.retold.md have different headings', self.err)

    def test_named_clip_note_outside_every_section_is_listed(self):
        text = '# Video\n\n<!-- Clip: "pricing.mp4", 0:11-0:26 -->\n\n## Plans\n\nHere is the price.\n'
        self.assertEqual(self.run_check(text, fill(shot('a', 40, 50, 'section:0/1', asset='pricing'))), (0, [
            'unchecked: script.md:3 | this Clip note is not under a section of the cut, Clip range not checked',
            '0 clashes, 0 unparsed notes, 1 unchecked']))

    def test_missing_project_is_a_plain_error(self):
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(err):
            self.assertEqual(main(['check-clip-notes', '--project', directory]), 2)
        self.assertEqual(len(err.getvalue().splitlines()), 1)


if __name__ == '__main__':
    unittest.main()
