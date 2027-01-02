"""Manual edit log (PLAN Phase 5). THE load-bearing decision:

Manual edits are an ordered list of small, named, validated operations keyed by
STABLE seg/span ids, persisted in the bundle (edits.json, D10), and applied
deterministically as a final engine stage after selection/trims. Reprocessing
re-applies the log on top — manual work is never lost. An op whose target no
longer exists becomes an ORPHANED op (surfaced, skipped, never crashing). All
exports + the MP4 render read the post-edit segments, so there is one timeline.

Two failure modes, both required:
- reject   — impossible on the current timeline (bad edge, split outside a clip,
             merge across takes). The apply RPC refuses it; it never enters the log.
- orphaned — was valid, target vanished after a reprocess or an earlier undo.
             Kept in the log, surfaced to the UI, skipped this replay.

Determinism (D6/D12): apply is a pure list[EditSegment] -> list[EditSegment]
transform; split parts get ids minted from the op id (not list position), so
removing an unrelated op never renames a segment a later op references.

ponytail: greedy in-place replay, not a CRDT. The op list IS the undo/redo stack.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import pickle
import re
import shutil
import uuid
from copy import copy, deepcopy
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from .models import Attempt, EditSegment, Sentence, SpokenToken
from .sequences import AI_RUNS, EDITS, EDITS_LOCK, EDITS_REQUIRED, HISTORY, MAIN, sequence_path
from .template import TUTORIAL
from .store import atomic_write
from .timeutil import snap
from . import ingest, trim
from .trim import build_segment
from .broll_timeline import (OVERLAY_KINDS, OverlayTargetMissing, apply_overlay_operation,
                             validate_overlay_operation)

MARKS = {"keep-exactly", "needs-review"}     # span marks that become export markers
MERGE_MAX_GAP_S = 10.0   # widest source gap a merge may re-include (split/pause/retake rejoins)
TAKE_BOUND = {"adjust", "restore_pause", "delete"}


@dataclass
class EditContext:
    """Everything a replay needs beyond the base segments (alternate rebuild + clamps)."""
    spoken_by_asset: dict[str, list[SpokenToken]]
    span_by_id: dict[int, Sentence]
    assets: dict                                  # asset_id -> Asset
    timebase: int = 30
    regions_by_asset: dict[str, list] = field(default_factory=dict)   # VAD handle clamp (FIX 1)
    source_generation: str | None = None
    corrected: dict = field(default_factory=dict)
    tokens: list = field(default_factory=list)
    script_sha: str | None = None
    initial_media: dict = field(default_factory=dict)
    sections: list = field(default_factory=list)
    retain_orphaned_media: bool = False
    attempts: list[Attempt] = field(default_factory=list)
    trim_context: object | None = None
    graphics: dict | None = None
    whole_bin: bool = False
    sequence: str = MAIN
    frame_size: tuple | None = None
    template: dict = field(default_factory=lambda: TUTORIAL)


def _index(segs: list[EditSegment], seg_id) -> int | None:
    for i, s in enumerate(segs):
        if s.seg_id == seg_id:
            return i
    return None


def _st(op: dict, status: str, note: str = "") -> dict:
    return {"id": op.get("id"), "kind": op.get("kind"), "status": status, "note": note}


def stamp_take(op: dict, segs: list[EditSegment], assets: dict) -> dict:
    if op.get('kind') == 'group':
        ops = [stamp_take(inner, segs, assets) for inner in op['ops']]
        return {**op, 'ops': ops} if ops != op['ops'] else op
    i = _index(segs, op.get("seg_id")) if op.get("kind") in TAKE_BOUND else None
    if i is None:
        return op
    return {**op, "source_sha256": assets[segs[i].asset_id].sha256}


def _take_changed(op: dict, segs: list[EditSegment], ctx: EditContext) -> dict | None:
    if op.get("kind") not in TAKE_BOUND or "source_sha256" not in op:
        return None
    i = _index(segs, op.get("seg_id"))
    if i is None:
        return None
    asset = ctx.assets[segs[i].asset_id]
    if asset.sha256 == op["source_sha256"]:
        return None
    return _st(op, "orphaned", f"the file for clip {op['seg_id']} changed since this edit (now {asset.filename})")


def _op_adjust(op: dict, segs: list[EditSegment], ctx: EditContext) -> dict:
    """Move one cut boundary, or (edge 'slip') shift the whole source window by the
    same delta — length + position unchanged. Clamp to available media and report."""
    i = _index(segs, op.get("seg_id"))
    if i is None:
        return _st(op, "orphaned", f"no segment {op.get('seg_id')}")
    edge = op.get("edge")
    if edge not in ("in", "out", "slip"):
        return _st(op, "rejected", "edge must be 'in', 'out' or 'slip'")
    delta = float(op.get("delta_ms", 0)) / 1000.0
    seg = segs[i]
    dur = ctx.assets[seg.asset_id].duration_s
    q = 1.0 / ctx.timebase                        # keep at least one frame of clip
    if edge == "slip":
        eff = max(-seg.source_in_s, min(delta, dur - seg.source_out_s))   # keep window in [0, dur]
        seg.source_in_s += eff
        seg.source_out_s += eff
        note = "clamped to available media" if abs(eff - delta) > 1e-6 else ""
        return _st(op, "clamped" if note else "applied", note)
    if edge == "in":
        target = seg.source_in_s + delta
        clamped = min(max(0.0, target), seg.source_out_s - q)
        seg.source_in_s = clamped
    else:
        target = seg.source_out_s + delta
        clamped = max(min(dur, target), seg.source_in_s + q)
        seg.source_out_s = clamped
    note = "clamped to available media" if abs(clamped - target) > 1e-6 else ""
    return _st(op, "clamped" if note else "applied", note)


def _op_restore_pause(op: dict, segs: list[EditSegment], ctx: EditContext) -> dict:
    """Give back a trimmed pause: adjust the edge outward by `ms` (default a
    paragraph pause). Same clamp as adjust — named separately so the log reads as
    intent and the Phase-6 LLM vocabulary has a target."""
    i = _index(segs, op.get("seg_id"))
    if i is not None and segs[i].kind == "external":
        return _st(op, "rejected", "an external clip has no trimmed pause to restore")
    edge = op.get("edge", "out")
    if edge not in ("in", "out"):
        return _st(op, "rejected", "edge must be 'in' or 'out'")
    asked = float(op.get("ms", trim.POST_PARAGRAPH_MS))
    room = _room_before_neighbour(segs, i, edge)
    ms = asked if room is None else min(asked, room * 1000)
    delta_ms = ms if edge == "out" else -ms       # outward on both edges
    result = _op_adjust({**op, "edge": edge, "delta_ms": delta_ms}, segs, ctx)
    if ms < asked and result["status"] == "applied":
        where = "the next clip from this take starts here" if edge == "out" else \
            "the previous clip from this take ends here"
        return _st(op, "clamped", f"no trimmed pause left; {where}")
    return result


def _room_before_neighbour(segs: list[EditSegment], i: int | None, edge: str) -> float | None:
    if i is None:
        return None
    seg = segs[i]
    if edge == "out" and i + 1 < len(segs):
        other = segs[i + 1]
        gap = other.source_in_s - seg.source_out_s
    elif edge == "in" and i > 0:
        other = segs[i - 1]
        gap = seg.source_in_s - other.source_out_s
    else:
        return None
    if other.asset_id != seg.asset_id or gap < -1e-3:
        return None
    return max(0.0, gap)


def _op_split(op: dict, segs: list[EditSegment], ctx: EditContext) -> dict:
    i = _index(segs, op.get("seg_id"))
    if i is None:
        return _st(op, "orphaned", f"no segment {op.get('seg_id')}")
    seg = segs[i]
    at = float(op.get("at_s", -1))
    q = 1.0 / ctx.timebase
    if not (seg.source_in_s + q <= at <= seg.source_out_s - q):
        return _st(op, "rejected", "split point must be inside the clip (>=1 frame each side)")
    left = replace(seg, source_out_s=at, markers=list(seg.markers), reasons=list(seg.reasons))
    right = replace(seg, source_in_s=at, seg_id=f"{seg.seg_id}:{op['id']}",
                    markers=list(seg.markers), reasons=list(seg.reasons))
    segs[i:i + 1] = [left, right]
    return _st(op, "applied")


def _op_merge(op: dict, segs: list[EditSegment], ctx: EditContext) -> dict:
    """Merge the clip into its right neighbour (they must be the same take)."""
    i = _index(segs, op.get("seg_id"))
    if i is None:
        return _st(op, "orphaned", f"no segment {op.get('seg_id')}")
    if i + 1 >= len(segs):
        return _st(op, "rejected", "no adjacent clip to merge into")
    a, b = segs[i], segs[i + 1]
    if a.asset_id != b.asset_id:
        return _st(op, "rejected", "cannot merge clips from different takes")
    # externals may only rejoin a split — there is no retake material to re-include
    if a.kind == "external" and abs(b.source_in_s - a.source_out_s) > 1e-6:
        return _st(op, "rejected", "external clips merge only when their source ranges are contiguous")
    # timeline adjacency does not imply source adjacency: alternates/edits can put
    # far-apart or reversed source windows next to each other, and min/max would
    # splice in everything between them — 20s of unselected retakes, applied silently
    gap = b.source_in_s - a.source_out_s
    if b.source_in_s < a.source_in_s:
        return _st(op, "rejected", "clips are out of source order — merging would rewind the take")
    if gap > MERGE_MAX_GAP_S:
        return _st(op, "rejected",
                   f"clips are {gap:.1f}s apart in the source — merging would splice in "
                   "unrelated material between them")
    if a.span_id != b.span_id:
        return _st(op, "rejected", "cannot merge clips from different script sentences")
    merged = replace(a, source_in_s=min(a.source_in_s, b.source_in_s),
                     source_out_s=max(a.source_out_s, b.source_out_s),
                     quiet_out_s=b.quiet_out_s if b.source_out_s >= a.source_out_s else a.quiet_out_s,
                     markers=list(dict.fromkeys(a.markers + b.markers)),
                     reasons=list(a.reasons))
    segs[i:i + 2] = [merged]
    return _st(op, "applied")


def _op_delete(op: dict, segs: list[EditSegment], ctx: EditContext) -> dict:
    """Remove a clip from the timeline. Unknown seg_id -> rejected with a clear
    note (never crashes a replay). Deleting the last remaining segment is allowed;
    undo comes free by dropping this op from the log (op-log-as-undo-stack)."""
    i = _index(segs, op.get("seg_id"))
    if i is None:
        return _st(op, "rejected", f"no segment {op.get('seg_id')} to delete")
    del segs[i]
    return _st(op, "applied")


def _op_drop_span(op: dict, segs: list[EditSegment], ctx: EditContext) -> dict:
    """Drop every clip of one script span (an accepted pacing suggestion).
    Span-keyed like alternate/mark so the intent survives reprocess geometry
    changes (pause-split seg_ids churn; span_id doesn't); no remaining clip ->
    ORPHANED, surfaced in the review queue — never a silent loss. Undo comes
    free by removing this op from the log (op-log-as-undo-stack)."""
    span_id = op.get("span_id")
    if span_id is None:
        return _st(op, "rejected", "drop_span requires a span_id (external clips have none)")
    idxs = [k for k, s in enumerate(segs) if s.span_id == span_id]
    if not idxs:
        return _st(op, "orphaned", f"no segment for span {span_id}")
    for k in reversed(idxs):
        del segs[k]
    return _st(op, "applied")


def _op_alternate(op: dict, segs: list[EditSegment], ctx: EditContext) -> dict:
    """Swap the whole span to one of its emitted alternate reads (Phase 2)."""
    span_id = op.get("span_id")
    if span_id is None:
        return _st(op, "rejected", "alternate requires a span_id — an external clip has no alternate takes")
    idxs = [k for k, s in enumerate(segs) if s.span_id == span_id]
    if not idxs:
        return _st(op, "orphaned", f"no segment for span {span_id}")
    asset_id, lo, hi = str(op.get("asset_id")), int(op.get("spoken_lo", -1)), int(op.get("spoken_hi", -1))
    base_alts = segs[idxs[0]].alternates
    if (asset_id, lo, hi) not in {(a, l, h) for (a, l, h, _s) in base_alts}:
        return _st(op, "rejected", "not a known alternate for this span")
    spoken = ctx.spoken_by_asset.get(asset_id)
    span = ctx.span_by_id.get(span_id)
    if spoken is None or span is None or asset_id not in ctx.assets or not (0 <= lo < hi <= len(spoken)):
        return _st(op, "rejected", "alternate take/range unavailable")
    neighbors = [s for s in segs if s.span_id != span_id and s.asset_id == asset_id]
    neighbor_ranges = [snap(s.source_in_s, s.source_out_s, ctx.timebase) for s in neighbors]
    midpoints = [(word.start + word.end) / 2 for word in spoken]
    claimed = {i for i, mid in enumerate(midpoints) if any(
        start / ctx.timebase <= mid < end / ctx.timebase
        for start, end in neighbor_ranges)}
    tokens = ctx.tokens or None
    attempt = next((a for a in ctx.attempts if (a.asset_id, a.span_id, a.spoken_lo, a.spoken_hi)
                    == (asset_id, span_id, lo, hi)), None)
    matched = attempt.matched_idxs if attempt is not None else []
    if attempt is None and tokens is not None:
        from .reconciler import _greedy_window
        window = _greedy_window(tokens[span.lo:span.hi], spoken[:hi], lo)
        matched = window.matched_idxs if window is not None else []
    while lo < hi and lo in claimed:
        lo += 1
    while hi > lo and hi - 1 in claimed:
        hi -= 1
    if lo == hi:
        return _st(op, "rejected", "all words in this alternate already play in other clips")
    if any(i in claimed for i in range(lo, hi)):
        return _st(op, "rejected", "this alternate overlaps words inside another retained clip")
    mean_conf = sum(t.confidence for t in spoken[lo:hi]) / max(1, hi - lo)
    new_seg = build_segment(asset_id, span, spoken, lo, hi, mean_conf, ctx.assets,
                            regions=ctx.regions_by_asset.get(asset_id),
                            reasons=[f"alternate take {asset_id} (manual)"], alternates=base_alts,
                            script_tokens=tokens, claimed_idxs=claimed, ctx=ctx.trim_context)
    parts = trim.clean_segment(new_seg, span, spoken, lo, hi, matched, claimed,
                               ctx.regions_by_asset.get(asset_id), tokens)
    if neighbors:
        def played_words():
            ranges = [snap(s.source_in_s, s.source_out_s, ctx.timebase) for s in parts]
            return {i for i, mid in enumerate(midpoints) if any(
                start / ctx.timebase <= mid < end / ctx.timebase for start, end in ranges)}

        retained = played_words() - claimed
        floor = max([0.0, *(end / ctx.timebase for _, end in neighbor_ranges
                            if end / ctx.timebase <= midpoints[lo])])
        ceiling = min([ctx.assets[asset_id].duration_s, *(start / ctx.timebase for start, _ in neighbor_ranges
                                                       if start / ctx.timebase > midpoints[hi - 1])])
        for part in parts:
            part.source_in_s = max(part.source_in_s, floor)
            part.source_out_s = min(part.source_out_s, ceiling)
        played = played_words()
        if (any(s.source_in_s >= s.source_out_s for s in parts)
                or played & claimed or not retained <= played):
            return _st(op, "rejected", "this alternate cannot keep its words without replaying another clip")
    first = idxs[0]
    for k in reversed(idxs):
        del segs[k]
    segs[first:first] = parts
    return _st(op, "applied")


def _op_mark(op: dict, segs: list[EditSegment], ctx: EditContext) -> dict:
    """Marks target a span (speech: survives reprocess geometry) or a seg_id
    (external clips, which have no span)."""
    mark = op.get("mark", "")
    if mark not in MARKS and mark != "":
        return _st(op, "rejected", f"mark must be one of {sorted(MARKS)} or '' to clear")
    if "seg_id" in op:
        i = _index(segs, op.get("seg_id"))
        if i is None:
            return _st(op, "orphaned", f"no segment {op.get('seg_id')}")
        targets = [segs[i]]
    else:
        span_id = op.get("span_id")
        if span_id is None:
            return _st(op, "rejected", "mark requires a span_id or a seg_id")
        targets = [s for s in segs if s.span_id == span_id]
        if not targets:
            return _st(op, "orphaned", f"no segment for span {span_id}")
    for s in targets:
        s.markers = [m for m in s.markers if m not in MARKS]
        if mark:
            s.markers.append(mark)
    return _st(op, "applied")


def _op_insert(op: dict, segs: list[EditSegment], ctx: EditContext) -> dict:
    """Insert an External Clip after `after_seg_id` (or at the sentinel "start").
    The payload is the clip's ONLY persistence: absolute path + the minted
    insert_seg_id. A vanished anchor orphans (matches stale-op semantics); a bad
    file rejects at the trust boundary."""
    seg_id = op.get("insert_seg_id")
    if not seg_id:
        return _st(op, "rejected", "insert is missing its minted insert_seg_id")
    if _index(segs, seg_id) is not None:
        return _st(op, "rejected", f"seg_id {seg_id} already exists on the timeline")
    anchor = op.get("after_seg_id")
    if anchor == "start":
        at = 0
    else:
        i = _index(segs, anchor)
        if i is None:
            return _st(op, "orphaned", f"anchor segment {anchor} no longer exists")
        at = i + 1
    try:
        asset = ingest.external_asset(str(op.get("path", "")), ctx.timebase)
    except ingest.ExternalMediaError as e:
        return _st(op, "rejected", str(e))
    known = ctx.assets.get(asset.id)
    if known is not None and known.path != asset.path:
        return _st(op, "rejected", f"asset id {asset.id} collides with {known.path}")
    ctx.assets[asset.id] = asset
    segs.insert(at, EditSegment(
        asset_id=asset.id, span_id=None, source_in_s=0.0, source_out_s=asset.duration_s,
        handle_before_ms=0, handle_after_ms=0, confidence=1.0,
        reasons=[f"external clip {asset.filename}"], kind="external", seg_id=seg_id))
    return _st(op, "applied")


HANDLERS = {"adjust": _op_adjust, "restore_pause": _op_restore_pause, "split": _op_split,
            "merge": _op_merge, "delete": _op_delete, "drop_span": _op_drop_span,
            "alternate": _op_alternate, "mark": _op_mark, "insert": _op_insert}
FOOTPRINT_KINDS = {'adjust', 'restore_pause', 'merge', 'alternate', 'mark'}
GROUP_KINDS = {'timeline_edit', 'overlay_props', 'overlay_effect', 'overlay_effect_set', *FOOTPRINT_KINDS}
GROUP_OPS = 256


def validate_group(op):
    if op.get('kind') != 'group' or op.keys() - {'id', 'kind', 'ops', 'chat', 'graphics', 'footprint'}:
        raise ValueError('A grouped edit has only id, kind, ops, chat, graphics and footprint')
    if 'footprint' in op and op['footprint'] is not True:
        raise ValueError('A grouped footprint must be true')
    ops = op.get('ops')
    if not isinstance(ops, list) or not 1 <= len(ops) <= GROUP_OPS:
        raise ValueError(f'A grouped edit holds 1 to {GROUP_OPS} operations')
    for inner in ops:
        if (not isinstance(inner, dict) or not isinstance(inner.get('kind'), str)
                or inner['kind'] not in GROUP_KINDS or inner.keys() & {'id', 'graphics', 'footprint'}):
            raise ValueError('Group operations must be a layout batch, clip settings or talking-head edit, without id, graphics or footprint')
        if inner['kind'] == 'timeline_edit':
            if inner.get('action') != 'batch':
                raise ValueError('A grouped layout edit must be a batch')
        elif inner['kind'] in FOOTPRINT_KINDS:
            from .tracks import finite
            if op.get('footprint') is not True:
                raise ValueError('Talking-head edits need a footprint group')
            if inner['kind'] == 'restore_pause' and (not finite(inner.get('ms')) or not 0 < inner['ms'] <= 10000):
                raise ValueError('A grouped pause needs ms greater than zero and at most 10000')
            if inner['kind'] == 'adjust' and (inner.get('edge') not in {'in', 'out', 'slip'} or not finite(inner.get('delta_ms'))):
                raise ValueError('A grouped adjustment needs an in, out or slip edge and finite delta_ms')
        else:
            validate_overlay_operation({**inner, 'id': 1})


def group_ids(op):
    return [{**inner, **({'footprint': True} if op.get('footprint') and inner['kind'] in FOOTPRINT_KINDS else {}),
             'id': op['id'] if k == 0 or inner['kind'] in OVERLAY_KINDS else f"{op['id']}g{k}"}
            for k, inner in enumerate(op['ops'])]


def _accepting(op, accepting_op_id):
    return accepting_op_id is not None and str(op['id']).partition('g')[0] == str(accepting_op_id)


def _apply_footprint(op, handler, segs, layout, overlays, ctx, media):
    from .tracks import clamp_fades, default_layout, follow_fades, footprint, project_layout, replace_footprint

    if op['kind'] == 'mark':
        return handler(op, segs, ctx), segs, overlays, layout
    index = _index(segs, op.get('seg_id'))
    if op['kind'] == 'alternate':
        targets = [s for s in segs if s.span_id == op.get('span_id')]
    else:
        targets = [] if index is None else segs[index:index+(2 if op['kind'] == 'merge' else 1)]
    ids = ['segment:'+s.seg_id for s in targets]
    try:
        old, first, last = footprint(layout, ids, ctx.assets)
    except ValueError as exc:
        return _st(op, 'rejected', str(exc)), segs, overlays, layout
    videos = sorted((c for c in old if c['kind'] == 'video'), key=lambda c: c['start_frame'])
    if op['kind'] == 'merge' and len({c['speed'] for c in videos}) > 1:
        return _st(op, 'rejected', 'Cannot merge clips with different speed. Match their speed first.'), segs, overlays, layout
    point = first if op.get('edge') == 'in' else last
    if op['kind'] == 'merge':
        point = videos[0]['start_frame']+videos[0]['duration_frames']
    capped = ''
    if op['kind'] in {'adjust', 'restore_pause'}:
        segment = segs[index]
        edge = op.get('edge', 'out')
        delta = op['ms']*(1 if edge == 'out' else -1) if op['kind'] == 'restore_pause' else op['delta_ms']
        if edge in {'in', 'out'}:
            peers = [s for s in segs if s is not segment and s.asset_id == segment.asset_id]
            ceiling = min((max(s.source_in_s, segment.source_out_s) for s in peers if s.source_out_s > segment.source_out_s+1e-8),
                          default=ctx.assets[segment.asset_id].duration_s)
            floor = max((min(s.source_out_s, segment.source_in_s) for s in peers if s.source_in_s < segment.source_in_s-1e-8), default=0)
            room = ceiling-segment.source_out_s if edge == 'out' else segment.source_in_s-floor
            outward = delta > 0 if edge == 'out' else delta < 0
            if outward and abs(delta) > room*1000:
                delta = max(0, room)*1000*(1 if edge == 'out' else -1)
                capped = 'stopped where the next clip from this take starts' if edge == 'out' else 'stopped where the previous clip from this take ends'
            speed = videos[0]['speed']
            if speed != 1:
                frames = round(abs(delta)*ctx.timebase/(1000*speed))
                if outward:
                    frames = min(frames, max(0, math.floor(room*ctx.timebase/speed+1e-8)))
                delta = math.copysign(frames*speed*1000/ctx.timebase, delta)
            op = {**op, **({'ms': abs(delta)} if op['kind'] == 'restore_pause' else {'delta_ms': delta})}
    new_segs = deepcopy(segs)
    entry = handler(op, new_segs, ctx)
    if entry['status'] not in {'applied', 'clamped'}:
        return entry, segs, overlays, layout
    if capped:
        entry = _st(op, 'clamped', capped)
    if op['kind'] == 'adjust' and op['edge'] == 'slip' and videos[0]['speed'] == 1:
        slipped = new_segs[index]
        count = videos[0]['duration_frames']
        start = snap(slipped.source_in_s, slipped.source_out_s, ctx.timebase)[0]
        limit = math.floor(ctx.assets[slipped.asset_id].duration_s*ctx.timebase+1e-8)-count
        slipped.source_in_s = max(0, min(start, limit))/ctx.timebase
        slipped.source_out_s = slipped.source_in_s+count/ctx.timebase
    if op['kind'] == 'merge' and videos[0]['speed'] != 1:
        merged = new_segs[index]
        length = (merged.source_out_s-merged.source_in_s)*ctx.timebase
        merged.timeline_speed = length/max(1, round(length/videos[0]['speed']))
    baseline = default_layout(new_segs, overlays, ctx.assets, ctx.timebase)
    new_ids = {'segment:'+s.seg_id for s in new_segs if s.span_id == op['span_id']} if op['kind'] == 'alternate' else {ids[0]}
    parts = [deepcopy(c) for c in baseline['clips'] if c['id'] in new_ids or c['id'].removeprefix('audio:') in new_ids]
    old_by_id = {c['id']: c for c in old}
    if op['kind'] == 'alternate':
        if any(not math.isclose(c['speed'], 1.0, rel_tol=0, abs_tol=1e-8) for c in videos):
            return _st(op, 'rejected', 'This sentence has a speed change. Reset its speed before swapping the read.'), segs, overlays, layout
        if any(c.get('effects') for c in videos):
            return _st(op, 'rejected', 'This sentence has clip effects. Remove them before swapping the read.'), segs, overlays, layout
        motion = lambda c: c.get('motion') or dict(offset_x=0, offset_y=0, scale=1)
        if (any(c['opacity'] != videos[0]['opacity'] or motion(c) != motion(videos[0]) for c in videos)
                or any(c.get('video_fade_in_frames', 0) for c in videos[1:])
                or any(c.get('video_fade_out_frames', 0) for c in videos[:-1])):
            return _st(op, 'rejected', 'The pieces of this sentence have different framing, opacity or fades inside it. Make them the same, then swap the read.'), segs, overlays, layout
        audios = [c for c in old if c['kind'] == 'audio']
        if (any(c['visible'] != videos[0]['visible'] for c in videos)
                or len({c.get('link_id') is None for c in old}) > 1
                or any((c['visible'], c['suppressed']) != (audios[0]['visible'], audios[0]['suppressed']) for c in audios)):
            return _st(op, 'rejected', 'The pieces of this sentence have different visibility, sound or link settings. Make them the same, then swap the read.'), segs, overlays, layout
        new_videos = [c for c in parts if c['kind'] == 'video']
        audio = audios[0] if audios else None
        for part in parts:
            if videos[0].get('link_id') is None:
                part['link_id'] = None
            if part['kind'] == 'video':
                part['visible'] = videos[0]['visible']
                part['opacity'] = videos[0]['opacity']
                if videos[0].get('motion') is not None:
                    part['motion'] = deepcopy(videos[0]['motion'])
            elif audio is not None:
                part['visible'] = audio['visible']
                part['suppressed'] = audio['suppressed']
        new_videos[0]['video_fade_in_frames'] = videos[0].get('video_fade_in_frames', 0)
        new_videos[-1]['video_fade_out_frames'] = videos[-1].get('video_fade_out_frames', 0)
        for part in new_videos:
            clamp_fades(part)
    else:
        for k, part in enumerate(parts):
            keys = ['source_in_s', 'source_out_s', 'duration_frames', 'speed']
            if part['kind'] == 'audio':
                keys += ['audio_fade_in_frames', 'audio_fade_out_frames']
            parts[k] = {**deepcopy(old_by_id[part['id']]), **{key: part[key] for key in keys}}
            clamp_fades(parts[k])
    try:
        result = replace_footprint(layout, old, parts, first, last, point, str(op['id']), ctx.assets, ctx.timebase, media,
                                   keep_covered=op['kind'] == 'alternate', frame_size=ctx.frame_size)
    except ValueError as exc:
        return _st(op, 'rejected', str(exc)), segs, overlays, layout
    new_segs, overlays = project_layout(result, new_segs, overlays)
    follow_fades(result, default_layout(new_segs, overlays, ctx.assets, ctx.timebase))
    result['baseline'] = default_layout(new_segs, overlays, ctx.assets, ctx.timebase)
    return entry, new_segs, overlays, result


def extra_line_op(note, ctx):
    asset, spoken, timebase = ctx.assets[note['asset_id']], ctx.spoken_by_asset[note['asset_id']], ctx.timebase
    line = build_segment(asset.id, Sentence(0, 0, 0, 0), spoken, note['lo'], note['hi'], 1.0, ctx.assets,
                         regions=ctx.regions_by_asset.get(asset.id))
    # Transcript times drift, and Review counts a word by its middle.
    first, last = ((spoken[i].start + spoken[i].end) / 2 for i in (note['lo'], note['hi'] - 1))
    lo, hi = max(0, min(line.source_in_s, first - 1 / timebase)), min(asset.duration_s, max(line.source_out_s, last + 1 / timebase))
    return {'kind': 'put_back', 'asset_id': asset.id, 'source_sha256': asset.sha256,
            'source_in_s': round(lo * timebase) / timebase, 'source_out_s': round(hi * timebase) / timebase}


def _put_back(op, segs, layout, overlays, ctx, media):
    from .tracks import copy_layout, default_layout, fade_fields, follow_fades, footprint, project_layout, replace_footprint

    asset, lo, hi = ctx.assets.get(op['asset_id']), op['source_in_s'], op['source_out_s']
    if asset is None or asset.sha256 != op['source_sha256']:
        raise ValueError('The take of this line is missing or its file changed.')
    layout = copy_layout(layout)
    clips = {c['id']: c for c in layout['clips']}
    speech = [c for c in clips.values() if c['asset_id'] == asset.id and c['kind'] == 'video' and c['origin_kind'] == 'segment']
    before = [c['source_out_s'] for c in speech if c['source_in_s'] + c['source_out_s'] < lo + hi]
    after = [c['source_in_s'] for c in speech if c['source_in_s'] + c['source_out_s'] >= lo + hi]
    start, end = max([lo, *before]), min([hi, *after])
    if end - start < (hi - lo) / 2:
        return None
    main = {t['id'] for t in layout['tracks'] if t['required']}
    near = min((c for c in speech if c['track_id'] in main), default=None,
               key=lambda c: max(start - c['source_out_s'], c['source_in_s'] - end))
    if near is None:
        raise ValueError('No clip of this take is left on V1.')
    out = near['source_out_s'] <= start
    point = footprint(layout, [near['id']], ctx.assets)[1 + out]
    index = _index(segs, near['origin_id'])
    line = EditSegment(asset.id, segs[index].span_id, start, end, 0, 0, 1.0, ['put back from Review'],
                       alternates=segs[index].alternates, seg_id=f"back:{op['id']}",
                       timeline_speed=op.get('speed', near['speed']))
    segs = [*segs[:index + out], line, *segs[index + out:]]
    parts = [c for c in default_layout(segs, overlays, ctx.assets, ctx.timebase)['clips'] if c['origin_id'] == line.seg_id]
    for part, twin in zip(parts, (near, clips.get('audio:' + near['id']))):
        part.update({key: twin[key] for key in ('visible', 'opacity', 'motion', 'suppressed') if key in twin})
    fade = fade_fields(near)[out]
    parts[0][fade] = min(near.pop(fade, 0), parts[0]['duration_frames'])
    result = replace_footprint(layout, [], parts, point, point, point, str(op['id']), ctx.assets, ctx.timebase, media,
                               frame_size=ctx.frame_size)
    segs, overlays = project_layout(result, segs, overlays)
    result['baseline'] = {**layout['baseline'], 'clips': [*layout['baseline']['clips'], *parts]}
    follow_fades(result, default_layout(segs, overlays, ctx.assets, ctx.timebase))
    return segs, overlays, result


@dataclass
class ReplayState:
    segments: list[EditSegment]
    log: list[dict]
    assets: dict
    corrections: list[dict] = field(default_factory=list)
    constraints: list[dict] = field(default_factory=list)
    media: dict = field(default_factory=dict)
    overlays: list = field(default_factory=list)
    layout: dict | None = None
    checkpoint: ReplayState | None = field(default=None, compare=False, repr=False)
    behind: bool = field(default=False, compare=False)
    marks: list = field(default_factory=list, compare=False, repr=False)
    resized: tuple | None = None


def apply_group(state: ReplayState, op: dict, ctx: EditContext, accepting_op_id: int | None = None) -> ReplayState:
    try:
        validate_group(op)
        start = deepcopy(state)
        if op.get('footprint') and start.layout is None:
            from .tracks import default_layout, project_layout
            baseline = default_layout(start.segments, start.overlays, ctx.assets, ctx.timebase, ctx.template)
            start.layout = {**baseline, 'baseline': baseline}
            start.segments, start.overlays = project_layout(start.layout, start.segments, start.overlays)
        trial = replay_edits([], group_ids(op), replace(ctx, graphics=None), start=start, accepting_op_id=accepting_op_id)
        entries = trial.log[len(state.log):]
        failed = next((entry for entry in entries if entry['status'] not in {'applied', 'clamped'}), None)
        if failed is None and len(entries) == len(op['ops']):
            return replace(trial.checkpoint, log=state.log + [_st(op, 'applied')])
        note = failed['note'] if failed is not None else 'The grouped edit did not apply every operation'
    except (HistoryError, ValueError) as exc:
        note = str(exc)
    return replace(state, log=state.log + [_st(op, 'orphaned', note)])


def _snapshot(op, ctx):
    from .words import source_words

    if not ctx.source_generation or op.get("source_generation") != ctx.source_generation:
        raise HistoryError("AI snapshot does not match the current source generation")
    if not all(isinstance(op.get(key), list) for key in ("segments", "corrections", "constraints")):
        raise HistoryError("AI snapshot must contain segments, corrections, and constraints")
    segments = []
    ids = set()
    for data in op["segments"]:
        seg = EditSegment(**data)
        if not isinstance(seg.seg_id, str) or not seg.seg_id or seg.seg_id in ids:
            raise HistoryError("AI snapshot clip IDs must be nonempty and unique")
        if seg.asset_id not in ctx.assets or seg.kind not in {"source", "speech", "external"}:
            raise HistoryError("AI snapshot contains an unknown source or clip kind")
        if seg.kind == "speech" and seg.span_id not in ctx.span_by_id:
            raise HistoryError("AI snapshot references an unknown script sentence")
        if seg.kind != "speech" and seg.span_id is not None:
            raise HistoryError("Source and external clips cannot claim a script sentence")
        if not all(type(t) in (int, float) and math.isfinite(t)
                   for t in (seg.source_in_s, seg.source_out_s, seg.confidence, seg.timeline_speed)) or seg.timeline_speed <= 0:
            raise HistoryError("AI snapshot has invalid clip measurements")
        if not 0 <= seg.source_in_s < seg.source_out_s <= ctx.assets[seg.asset_id].duration_s:
            raise HistoryError("AI snapshot clip is outside its source")
        if any(value is not None and (type(value) not in (int, float) or not math.isfinite(value)
                                      or not 0 <= value <= ctx.assets[seg.asset_id].duration_s)
               for value in (seg.quiet_in_s, seg.quiet_out_s)):
            raise HistoryError("AI snapshot contains invalid quiet boundaries")
        if not 0 <= seg.confidence <= 1 or any(
            not isinstance(items, list) or any(not isinstance(s, str) for s in items)
            for items in (seg.reasons, seg.markers)
        ):
            raise HistoryError("AI snapshot contains invalid clip metadata")
        ids.add(seg.seg_id)
        segments.append(seg)
    for correction in op["corrections"]:
        if not isinstance(correction, dict) or correction.get("asset_id") not in ctx.spoken_by_asset:
            raise HistoryError("Text correction references an unknown source")
        if not isinstance(correction.get("original"), str) or not isinstance(correction.get("reason"), str):
            raise HistoryError("Text corrections must preserve the original text and a reason")
        words = ctx.spoken_by_asset[correction["asset_id"]]
        lo, hi = correction.get("word_lo"), correction.get("word_hi")
        if type(lo) is not int or type(hi) is not int or not 0 <= lo < hi <= len(words):
            raise HistoryError("Text correction references an invalid word range")
        original = " ".join(w.text.strip() for w in words[lo:hi])
        if correction["original"] != original:
            raise HistoryError(f"Text correction original does not match its source anchors; expected {original!r}")
    source_words(ctx.spoken_by_asset, op["corrections"])
    for constraint in op["constraints"]:
        if not isinstance(constraint, dict) or constraint.get("asset_id") not in ctx.assets:
            raise HistoryError("Keep instruction references an unknown source")
        start, end = constraint.get("start"), constraint.get("end")
        if not all(type(t) in (int, float) and math.isfinite(t) for t in (start, end)):
            raise HistoryError("Invalid keep interval")
        if not 0 <= start < end <= ctx.assets[constraint["asset_id"]].duration_s:
            raise HistoryError("Keep interval is outside its source")
        remaining = start
        for segment in sorted((s for s in segments if s.asset_id == constraint["asset_id"]),
                              key=lambda s: s.source_in_s):
            if segment.source_in_s <= remaining:
                remaining = max(remaining, segment.source_out_s)
        if remaining < end - 1e-8:
            raise HistoryError("AI snapshot removes a protected source interval")
    return segments


SCRIPT_CHANGED = ('The script changed after cue corrections. Restore the prior script or recover a history revision '
                  'before those corrections, then explicitly reprocess.')


def check_script_corrections(ops, script_sha):
    if any(op.get('kind') == 'correct' and op.get('correction', {}).get('script_sha') not in (None, script_sha)
           for op in ops):
        raise HistoryError(SCRIPT_CHANGED)


def sequence_start_op(state, ctx, assets, script_sha, source_generation, *, keep_tracks):
    segments = [{**asdict(s), 'source_sha256': assets[s.asset_id].sha256,
                 **({'path': assets[s.asset_id].path} if s.kind == 'external' else {})} for s in state.segments]
    layout, overlays = None, []
    if keep_tracks:
        media = {**ctx.initial_media, **state.media}.values()
        graphics = {e.asset.id for e in media if e.role == 'motion_graphics'}
        overlays = [asdict(c) for c in state.overlays if c.asset_id not in graphics]
        if state.layout is not None:
            layout = _without_assets(state.layout, graphics)
    clips = [*(layout['clips'] if layout is not None else []), *overlays]
    return {'kind': 'sequence_start', 'source_generation': source_generation, 'script_sha': script_sha,
            'segments': segments, 'corrections': deepcopy(state.corrections),
            'constraints': deepcopy(state.constraints), 'layout': layout, 'overlays': overlays,
            'fingerprints': {c['asset_id']: assets[c['asset_id']].sha256 for c in clips if c['asset_id'] in assets}}


def _without_assets(layout, asset_ids, seg_ids=()):
    def kept(clips):
        return [c for c in clips if c['asset_id'] not in asset_ids and c.get('origin_id') not in seg_ids]
    result = {**deepcopy(layout), 'clips': kept(layout['clips'])}
    if 'baseline' in layout:
        result['baseline'] = {**deepcopy(layout['baseline']), 'clips': kept(layout['baseline']['clips'])}
    return result


def _clock(seconds):
    return f'{int(seconds) // 60:02d}:{int(seconds) % 60:02d}'


def _relink(seg, ctx):
    words = [w for w in ctx.corrected.get(seg.asset_id, [])
             if seg.source_in_s <= (w.start + w.end) / 2 < seg.source_out_s and w.span_id in ctx.span_by_id]
    counts = {}
    for word in words:
        counts[word.span_id] = counts.get(word.span_id, 0) + 1
    if not counts:
        return replace(seg, kind='source', span_id=None)
    best = max(counts.values())
    return replace(seg, span_id=min(span for span, n in counts.items() if n == best))


def _sequence_start(op, ctx):
    from .broll_timeline import _decode_clip
    from .transcript import merge_correction, script_projection, validate_correction

    warnings, dropped, bad_assets, segments = [], {}, set(), []
    relink = ctx.source_generation is None and op.get('script_sha') != ctx.script_sha
    for data in op['segments']:
        data = dict(data)
        sha, path = data.pop('source_sha256'), data.pop('path', None)
        seg = EditSegment(**data)
        asset = ctx.assets.get(seg.asset_id)
        if asset is None and seg.kind == 'external' and path:
            try:
                probed = ingest.external_asset(str(path), ctx.timebase)
            except ingest.ExternalMediaError:
                probed = None
            if probed is not None and probed.id == seg.asset_id:
                ctx.assets[probed.id] = asset = probed
        changed = asset is None or asset.sha256 != sha
        if changed or not 0 <= seg.source_in_s < seg.source_out_s <= asset.duration_s:
            if changed:
                bad_assets.add(seg.asset_id)
            name = asset.filename if asset is not None else Path(path or seg.asset_id).name
            dropped.setdefault(seg.asset_id, [name, set()])[1].add(seg.seg_id)
            continue
        if relink and seg.kind == 'speech':
            linked = _relink(seg, ctx)
            if linked.kind == 'source':
                warnings.append(f'A piece of {asset.filename} at {_clock(seg.source_in_s)} no longer matches a script '
                                'sentence; it stays as a plain source piece, so its sound mix and word fixes changed with it.')
            seg = linked
        segments.append(seg)
    for asset_id, sha in op.get('fingerprints', {}).items():
        asset = ctx.assets.get(asset_id)
        if asset is None or asset.sha256 != sha:
            bad_assets.add(asset_id)
            dropped.setdefault(asset_id, [asset.filename if asset is not None else asset_id, set()])
    clips = op['layout']['clips'] if op['layout'] is not None else op['overlays']
    for asset_id, (name, seg_ids) in dropped.items():
        placed = {c.get('origin_id') or c.get('id') or c.get('clip_id') for c in clips if c['asset_id'] == asset_id} - seg_ids
        count = len(seg_ids) + (len(placed) if asset_id in bad_assets else 0)
        warnings.append(f'Take {name} changed since this sequence was made; {count} piece(s) were left out. '
                        'Put the original file back to bring them back.')
    dropped_ids = {i for _, ids in dropped.values() for i in ids}
    corrections = []
    for correction in op['corrections']:
        try:
            validate_correction(correction, ctx)
            merged = merge_correction(corrections, correction)
            script_projection(ctx, merged)
            corrections = merged
        except (ValueError, KeyError, TypeError):
            warnings.append(f'The word fix “{correction.get("original", "")}” → “{correction.get("text", "")}” '
                            'no longer matches its words and is switched off.')
    constraints = [deepcopy(c) for c in op['constraints']
                   if c.get('asset_id') in ctx.assets and c.get('asset_id') not in bad_assets]
    overlays = [c for c in (_decode_clip(d) for d in op['overlays']) if c.asset_id not in bad_assets]
    layout = _without_assets(op['layout'], bad_assets, dropped_ids) if op['layout'] is not None else None
    return segments, corrections, constraints, layout, overlays, warnings


def replay_edits(base: list[EditSegment], ops: list[dict], ctx: EditContext, *,
                 accepting_op_id: int | None = None, start: ReplayState | None = None,
                 mark_every: int = 0) -> ReplayState:
    if start is None:
        ctx = replace(ctx, assets=dict(ctx.assets))
        segs = [replace(s, seg_id=s.seg_id or str(s.span_id), markers=list(s.markers),
                        reasons=list(s.reasons), alternates=list(s.alternates)) for s in base]
        # ops target segments by seg_id and _index returns the first match — a
        # duplicate would make every op silently hit only one of the twins
        seen: dict[str, int] = {}
        for k, s in enumerate(segs):
            n = seen.get(s.seg_id, 0)
            seen[s.seg_id] = n + 1
            if n:
                segs[k] = replace(s, seg_id=f"{s.seg_id}~{n}")
        log: list[dict] = []
        corrections, constraints = [], []
        media = deepcopy(ctx.initial_media)
        overlays = []
        layout = None
        resized = None
        ctx.assets.update({entry.asset.id: entry.asset for entry in media.values()})
    else:
        resized = start.resized
        ctx = replace(ctx, assets=dict(start.assets), frame_size=resized or ctx.frame_size)
        segs, log = deepcopy(start.segments), list(start.log)
        corrections, constraints, media = start.corrections, start.constraints, start.media
        overlays, layout = start.overlays, start.layout
    marks = []
    for k, op in enumerate(ops):
        if k and mark_every and k % mark_every == 0:
            marks.append((len(ops) - k, pickle.dumps(ReplayState(segs, log, ctx.assets, corrections, constraints,
                                                                 media, overlays, layout, resized=resized))))
        from .tracks import default_layout, sync_layout, apply_layout, project_layout, merge_video_fades, follow_fades, insert_intro, validate_layout, occupied
        baseline = default_layout(segs, overlays, ctx.assets, ctx.timebase, ctx.template)
        layout = sync_layout(layout, baseline, ctx.assets)
        if 'graphics' in op and ctx.sequence == MAIN:
            from .motion_graphics import apply_facts, decode_facts
            segs, overlays, layout, media, ctx.assets, _ = apply_facts(
                segs, overlays, layout, media, ctx.assets, decode_facts(op['graphics']), ctx.timebase)
            baseline = default_layout(segs, overlays, ctx.assets, ctx.timebase, ctx.template)
        if op.get('kind') == 'resize':
            from .tracks import scale_positions
            resized = (op['width'], op['height'])
            if layout is not None:
                layout = {**layout, 'clips': scale_positions(layout['clips'], op['from'], resized)}
            ctx = replace(ctx, frame_size=resized)
            log.append(_st(op, 'applied'))
            continue
        if op.get('kind') == 'timeline_edit':
            try:
                layout = apply_layout(layout or {**baseline, 'baseline': baseline}, op, ctx.assets, ctx.timebase, media.values(),
                                      strict=_accepting(op, accepting_op_id), frame_size=ctx.frame_size)
                segs, overlays = project_layout(layout, segs, overlays)
                follow_fades(layout, default_layout(segs, overlays, ctx.assets, ctx.timebase))
                log.append(_st(op, 'applied'))
            except (ValueError, TypeError, KeyError, OverflowError) as exc:
                log.append(_st(op, 'rejected', str(exc)))
            continue
        if op.get('kind') == 'put_back':
            try:
                placed = _put_back(op, segs, layout or {**baseline, 'baseline': baseline}, overlays, ctx, media.values())
                segs, overlays, layout = placed or (segs, overlays, layout)
                note = '' if placed else 'This line already plays in the cut.'
                log.append(_st(op, 'rejected' if note and _accepting(op, accepting_op_id) else 'applied', note))
            except ValueError as exc:
                log.append(_st(op, 'orphaned', str(exc)))
            continue
        if op.get('kind') == 'group':
            state = apply_group(ReplayState(segs, log, ctx.assets, corrections, constraints, media, overlays, layout), op, ctx,
                                accepting_op_id if op['id'] == accepting_op_id else None)
            segs, log, ctx.assets = state.segments, state.log, state.assets
            corrections, constraints, media = state.corrections, state.constraints, state.media
            overlays, layout = state.overlays, state.layout
            continue
        if op.get("kind") == "broll_replace":
            from .broll_run import apply_replace
            try:
                overlays = apply_replace(overlays, op, ctx.assets, ctx.timebase)
                log.append(_st(op, "applied"))
            except (ValueError, TypeError, KeyError) as exc:
                log.append(_st(op, "rejected", str(exc)))
            continue
        if op.get('kind') == 'screencast_update':
            from .screencast_update import replay_update
            try:
                layout, segs, overlays = replay_update(layout, segs, overlays, op, ctx.assets, ctx.timebase, media.values(),
                                                       ctx.frame_size)
                log.append(_st(op, 'applied'))
            except (ValueError, TypeError, KeyError) as exc:
                log.append(_st(op, 'rejected', str(exc)))
            continue
        if op.get("kind") in OVERLAY_KINDS:
            try:
                merged_layout = layout
                if layout is not None and op['kind'] == 'overlay_merge':
                    target = next((c for c in layout['clips'] if c['id'] == 'overlay:' + op['clip_id']), None)
                    if target is not None:
                        lane = sorted((c for c in layout['clips'] if c['track_id'] == target['track_id']), key=lambda c: c['start_frame'])
                        index = lane.index(target)
                        if index+1 < len(lane):
                            merged_layout = merge_video_fades(layout, target['id'], lane[index+1]['id'])
                overlays = apply_overlay_operation(overlays, op, ctx.assets, ctx.timebase,
                                                   separate_layers=op.get('separate_layers', False))
                layout = merged_layout
                log.append(_st(op, "applied"))
            except OverlayTargetMissing as exc:
                log.append(_st(op, "orphaned", str(exc)))
            except (ValueError, TypeError, KeyError) as exc:
                log.append(_st(op, "rejected", str(exc)))
            continue
        if op.get("kind") in {"media_add", "media_remove", "intro_place"}:
            from .broll_media import apply_media_operation
            media_ctx = replace(ctx, retain_orphaned_media=False) if op["id"] == accepting_op_id else ctx
            state = apply_media_operation(ReplayState(segs, log, ctx.assets, corrections, constraints, media, overlays, layout), op, media_ctx)
            if op['kind'] == 'intro_place' and layout is not None and state.log[-1]['status'] == 'applied':
                try:
                    placed = insert_intro(layout, default_layout(state.segments, state.overlays, state.assets, ctx.timebase),
                                          op, ctx.timebase, strict=_accepting(op, accepting_op_id))
                    validate_layout(placed, state.assets, ctx.timebase, state.media.values(), ctx.frame_size)
                    projected, shifted = project_layout(placed, state.segments, state.overlays)
                    state = replace(state, layout=placed, segments=projected, overlays=shifted)
                except (ValueError, TypeError, KeyError) as exc:
                    log.append(_st(op, 'rejected', str(exc)))
                    continue
            segs, log, ctx.assets = state.segments, state.log, state.assets
            media, overlays, layout = state.media, state.overlays, state.layout
            continue
        if op.get("kind") == "sequence_start":
            if ctx.sequence == MAIN or start is not None or op is not ops[0]:
                log.append(_st(op, "rejected", "An opening step belongs only at the start of another sequence"))
                continue
            segs, corrections, constraints, layout, overlays, warnings = _sequence_start(op, ctx)
            log.append({**_st(op, "applied"), "warnings": warnings})
            continue
        if op.get("kind") == "snapshot":
            try:
                segs = _snapshot(op, ctx)
            except (TypeError, ValueError, KeyError) as exc:
                raise HistoryError(f"Invalid AI snapshot: {exc}") from exc
            if layout is not None:
                layout = sync_layout(layout, default_layout(segs, overlays, ctx.assets, ctx.timebase),
                                     ctx.assets, ripple_narration=True)
            corrections = deepcopy(op["corrections"])
            constraints = deepcopy(op["constraints"])
            log.append(_st(op, "applied"))
            continue
        if op.get("kind") == "correct":
            from .transcript import CorrectionSourceChanged, validate_correction, merge_correction, script_projection
            try:
                if op.get("source_generation") != ctx.source_generation:
                    raise ValueError("Correction belongs to a different source generation")
                validate_correction(op["correction"], ctx)
                merged = merge_correction(corrections, op["correction"])
                script_projection(ctx, merged)
                corrections = merged
                log.append(_st(op, "applied"))
            except (ValueError, KeyError, TypeError) as exc:
                if (isinstance(exc, CorrectionSourceChanged) and op['correction'].get('scripted')
                        and ctx.source_generation is None
                        and op['correction'].get('script_sha') in (None, ctx.script_sha)
                        and op.get('id') != accepting_op_id and ctx.sequence == MAIN):
                    raise HistoryError('A saved cue correction no longer matches the transcript. Restore the prior dictionary and transcription settings, or start a new project to transcribe again.') from exc
                log.append(_st(op, "orphaned", str(exc)))
            continue
        if op.get("kind") == "unkeep":
            remaining = [c for c in constraints if constraint_id(c) != op.get("constraint_id")]
            removed = len(remaining) < len(constraints)
            log.append(_st(op, "applied" if removed else "orphaned",
                           "" if removed else "Keep instruction no longer exists"))
            constraints = remaining
            continue
        h = HANDLERS.get(op.get("kind"))
        if h is None:
            log.append(_st(op, "rejected", f"unknown op kind {op.get('kind')!r}"))
            continue
        merged_layout = layout
        if layout is not None and op.get('kind') == 'merge':
            index = _index(segs, op.get('seg_id'))
            if index is not None and index+1 < len(segs):
                identities = ['segment:' + segs[i].seg_id for i in (index, index+1)]
                try:
                    merged_layout = merge_video_fades(layout, *identities)
                except ValueError as exc:
                    log.append(_st(op, 'rejected', str(exc)))
                    continue
        try:
            changed = _take_changed(op, segs, ctx)
            if changed is None and op.get('footprint') and layout is not None and op['kind'] in FOOTPRINT_KINDS:
                entry, segs, overlays, layout = _apply_footprint(op, h, segs, merged_layout, overlays, ctx, media.values())
                log.append(entry)
                continue
            resizes = layout is not None and op['kind'] in {'adjust', 'restore_pause', 'delete', 'drop_span'}
            trial = list(segs) if resizes else segs
            if resizes and (target := _index(trial, op.get('seg_id'))) is not None:
                trial[target] = copy(trial[target])
            entry = changed or h(op, trial, ctx)
            if entry['status'] == 'applied':
                layout = merged_layout
            if resizes and entry['status'] in {'applied', 'clamped'}:
                ripples = op['kind'] != 'restore_pause'
                synced = sync_layout(layout, default_layout(trial, overlays, ctx.assets, ctx.timebase),
                                     ctx.assets, ripple_narration=ripples)
                if not _accepting(op, accepting_op_id) and occupied(synced) and not occupied(layout):
                    entry, trial = _st(op, 'orphaned', 'This edit no longer fits: it would overlap another clip on its track'), segs
                elif ripples:
                    layout = synced
            segs = trial
            log.append(entry)
        except Exception as e:                    # noqa: BLE001 — a bad op orphans, never crashes
            log.append(_st(op, "orphaned", f"{type(e).__name__}: {e}"))
    checkpoint = deepcopy(ReplayState(segs, log, ctx.assets, corrections, constraints, media, overlays, layout, resized=resized))
    from .tracks import default_layout, sync_layout
    layout = sync_layout(layout, default_layout(segs, overlays, ctx.assets, ctx.timebase), ctx.assets)
    behind = False
    if ctx.graphics is not None and ctx.sequence == MAIN:
        from .motion_graphics import apply_facts
        segs, overlays, layout, media, ctx.assets, behind = apply_facts(
            segs, overlays, layout, media, ctx.assets, ctx.graphics, ctx.timebase)
    if layout is not None:
        from .tracks import project_layout
        segs, overlays = project_layout(layout, segs, overlays)
        positions = {c['origin_id']: c['start_frame'] for c in layout['clips'] if c['kind'] == 'video' and c['origin_kind'] == 'segment'}
        for segment in segs:
            segment.timeline_start_frame = positions[segment.seg_id]
        from .tracks import validate_layout
        try:
            validate_layout(layout, ctx.assets, ctx.timebase, media.values(), ctx.frame_size)
        except ValueError as exc:
            if accepting_op_id is None:
                raise HistoryError(f'The saved track arrangement cannot be applied: {exc}') from exc
            log[-1] = _st(ops[-1], 'rejected', str(exc))
    return ReplayState(segs, log, ctx.assets, corrections, constraints, media, overlays, layout, checkpoint, behind, marks, resized)


def replay_media(history, initial_media: dict, graphics: dict | None = None, *, whole_bin=False) -> ReplayState:
    kinds = {"media_add", "media_remove", "intro_place", *OVERLAY_KINDS}
    if any(op.get('kind') == 'group' for op in history.active):
        kinds.update({'group', 'timeline_edit', 'broll_replace', 'screencast_update'})
    ops = [op if op.get("kind") in kinds else {"id": op["id"], "kind": "media_add", "entries": [], "graphics": op["graphics"]}
           for op in history.active if op.get("kind") in kinds or "graphics" in op]
    return replay_edits([], ops, EditContext({}, {}, {}, initial_media=initial_media, retain_orphaned_media=True,
                                             graphics=graphics, whole_bin=whole_bin))


def apply_edit_log(base: list[EditSegment], ops: list[dict],
                   ctx: EditContext) -> tuple[list[EditSegment], list[dict], dict]:
    state = replay_edits(base, ops, ctx)
    return state.segments, state.log, state.assets


class HistoryError(ValueError):
    pass


@dataclass(frozen=True)
class EditHistory:
    ops: list[dict] = field(default_factory=list)
    cursor: int = 0
    next_id: int = 1
    revision: int = 0
    source_generation: str | None = None

    @property
    def active(self):
        return deepcopy(self.ops[:self.cursor])

    def append(self, op):
        return EditHistory(self.active + [{**deepcopy(op), "id": self.next_id}],
                           self.cursor + 1, self.next_id + 1, self.revision + 1, self.source_generation)

    @property
    def floor(self):
        return 1 if self.ops and self.ops[0]["kind"] == "sequence_start" else 0

    def move(self, delta):
        if delta not in (-1, 1) or not self.floor <= self.cursor + delta <= len(self.ops):
            raise HistoryError("Nothing to undo" if delta == -1 else "Nothing to redo")
        return replace(self, cursor=self.cursor + delta, revision=self.revision + 1)

    def status(self):
        return {"revision": self.revision, "can_undo": self.cursor > self.floor,
                "can_redo": self.cursor < len(self.ops)}


def only_resizes(ops):
    return all(op['kind'] == 'resize' for op in ops)


def _validate_history(data):
    if not isinstance(data, dict):
        raise HistoryError("Edit history must be an object")
    if "schema_version" in data and (type(data["schema_version"]) is not int or data["schema_version"] not in (1, 2)):
        raise HistoryError(f"Unsupported edit history version: {data['schema_version']}")
    try:
        json.dumps(data, allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise HistoryError("Edit history contains invalid values") from exc
    ops = data.get("ops", [])
    if not isinstance(ops, list):
        raise HistoryError("Edit history operations must be an array")
    ids = []
    for op in ops:
        if not isinstance(op, dict) or type(op.get("id")) is not int or op["id"] < 1:
            raise HistoryError("Every edit must have a positive integer ID")
        if op.get("kind") not in {*HANDLERS, *OVERLAY_KINDS, "snapshot", "correct", "unkeep", "media_add", "media_remove", "intro_place", "broll_replace", "screencast_update", "timeline_edit", "group", "put_back", "sequence_start", "resize"}:
            raise HistoryError(f"Unsupported edit operation: {op.get('kind')}")
        if op['kind'] == 'sequence_start':
            _validate_sequence_start(op, op is ops[0])
        if op['kind'] != 'group' and 'footprint' in op:
            raise HistoryError('Only a group may carry footprint')
        if op['kind'] == 'group':
            try:
                validate_group(op)
            except ValueError as exc:
                raise HistoryError(f'Invalid grouped edit: {exc}') from exc
        if op['kind'] == 'resize':
            from .tracks import is_size
            if not is_size(op.get('from')) or not is_size([op.get('width'), op.get('height')]):
                raise HistoryError('Invalid size change: it needs the old and the new width and height')
        if op['kind'] == 'put_back':
            from .tracks import finite
            lo, hi, speed = (op.get(key) for key in ('source_in_s', 'source_out_s', 'speed'))
            if (not all(isinstance(op.get(key), str) for key in ('asset_id', 'source_sha256'))
                    or not all(map(finite, (lo, hi, speed))) or not 0 <= lo < hi or speed <= 0):
                raise HistoryError('Invalid put back edit: it needs a take, a range in its file and a speed')
        if op['kind'] == 'broll_replace':
            from .broll_run import validate_replace
            try:
                validate_replace(op)
            except (ValueError, TypeError, KeyError) as exc:
                raise HistoryError(f'Invalid B-roll replacement: {exc}') from exc
        if op['kind'] == 'screencast_update':
            from .screencast_update import validate_update
            try:
                validate_update(op)
            except (ValueError, TypeError, KeyError) as exc:
                raise HistoryError(f'Invalid screencast update: {exc}') from exc
        if op['kind'] in OVERLAY_KINDS:
            try:
                validate_overlay_operation(op)
            except (ValueError, TypeError, KeyError) as exc:
                raise HistoryError(f'Invalid overlay operation: {exc}') from exc
        if 'graphics' in op:
            from .motion_graphics import decode_facts
            try:
                decode_facts(op['graphics'])
            except (ValueError, TypeError, KeyError) as exc:
                raise HistoryError(f'Invalid graphics facts: {exc}') from exc
        if op['kind'] in {'media_add', 'media_remove', 'intro_place'}:
            from .broll_media import validate_media_operation
            try:
                validate_media_operation(op)
            except (ValueError, TypeError, KeyError) as exc:
                raise HistoryError(f'Invalid media operation: {exc}') from exc
        if op['kind'] == 'snapshot':
            outcomes = op.get('feedback_outcomes', [])
            if not isinstance(outcomes, list):
                raise HistoryError('Feedback outcomes must be an array')
            seen = set()
            for outcome in outcomes:
                if (not isinstance(outcome, dict) or not isinstance(outcome.get('id'), str)
                        or not outcome['id'] or type(outcome.get('version')) is not int or outcome['version'] < 1
                        or outcome.get('status') not in ('applied', 'unresolved', 'skipped')
                        or not isinstance(outcome.get('reason'), str) or not outcome['reason'].strip()):
                    raise HistoryError('Invalid feedback outcome in AI snapshot')
                identity = (outcome['id'], outcome['version'])
                if identity in seen:
                    raise HistoryError('Duplicate feedback outcome in AI snapshot')
                seen.add(identity)
        ids.append(op["id"])
    if len(set(ids)) != len(ids):
        raise HistoryError("Duplicate edit operation ID")
    history = EditHistory(ops, data.get("cursor", len(ops)),
                          data.get("next_id", max(ids, default=0) + 1), data.get("revision", 0),
                          data.get("source_generation"))
    if history.source_generation is not None and (
        not isinstance(history.source_generation, str)
        or not re.fullmatch(r"[a-f0-9]{64}", history.source_generation)
    ):
        raise HistoryError("Invalid history source generation")
    if any(type(v) is not int for v in (history.cursor, history.next_id, history.revision)):
        raise HistoryError("Invalid edit history counters")
    if not 0 <= history.cursor <= len(ops) or history.next_id <= max(ids, default=0) or history.revision < 0:
        raise HistoryError("Invalid edit history position or IDs")
    if "schema_version" in data and not {"ops", "cursor", "next_id", "revision"} <= data.keys():
        raise HistoryError("Incomplete versioned edit history")
    return history


def _validate_sequence_start(op, first):
    if not first:
        raise HistoryError("An opening step belongs only at the start of another sequence")
    if (not all(isinstance(op.get(key), list) for key in ("segments", "corrections", "constraints", "overlays"))
            or not (op.get("layout") is None or isinstance(op["layout"], dict))
            or not (op.get("script_sha") is None or isinstance(op["script_sha"], str))
            or not isinstance(op.get("fingerprints", {}), dict)
            or any(not isinstance(sha, str) for sha in op.get("fingerprints", {}).values())
            or any(not isinstance(s, dict) or not isinstance(s.get("source_sha256"), str) for s in op["segments"])):
        raise HistoryError("Invalid opening step")


def snapshot_path(project, run_id, sequence=MAIN):
    if not isinstance(run_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", run_id):
        raise HistoryError("Invalid AI run identity")
    return sequence_path(project, sequence, f"{AI_RUNS}/{run_id}/result.json")


def constraint_id(constraint):
    return hashlib.sha256(json.dumps(constraint, sort_keys=True).encode()).hexdigest()


def _validate_artifacts(project, history, sequence=MAIN, checked=None):
    from .broll_run import result_path
    from .source import load_generation

    checked = {} if checked is None else checked
    generations = {op.get("source_generation") for op in history.ops if op["kind"] == "snapshot"}
    if history.source_generation:
        generations.add(history.source_generation)
    for generation in generations - checked.keys():
        load_generation(project, generation)
        checked[generation] = True
    for op in history.ops:
        if op["kind"] in {"broll_replace", "screencast_update"}:
            path, problem = result_path(project, op.get("run_id"), sequence), "B-roll run artifact does not match its committed result"
        elif op["kind"] == "snapshot":
            path, problem = snapshot_path(project, op.get("run_id"), sequence), "AI run artifact does not match its committed snapshot"
        else:
            continue
        if path not in checked:
            checked[path] = json.loads(path.read_text())
        if checked[path] != {k: v for k, v in op.items() if k != "id"}:
            raise HistoryError(problem)


def _load(project, sequence, checked=None):
    path = sequence_path(project, sequence, EDITS)
    if not path.exists():
        if sequence_path(project, sequence, EDITS_REQUIRED).exists():
            raise HistoryError("Edit history is missing; restore edits.json from a project backup")
        return EditHistory()
    try:
        history = _validate_history(json.loads(path.read_text()))
        _validate_artifacts(project, history, sequence, checked)
        return history
    except (OSError, ValueError) as exc:
        raise HistoryError(f"Cannot load {path.name}; the file was preserved: {exc}") from exc


def _check_opening(history, sequence):
    if sequence == MAIN and history.floor:
        raise HistoryError("An opening step belongs only at the start of another sequence")
    if sequence != MAIN and not history.floor:
        raise HistoryError("This sequence has no opening step")


def load_history(project, sequence=MAIN):
    history = _load(project, sequence)
    _check_opening(history, sequence)
    return history


def _history_version(root) -> int:
    from .broll_media import bin_path
    return 2 if bin_path(root).exists() else 1


def save_history(project, history, expected_revision, sequence=MAIN):
    _validate_history({"schema_version": 1, **vars(history)})
    _check_opening(history, sequence)
    lock_path = sequence_path(project, sequence, EDITS_LOCK)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        checked = {}
        _validate_artifacts(project, history, sequence, checked)
        current = _load(project, sequence, checked)
        if current.revision != expected_revision:
            raise HistoryError("The edit changed since this operation started; reload before applying it")
        if history.revision not in (current.revision, current.revision + 1):
            raise HistoryError("Edit revision must advance by one")
        if history.revision == current.revision and history != current:
            raise HistoryError("An edit mutation must advance the revision")
        if history.next_id < current.next_id:
            raise HistoryError("Edit IDs cannot be reused")
        if current.source_generation and history.source_generation != current.source_generation:
            raise HistoryError("An established source generation cannot change underneath its edit history")
        if current.ops == history.ops and abs(current.cursor - history.cursor) > 1:
            raise HistoryError("Undo and redo move one operation at a time")
        added = history.ops[current.cursor:]
        if current.ops and history.ops != current.ops and (
            not added or len(added) > 1 and not only_resizes(current.ops) or history.ops[:current.cursor] != current.ops[:current.cursor]
            or [op["id"] for op in added] != list(range(current.next_id, current.next_id + len(added)))
            or history.cursor != len(history.ops) or history.next_id != current.next_id + len(added)
        ):
            raise HistoryError("Existing history operations are immutable; append or move the cursor")
        if history != current:
            from .broll_media import ensure_bin
            ensure_bin(project)
        version = _history_version(project)
        path = sequence_path(project, sequence, EDITS)
        if path.exists() and history != current:
            atomic_write(sequence_path(project, sequence, f"{HISTORY}/revision-{current.revision}.json"),
                         json.dumps({"schema_version": version, **vars(current)}, separators=(",", ":")))
        atomic_write(sequence_path(project, sequence, EDITS_REQUIRED),
                     {"revision": history.revision, "next_id": history.next_id})
        data = {"schema_version": version, **vars(history)}
        if history != current or not path.exists() or json.loads(path.read_text()) != data:
            atomic_write(path, json.dumps(data, separators=(",", ":")))


def stamp_history(root):
    path = sequence_path(root, MAIN, EDITS)
    history = load_history(root) if path.exists() else EditHistory()
    atomic_write(path, {"schema_version": 2, **asdict(history)})


def recovery_options(project, sequence=MAIN):
    options = []
    for path in sequence_path(project, sequence, HISTORY).glob("revision-*.json"):
        try:
            history = _validate_history(json.loads(path.read_text()))
            _validate_artifacts(project, history, sequence)
            options.append({"revision": history.revision, "operations": history.cursor,
                            "source_generation": history.source_generation})
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return sorted(options, key=lambda item: item["revision"], reverse=True)


def _stored_version(path):
    try:
        return json.loads(path.read_text()).get("schema_version")
    except (OSError, ValueError, AttributeError):
        return None


def recover_history(project, revision, sequence=MAIN):
    if type(revision) is not int or revision < 0:
        raise HistoryError("Choose a valid recovery revision")
    history_dir, path = sequence_path(project, sequence, HISTORY), sequence_path(project, sequence, EDITS)
    with sequence_path(project, sequence, EDITS_LOCK).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        target = _validate_history(json.loads((history_dir / f"revision-{revision}.json").read_text()))
        _validate_artifacts(project, target, sequence)
        from .broll_media import bin_path
        if not bin_path(Path(project)).exists() and any(
                _stored_version(stored) == 2 for stored in (path, history_dir / f"revision-{revision}.json")):
            raise HistoryError("The media bin is missing; restore bin.json from a project backup")
        counters, ids = [revision], [target.next_id]
        marker = sequence_path(project, sequence, EDITS_REQUIRED)
        if marker.exists():
            reserved = json.loads(marker.read_text())
            if isinstance(reserved, dict):
                if any(type(reserved.get(key)) is not int or reserved[key] < 0 for key in ("revision", "next_id")):
                    raise HistoryError("Cannot recover invalid history counters; restore a project backup")
                counters.append(reserved["revision"])
                ids.append(reserved["next_id"])
        for stored_path in [path, *history_dir.glob("revision-*.json")]:
            try:
                stored = _validate_history(json.loads(stored_path.read_text()))
                counters.append(stored.revision)
                ids.append(stored.next_id)
            except (OSError, ValueError, TypeError, KeyError):
                continue
        recovered = replace(target, revision=max(counters) + 1, next_id=max(ids))
        if path.exists():
            shutil.copyfile(path, history_dir / f"damaged-{uuid.uuid4().hex}.json")
        atomic_write(marker, {"revision": recovered.revision, "next_id": recovered.next_id})
        atomic_write(path, {"schema_version": _history_version(project), **asdict(recovered)})
        return recovered

def load_edits(project: str, warnings=None) -> tuple[list[dict], int]:
    history = load_history(project)
    return history.active, history.next_id


def save_edits(project: str, ops: list[dict], next_id: int) -> None:
    current = load_history(project)
    if current.ops:
        raise HistoryError("Use cursor operations to change an existing edit history")
    save_history(project, EditHistory(ops, len(ops), next_id, current.revision + 1), current.revision)


if __name__ == "__main__":                        # ponytail self-check: no fixtures, no framework
    from .models import Asset

    def _asset(aid):
        return Asset(id=aid, path=f"/m/{aid}.mp4", filename=f"{aid}.mp4", duration_s=30.0,
                     r_frame_rate="30/1", avg_frame_rate="30/1", timebase=30, width=1920,
                     height=1080, audio_sample_rate=48000, audio_channels=1, sha256="x")

    def _tok(aid, i, t):
        return SpokenToken(idx=i, asset_id=aid, start=float(i), end=float(i) + 0.5, text=t, confidence=0.9)

    assets = {"1": _asset("1"), "2": _asset("2")}
    spoken = {"1": [_tok("1", i, "w") for i in range(10)],
              "2": [_tok("2", i, "w") for i in range(10)]}
    spans = {0: Sentence(0, 0, 0, 2, text="one"), 1: Sentence(1, 0, 2, 4, text="two")}
    ctx = EditContext(spoken, spans, assets, 30)
    base = [build_segment("1", spans[0], spoken["1"], 1, 3, 0.9, assets,
                          alternates=[("2", 1, 3, 0.8)]),
            build_segment("1", spans[1], spoken["1"], 4, 6, 0.9, assets)]

    # adjust out beyond media -> clamped (span 0 -> seg_id "0")
    segs, log, _ = apply_edit_log(base, [{"id": 1, "kind": "adjust", "seg_id": "0",
                                       "edge": "out", "delta_ms": 999999}], ctx)
    assert log[0]["status"] == "clamped" and abs(segs[0].source_out_s - 30.0) < 1e-6, log

    # slip shifts the whole window, preserving its length; clamps at media end
    segs, log, _ = apply_edit_log(base, [{"id": 1, "kind": "adjust", "seg_id": "0",
                                       "edge": "slip", "delta_ms": 999999}], ctx)
    length = base[0].source_out_s - base[0].source_in_s
    assert log[0]["status"] == "clamped" and abs(segs[0].source_out_s - 30.0) < 1e-6, log
    assert abs((segs[0].source_out_s - segs[0].source_in_s) - length) < 1e-6, "slip changed length"

    # split then merge restores geometry
    b0 = base[0]
    segs, log, _ = apply_edit_log(base, [{"id": 1, "kind": "split", "seg_id": "0", "at_s": 2.0},
                                      {"id": 2, "kind": "merge", "seg_id": "0"}], ctx)
    assert [e["status"] for e in log] == ["applied", "applied"], log
    assert abs(segs[0].source_out_s - b0.source_out_s) < 1e-6, "merge did not restore out"

    # orphan: unknown seg_id is surfaced, sibling still applies
    segs, log, _ = apply_edit_log(base, [{"id": 1, "kind": "adjust", "seg_id": "999", "edge": "out",
                                       "delta_ms": 100},
                                      {"id": 2, "kind": "mark", "span_id": 0, "mark": "keep-exactly"}], ctx)
    assert log[0]["status"] == "orphaned" and log[1]["status"] == "applied", log
    assert "keep-exactly" in segs[0].markers

    # alternate swaps the take; deterministic replay
    op = [{"id": 1, "kind": "alternate", "span_id": 0, "asset_id": "2", "spoken_lo": 1, "spoken_hi": 3}]
    s1, _, _ = apply_edit_log(base, op, ctx)
    s2, _, _ = apply_edit_log(base, op, ctx)
    assert s1[0].asset_id == "2" and [x.source_in_s for x in s1] == [x.source_in_s for x in s2]

    # reject: merge across takes
    two = [build_segment("1", spans[0], spoken["1"], 1, 3, 0.9, assets),
           build_segment("2", spans[1], spoken["2"], 1, 3, 0.9, assets)]
    _, log, _ = apply_edit_log(two, [{"id": 1, "kind": "merge", "seg_id": "0"}], ctx)
    assert log[0]["status"] == "rejected", log

    # delete removes exactly that segment; a sibling op still applies; unknown -> rejected
    segs, log, _ = apply_edit_log(base, [{"id": 1, "kind": "delete", "seg_id": "0"},
                                      {"id": 2, "kind": "mark", "span_id": 1, "mark": "keep-exactly"}], ctx)
    assert log[0]["status"] == "applied" and [s.span_id for s in segs] == [1], segs
    assert "keep-exactly" in segs[0].markers
    _, log, _ = apply_edit_log(base, [{"id": 1, "kind": "delete", "seg_id": "999"}], ctx)
    assert log[0]["status"] == "rejected", log

    # drop_span removes every part of the span (incl. a pause-split part); missing span orphans
    split_then_drop = [{"id": 1, "kind": "split", "seg_id": "0", "at_s": 2.0},
                       {"id": 2, "kind": "drop_span", "span_id": 0}]
    segs, log, _ = apply_edit_log(base, split_then_drop, ctx)
    assert [e["status"] for e in log] == ["applied", "applied"], log
    assert [s.span_id for s in segs] == [1], segs
    _, log, _ = apply_edit_log(base, [{"id": 1, "kind": "drop_span", "span_id": 99}], ctx)
    assert log[0]["status"] == "orphaned", log
    print("edits self-check ok")
