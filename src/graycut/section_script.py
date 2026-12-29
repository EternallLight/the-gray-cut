from dataclasses import replace
import hashlib
import json
from pathlib import Path

from .broll_sections import parse_sections
from .script_norm import normalize_script


def document(name, text):
    if not isinstance(name, str) or not name or Path(name).name != name:
        raise ValueError('Section script requires a filename')
    if not isinstance(text, str) or not text.strip():
        raise ValueError('Section script must contain text')
    return {'schema_version': 1, 'filename': name, 'text': text,
            'digest': hashlib.sha256(text.encode('utf-8')).hexdigest()}


def read_document(project):
    path = Path(project) / 'section-script.json'
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict) or data != document(data.get('filename'), data.get('text')):
        raise ValueError('Invalid persisted section script')
    return data


def sections_for(data):
    spans = normalize_script(data['text'])[0]
    return [replace(section, id=f"replacement:{data['digest']}:{section.id}")
            for section in parse_sections(data['text'], spans)]


def clear_original_owners(word):
    return replace(word, span_id=None,
                   original_words=tuple(clear_original_owners(original) for original in word.original_words))
