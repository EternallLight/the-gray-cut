import io
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from broll_fixtures import tiny_media
from graycut import chat, template
from graycut.sequences import MAIN, SIZE_RULE, TUTORIAL_RULE, load_sequences, save_sequences
from graycut.server import RpcError, Server

SIZES = {'big.mp4': (64, 36), 'small.mp4': (32, 18), 'phone.mp4': (36, 64), 'mid.mp4': (640, 360), 'huge.mp4': (7680, 4320)}
HD, UHD, SQUARE = (1920, 1080), (3840, 2160), (1080, 1080)


class StoredSizeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def start(self, blank=True):
        self.project = self.root / ('blank' if blank else 'tutorial')
        self.project.mkdir()
        (self.project / 'project.json').write_text('{}')
        if blank:
            shutil.copy(template.FOLDER / 'blank.json', self.project / template.FILE)
        self.role = {} if blank else {'role': 'screencast'}
        self.open()

    def open(self, sequence=MAIN, **options):
        self.server = Server(io.StringIO())
        self.server.m_project_open({'project': str(self.project), 'inputs': [], 'sequence': sequence, **options})
        self.server._align()

    def add(self, *names):
        for name in names:
            path = tiny_media(self.root, name, size='x'.join(map(str, SIZES[name])))
            self.server.m_media_add({'paths': [path], **self.role})

    def entry(self, name):
        return next(e for e in self.server._last.media.values() if e.asset.filename == name)

    def edit(self, **op):
        self.server.m_edits_apply({'kind': 'timeline_edit', **op})

    def place(self, name, track='v2', at=0):
        self.edit(action='place', asset_id=self.entry(name).asset.id, track_id=track, start_frame=at)
        return next(c['id'] for c in self.clips() if (c['track_id'], c['start_frame']) == (track, at))

    def hide(self, name):
        self.server.m_media_hide({'media_id': self.entry(name).id})

    def clips(self):
        return self.server._last.layout['clips']

    def label(self):
        row = self.server.m_sequences_list({})['sequences'][0]
        return row['width'], row['height']

    def exported(self, **options):
        out = self.root / 'out.xml'
        self.server.m_export({'out_xml': str(out), **options})
        size = ET.parse(out).getroot().find('sequence/media/video/format/samplecharacteristics')
        return int(size.findtext('width')), int(size.findtext('height'))

    def resize(self, size, **fields):
        return self.server.m_sequences_update({'id': self.server._sequence(), 'width': size[0], 'height': size[1], **fields})

    def sequence(self, size, name='Other'):
        made = self.server.m_sequences_create({'name': name, 'width': size[0], 'height': size[1]})['sequence']['id']
        self.server.m_sequences_open({'id': made})
        return made

    def row(self, sequence):
        return next(row for row in self.server.m_sequences_list({})['sequences'] if row['id'] == sequence)

    def copy(self, clip):
        return self.server.m_clipboard_copy({'clip_ids': [clip], 'expected_revision': self.server._session.history.revision})

    def positions(self):
        return [((c.get('motion') or {}).get('offset_x'), (c.get('motion') or {}).get('offset_y'), (c.get('keyframes') or {}).get('position'))
                for c in sorted(self.clips(), key=lambda c: c['start_frame']) if c['kind'] == 'video']

    def refusal(self, call, *args, **options):
        with self.assertRaises(RpcError) as refused:
            call(*args, **options)
        return refused.exception.message

    def assert_empty_size(self, size):
        shown = self.server.m_timeline_get({})['sequence_format']
        self.assertEqual(((shown['width'], shown['height']), self.label()), (size, size))

    def assert_size(self, name):
        shown = self.server.m_timeline_get({})['sequence_format']
        self.assertEqual({'player': (shown['width'], shown['height']), 'label': self.label(),
                          'premiere': self.exported(track_export=True), 'resolve': self.exported(resolve=True),
                          'chat': chat._size(self.server._last)},
                         dict.fromkeys(('player', 'label', 'premiere', 'resolve', 'chat'), SIZES.get(name, name)))

    def test_hiding_a_file_keeps_the_size_and_the_clips(self):
        for blank in (True, False):
            with self.subTest(blank=blank):
                self.start(blank)
                self.add('big.mp4', 'small.mp4')
                clip = self.place('big.mp4')
                self.place('small.mp4', at=90)
                self.edit(action='clip_motion', clip_id=clip, motion={'offset_x': 16.0, 'offset_y': 0.0, 'scale': .5})
                self.assert_size('big.mp4')
                before = self.clips()
                self.hide('big.mp4')
                self.assert_size('big.mp4')
                self.open()
                self.assert_size('big.mp4')
                self.add('phone.mp4')
                self.add('big.mp4')
                self.open()
                self.assert_size('big.mp4')
                self.assertEqual(self.clips(), before)

    def test_the_first_clip_on_the_timeline_decides(self):
        self.start()
        self.add('small.mp4', 'phone.mp4', 'big.mp4')
        steps = [dict(action='place', asset_id=self.entry(name).asset.id, track_id=track, start_frame=at)
                 for name, track, at in (('phone.mp4', 'v2', 0), ('small.mp4', 'v1', 200), ('big.mp4', 'v1', 90))]
        self.edit(action='batch', steps=steps)
        self.assert_size('big.mp4')

    def test_undoing_the_first_clip_gives_the_size_back(self):
        self.start()
        self.add('small.mp4', 'phone.mp4')
        self.edit(action='add_track', track_kind='video', name='Extra')
        self.place('phone.mp4')
        self.assert_size('phone.mp4')
        self.server._move_history(-1)
        self.assertEqual(self.label(), SIZES['small.mp4'])
        self.server._move_history(1)
        self.assert_size('phone.mp4')
        self.server._move_history(-1)
        self.open()
        self.place('small.mp4')
        self.assert_size('small.mp4')

    def test_another_open_sequence_shows_the_size_of_the_first(self):
        self.start()
        self.add('small.mp4', 'phone.mp4')
        self.place('phone.mp4')
        other = self.server.m_sequences_create({'name': 'Other', 'width': 640, 'height': 360})['sequence']['id']
        self.server.m_sequences_open({'id': other})
        self.hide('phone.mp4')
        self.assertEqual(self.label(), SIZES['phone.mp4'])
        self.server.m_sequences_open({'id': MAIN})
        self.server._move_history(-1)
        self.server.m_sequences_open({'id': other})
        self.assertEqual(self.label(), SIZES['small.mp4'])

    def test_an_old_project_that_opens_on_another_sequence_keeps_its_size(self):
        self.start()
        self.add('small.mp4', 'big.mp4')
        self.place('small.mp4')
        other = self.server.m_sequences_create({'name': 'Other', 'width': 640, 'height': 360})['sequence']['id']
        entries = load_sequences(self.project)
        del entries[0]['size']
        save_sequences(self.project, entries)
        self.open(other)
        self.hide('small.mp4')
        self.assertEqual(self.label(), SIZES['small.mp4'])
        self.server.m_sequences_open({'id': MAIN})
        self.assert_size('small.mp4')

    def test_a_damaged_first_sequence_does_not_hide_the_others(self):
        self.start()
        self.add('small.mp4')
        self.place('small.mp4')
        other = self.server.m_sequences_create({'name': 'Other', 'width': 640, 'height': 360})['sequence']['id']
        (self.project / 'edits.json').write_text('{')
        for saved in (True, False):
            with self.subTest(saved=saved):
                if not saved:
                    entries = load_sequences(self.project)
                    del entries[0]['size']
                    save_sequences(self.project, entries)
                self.open(other)
                self.assertEqual([row['id'] for row in self.server.m_sequences_list({})['sequences']], [MAIN, other])

    def test_a_size_that_would_drop_an_old_edit_is_not_kept(self):
        self.start()
        self.add('small.mp4', 'big.mp4')
        clip = self.place('small.mp4')
        self.edit(action='clip_motion', clip_id=clip, motion={'offset_x': 8.0, 'offset_y': 0.0, 'scale': 6.0})
        before = self.clips()
        (self.project / 'sequences.json').unlink()
        self.hide('small.mp4')
        self.open()
        self.assertEqual((self.label(), self.clips()), (SIZES['big.mp4'], before))

    def test_a_new_size_keeps_every_clip_in_its_place_and_is_one_undo(self):
        for blank in (True, False):
            with self.subTest(blank=blank):
                self.start(blank)
                self.add('mid.mp4')
                self.resize(HD)
                corner, moving = self.place('mid.mp4'), self.place('mid.mp4', at=90)
                self.edit(action='clip_motion', clip_id=corner, motion={'offset_x': 481.0, 'offset_y': -271.0, 'scale': .5})
                self.edit(action='clip_keyframes', clip_id=moving, setting='position', keys=[[0.0, 0.0, 0.0], [.5, 333.0, 111.0]])
                hd = self.clips()
                self.resize(UHD)
                self.assert_size(UHD)
                self.assertEqual(self.positions(), [(962, -542, None), (None, None, [[0, 0, 0], [.5, 666, 222]])])
                uhd = self.clips()
                self.open()
                self.assert_size(UHD)
                self.assertEqual(self.clips(), uhd)
                self.server._move_history(-1)
                self.assert_size(HD)
                self.assertEqual(self.clips(), hd)
                self.open()
                self.assert_size(HD)
                self.server._move_history(1)
                self.assertEqual(self.clips(), uhd)
                self.resize(HD)
                self.assertEqual(self.clips(), hd)
                self.server._move_history(-1)
                self.edit(action='clip_motion', clip_id=corner, motion={'offset_x': 100.0, 'offset_y': 0.0, 'scale': 1.0})
                self.open()
                self.assert_size(UHD)
                self.assertEqual(self.positions()[0], (100, 0, None))

    def test_square_and_four_by_five_show_the_same_size_everywhere(self):
        self.start()
        self.add('big.mp4')
        clip = self.place('big.mp4')
        self.edit(action='clip_motion', clip_id=clip, motion={'offset_x': 32.0, 'offset_y': -18.0, 'scale': .5})
        for size in (SQUARE, (1080, 1350)):
            self.resize(size)
            self.assert_size(size)
            self.assertEqual(self.positions(), [(size[0] / 2, -size[1] / 2, None)])

    def test_a_clip_that_gets_too_large_is_named_and_nothing_changes(self):
        self.start()
        self.add('big.mp4')
        self.resize((640, 360))
        self.place('big.mp4')
        clip = self.place('big.mp4', at=375)
        self.edit(action='clip_motion', clip_id=clip, motion={'offset_x': 0.0, 'offset_y': 0.0, 'scale': 1.0})
        before, saved = self.clips(), (self.project / 'edits.json').read_bytes()
        self.assertEqual(self.refusal(self.resize, UHD, name='New name'),
                         '“big.mp4” at 0:12 is scaled too much for this size. Make it smaller first.')
        self.assert_size((640, 360))
        self.assertEqual((self.clips(), (self.project / 'edits.json').read_bytes(), self.row(MAIN)['name']), (before, saved, 'Main'))

    def test_a_size_picked_for_a_new_project_is_there_before_the_first_clip(self):
        for blank in (True, False):
            with self.subTest(blank=blank):
                self.start(blank)
                self.open(size={'width': 3840, 'height': 2160})
                self.assert_empty_size(UHD)
                self.add('small.mp4')
                self.place('small.mp4')
                self.assert_size(UHD)
                self.server._move_history(-1)
                self.assertFalse(self.server._session.history.status()['can_undo'])
                self.assert_empty_size(UHD)
                self.open(size={'width': 1920, 'height': 1080})
                self.assert_empty_size(UHD)

    def test_a_wrong_size_for_a_new_project_is_refused_before_anything_is_saved(self):
        for blank, size, text in ((True, (3840, 3840), SIZE_RULE), (False, (1921, 1080), SIZE_RULE), (False, SQUARE, TUTORIAL_RULE)):
            with self.subTest(blank=blank, size=size), tempfile.TemporaryDirectory() as folder:
                if blank:
                    shutil.copy(template.FOLDER / 'blank.json', Path(folder) / template.FILE)
                before = sorted(Path(folder).iterdir())
                said = self.refusal(Server(io.StringIO()).m_project_open,
                                    {'project': folder, 'inputs': [], 'size': {'width': size[0], 'height': size[1]}})
                self.assertEqual((said, sorted(Path(folder).iterdir())), (text, before))

    def test_undoing_a_size_picked_by_hand_lets_the_first_clip_decide_again(self):
        self.start()
        self.add('small.mp4')
        self.resize(SQUARE)
        self.place('small.mp4')
        self.assert_size(SQUARE)
        self.server._move_history(-1)
        self.server._move_history(-1)
        self.place('small.mp4')
        self.assert_size('small.mp4')

    def test_picking_the_shown_size_before_the_first_clip_keeps_it(self):
        for blank in (True, False):
            with self.subTest(blank=blank):
                self.start(blank)
                self.assert_empty_size(HD)
                self.resize(HD)
                self.assertTrue(self.server._session.history.status()['can_undo'])
                self.add('small.mp4')
                self.place('small.mp4')
                self.assert_size(HD)
                revision = self.server._session.history.revision
                self.resize(HD)
                self.assertEqual(self.server._session.history.revision, revision)

    def test_a_name_is_saved_with_a_shown_size_that_cannot_be_picked(self):
        for blank, name in ((True, 'big.mp4'), (True, 'huge.mp4'), (False, 'phone.mp4')):
            with self.subTest(blank=blank, name=name):
                self.root = Path(tempfile.mkdtemp(dir=self.root))
                self.start(blank)
                self.add(name)
                self.assert_empty_size(SIZES[name])
                revision = self.server._session.history.revision
                self.resize(SIZES[name], name='New name')
                self.assertEqual((self.row(MAIN)['name'], self.server._session.history.revision), ('New name', revision))
                self.assert_empty_size(SIZES[name])

    def test_a_first_clip_above_the_limit_gives_a_smaller_size_of_the_same_shape(self):
        self.start()
        self.add('huge.mp4')
        self.place('huge.mp4')
        self.assert_size(UHD)
        entries = load_sequences(self.project)
        del entries[0]['size']
        save_sequences(self.project, entries)
        self.open()
        self.assert_size('huge.mp4')

    def test_a_corner_clip_pasted_into_another_size_stays_in_the_corner(self):
        self.start()
        self.add('mid.mp4')
        self.sequence(UHD, '4K')
        clip = self.place('mid.mp4')
        self.edit(action='clip_motion', clip_id=clip, motion={'offset_x': 960.0, 'offset_y': -540.0, 'scale': .5})
        copied = self.copy(clip)
        for target, corner in ((HD, (480, -270, None)), (None, (160, -90, None))):
            with self.subTest(target=target):
                opened = self.sequence(target) if target else MAIN
                self.server.m_sequences_open({'id': opened})
                self.edit(action='paste_clips', snapshot=copied, start_frame=0)
                self.assertEqual(self.positions(), [corner])
                pasted = self.clips()
                self.server._move_history(-1)
                self.server._move_history(1)
                self.assertEqual(self.clips(), pasted)
                self.open(opened)
                self.assertEqual(self.clips(), pasted)
        self.assert_size('mid.mp4')

    def test_name_and_size_change_in_one_call(self):
        self.start()
        self.add('big.mp4')
        first = self.sequence(HD)
        reply = self.resize(SQUARE, name='  Square cut ')
        self.assertEqual((reply['timeline']['sequence_format'], reply['can_undo'], self.row(first)['name']),
                         ({'width': 1080, 'height': 1080, 'fps': 30}, True, 'Square cut'))
        self.sequence(UHD, 'Second')
        self.assertEqual((self.row(first)['width'], self.row(first)['height']), SQUARE)
        closed = {'id': first, 'width': 1920, 'height': 1080}
        self.assertEqual(self.refusal(self.server.m_sequences_update, closed), 'Open the sequence to change its size.')
        self.server.m_sequences_update({'id': first, 'name': 'Closed', 'width': 1080, 'height': 1080})
        self.assertEqual(self.row(first)['name'], 'Closed')
        self.server.m_sequences_open({'id': first})
        revision = self.server._session.history.revision
        self.resize(SQUARE, name='Again')
        self.assertEqual((self.server._session.history.revision, self.row(first)['name']), (revision, 'Again'))
        copied = self.server.m_sequences_duplicate({'id': first})['sequence']
        self.assertEqual((copied['width'], copied['height']), SQUARE)

    def test_a_size_sent_with_wrong_captions_changes_nothing(self):
        self.start()
        self.sequence(HD)
        revision = self.server._session.history.revision
        for captions in (None, {'on': True}, {'on': True, 'style': 'punch', 'more': 1}, {'on': 1, 'style': 'punch'}):
            with self.subTest(captions=captions):
                self.refusal(self.resize, SQUARE, captions=captions)
                self.assertEqual((self.server._session.history.revision, self.server._stored_size()), (revision, HD))

    def test_a_tall_tutorial_sequence_keeps_its_size(self):
        self.start(blank=False)
        tall = self.sequence((1080, 1920))
        self.assertEqual(self.refusal(self.resize, HD), 'Only the name can change in a tall tutorial sequence.')
        self.resize((1080, 1920), name='Short')
        self.assertEqual((self.row(tall)['name'], self.row(tall)['height']), ('Short', 1920))
        self.sequence(HD)
        self.assertEqual(self.refusal(self.resize, (1080, 1920)), TUTORIAL_RULE)

    def test_the_list_of_sizes_and_the_check_of_one_size(self):
        sizes = Server(io.StringIO()).m_sequences_sizes
        names = {kind: [(s['name'], s['width'], s['height']) for s in sizes({'talking_head': kind})['sizes']] for kind in (True, False)}
        self.assertEqual(names[True], [('1080p', 1920, 1080), ('4K', 3840, 2160)])
        self.assertEqual(names[False], [*names[True], ('Tall', 1080, 1920), ('Square', 1080, 1080), ('4:5', 1080, 1350)])
        self.assertEqual(SIZE_RULE, 'Use even numbers from 360 to 3840. One side must be 2160 or less.')
        for size, blank, tutorial in ((SQUARE, None, TUTORIAL_RULE), ((1440, 1080), None, TUTORIAL_RULE), ((3840, 3840), SIZE_RULE, SIZE_RULE),
                                      ((1921, 1080), SIZE_RULE, SIZE_RULE), ((358, 640), SIZE_RULE, SIZE_RULE), ((360, 3840), None, TUTORIAL_RULE),
                                      ((2160, 3840), None, TUTORIAL_RULE), ((3842, 1080), SIZE_RULE, SIZE_RULE), ((None, 1080), SIZE_RULE, SIZE_RULE),
                                      (UHD, None, None), ((640, 360), None, None)):
            with self.subTest(size=size):
                problems = [sizes({'talking_head': kind, 'width': size[0], 'height': size[1]})['problem'] for kind in (False, True)]
                self.assertEqual(problems, [blank, tutorial])


if __name__ == '__main__':
    unittest.main()
