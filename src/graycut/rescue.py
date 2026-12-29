"""Paraphrase-tolerant rescue pass (FIX 8).

After primary reconciliation + selection, some script sentences the speaker DID
deliver — heavily paraphrased on camera — end uncovered: the exact-ish reconciler
could not open a window because synonyms replaced scripted words and coverage
fell below MIN_COVERAGE. This second pass re-scans the audio NO selected clip
claimed with a relaxed matcher and rescues a span only when the unclaimed run is
a tight, in-order, distinctive-word-bearing read of it.

Conservative by construction (a wrong rescue is worse than an uncovered flag):
three independent gates, each of which ALONE keeps a different never-spoken span
out (tuned + validated on the openspec-speckit cache — see
docs/research/fix8-paraphrase-rescue.md):
  - coverage  : enough of the sentence's words appear at all;
  - density   : they form a tight run, not a scatter stitched from a neighbour;
  - rare recall: the sentence's DISTINCTIVE (script-wide-rare) words are present,
                 so an echo of a different sentence sharing only common words
                 cannot rescue.
A rescued clip carries a `rescued-paraphrase` marker and rides the same review
queue as an uncovered span — the human still eyeballs every one. It never claims
audio owned by an existing clip or an earlier rescue.

ponytail: additive second pass in its own module, not a relaxation of the primary
reconciler — untouched primary code keeps covered videos byte-identical.
"""
from __future__ import annotations

import copy
from collections import Counter
from dataclasses import dataclass, field

from rapidfuzz import fuzz

from .models import Attempt, ScriptToken, Sentence, SpokenToken, normalize

R_MATCH_MIN = 0.74        # relaxed per-token accept (primary MATCH_MIN is exact-ish; this is fuzzier)
R_MAX_GAP = 6             # consecutive spoken skips tolerated between matches (paraphrase inserts synonyms)
R_COVERAGE = 0.70         # matched script tokens / span tokens
R_DENSITY = 0.85          # matched / spoken-window width — a tight read, not a cross-sentence stitch
R_RARE_RECALL = 0.76      # fraction of the span's distinctive tokens matched
R_RARE_DF = 3             # a token in <= this many script positions is "distinctive"
R_COVERAGE_NORARE = 0.85  # spans with no distinctive token need higher coverage (no rare gate to lean on)


def _rtok(forms: list[list[str]], sp_norm: str) -> float:
    """Relaxed similarity of one spoken token (already normalized) to a script
    token's accepted forms. Exact = 1.0; else fuzz ratio, lifted for code-token /
    substring containment ('claude' vs '.claude/'->'claude', 'specify' vs 'spec').
    Multi-word forms (numeral 'twenty nine', 'cloud dot md') are joined — a single
    matched digit/word still scores; the wider multi-token bridge stays the primary
    reconciler's job."""
    best = 0.0
    for form in forms:
        f = "".join(form)
        if not f:
            continue
        if sp_norm == f:
            return 1.0
        r = fuzz.ratio(sp_norm, f) / 100.0
        if len(f) >= 4 and len(sp_norm) >= 4 and (f in sp_norm or sp_norm in f):
            r = max(r, 0.9)
        best = max(best, r)
    return best


@dataclass
class _Win:
    lo: int
    hi: int
    matched_idxs: list[int]        # spoken indices genuinely matched
    matched_si: set[int]           # span-local script indices covered
    n: int                         # span length
    mean_conf: float
    pairs: list[tuple[int, int, int]] = field(default_factory=list)
    cov: float = 0.0
    density: float = 0.0

    def __post_init__(self):
        self.cov = len(self.matched_si) / self.n
        self.density = len(self.matched_idxs) / max(1, self.hi - self.lo)


