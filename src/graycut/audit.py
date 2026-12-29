"""Output audit (FIX 4 item 3): make the double-play class visible forever.

Two pure detectors over the built timeline. resolve_overlaps (trim.py) removes the
clear same-asset double-plays at the source; anything it can't cleanly split (a clip
fully inside another — a take mis-selection) or that survives across takes is surfaced
here as a `possible-repeat` review item, never silently shipped (D4/D5). Pure over
plain dicts so both detectors unit-test without a live engine.

A "clip" here is one selected read's voiced extent — the matched spoken words
[vin, vout], NOT the handle-padded source range. Adjacent sentences from one take
routinely share a handle over the pause between them; that is not a repeat. Only
overlapping VOICED audio, or a real word echoed across a boundary, is.
"""
from __future__ import annotations

from operator import itemgetter

OVERLAP_EPS_S = 0.05             # ignore sub-frame voiced touches (rounding, not a repeat)


def overlapping_source(clips: list[dict]) -> list[tuple[str, int]]:
    """Same-asset clips whose voiced extents overlap → the same source audio plays
    twice. clips: [{"id","asset","vin","vout","span"}]. Returns (clip id, other span)
    per involved clip. Same-span pairs (pause-tightened splits of one read) are
    butted at a silence and never flagged."""
    by_asset: dict = {}
    for i, c in enumerate(clips):
        by_asset.setdefault(c["asset"], []).append((c["vin"], c["vout"], c["span"], i))
    later: list[list[int]] = [[] for _ in clips]
    for reads in by_asset.values():
        reads.sort(key=itemgetter(0))
        for a, (_, vout, span, i) in enumerate(reads):
            for vin_d, vout_d, span_d, j in reads[a + 1:]:
                if vout - vin_d <= OVERLAP_EPS_S:
                    break
                if span != span_d and min(vout, vout_d) - vin_d > OVERLAP_EPS_S:
                    if i < j:
                        later[i].append(j)
                    else:
                        later[j].append(i)
    out: list[tuple[str, int]] = []
    for i, js in enumerate(later):
        if js:
            js.sort()
            c = clips[i]
            for j in js:
                d = clips[j]
                out.append((c["id"], d["span"]))
                out.append((d["id"], c["span"]))
    return out


