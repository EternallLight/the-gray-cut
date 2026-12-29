from __future__ import annotations

from .store import atomic_write

NOTES = {'no_audio': 'no sound, so no transcript', 'missing': 'source file is missing, so no transcript'}


def _clock(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours}:{minutes:02d}:{seconds:02d}' if hours else f'{minutes}:{seconds:02d}'


def transcripts_text(screencasts):
    from .broll_run import word_lines
    blocks = ['Screencast transcripts from The Gray Cut. Times count from the start of each file.']
    for asset, status in screencasts:
        lines = [f"[{_clock(line[0]['start'])}] {' '.join(''.join(word['text'] for word in line).split())}"
                 for line in word_lines(status['words'])]
        if not lines:
            failed = f"transcription failed: {status['error']}" if status['readiness'] == 'failed' else 'no speech found'
            lines = [f"({NOTES.get(status['readiness'], failed)})"]
        blocks.append('\n'.join([f'## {asset.filename} ({_clock(asset.duration_s)})', *lines]))
    return '\n\n'.join(blocks) + '\n'


def write_screencast_transcripts(screencasts, path) -> list[str]:
    if not screencasts:
        raise ValueError('Add a screencast first')
    waiting = sum(status['readiness'] in {'pending', 'transcribing'} for _, status in screencasts)
    if waiting:
        raise ValueError(f'{waiting} screencast is still being transcribed. Export again when it is ready.'
                         if waiting == 1 else
                         f'{waiting} screencasts are still being transcribed. Export again when they are ready.')
    atomic_write(path, transcripts_text(screencasts))
    return [f"{asset.filename} has no transcript: {status['error']}"
            for asset, status in screencasts if status['readiness'] in {'failed', 'missing'}]
