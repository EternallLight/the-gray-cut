"""Coarse file->script-region mapping (Δ3). Files are recorded in script order;
banding the reconciler's search to each file's region dissolves most repeated-
phrase ambiguity. Reuses the phase-0 rapidfuzz region-locate trick."""
from __future__ import annotations

from bisect import bisect_right

from rapidfuzz import fuzz

from .models import Sentence, SpokenToken, ScriptToken, normalize


def _char_to_token(offsets: list[int], char: int) -> int:
    return max(0, min(len(offsets) - 1, bisect_right(offsets, char) - 1))


def map_regions(spoken_by_asset: dict[str, list[SpokenToken]], tokens: list[ScriptToken],
                spans: list[Sentence], pad_spans: int = 2) -> dict[str, tuple[int, int]]:
    words = [t.canonical for t in tokens]
    script_str = " ".join(words)
    offsets, pos = [], 0
    for w in words:
        offsets.append(pos); pos += len(w) + 1

    n_spans = len(spans)
    regions: dict[str, tuple[int, int]] = {}
    for asset_id, spoken in spoken_by_asset.items():
        hyp = " ".join(normalize(s.text) for s in spoken).strip()
        al = fuzz.partial_ratio_alignment(hyp, script_str) if hyp else None
        if al is None:
            regions[asset_id] = (0, n_spans - 1)
            continue
        lo_span = tokens[_char_to_token(offsets, al.dest_start)].sent_idx
        hi_span = tokens[_char_to_token(offsets, max(al.dest_start, al.dest_end - 1))].sent_idx
        regions[asset_id] = (max(0, lo_span - pad_spans),
                             min(n_spans - 1, hi_span + pad_spans))
    return regions
