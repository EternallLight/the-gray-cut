import base64
import hashlib
import re
import tempfile
from pathlib import Path

from .context import MAX_IMAGE_BYTES

PICTURES_PER_MESSAGE = 4
SHORT = 12
TOO_MANY_PICTURES = 'A message holds at most 4 pictures.'
NOT_A_PICTURE = 'Paste a PNG or JPEG picture.'
PICTURE_TOO_BIG = 'This picture is over 8 MB even at 1568 pixels. Paste a smaller one.'
PICTURE_GONE = 'A pasted picture is missing. Paste it again.'
UNKNOWN_PICTURE = 'Unknown picture. Use a picture id from this conversation.'
PICTURE_CHANGED = 'This picture is missing or changed on disk. Tell the user to paste it again.'


def is_part(part):
    return (isinstance(part, dict) and part.keys() == {'picture', 'suffix'}
            and isinstance(part['picture'], str) and re.fullmatch(r'[0-9a-f]{64}', part['picture']) is not None
            and isinstance(part['suffix'], str) and part['suffix'] in ('.png', '.jpg'))


def short(part):
    return part['picture'][:SHORT]


def _folder(project):
    chats = Path(project) / 'chats'
    folder = chats / 'pictures'
    if chats.is_symlink() or folder.is_symlink():
        raise ValueError(PICTURE_CHANGED)
    return folder


def _suffix(content):
    if content.startswith(b'\x89PNG\r\n\x1a\n'):
        return '.png'
    if content.startswith(b'\xff\xd8\xff'):
        return '.jpg'
    raise ValueError(NOT_A_PICTURE)


def store(project, data):
    if not isinstance(data, str):
        raise ValueError(NOT_A_PICTURE)
    if len(data) > 4 * (MAX_IMAGE_BYTES // 3 + 1):
        raise ValueError(PICTURE_TOO_BIG)
    try:
        content = base64.b64decode(data, validate=True)
    except ValueError:
        raise ValueError(NOT_A_PICTURE) from None
    if len(content) > MAX_IMAGE_BYTES:
        raise ValueError(PICTURE_TOO_BIG)
    suffix = _suffix(content)
    identity = hashlib.sha256(content).hexdigest()
    part = {'picture': identity, 'suffix': suffix}
    folder = _folder(project)
    target = folder / f'{identity}{suffix}'
    try:
        folder.mkdir(parents=True, exist_ok=True)
        if target.is_symlink():
            raise ValueError(PICTURE_CHANGED)
        if target.is_file() and target.stat().st_size == len(content) and _read_bytes(target) == content:
            return part
        with tempfile.TemporaryDirectory(prefix='.picture-', dir=folder) as directory:
            temporary = Path(directory) / 'picture'
            temporary.write_bytes(content)
            temporary.replace(target)
    except OSError:
        raise ValueError('Could not save the pasted picture.') from None
    return part


def _read_bytes(path):
    with path.open('rb') as stream:
        return stream.read(MAX_IMAGE_BYTES + 1)


def _verified_content(project, part):
    try:
        path = _folder(project) / (part['picture'] + part['suffix'])
        if path.is_symlink() or not path.is_file():
            raise ValueError(PICTURE_CHANGED)
        content = _read_bytes(path)
        if (len(content) <= MAX_IMAGE_BYTES and hashlib.sha256(content).hexdigest() == part['picture']
                and _suffix(content) == part['suffix']):
            return content
    except (ValueError, OSError):
        pass
    raise ValueError(PICTURE_CHANGED)


def check(project, parts):
    pictures = [part for part in parts if is_part(part)]
    if len(pictures) > PICTURES_PER_MESSAGE:
        raise ValueError(TOO_MANY_PICTURES)
    for part in pictures:
        try:
            _verified_content(project, part)
        except ValueError:
            raise ValueError(PICTURE_GONE) from None


def attached(messages):
    return {short(part): part for message in messages if message['role'] == 'user'
            for part in message['parts'] if is_part(part)}


def read(project, part):
    content = _verified_content(project, part)
    mime = 'image/png' if part['suffix'] == '.png' else 'image/jpeg'
    return [{'type': 'image', 'mimeType': mime, 'data': base64.b64encode(content).decode()}]


def prompt_line(question):
    ids = ', '.join(short(part) for part in question['parts'] if is_part(part))
    return ['', f'Pictures in this message: {ids}. Open each one with the picture tool before you answer.'] if ids else []
