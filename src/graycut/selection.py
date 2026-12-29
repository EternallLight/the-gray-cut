"""Take selection.

`select` is the Phase-1 v0 baseline (coverage + confidence, recency tie-break) —
kept intact as the eval's control and for the reconciler unit tests.

`select_weighted` is the Phase-2 scorer (Δ4/D3): full weighted score per attempt,
group-relative recency, `forceTake` manual overrides, and margin-based alternates
for near-ties (emitted, never silently dropped)."""
from __future__ import annotations

import re

from .models import Attempt
from .scorer import ScorerWeights, ScoringContext, score_attempt
from .reconciler import NMS_OVERLAP, _tok_match

CONF_WEIGHT = 0.3
SOURCE_ORDER_MAX_FIDELITY = 0.9
SOURCE_ORDER_MIN_FIDELITY_GAIN = 0.15
SOURCE_ORDER_MAX_SCORE_DEFICIT = 1.3


def _score(a: Attempt) -> tuple:
    # coverage dominates; confidence breaks near-ties; then recency (later read).
    return (round(a.coverage + CONF_WEIGHT * a.mean_conf, 4), a.spoken_lo, a.asset_id)


def select(attempts: list[Attempt]) -> list[Attempt]:
    """v0: mark one selected Attempt per script span; return selected in script order."""
    by_span: dict[int, list[Attempt]] = {}
    for a in attempts:
        by_span.setdefault(a.span_id, []).append(a)
    chosen = []
    for span_id, group in by_span.items():
        best = max(group, key=_score)
        best.selected = True
        best.reasons.append(
            f"coverage={best.coverage:.2f} conf={best.mean_conf:.2f} "
            f"over {len(group)} attempt(s)")
        chosen.append(best)
    return sorted(chosen, key=lambda a: a.span_id)


def _asset_key(asset_id: str) -> tuple:
    # natural sort: '10 outro' records after '2 rename' — lexicographic order
    # inverted recency once a video had 10+ named takes (take-scorer-tuning.md)
    return tuple(int(c) if c.isdigit() else c for c in re.split(r"(\d+)", asset_id))


def _match_fidelity(a: Attempt, ctx: ScoringContext) -> float:
    pairs = zip(a.matched_scr_idxs, a.matched_idxs)
    scores = [
        _tok_match(ctx.tokens[script_idx], ctx.spoken_by_asset[a.asset_id], spoken_idx,
                   join_compounds=True)[1]
        for script_idx, spoken_idx in pairs
    ]
    return sum(scores) / len(scores) if scores else 0.0


def _repair_source_order(winners: dict[int, Attempt],
                         by_span: dict[int, list[Attempt]],
                         ctx: ScoringContext,
                         overrides: dict[int, str]) -> dict[int, Attempt]:
    repaired = dict(winners)
    for span_id, current in winners.items():
        prev, nxt = winners.get(span_id - 1), winners.get(span_id + 1)
        if span_id in overrides or prev is None or nxt is None:
            continue
        if prev.asset_id != nxt.asset_id or prev.spoken_hi > nxt.spoken_lo:
            continue
        current_fidelity = _match_fidelity(current, ctx)
        if current_fidelity >= SOURCE_ORDER_MAX_FIDELITY:
            continue
        candidates = [
            a for a in by_span[span_id]
            if a.asset_id == prev.asset_id
            and prev.spoken_hi <= a.spoken_lo
            and a.spoken_hi <= nxt.spoken_lo
            and _match_fidelity(a, ctx) - current_fidelity >= SOURCE_ORDER_MIN_FIDELITY_GAIN
            and current.score - a.score <= SOURCE_ORDER_MAX_SCORE_DEFICIT
        ]
        if candidates:
            repaired[span_id] = max(candidates, key=lambda a: a.score)
            repaired[span_id].reasons.append(
                "source-order repair: higher-fidelity read between neighboring spans")
    return repaired


def _shares_read(a: Attempt, neighbors: list[Attempt]) -> bool:
    return any(n.asset_id == a.asset_id
               and min(a.spoken_hi, n.spoken_hi) - max(a.spoken_lo, n.spoken_lo)
               > NMS_OVERLAP * min(a.spoken_hi - a.spoken_lo, n.spoken_hi - n.spoken_lo)
               for n in neighbors)


def _fits_between_picks(a: Attempt, span_id: int, others: dict[int, Attempt]) -> bool:
    same = [s for s, p in others.items() if p.asset_id == a.asset_id]
    prev = max((s for s in same if s < span_id), default=None)
    nxt = min((s for s in same if s > span_id), default=None)
    return ((prev is None or others[prev].spoken_hi <= a.spoken_lo)
            and (nxt is None or a.spoken_hi <= others[nxt].spoken_lo))