def _best_window(scr: list[ScriptToken], spoken: list[SpokenToken],
                 claimed: set[int]) -> _Win | None:
    """Best contiguous UNCLAIMED spoken window reading `scr` in order under the
    relaxed matcher. Walks greedily from every plausible start, allowing script
    omissions (paraphrase drops words) and a bounded run of spoken insertions;
    stops the moment it would enter claimed audio (never steal an existing clip)."""
    forms = [t.match_forms for t in scr]
    n = len(scr)
    nrm = [normalize(s.text) for s in spoken]
    best: _Win | None = None
    starts = [j for j in range(len(spoken)) if j not in claimed
              and any(_rtok(forms[si], nrm[j]) >= R_MATCH_MIN for si in range(min(3, n)))]
    for j0 in starts:
        si0 = min((si for si in range(min(3, n)) if _rtok(forms[si], nrm[j0]) >= R_MATCH_MIN),
                  default=0)
        si, sp, gap = si0, j0, 0
        matched_idxs: list[int] = []
        matched_si: set[int] = set()
        pairs: list[tuple[int, int, int]] = []
        lo = hi = None
        confs: list[float] = []
        while si < n and sp < len(spoken) and sp not in claimed:
            if _rtok(forms[si], nrm[sp]) >= R_MATCH_MIN:
                matched_idxs.append(sp); matched_si.add(si)
                pairs.append((scr[si].idx, sp, 1))
                confs.append(spoken[sp].confidence)
                lo = j0 if lo is None else lo
                hi = sp + 1
                sp += 1; si += 1; gap = 0
                continue
            ahead_scr = any(si + k < n and _rtok(forms[si + k], nrm[sp]) >= R_MATCH_MIN
                            for k in range(1, 4))
            if ahead_scr:
                si += 1                       # script omission (paraphrase dropped a word)
            else:
                sp += 1; gap += 1             # spoken insertion (synonym/filler)
            if gap > R_MAX_GAP:
                break
        if lo is None:
            continue
        w = _Win(lo, hi, matched_idxs, matched_si, n,
                 sum(confs) / len(confs) if confs else 0.0, pairs)
        if best is None or w.cov > best.cov:
            best = w
    return best


def _doc_freq(tokens: list[ScriptToken]) -> Counter:
    return Counter(normalize(t.canonical) for t in tokens)


def _accept(w: _Win, scr: list[ScriptToken], df: Counter) -> bool:
    if w.cov < R_COVERAGE or w.density < R_DENSITY:
        return False
    rare_idx = [i for i, t in enumerate(scr) if df[normalize(t.canonical)] <= R_RARE_DF]
    if rare_idx:
        rare_recall = sum(1 for i in rare_idx if i in w.matched_si) / len(rare_idx)
        return rare_recall >= R_RARE_RECALL
    return w.cov >= R_COVERAGE_NORARE


def _word_between_neighbors(span_id: int, scr: list[ScriptToken], picks: dict[int, Attempt],
                            spoken_by_asset: dict[str, list[SpokenToken]],
                            claimed: dict[str, set[int]]) -> tuple[str, _Win] | None:
    prev, nxt = picks.get(span_id - 1), picks.get(span_id + 1)
    if prev is None or nxt is None or prev.asset_id != nxt.asset_id or prev.spoken_hi > nxt.spoken_lo:
        return None
    spoken = spoken_by_asset.get(prev.asset_id, [])
    taken = claimed.setdefault(prev.asset_id, set())
    for j in range(prev.spoken_hi, min(nxt.spoken_lo, len(spoken))):
        if j not in taken and _rtok(scr[0].match_forms, normalize(spoken[j].text)) == 1.0:
            return prev.asset_id, _Win(j, j + 1, [j], {0}, 1, spoken[j].confidence,
                                       [(scr[0].idx, j, 1)])
    return None


