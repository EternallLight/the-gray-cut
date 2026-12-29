import tempfile
import unittest
import base64
import json
import io
from pathlib import Path
from unittest import mock

from graycut.context import (
    PAGE_CHARS, add_attachment, add_attachments, attachments, list_folder, read_attachment,
    remove_attachment, search_attachments,
)


class ContextTests(unittest.TestCase):
    def test_reference_changes_without_a_prepared_session_are_project_scoped(self):
        from graycut.server import RpcError, Server
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'project'
            project.mkdir()
            source = root / 'notes.txt'
            source.write_text('Copied while setup is offline')
            server = Server(io.StringIO())
            files = server.m_context_add({'project': str(project), 'paths': [str(source)]})['files']
            source.unlink()
            self.assertEqual(server.m_context_list({'project': str(project)})['files'], files)
            self.assertEqual(read_attachment(project, files, files[0]['id'])['content'][0]['text'],
                             'Copied while setup is offline')
            self.assertEqual(server.m_context_remove({'project': str(project), 'id': files[0]['id']})['files'], [])
            for invalid in ['relative', str(root / 'missing'), None]:
                with self.assertRaises(RpcError):
                    server.m_context_list({'project': invalid})
            take = root / '1.mp4'
            take.write_bytes(b'fixture')
            server.m_project_open({'project': str(project), 'inputs': [str(take)]})
            other = root / 'other'
            other.mkdir()
            with self.assertRaisesRegex(RpcError, 'another project'):
                server.m_context_list({'project': str(other)})

    def test_project_reference_rpc_survives_reopen_and_original_movement(self):
        from graycut.server import Server
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            take = root / '1.mp4'
            take.write_bytes(b'fixture')
            reference = root / 'research.txt'
            reference.write_text('Reference research')
            params = {'project': str(root / 'project'), 'inputs': [str(take)]}
            server = Server(io.StringIO())
            server.m_project_open(params)
            attached = server.m_context_add({'paths': [str(reference)]})['files']
            reference.rename(reference.with_suffix('.moved'))
            reopened = Server(io.StringIO())
            reopened.m_project_open(params)
            self.assertEqual(reopened.m_context_list({})['files'], attached)
            self.assertEqual(read_attachment(root / 'project', attached, attached[0]['id'])['content'][0]['text'],
                             'Reference research')
            self.assertEqual(reopened.m_context_remove({'id': attached[0]['id']})['files'], [])
            server.m_project_open(params)
            self.assertEqual(server.m_context_list({})['files'], [])

    def test_supported_alias_images_limits_and_search_pages(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'project'
            text = root / 'notes.markdown'
            text.write_text('Needle ' * 25)
            item = add_attachment(project, text)
            selected = attachments(project)
            self.assertEqual(list_folder(root, [item['id']])[0]['reason'], 'Already added')
            first = search_attachments(project, selected, 'needle')
            self.assertEqual((len(first['matches']), first['total'], first['next_offset']), (20, 25, 20))
            self.assertEqual(len(search_attachments(project, selected, 'needle', 20)['matches']), 5)
            with self.assertRaisesRegex(ValueError, 'outside'):
                read_attachment(project, [], item['id'])
            for name, content, mime in [('image.png', b'\x89PNG\r\n\x1a\nfixture', 'image/png'),
                                        ('image.jpg', b'\xff\xd8\xfffixture', 'image/jpeg')]:
                image = root / name
                image.write_bytes(content)
                attached = add_attachment(project, image)
                result = read_attachment(project, attachments(project), attached['id'])['content'][0]
                self.assertEqual(result['mimeType'], mime)
                self.assertEqual(base64.b64decode(result['data']), content)
            for name, content in [('large.txt', b'x' * (2 * 1024 * 1024 + 1)),
                                  ('large.png', b'\x89PNG\r\n\x1a\n' + b'x' * (8 * 1024 * 1024)),
                                  ('bad.png', b'invalid'), ('bad.csv', b'text')]:
                source = root / name
                source.write_bytes(content)
                with self.assertRaises(ValueError):
                    add_attachment(project, source)
            reasons = {item['name']: item['reason'] for item in list_folder(root)}
            self.assertEqual(reasons['large.txt'], 'Over 2 MB')
            self.assertEqual(reasons['large.png'], 'Over 8 MB')
            for offset in [-1, True, '0']:
                with self.assertRaises(ValueError):
                    read_attachment(project, selected, item['id'], offset)
                with self.assertRaises(ValueError):
                    search_attachments(project, selected, 'needle', offset)
            copied = project / 'context' / f"{item['id']}.markdown"
            copied.write_text('changed')
            with self.assertRaisesRegex(ValueError, 'changed'):
                read_attachment(project, selected, item['id'])
            manifest = project / 'context' / 'manifest.json'
            value = json.loads(manifest.read_text())
            value['files'][0]['suffix'] = '/../../private'
            manifest.write_text(json.dumps(value))
            with self.assertRaisesRegex(ValueError, 'identity'):
                attachments(project)

    def test_copies_pagination_removal_and_file_boundaries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project, folder = root / "project", root / "research"
            folder.mkdir()
            source = folder / "details.md"
            source.write_text("x" * (PAGE_CHARS - 3) + "Claude Code" + " end")
            (folder / ".hidden.md").write_text("hidden")
            outside = root / "outside.txt"
            outside.write_text("private")
            (folder / "link.md").symlink_to(outside)
            (folder / ".git").mkdir()
            (folder / ".git" / "notes.md").write_text("hidden")
            (folder / "linked").symlink_to(root)
            self.assertEqual([f["name"] for f in list_folder(folder)], ["details.md"])
            item = add_attachment(project, source)
            selected = attachments(project)
            source.unlink()
            first = read_attachment(project, selected, item["id"])
            self.assertEqual(first["next_offset"], PAGE_CHARS)
            self.assertIsNone(read_attachment(project, selected, item["id"], PAGE_CHARS)["next_offset"])
            found = search_attachments(project, selected, "Claude Code")
            self.assertEqual(found["total"], 1)
            self.assertEqual(found["matches"][0]["offset"], PAGE_CHARS - 3)
            remove_attachment(project, item["id"])
            self.assertFalse(attachments(project)[0]["active"])
            self.assertEqual(read_attachment(project, selected, item["id"]), first)
            with self.assertRaises(ValueError):
                read_attachment(project, selected, "../../outside.txt")
            copied = project / "context" / f"{item['id']}.md"
            copied.unlink()
            copied.symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "symlink"):
                read_attachment(project, selected, item["id"])

    def test_batch_add_writes_the_manifest_once_and_all_or_nothing(self):
        import graycut.context as context
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            sources = []
            for index in range(50):
                sources.append(root / f"note{index}.md")
                sources[-1].write_text(f"note {index}")
            (root / "copy.md").write_text("note 0")
            with mock.patch.object(context, "_save", wraps=context._save) as save:
                added = add_attachments(project, sources + [root / "copy.md"])
            self.assertEqual(save.call_count, 1)
            self.assertEqual(len(attachments(project)), 50)
            self.assertEqual(added[-1]["id"], added[0]["id"])
            (root / "bad.png").write_bytes(b"invalid")
            (root / "new.md").write_text("new")
            with self.assertRaisesRegex(ValueError, "bad.png: Invalid PNG"):
                add_attachments(project, [root / "new.md", root / "bad.png"])
            self.assertEqual(len(attachments(project)), 50)
            from graycut.server import RpcError, Server
            for invalid in [{}, {"paths": str(root / "new.md")}, {"paths": [None]}]:
                with self.assertRaises(RpcError):
                    Server(io.StringIO()).m_context_add({"project": str(project), **invalid})


if __name__ == "__main__":
    unittest.main()
