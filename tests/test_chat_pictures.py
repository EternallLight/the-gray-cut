import base64
import hashlib
import json
import struct
import subprocess
import unittest
import zlib
from unittest.mock import patch

from graycut import chat
from graycut.context import MAX_IMAGE_BYTES
from graycut.server import INVALID_PARAMS, NO_PROJECT, RpcError, Server
from test_chat import ChatCase


PNG = b'\x89PNG\r\n\x1a\n'
TOO_MANY = 'A message holds at most 4 pictures.'
NOT_PICTURE = 'Paste a PNG or JPEG picture.'
TOO_BIG = 'This picture is over 8 MB even at 1568 pixels. Paste a smaller one.'
GONE = 'A pasted picture is missing. Paste it again.'
UNKNOWN = 'Unknown picture. Use a picture id from this conversation.'
CHANGED = 'This picture is missing or changed on disk. Tell the user to paste it again.'


def png(tint=15):
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))

    pixels = (b'\0' + bytes((tint, 90, 120)) * 8) * 6
    return (PNG + chunk(b'IHDR', struct.pack('>IIBBBBB', 8, 6, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(pixels)) + chunk(b'IEND', b''))


def encoded(content):
    return base64.b64encode(content).decode()


class PictureTests(ChatCase):
    @property
    def folder(self):
        return self.project / 'chats' / 'pictures'

    def path(self, part):
        return self.folder / (part['picture'] + part['suffix'])

    def store(self, content=None):
        return self.server.m_chat_picture({'data': encoded(png() if content is None else content)})

    def reject_send(self, parts, reason):
        self.assertEqual(self.refused('chat.send', parts=parts, provider='claude', model='m'), (INVALID_PARAMS, reason))

    def test_stores_png_once_by_content_hash(self):
        data = png()
        part = {'picture': hashlib.sha256(data).hexdigest(), 'suffix': '.png'}
        self.assertEqual(self.store(data), part)
        self.assertEqual(self.path(part).read_bytes(), data)
        self.assertEqual(self.result('chat.picture', data=encoded(data)), part)
        self.assertEqual(list(self.folder.iterdir()), [self.path(part)])

    def test_jpeg_uses_jpg_suffix(self):
        path = self.root / 'p.jpg'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=red:s=64x48',
                        '-frames:v', '1', str(path)], check=True)
        part = self.store(path.read_bytes())
        self.assertEqual(part['suffix'], '.jpg')
        self.assertEqual(self.path(part).read_bytes(), path.read_bytes())

    def test_repasting_repairs_changed_bytes_of_the_same_size(self):
        data = png()
        part = self.store(data)
        self.path(part).write_bytes(b'x' * len(data))
        self.assertEqual(self.store(data), part)
        self.assertEqual(self.path(part).read_bytes(), data)

    def test_store_does_not_follow_a_symlinked_picture_folder(self):
        self.folder.parent.mkdir(exist_ok=True)
        other = self.root / 'other'
        other.mkdir()
        self.folder.symlink_to(other, target_is_directory=True)
        with self.assertRaisesRegex(RpcError, CHANGED):
            self.store()
        self.assertEqual(list(other.iterdir()), [])

    def test_invalid_inputs_leave_no_picture(self):
        for data in (encoded(b'GIF89a'), encoded(b'text'), 'not base64!', 'ä', None):
            with self.subTest(data=data), self.assertRaisesRegex(RpcError, NOT_PICTURE) as rejected:
                self.server.m_chat_picture({'data': data})
            self.assertEqual(rejected.exception.code, INVALID_PARAMS)
        self.assertEqual(list(self.folder.glob('*')), [])
        with self.assertRaises(RpcError) as rejected:
            Server(self.out).m_chat_picture({'data': encoded(png())})
        self.assertEqual(rejected.exception.code, NO_PROJECT)

    def test_size_limit_after_decoding(self):
        at_limit = PNG.ljust(MAX_IMAGE_BYTES, b'x')
        with self.assertRaisesRegex(RpcError, TOO_BIG):
            self.store(at_limit + b'x')
        self.assertEqual(list(self.folder.glob('*')), [])
        part = self.store(at_limit)
        self.assertEqual(self.path(part).stat().st_size, MAX_IMAGE_BYTES)

    def test_sends_pictures_in_order_and_lists_them(self):
        parts = [{'text': 'What is this?'}, self.store(), self.store(png(16))]
        self.ask(parts=parts)
        self.assertEqual(self.stored()[0]['parts'], parts)
        self.assertEqual(self.result('chat.list')['messages'][0]['parts'], parts)
        self.assertEqual(json.loads(self.history.read_bytes())['schema_version'], chat.VERSION)

    def test_a_fifth_picture_never_starts_an_answer(self):
        self.ask()
        before = self.history.read_bytes()
        self.reject_send([self.store(png(tint)) for tint in range(5)], TOO_MANY)
        self.assertEqual(self.history.read_bytes(), before)
        self.assertIsNone(self.server._chat)

    def test_missing_changed_and_symlinked_files_never_start_an_answer(self):
        self.ask()
        before = self.history.read_bytes()
        part = self.store()
        path = self.path(part)
        path.unlink()
        self.reject_send([part], GONE)
        path.write_bytes(b'changed')
        self.reject_send([part], GONE)
        path.unlink()
        other = self.root / 'other.png'
        other.write_bytes(png())
        path.symlink_to(other)
        self.reject_send([part], GONE)
        self.assertEqual(self.history.read_bytes(), before)
        self.assertIsNone(self.server._chat)

    def test_picture_only_message_is_valid(self):
        part = self.store()
        self.ask(parts=[part])
        self.assertEqual(self.stored()[0]['parts'], [part])
        for parts in ([], [{'text': '  '}]):
            self.reject_send(parts, 'Write a message first')

    def test_prompt_names_new_pictures_and_replays_old_picture_ids(self):
        first, second = self.store(), self.store(png(16))
        ids = [part['picture'][:12] for part in (first, second)]
        inline = 'What is this?' + ''.join(f'[picture {identity}]' for identity in ids)
        self.ask(parts=[{'text': 'What is this?'}, first, second])
        self.assertIn(inline, self.prompts[-1])
        self.assertIn(f'Pictures in this message: {", ".join(ids)}. Open each one with the picture tool before you answer.',
                      self.prompts[-1])
        self.ask('And then?')
        self.assertIn(f'User: {inline}', self.prompts[-1])
        self.assertNotIn('Pictures in this message:', self.prompts[-1])

    def test_tool_returns_image_bytes_but_replays_only_the_summary(self):
        part = self.store()
        identity = part['picture'][:12]
        results = []

        def model(prompt, call, options):
            for value in (identity, part['picture']):
                results.append(call('picture', {'id': value}))
            return {'text': 'Done.'}

        self.ask(parts=[part], reply=model)
        self.assertEqual(len(results), 2)
        for result in results:
            self.assertFalse(result.get('isError'), result)
            words, image = result['content']
            self.assertIn(identity, words['text'])
            self.assertEqual(image, {'type': 'image', 'mimeType': 'image/png', 'data': encoded(png())})
        self.assertEqual(self.stored()[-1]['tools'], [{'name': 'picture', 'summary': 'a pasted picture', 'failed': False}] * 2)
        self.ask('And then?')
        self.assertNotIn('data:', self.prompts[-1])
        self.assertNotIn('iVBOR', self.prompts[-1])
        self.assertNotRegex(self.prompts[-1], r'[A-Za-z0-9+/]{201,}')

    def test_tool_refuses_other_chats_paths_and_changed_files(self):
        part, other = self.store(), self.store(png(16))
        self.ask(parts=[part])
        first = self.result('chat.list')['chat_id']
        second = self.result('chat.clear')['chat_id']
        self.ask(parts=[other], chat_id=second)
        results = []

        def model(prompt, call, options):
            self.path(part).unlink()
            for identity in (other['picture'], '../../etc/passwd', part['picture']):
                results.append(call('picture', {'id': identity}))
            return {'text': 'Done.'}

        self.ask(chat_id=first, reply=model)
        self.assertEqual([result['content'][0]['text'] for result in results], [UNKNOWN, UNKNOWN, CHANGED])
        self.assertTrue(all(result['isError'] for result in results))
        self.assertEqual(self.stored()[-1]['tools'], [{'name': 'picture', 'summary': 'a pasted picture', 'failed': True}] * 3)

    def test_tool_caches_model_picture_support_per_turn(self):
        part = self.store()
        results = []

        def model(prompt, call, options):
            for _ in range(2):
                results.append(call('picture', {'id': part['picture']}))
            return {'text': 'Done.'}

        with patch('graycut.chat.takes_pictures', return_value=False) as supported:
            self.ask(parts=[part], reply=model, provider='codex', model='chosen')
        supported.assert_called_once()
        self.assertEqual([result['content'][0]['text'] for result in results], [chat.NO_PICTURE_MODEL] * 2)
        self.assertTrue(all(result['isError'] for result in results))

    def test_old_chats_open_and_upgrade_on_save(self):
        self.ask()
        path = self.history
        original = json.loads(path.read_bytes())
        for version in (2, 3):
            with self.subTest(version=version):
                path.write_text(json.dumps({**original, 'schema_version': version}))
                listed = self.result('chat.list')
                self.assertNotIn('warning', listed)
                self.assertFalse(listed.get('unsupported'))
                self.ask()
                self.assertEqual(json.loads(path.read_bytes())['schema_version'], chat.VERSION)

    def test_old_reader_leaves_newer_chat_untouched(self):
        self.ask(parts=[self.store()])
        path = self.history
        before, files = path.read_bytes(), set(path.parent.iterdir())
        with patch.object(chat, 'VERSION', chat.VERSION - 1):
            listed = self.result('chat.list')
            self.assertTrue(listed['unsupported'])
            self.assertNotIn('warning', listed)
            self.reject_send([{'text': 'Hello'}], chat.NEWER)
        self.assertEqual((path.read_bytes(), set(path.parent.iterdir())), (before, files))

    def test_reader_sets_aside_damaged_picture_parts(self):
        part = self.store()
        for role, parts in (('user', [{'picture': 'abc', 'suffix': '.png'}]),
                            ('user', [{**part, 'suffix': '.gif'}]),
                            ('user', [{**part, 'extra': True}]),
                            ('user', [part] * 5), ('assistant', [part]), ('summary', [part])):
            with self.subTest(role=role, parts=parts):
                self.ask()
                path = self.history
                data = json.loads(path.read_bytes())
                if role == 'summary':
                    data['messages'][-1].update(role=role, model='m', message_count=1)
                index = -2 if role == 'user' else -1
                data['messages'][index]['parts'] = parts
                path.write_text(json.dumps(data))
                self.assertEqual(self.result('chat.list')['warning'], chat.SET_ASIDE)
                self.assertFalse(path.exists())

    def test_instructions_include_both_picture_sources(self):
        self.assertIn(chat.PASTED, chat.INSTRUCTIONS)
        self.assertIn(chat.SEEING, chat.INSTRUCTIONS)


if __name__ == '__main__':
    unittest.main()