def _within_margin(a: Attempt, current: Attempt, alt_margin: float) -> bool:
    return current.score - a.score <= alt_margin * abs(current.score)


def _place_contested_in_order(repaired: dict[int, Attempt], by_span: dict[int, list[Attempt]],
                              alt_margin: float, overrides: dict[int, str]) -> set[int]:
    placed_ids: set[int] = set()
    for asset_id in {a.asset_id for a in repaired.values()}:
        on_take = {s: a for s, a in repaired.items() if a.asset_id == asset_id}
        contested = [s for s in sorted(on_take) if s not in overrides
                     and _shares_read(on_take[s], [a for o, a in on_take.items() if o != s])]
        fixed = {s: a for s, a in on_take.items() if s not in contested}
        options = {s: [a for a in by_span[s] if a.asset_id == asset_id
                       and _within_margin(a, on_take[s], alt_margin)] for s in contested}
        sole = {s: opts[0] for s, opts in options.items() if len(opts) == 1}
        last: Attempt | None = None
        for span_id in contested:
            fits = [a for a in options[span_id]
                    if (last is None or last.spoken_hi <= a.spoken_lo)
                    and _fits_between_picks(a, span_id, fixed)
                    and not _shares_read(a, list(fixed.values()))
                    and not _shares_read(a, [r for s, r in sole.items() if s != span_id])]
            if not fits:
                continue
            last = min(fits, key=lambda a: (a.spoken_lo, -a.score))
            if last is not on_take[span_id]:
                last.reasons.append(
                    f"overlap repair: span {span_id}'s top read also belongs to another span")
            repaired[span_id] = last
            placed_ids.add(span_id)
    return placed_ids


def _avoid_shared_reads(winners: dict[int, Attempt],
                        by_span: dict[int, list[Attempt]],
                        alt_margin: float,
                        overrides: dict[int, str]) -> dict[int, Attempt]:
    repaired = dict(winners)
    placed = _place_contested_in_order(repaired, by_span, alt_margin, overrides)
    forced = [repaired[s] for s in overrides if s in repaired]
    for span_id in sorted(winners):
        if span_id in overrides or span_id in placed:
            continue
        current = repaired[span_id]
        guarded = [repaired[s] for s in (span_id - 1, span_id + 1) if s in repaired] + forced
        if not _shares_read(current, guarded):
            continue
        claimed = guarded + [repaired[s] for s in placed]
        others = [a for s, a in repaired.items() if s != span_id]
        free = [a for a in by_span[span_id]
                if a.asset_id == current.asset_id and not _shares_read(a, claimed)
                and _within_margin(a, current, alt_margin)]
        if free:
            pick = max(free, key=lambda a: (not _shares_read(a, others), a.score))
            pick.reasons.append(
                f"overlap repair: span {span_id}'s top read also belongs to another span")
            repaired[span_id] = pick
    return repaired


def enforce_source_order(chosen: list[Attempt], asset_ids,
                         attempts: list[Attempt] | tuple = ()) -> list[Attempt]:
    """Keep the highest-coverage non-rewinding source sequence."""
    ordered = sorted(chosen, key=lambda a: a.span_id)
    asset_ids = [str(asset_id) for asset_id in asset_ids]
    if len(ordered) < 2 or not all(asset_id.isdigit() for asset_id in asset_ids):
        return ordered
    ranks = {asset_id: rank for rank, asset_id in enumerate(asset_ids)}

    weights = [max(1, len(set(a.matched_scr_idxs))) for a in ordered]
    scores = list(weights)
    parents: list[int | None] = [None] * len(ordered)
    for i, current in enumerate(ordered):
        current_rank = ranks.get(current.asset_id)
        if current_rank is None:
            continue
        for j in range(i):
            previous_rank = ranks.get(ordered[j].asset_id)
            if previous_rank is None or previous_rank > current_rank:
                continue
            candidate = scores[j] + weights[i]
            if candidate > scores[i]:
                scores[i] = candidate
                parents[i] = j

    cursor = max(range(len(ordered)), key=lambda i: (scores[i], i))
    keep = set()
    while cursor is not None:
        keep.add(cursor)
        cursor = parents[cursor]
    keep.update(i for i, a in enumerate(ordered) if a.forced)

    def plays_before(a: Attempt | None, b: Attempt | None) -> bool:
        return a is None or b is None or (ranks[a.asset_id], a.spoken_hi) <= (ranks[b.asset_id], b.spoken_lo)

    result: list[Attempt] = []
    for i, attempt in enumerate(ordered):
        if i in keep:
            result.append(attempt)
            continue
        attempt.selected = False
        prev = result[-1] if result else None
        nxt = next((ordered[j] for j in range(i + 1, len(ordered)) if j in keep), None)
        fits = [a for a in attempts
                if a.span_id == attempt.span_id and a is not attempt
                and plays_before(prev, a) and plays_before(a, nxt)]
        if fits:
            repair = max(fits, key=lambda a: a.score)
            repair.selected = True
            repair.reasons.append(
                "source-order repair: best take that keeps the recorded source sequence")
            result.append(repair)
        elif not any(reason.startswith("source-order drop:") for reason in attempt.reasons):
            attempt.reasons.append(
                f"source-order drop: take {attempt.asset_id} would rewind the recorded source sequence")
    return result


