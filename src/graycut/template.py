import json
from pathlib import Path

FILE = 'template.json'
FOLDER = Path(__file__).with_name('templates')
FILE_KINDS = {'talking_head', 'script', 'screencast', 'motion_graphics', 'intro', 'audio', 'video'}


def read(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        if data['version'] != 1:
            raise ValueError('it was made by a newer version of The Gray Cut')
        tracks, files = data['tracks'], set(data['files'])
        if len({t['id'] for t in tracks}) != len(tracks) or any(
                not (t['id'] and isinstance(t['id'], str)) or t['kind'] not in ('video', 'audio') or not isinstance(t['name'], str)
                or type(t.get('gain_db', 0)) not in (int, float) or not -60 <= t.get('gain_db', 0) <= 12 for t in tracks):
            raise ValueError('its tracks are not valid')
        if not files <= FILE_KINDS or not files & {'screencast', 'video'}:
            raise ValueError('its kinds of files are not valid')
        return data
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f'Cannot read {path}: {exc}') from exc


TUTORIAL = read(FOLDER / 'screencast-tutorial.json')


def load(project):
    path = Path(project) / FILE
    return read(path) if path.exists() or path.is_symlink() else TUTORIAL
