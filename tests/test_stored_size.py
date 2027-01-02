import io
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from broll_fixtures import tiny_media
from graycut import chat, template
from graycut.sequences import MAIN, load_sequences, save_sequences
from graycut.server import Server

SIZES = {'big.mp4': (64, 36), 'small.mp4': (32, 18), 'phone.mp4': (36, 64)}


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

    def open(self, sequence=MAIN):
        self.server = Server(io.StringIO())
        self.server.m_project_open({'project': str(self.project), 'inputs': [], 'sequence': sequence})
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

    def assert_size(self, name):
        shown = self.server.m_timeline_get({})['sequence_format']
        self.assertEqual({'player': (shown['width'], shown['height']), 'label': self.label(),
                          'premiere': self.exported(track_export=True), 'resolve': self.exported(resolve=True),
                          'chat': chat._size(self.server._last)},
                         dict.fromkeys(('player', 'label', 'premiere', 'resolve', 'chat'), SIZES[name]))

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


if __name__ == '__main__':
    unittest.main()
