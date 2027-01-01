import json
from pathlib import Path

FOLDER = Path(__file__).with_name('templates')
TUTORIAL = json.loads((FOLDER / 'screencast-tutorial.json').read_text(encoding='utf-8'))
