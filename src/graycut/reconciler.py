"""Reconciler v1 — the IP (PLAN D2, Oracle findings §3E).

Maps a messy, accented, repetitive spoken-token stream onto the clean script.
Per script sentence it finds every contiguous spoken window that covers it;
multiple windows for one sentence = retakes (backward jumps allowed). Every
spoken word is labelled; each window becomes an Attempt candidate.

ponytail: greedy windowed matcher, not a full weighted DP. Upgrade path is a
banded Needleman-Wunsch with phonetic costs; this passes the Phase-1 cases and
stays debuggable. Constants below are the tuning surface.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from rapidfuzz import fuzz

from .models import Attempt, Label, Sentence, SpokenToken, ScriptToken, normalize

START_MIN = 0.70       # score to open a window on / detect a span restart
MATCH_MIN = 0.55       # score to accept a script<->spoken token match
LOOKAHEAD = 2          # spoken tokens to peek past a miss (filler tolerance)
MAX_SKIP = 3           # consecutive misses before a window ends
MIN_COVERAGE = 0.50    # window must cover this fraction of the sentence
FALSE_START_MAX = 0.60 # a superseded window below this coverage is a false start
NMS_OVERLAP = 0.50     # windows overlapping more than this are the same read

# Pure disfluencies only — content words ("so", "right", "like") stay out so a
# matched script word is never mislabelled filler. ponytail: bigram fillers later.
FILLERS = {"uh", "um", "umm", "uhh", "uhm", "er", "err", "erm", "ah", "ahh",
           "hmm", "mm", "mmm", "mhm"}


@dataclass
class Window:
    lo: int                          # spoken index range [lo, hi)
    hi: int
    matched: int
    matched_idxs: list[int] = field(default_factory=list)
    matched_scr_idxs: list[int] = field(default_factory=list)  # absolute script tokens hit
    numeral_spoken: list[int] = field(default_factory=list)    # spoken idxs bridged via numeral
    conf_sum: float = 0.0
    pairs: list[tuple[int, int, int]] = field(default_factory=list)


def _negates(a: str, b: str) -> bool:
    short, long = sorted((a, b), key=len)
    if long.startswith(short) and long[len(short):] in ("out", "nt", "not"):
        return True
    for w, o in ((a, b), (b, a)):
        for p in ("mis", "un", "dis", "non", "in"):
            rest = w[len(p):]
            if w.startswith(p) and len(rest) >= 4 and (o == rest or p == "dis" and o == "en" + rest):
                return True
    return False


def _heard_as_opposite(scr: ScriptToken, spoken: list[SpokenToken], j: int) -> bool:
    return j < len(spoken) and any(
        len(f) == 1 and _negates(normalize(spoken[j].text), f[0]) for f in scr.match_forms)


def _tok_match(scr: ScriptToken, spoken: list[SpokenToken], j: int,
               join_compounds: bool = False) -> tuple[int, float]:
    """Best (n_spoken_consumed, score) matching `scr` starting at spoken[j]."""
    if j >= len(spoken):
        return 0, 0.0
    nj = normalize(spoken[j].text)
    best_n, best_s = 0, 0.0
    for form in scr.match_forms:
        if len(form) == 1:
            s = fuzz.ratio(nj, form[0]) / 100.0
            if s >= MATCH_MIN and _negates(nj, form[0]):
                s = 0.0
            if s > best_s:
                best_n, best_s = 1, s
            if join_compounds:
                # ASR often splits a coined compound ("thegraycut" -> "the gray
                # cut"). Limit joining to the forward alignment step; restart
                # detection needs one spoken token at a time.
                for n in range(2, min(3, len(spoken) - j) + 1):
                    if "".join(normalize(spoken[j + k].text) for k in range(n)) == form[0]:
                        best_n, best_s = n, 1.0
                        break
        else:
            # ASR hyphenates freely ("fifty-five"), so compare the joined text
            target, joined, n = "".join(form), "", 0
            while j + n < len(spoken) and len(joined) < len(target):
                joined += normalize(spoken[j + n].text)
                n += 1
            if joined == target:
                best_n, best_s = n, 1.0
    return best_n, best_s


def _greedy_window(span: list[ScriptToken], spoken: list[SpokenToken], j0: int) -> Window | None:
    """Walk `span` forward from spoken[j0], allowing filler skips and script
    omissions; stop at a span restart (false-start boundary)."""
    si, sp = 0, j0
    matched, matched_idxs, matched_scr_idxs, numeral_spoken, conf_sum = 0, [], [], [], 0.0
    pairs: list[tuple[int, int, int]] = []
    lo = hi = None
    consec_miss = 0
    while si < len(span) and sp < len(spoken):
        n, s = _tok_match(span[si], spoken, sp, join_compounds=True)
        if s >= MATCH_MIN and n > 0:
            matched += 1
            matched_idxs.append(sp)
            matched_scr_idxs.append(span[si].idx)
            pairs.append((span[si].idx, sp, n))
            if span[si].is_numeral:
                numeral_spoken.extend(range(sp, sp + n))
            conf_sum += sum(spoken[sp + k].confidence for k in range(n)) / n
            lo = sp if lo is None else lo
            hi = sp + n
            sp += n
            si += 1
            consec_miss = 0
            continue
        # a fresh, strong hit on the span's opening two tokens = the reader restarted
        if si > 0 and _tok_match(span[0], spoken, sp)[1] >= START_MIN and (
                len(span) < 2 or any(_tok_match(span[1], spoken, sp + k)[1] >= MATCH_MIN
                                     for k in (1, 2))):
            break
        ahead = any(_tok_match(span[si], spoken, sp + k)[1] >= MATCH_MIN
                    or _heard_as_opposite(span[si], spoken, sp + k)
                    for k in range(1, LOOKAHEAD + 1))
        if ahead:
            sp += 1                     # skip spoken token (filler/insertion)
            consec_miss += 1
        else:
            si += 1                     # skip script token (omission)
        if consec_miss > MAX_SKIP:
            break
    if lo is None:
        return None
    return Window(lo, hi, matched, matched_idxs, matched_scr_idxs, numeral_spoken, conf_sum,
                  pairs)


def _nms(windows: list[Window]) -> list[Window]:
    """Keep distinct reads: drop windows heavily overlapping a better one."""
    kept: list[Window] = []
    for w in sorted(windows, key=lambda w: (-w.matched, w.hi - w.lo, w.lo)):
        span_w = max(1, w.hi - w.lo)
        clash = any(
            (min(w.hi, k.hi) - max(w.lo, k.lo)) / span_w > NMS_OVERLAP
            for k in kept
        )
        if not clash:
            kept.append(w)
    return sorted(kept, key=lambda w: w.lo)


def _find_windows(span: list[ScriptToken], spoken: list[SpokenToken]) -> list[Window]:
    """All windows matching >=2 span tokens (NMS'd). Coverage split happens in
    reconcile so low-coverage false-start fragments survive to be labelled.

    Seeds on the first TWO span tokens so a misheard leading word (ASR "When"
    for script "One") doesn't sink an otherwise clean read — the greedy walk
    treats the skipped first token as an omission. When span[0] IS present its
    full-coverage window dominates in NMS, so this only adds windows otherwise
    lost. ponytail: 2 tokens covers first-word mishearings; widen only if a
    later fixture shows two leading words dropped together."""
    seeds = {j for si0 in range(min(2, len(span))) for j in range(len(spoken))
             if _tok_match(span[si0], spoken, j)[1] >= START_MIN}
    cands = []
    for j in sorted(seeds):
        w = _greedy_window(span, spoken, j)
        if w and w.matched >= 2:
            cands.append(w)
    return _nms(cands)


def reconcile(spans: list[Sentence], tokens: list[ScriptToken],
              spoken: list[SpokenToken],
              anchors: dict[int, list[tuple[str, int, int]]] | None = None) -> list[Attempt]:
    """Label spoken words and emit Attempt candidates for one asset's stream.

    Labels are provisional: repeated-read vs false-start is finalised after
    cross-asset selection (see finalize_labels)."""
    if not spoken:
        return []
    attempts: list[Attempt] = []
    for span in spans:
        span_toks = tokens[span.lo:span.hi]
        if not span_toks:
            continue
        windows = _find_windows(span_toks, spoken)
        reads = (anchors or {}).get(span.span_id)
        if reads:
            windows = [w for w in windows if any(
                aid == spoken[0].asset_id and w.lo < hi and w.hi > lo for aid, lo, hi in reads)]
        full = [w for w in windows if w.matched / len(span_toks) >= MIN_COVERAGE]
        for w in full:
            attempts.append(Attempt(
                asset_id=spoken[0].asset_id, span_id=span.span_id,
                spoken_lo=w.lo, spoken_hi=w.hi,
                mean_conf=w.conf_sum / max(1, w.matched),
                coverage=w.matched / len(span_toks),
                matched_scr_idxs=list(w.matched_scr_idxs),
                matched_idxs=list(w.matched_idxs),
                matched_pairs=list(w.pairs),
            ))
            for i in w.matched_idxs:
                spoken[i].label = Label.MATCH
            for i in w.numeral_spoken:
                spoken[i].via_numeral = True
                spoken[i].label = Label.MATCH
        # short partials superseded by a full read of the same span = false starts
        for w in windows:
            if w not in full and any(f.lo >= w.hi - 1 for f in full):
                for i in w.matched_idxs:
                    if spoken[i].label != Label.MATCH:
                        spoken[i].label = Label.FALSE_START

    win_ranges = [(a.spoken_lo, a.spoken_hi) for a in attempts]
    for tok in spoken:
        if tok.label in (Label.MATCH, Label.FALSE_START):
            continue
        inside = any(lo <= tok.idx < hi for lo, hi in win_ranges)
        if normalize(tok.text) in FILLERS:
            tok.label = Label.FILLER
        elif inside:
            tok.label = Label.AD_LIB      # spoken inside a read but not scripted
        # else stays UNCERTAIN (between reads); Review lists the extra lines there
    return attempts


def finalize_labels(attempts: list[Attempt], spoken_by_asset: dict[str, list[SpokenToken]]) -> None:
    """After selection, relabel non-selected attempts' matched words as
    repeated-read (or false-start if a short, superseded read)."""
    by_span: dict[int, list[Attempt]] = {}
    for a in attempts:
        by_span.setdefault(a.span_id, []).append(a)
    for group in by_span.values():
        if not any(a.selected for a in group):
            continue
        for a in group:
            if a.selected:
                continue
            spoken = spoken_by_asset[a.asset_id]
            later_fuller = any(
                b.asset_id == a.asset_id and b.spoken_lo > a.spoken_lo
                and b.coverage > a.coverage for b in group
            )
            lab = (Label.FALSE_START
                   if a.coverage < FALSE_START_MAX and later_fuller
                   else Label.REPEATED_READ)
            for tok in spoken[a.spoken_lo:a.spoken_hi]:
                if tok.label == Label.MATCH:
                    tok.label = lab


TAIL_REPAIR_MAX_TOKENS = 12    # longest forward walk past a closed window
TAIL_REPAIR_SLACK = 2          # unmatched spoken tokens tolerated between tail matches
HEAD_REPAIR_MAX_TOKENS = 3     # bounded prefix recovery; never changes take selection
# Exact-prefix candidates: user fixes were 0.26s/0.36s; accepted fixture cases
# top out at 0.86s; the next rejected candidate is 2.8s away.
HEAD_REPAIR_MAX_S = 1.0


def repair_heads(chosen: list[Attempt], tokens: list[ScriptToken],
                 span_by_id: dict[int, Sentence],
                 spoken_by_asset: dict[str, list[SpokenToken]]) -> int:
    """Recover exact prefix words immediately before a weak fuzzy opening match.

    Whisper may omit the first script word, then the greedy window can skip the
    real following words and weakly map a later word onto the opening ("What I
    got was" became a window starting at "was"). Selection is already locked;
    this only extends that chosen window backward when the preceding audio is an
    exact consecutive match for the missing prefix, or is the opening word heard
    as its opposite."""
    repaired = 0
    for a in chosen:
        span = span_by_id.get(a.span_id)
        spoken = spoken_by_asset[a.asset_id]
        if span is None or a.rescued or a.spoken_lo <= 0 or span.hi - span.lo < 2:
            continue
        j = a.spoken_lo - 1
        if (min(a.matched_scr_idxs, default=-1) == span.lo + 1
                and spoken[a.spoken_lo].start - spoken[j].start <= HEAD_REPAIR_MAX_S
                and _heard_as_opposite(tokens[span.lo], spoken, j)
                and not any(b.asset_id == a.asset_id and b.spoken_lo <= j < b.spoken_hi
                            for b in chosen)):
            a.spoken_lo = j
            a.reasons.append("head-repair: kept an opening word heard as its opposite")
            repaired += 1
            continue
        _, opening_score = _tok_match(tokens[span.lo], spoken, a.spoken_lo)
        if not (MATCH_MIN <= opening_score < START_MIN):
            continue
        limit = min(HEAD_REPAIR_MAX_TOKENS, a.spoken_lo, span.hi - span.lo - 1)
        best = 0
        for n in range(1, limit + 1):
            start = a.spoken_lo - n
            if spoken[a.spoken_lo].start - spoken[start].start > HEAD_REPAIR_MAX_S:
                continue
            if all(_tok_match(tokens[span.lo + 1 + k], spoken, start + k) == (1, 1.0)
                   for k in range(n)):
                best = n
        if not best:
            continue
        start = a.spoken_lo - best
        added_scr = list(range(span.lo + 1, span.lo + 1 + best))
        if any(i in a.matched_scr_idxs for i in added_scr):
            continue
        weak_opening = a.spoken_lo
        a.spoken_lo = start
        a.matched_idxs = list(range(start, start + best)) + a.matched_idxs
        a.matched_scr_idxs = added_scr + a.matched_scr_idxs
        a.matched_pairs = ([(span.lo + 1 + k, start + k, 1) for k in range(best)]
                           + [p for p in a.matched_pairs if p[1] != weak_opening])
        a.coverage = round(len(set(a.matched_scr_idxs)) / max(1, span.hi - span.lo), 4)
        for i in range(start, start + best):
            spoken[i].label = Label.MATCH
        a.reasons.append(f"head-repair: recovered {best} opening script word(s) "
                         "the window had skipped")
        repaired += 1
    return repaired


def repair_tails(chosen: list[Attempt], tokens: list[ScriptToken],
                 span_by_id: dict[int, Sentence],
                 spoken_by_asset: dict[str, list[SpokenToken]]) -> int:
    """Extend a SELECTED window forward while the take keeps reading the span's
    unread tail. The greedy walk can close a window early (consecutive-miss break,
    a mid-sentence restart heuristic) even though the very next spoken tokens
    still read the rest of the sentence — the out-point then lands mid-thought
    and the trailing clause never reaches the timeline ('…and the quality of the
    edits wasn't good either' was cut this way). Strictly sequential matching
    against the remaining script words, bounded to TAIL_REPAIR_MAX_TOKENS, never
    into another selected window on the same asset. Mutates the attempts in
    place; returns how many were repaired."""
    by_asset: dict[str, list[Attempt]] = {}
    for a in chosen:
        by_asset.setdefault(a.asset_id, []).append(a)
    repaired = 0
    for a in chosen:
        span = span_by_id.get(a.span_id)
        if span is None or a.rescued or not a.matched_scr_idxs:
            continue
        si = max(a.matched_scr_idxs) + 1              # next unread script token
        if si >= span.hi:
            continue                                  # tail already covered
        spoken = spoken_by_asset[a.asset_id]
        cap = min([len(spoken), a.spoken_hi + TAIL_REPAIR_MAX_TOKENS]
                  + [b.spoken_lo for b in by_asset[a.asset_id]
                     if b is not a and b.spoken_lo >= a.spoken_hi])
        j, slack, end = a.spoken_hi, 0, a.spoken_hi
        added: list[tuple[int, int, int, float]] = []  # (spoken_idx, script_idx, n_consumed, score)
        slips = 0
        while si < span.hi and j < cap:
            n, s = _tok_match(tokens[si], spoken, j)
            if s >= MATCH_MIN and n > 0 and j + n <= cap:  # multi-token match may not cross cap
                added.append((j, si, n, s))
                j += n
                si += 1
                slack, end = 0, j
            elif si + 1 < span.hi and (_tok_match(tokens[si + 1], spoken, j)[1] >= MATCH_MIN
                                       or _heard_as_opposite(tokens[si + 1], spoken, j)):
                si += 1                               # script omission ('designer[, and] the quality…')
            elif _heard_as_opposite(tokens[si], spoken, j):
                slips += 1
                j += 1
                si += 1
                slack, end = 0, j
            elif slack < TAIL_REPAIR_SLACK:
                j += 1                                # filler / mistranscription between tail words
                slack += 1
            else:
                break
        if not (added or slips):
            continue
        a.spoken_hi = end
        repaired += 1
        if slips:
            a.reasons.append(f"tail-repair: kept {slips} trailing word(s) heard as their opposite")
        if not added:
            continue
        prev_n = len(a.matched_scr_idxs)              # matched count before the repair
        for jj, ssi, n, _s in added:
            a.matched_idxs.append(jj)
            a.matched_scr_idxs.append(ssi)
            a.matched_pairs.append((ssi, jj, n))
        a.coverage = round(len(set(a.matched_scr_idxs)) / max(1, span.hi - span.lo), 4)
        # fold the recovered words into the reported confidence (display parity:
        # the segment now claims these words, so its mean_conf must include them)
        a.mean_conf = round((a.mean_conf * prev_n + sum(x[3] for x in added))
                            / max(1, prev_n + len(added)), 4)
        a.reasons.append(f"tail-repair: recovered {len(added)} trailing script word(s) "
                         "the window had dropped")
    return repaired


def flag_opposites(chosen: list[Attempt], tokens: list[ScriptToken],
                   span_by_id: dict[int, Sentence],
                   spoken_by_asset: dict[str, list[SpokenToken]]) -> None:
    for a in chosen:
        span = span_by_id.get(a.span_id)
        if span is None or a.rescued:
            continue
        spoken = spoken_by_asset[a.asset_id]
        unread = [tokens[i] for i in range(span.lo, span.hi) if i not in a.matched_scr_idxs]
        matched = {sp + k for _, sp, n in a.matched_pairs for k in range(n)}
        for j in range(a.spoken_lo, a.spoken_hi):
            if j not in matched and any(_heard_as_opposite(t, spoken, j) for t in unread):
                spoken[j].label = Label.AD_LIB
