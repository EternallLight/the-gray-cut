"""Crash-safe bundle I/O (Phase 7, D10): atomic writes + torn-write recovery.

A simulated torn write (a half-written JSON file, as a crash mid-write would
leave) must be quarantined on load — never crash the engine, never silently drop
the recoverable copy. Pure synthetic; runs on a bare checkout:

    uv run python tests/test_store.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.edits import HistoryError, load_edits
from graycut.store import atomic_write, load_json

TORN = '{"next_id": 3, "ops": [{"id": 1, "kind": "adjust", "seg_id":'   # truncated mid-op


def test_atomic_write_roundtrip_no_temp_left():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "nested" / "x.json"
        atomic_write(p, {"a": 1, "b": [2, 3]})
        assert load_json(p) == {"a": 1, "b": [2, 3]}
        assert not list(p.parent.glob(".*.tmp-*")), "temp sibling lingered after write"


def test_load_json_missing_returns_default():
    with tempfile.TemporaryDirectory() as d:
        assert load_json(Path(d) / "nope.json", default=[]) == []


def test_load_json_default_still_recovers_when_quarantine_fails():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "x.json"
        p.write_text(TORN)
        warnings = []
        with patch("graycut.store.os.replace", side_effect=PermissionError("denied")):
            assert load_json(p, default=[], warnings=warnings) == []
        assert p.read_text() == TORN
        assert len(warnings) == 1


def test_torn_edits_json_is_preserved_and_loading_stops():
    with tempfile.TemporaryDirectory() as proj:
        path = Path(proj) / "edits.json"
        path.write_text(TORN)
        try:
            load_edits(proj)
            raise AssertionError("Corrupt edit history must not become an empty edit")
        except HistoryError:
            assert path.read_text() == TORN


def test_torn_notes_recovers_and_appends():
    with tempfile.TemporaryDirectory() as proj:
        path = Path(proj) / "notes.json"
        path.write_text("not json at all {{{")
        entries = load_json(path, default=[])
        entries.append({"text": "Saved note"})
        atomic_write(path, entries)
        assert load_json(path, default=[]) == [{"text": "Saved note"}]
        assert list(Path(proj).glob("notes.json.corrupt-*"))


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