def contained_reads(clips: list[dict]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for i, c in enumerate(clips):
        for d in clips[i + 1:]:
            if c["asset"] != d["asset"] or c["span"] == d["span"]:
                continue
            inner, outer = (c, d) if c["vout"] - c["vin"] < d["vout"] - d["vin"] else (d, c)
            if inner["vin"] >= outer["vin"] - OVERLAP_EPS_S and inner["vout"] <= outer["vout"] + OVERLAP_EPS_S:
                out.append((inner["id"], outer["id"]))
    return out


def repeated_runs(clips: list[dict], script_counts: dict[tuple, int],
                  min_run: int = 3, window_s: float = 15.0) -> list[tuple[str, int, str]]:
    """Same script sentence reaching the timeline twice from two DIFFERENT source
    reads (FIX 6). `overlapping_source`/`boundary_echoes` are blind to this: the two
    reads don't overlap in source and the echo is a multi-word run, not one boundary
    word. Scan the played token stream for a normalized `min_run`-gram that repeats
    inside `window_s` of output — whether within one clip (an in-read retake Whisper
    tokenized) or across a neighbouring clip pair.

    clips: [{"id","span","at_s","toks"}] (toks = normalized words actually inside the
    rendered window, in output order), timeline-ordered. `script_counts` maps each
    normalized min_run-gram to how many times it occurs in the SCRIPT — the script is
    ground truth for legitimacy (D1): a gram the script genuinely repeats (a CTA like
    'if you want to') is not a defect and is never flagged. Returns (later clip id,
    earlier span, run text) per flagged repeat."""
    occ: dict[tuple, list[tuple[float, str, int]]] = {}
    for c in clips:
        toks = c["toks"]
        for i in range(len(toks) - min_run + 1):
            gram = tuple(toks[i:i + min_run])
            at = c['times'][i] if 'times' in c else c['at_s']
            occ.setdefault(gram, []).append((at, c["id"], c["span"]))
    out: list[tuple[str, int, str]] = []
    seen: set[tuple[str, tuple]] = set()
    for gram, hits in occ.items():
        if len(hits) < 2 or script_counts.get(gram, 0) >= 2:
            continue                              # script legitimately repeats it -> not a defect
        hits.sort()
        for (t0, _id0, sp0), (t1, id1, _sp1) in zip(hits, hits[1:]):
            if t1 - t0 <= window_s and (id1, gram) not in seen:
                seen.add((id1, gram))
                out.append((id1, sp0, " ".join(gram)))
    return out


def boundary_echoes(clips: list[dict], legit: set) -> list[tuple[str, int, str]]:
    """Adjacent clips (timeline order) where the normalized last word of clip N
    equals the first word of clip N+1 and the script does not double it there.
    clips: [{"id","span","head","tail"}] in order; legit: set of frozenset({spanN,
    spanN+1}) whose shared boundary word IS scripted (skip those). Returns
    (later clip id, earlier span, word)."""
    out: list[tuple[str, int, str]] = []
    for a, b in zip(clips, clips[1:]):
        if a["span"] == b["span"]:
            continue
        if a["tail"] and a["tail"] == b["head"] and frozenset((a["span"], b["span"])) not in legit:
            out.append((b["id"], a["span"], a["tail"]))
    return out


if __name__ == "__main__":               # ponytail self-check: no fixtures, no framework
    # (a) two reads of one asset overlapping in voiced source; a disjoint neighbour is clean.
    clips = [
        {"id": "39", "asset": "3", "vin": 85.6, "vout": 96.4, "span": 39},
        {"id": "35", "asset": "3", "vin": 89.0, "vout": 90.6, "span": 35},   # inside 39
        {"id": "40", "asset": "3", "vin": 97.0, "vout": 99.0, "span": 40},   # clean
        {"id": "x",  "asset": "9", "vin": 89.0, "vout": 90.6, "span": 99},   # other asset, no clash
    ]
    ov = overlapping_source(clips)
    assert ("35", 39) in ov and ("39", 35) in ov, ov
    assert not any(cid == "40" for cid, _ in ov), ov
    assert not any(cid == "x" for cid, _ in ov), ov

    # (b) echoed boundary word flagged unless the script genuinely doubles it there.
    seq = [
        {"id": "77", "span": 77, "head": "i", "tail": "skill"},
        {"id": "78", "span": 78, "head": "skill", "tail": "effort"},   # 'skill. That skill' — scripted
        {"id": "90", "span": 90, "head": "the", "tail": "plan"},
        {"id": "91", "span": 91, "head": "plan", "tail": "done"},      # real echo, not scripted
    ]
    ech = boundary_echoes(seq, legit={frozenset((77, 78))})
    assert ("91", 90, "plan") in ech, ech
    assert not any(cid == "78" for cid, *_ in ech), ech      # scripted doubling suppressed

    # (c) same sentence from two different reads: a 3-gram repeats across a clip pair
    # within 15s -> flagged; a script-legit CTA repeat (count>=2) is not.
    clips = [
        {"id": "53", "span": 53, "at_s": 327.6, "toks": ["the", "reconciliation", "can", "grind"]},
        {"id": "54", "span": 54, "at_s": 336.7, "toks": ["the", "reconciliation", "can", "grind"]},
        {"id": "74", "span": 74, "at_s": 490.0, "toks": ["if", "you", "want", "to", "trade",
                                                         "if", "you", "want", "to", "caffeinate"]},
    ]
    counts = {("if", "you", "want"): 2, ("you", "want", "to"): 2}   # script has the CTA twice
    rr = repeated_runs(clips, counts)
    assert ("54", 53, "the reconciliation can") in rr, rr
    assert not any(cid == "74" for cid, *_ in rr), rr        # CTA legit in script -> not flagged
    print("audit self-check ok")
