"""MFA adapter: graceful fallback + TextGrid parsing (Phase 2).

The pipeline must NEVER hard-require MFA. These run without MFA installed. Run:
    uv run python tests/test_mfa.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut import mfa
from graycut.models import Asset, EditSegment, Sentence


def _asset(aid):
    return Asset(id=aid, path="", filename=f"{aid}.mp4", duration_s=60.0, r_frame_rate="30/1",
                avg_frame_rate="30/1", timebase=30, width=1920, height=1080,
                audio_sample_rate=16000, audio_channels=1, sha256="deadbeef", wav_path="")


def test_missing_mfa_is_graceful():
    """A bogus env leaves segments untouched and reports the fallback — no raise."""
    seg = EditSegment("1", 0, 1.0, 4.0, 300, 400, 0.9)
    stats = mfa.refine([seg], {"1": _asset("1")}, {0: Sentence(0, 0, 0, 3, text="hi")},
                       [], {}, Path(tempfile.mkdtemp()), env_bin="/no/such/mfa", log=lambda *a: None)
    assert stats["used"] is False and "mfa binary not found" in stats["reason"]
    assert seg.source_in_s == 1.0 and seg.boundary_source == "whisper"


def test_refine_keeps_butted_edges():
    segs = [EditSegment("1", 0, 1.0, 2.0, 0, 0, 0.9), EditSegment("1", 1, 2.0, 3.0, 0, 0, 0.9)]
    spans = {0: Sentence(0, 0, 0, 1, text="one"), 1: Sentence(1, 0, 1, 2, text="two")}

    def shrink(todo, texts, assets, lexicon, cache_dir, env_bin, key, log):
        return {key(s, texts[id(s)]): {"in": s.source_in_s + 0.1, "out": s.source_out_s - 0.1} for s in todo}

    with patch.object(mfa, "_run_mfa", shrink), patch.object(mfa, "available", lambda *_: (True, "")):
        mfa.refine(segs, {"1": _asset("1")}, spans, [], {}, Path(tempfile.mkdtemp()), log=lambda *a: None)
    assert [(s.source_in_s, s.source_out_s) for s in segs] == [(1.1, 2.0), (2.0, 2.9)]


def test_parse_textgrid():
    tg = ('File type = "ooTextFile"\nObject class = "TextGrid"\nxmin = 0\nxmax = 3\n'
          'item []:\n  item [1]:\n    class = "IntervalTier"\n    name = "words"\n'
          '    intervals: size = 3\n'
          '    intervals [1]:\n      xmin = 0.0\n      xmax = 0.5\n      text = ""\n'
          '    intervals [2]:\n      xmin = 0.5\n      xmax = 1.2\n      text = "hello"\n'
          '    intervals [3]:\n      xmin = 1.2\n      xmax = 2.0\n      text = "world"\n')
    p = Path(tempfile.mkdtemp()) / "x.TextGrid"
    p.write_text(tg)
    assert mfa._parse_textgrid(p) == (0.5, 2.0)


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
