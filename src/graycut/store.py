"""Crash-safe bundle JSON I/O (D10, Phase 7).

Every artifact the app/engine mutates (edits.json, reviewed.json,
lexicon.json) writes through `atomic_write` (temp file + os.replace, so a crash
mid-write can never leave a truncated file) and loads through `load_json` (a torn
or corrupt file is renamed `<name>.corrupt-<ts>` and the default returned — never
a crash, never a silent reset that loses the .corrupt copy).

ponytail: os.replace on the same filesystem is the whole atomicity story; the
directory fsync that would also survive a power cut is skipped — a rename is
enough for the crash/kill case this defends against.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def atomic_write(path, data) -> None:
    """Write `data` (a str, or a JSON-serializable object) so a reader always sees
    the whole old file or the whole new one. Temp sibling + fsync + os.replace."""
    p = Path(path)
    text = data if isinstance(data, str) else json.dumps(data, indent=2)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.tmp-{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)                       # atomic within the filesystem


def load_json(path, default=None, warnings=None, *, validate=None, strict_quarantine=False):
    """Parse JSON at `path`, or quarantine a corrupt file and return `default`.

    A parse failure renames `path` -> `<name>.corrupt-<ts>` (recoverable, never
    deleted) and records a one-line reason to `warnings` if given, else stderr.
    Missing file -> `default` (not an error)."""
    p = Path(path)
    if not p.exists():
        return default
    try:
        data = json.loads(p.read_text())
        if validate is not None:
            validate(data)
        return data
    except ValueError as e:                          # JSONDecodeError + UnicodeDecodeError are ValueErrors
        q = p.with_name(f"{p.name}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns()}")
        try:
            os.replace(p, q)
        except OSError:
            if strict_quarantine:
                raise
            q = p                            # best-effort; still never crash
        msg = f"quarantined corrupt {p.name} -> {q.name} ({type(e).__name__}); using default"
        if warnings is not None:
            warnings.append(msg)
        else:
            print(f"graycut: {msg}", file=sys.stderr)
        return default


if __name__ == "__main__":               # ponytail self-check: no fixtures, no framework
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "sub" / "x.json"

        # roundtrip: object -> file -> object; no temp left behind
        atomic_write(p, {"a": 1, "b": [2, 3]})
        assert load_json(p) == {"a": 1, "b": [2, 3]}
        assert not list(p.parent.glob(".*.tmp-*")), "temp file lingered"

        # missing file -> default, no quarantine
        assert load_json(Path(d) / "nope.json", default=[]) == []

        # simulated torn write: a half-written file is quarantined, default returned
        p.write_text('{"a": 1, "b": [2, 3')      # truncated mid-array (a crash)
        warns: list[str] = []
        assert load_json(p, default={}, warnings=warns) == {}
        assert len(warns) == 1 and "quarantined" in warns[0], warns
        assert not p.exists(), "corrupt file was not moved aside"
        assert list(p.parent.glob("x.json.corrupt-*")), "no .corrupt- quarantine copy"

    print("store self-check ok")