def rescue_uncovered(chosen: list[Attempt], spans: list[Sentence],
                     tokens: list[ScriptToken],
                     spoken_by_asset: dict[str, list[SpokenToken]],
                     anchors: dict[int, list[tuple[str, int, int]]] | None = None) -> list[Attempt]:
    """Rescue paraphrased reads of spans that ended uncovered. Returns new selected
    Attempts (rescued=True) to fold into `chosen`; empty when every span is covered
    (the common case — a no-op that cannot perturb a fully-covered cut)."""
    covered = {a.span_id for a in chosen}
    uncovered = [s for s in spans if s.span_id not in covered]
    if not uncovered:
        return []
    df = _doc_freq(tokens)
    claimed: dict[str, set[int]] = {}
    for a in chosen:
        claimed.setdefault(a.asset_id, set()).update(range(a.spoken_lo, a.spoken_hi))

    picks = {a.span_id: a for a in chosen}
    rescued: list[Attempt] = []
    for span in uncovered:
        scr = tokens[span.lo:span.hi]
        if not scr:
            continue
        reads = (anchors or {}).get(span.span_id)
        pick = None if reads or len(scr) != 1 else _word_between_neighbors(
            span.span_id, scr, picks, spoken_by_asset, claimed)
        if pick is None:
            for aid, spoken in spoken_by_asset.items():
                free = claimed.setdefault(aid, set())
                if reads:
                    inside = {i for a, lo, hi in reads if a == aid for i in range(lo, hi)}
                    if not inside:
                        continue
                    free = free | (set(range(len(spoken))) - inside)
                w = _best_window(scr, spoken, free)
                if w and (pick is None or w.cov > pick[1].cov):
                    pick = (aid, w)
        if pick is None or not _accept(pick[1], scr, df):
            continue
        aid, w = pick
        claimed[aid].update(range(w.lo, w.hi))         # a later rescue can't reuse this audio
        rare_idx = [i for i, t in enumerate(scr) if df[normalize(t.canonical)] <= R_RARE_DF]
        rr = (sum(1 for i in rare_idx if i in w.matched_si) / len(rare_idx)) if rare_idx else 1.0
        rescued.append(Attempt(
            asset_id=aid, span_id=span.span_id,
            spoken_lo=w.lo, spoken_hi=w.hi,
            mean_conf=round(w.mean_conf, 3), coverage=round(w.cov, 3),
            matched_scr_idxs=[scr[i].idx for i in sorted(w.matched_si)],
            matched_idxs=list(w.matched_idxs), matched_pairs=list(w.pairs),
            selected=True, rescued=True,
            reasons=[f"rescued-paraphrase: cov {w.cov:.2f} dens {w.density:.2f} "
                     f"rare {rr:.2f} — paraphrased read recovered from unclaimed audio (review)"]))
    return rescued


INSIDE_COVERAGE = 0.80    # a drag-absorbed sentence must be a near-complete read


def spans_read_inside(segments, spans: list[Sentence], tokens: list[ScriptToken],
                      spoken_by_asset: dict[str, list[SpokenToken]],
                      known: dict | None = None) -> dict[int, str]:
    """{span_id: seg_id} for spans with no clip of their own whose sentence is
    confidently read INSIDE a surviving post-edit segment window — a manual drag
    can pull a neighbouring sentence's audio into a kept clip, so it should not
    flag as uncovered. Uses the primary reconciler (it consumes multi-word
    numerals correctly) with a stricter coverage floor than selection's."""
    from .reconciler import reconcile

    known = {} if known is None else known
    have = {s.span_id for s in segments if s.span_id is not None}
    missing = [sp for sp in spans if sp.span_id not in have and sp.hi > sp.lo]
    if not missing:
        known.clear()
        return {}
    kept: dict[tuple, dict[tuple, bool]] = {}
    clips = [seg for seg in segments if seg.span_id is not None]
    windows: list[tuple | None] = [None] * len(clips)
    out: dict[int, str] = {}
    for sp in missing:
        n_scr = sp.hi - sp.lo
        script = None
        for k, seg in enumerate(clips):
            if windows[k] is None:
                spoken = [w for w in spoken_by_asset.get(seg.asset_id, [])
                          if w.start >= seg.source_in_s - 0.05 and w.end <= seg.source_out_s + 0.05]
                heard = tuple(w.text for w in spoken)
                windows[k] = (seg.seg_id or str(seg.span_id), spoken, known.get(heard, {}),
                              kept.setdefault(heard, {}))
            seg_id, spoken, before, now = windows[k]
            if len(spoken) < n_scr // 2:
                continue
            if script is None:
                script = tuple((t.canonical, tuple(t.spoken_variants)) for t in tokens[sp.lo:sp.hi])
            read = before.get(script)
            if read is None:
                # copies: reconcile relabels its spoken tokens, live state must not move
                read = any(a.coverage >= INSIDE_COVERAGE
                           for a in reconcile([sp], tokens, [copy.copy(w) for w in spoken]))
            now[script] = read
            if read:
                out[sp.span_id] = seg_id
                break
    known.clear()
    known.update(kept)
    return out