def select_weighted(attempts: list[Attempt], ctx: ScoringContext,
                    weights: ScorerWeights = ScorerWeights(),
                    overrides: dict | None = None) -> list[Attempt]:
    """Weighted best-take selection. `overrides` = {span_id: asset_id} forceTake."""
    overrides = {int(k): str(v) for k, v in (overrides or {}).items()}
    for a in attempts:
        score_attempt(a, ctx, weights)

    by_span: dict[int, list[Attempt]] = {}
    for a in attempts:
        by_span.setdefault(a.span_id, []).append(a)

    for span_id, group in by_span.items():
        order = sorted(group, key=lambda a: (_asset_key(a.asset_id), a.spoken_lo))
        n = len(order)
        for rank, a in enumerate(order):
            rec = rank / (n - 1) if n > 1 else 0.0
            a.breakdown["recency"] = round(weights.recency * rec, 4)
            a.score = round(a.score + a.breakdown["recency"], 4)

    winners = {sid: _best(group, sid, overrides) for sid, group in by_span.items()}
    if weights.continuity:
        for sid, group in by_span.items():
            neigh = {winners[s].asset_id for s in (sid - 1, sid + 1) if s in winners}
            for a in group:
                bonus = weights.continuity if a.asset_id in neigh else 0.0
                a.breakdown["continuity"] = round(bonus, 4)
                a.score = round(a.score + bonus, 4)
        winners = {sid: _best(group, sid, overrides) for sid, group in by_span.items()}
        winners = _repair_source_order(winners, by_span, ctx, overrides)
    winners = _avoid_shared_reads(winners, by_span, weights.alt_margin, overrides)

    chosen = []
    for span_id, group in by_span.items():
        n = len(group)
        best = _pick(group, span_id, overrides) if span_id in overrides else winners[span_id]
        best.selected = True
        b = best.breakdown
        best.reasons.append(
            f"score={best.score:.2f} (cov {b.get('coverage',0):.1f}+conf "
            f"{b.get('confidence',0):.1f}+term {b.get('term',0):.1f}) over {n} attempt(s)")

        margin = weights.alt_margin * abs(best.score)
        best.alternates = [
            (a.asset_id, a.spoken_lo, a.spoken_hi, a.score)
            for a in sorted(group, key=lambda a: -a.score)
            if a is not best and best.score - a.score <= margin
        ]
        if best.alternates:
            best.reasons.append(f"{len(best.alternates)} near-tie alternate(s) within "
                                f"{weights.alt_margin:.0%} — review")
        chosen.append(best)
    return enforce_source_order(chosen, ctx.spoken_by_asset, attempts)


def _best(group: list[Attempt], span_id: int, overrides: dict) -> Attempt:
    """Score-max with forceTake honoured — _pick without its reason/flag side
    effects, for the provisional continuity pass."""
    if span_id in overrides:
        forced = [a for a in group if a.asset_id == overrides[span_id]]
        if forced:
            return max(forced, key=lambda a: a.score)
    return max(group, key=lambda a: a.score)


def _pick(group: list[Attempt], span_id: int, overrides: dict) -> Attempt:
    if span_id in overrides:
        forced = [a for a in group if a.asset_id == overrides[span_id]]
        if forced:
            best = max(forced, key=lambda a: a.score)
            best.forced = True
            best.reasons.append(f"forceTake=take {overrides[span_id]} (manual override)")
            return best
        # can't force a take the reconciler never detected — fall back, but flag it
        best = max(group, key=lambda a: a.score)
        best.reasons.append(f"forceTake=take {overrides[span_id]} IGNORED — no detected attempt")
        return best
    return max(group, key=lambda a: a.score)
