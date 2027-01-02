"""Conservative trim generation (D4/D5, Oracle findings §3H).

Never cut inside a word; ±300ms-class accuracy handles on every cut (phase-0:
90% word-boundary hit at ±300ms); preserve punctuation pauses; keep + mark
ad-libs. A slightly slower rough cut beats a harsh, wrong one."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import replace
from itertools import accumulate

from . import audit
from .autoscript import OPENERS
from .models import Asset, Attempt, EditSegment, Label, Sentence, ScriptToken, SpokenToken, middle, normalize, voice
from .reconciler import MATCH_MIN, START_MIN, _tok_match

# settings.py rebinds the constants below per project — import the MODULE, not
# the name, or you'll capture the pre-rebind value forever.
ACCURACY_HANDLE_MS = 300     # absorbs Whisper boundary error (phase-0 §3d); fallback only
PRE_ROLL_MS = 100            # tight lead-in when VAD anchors the true speech onset
ONSET_ANCHOR_MAX_S = 0.6     # word start vs region start agreement needed to anchor
# Tail handles tuned from the benchmark vs the user's real Premiere edit (see
# docs/research/benchmark-vs-human-edit.md). Old 300/500 overshot the human tail by
# +60ms (sentence) / +300ms (paragraph): he does NOT preserve a longer paragraph
# pause, so both converge to one conservative 240ms tail — lands the tail medians at
# +7ms (sentence) / +40ms (paragraph), within the ~50ms target, with no paragraph<
# sentence inversion.
POST_PERIOD_MS = 240         # pause after a sentence
POST_PARAGRAPH_MS = 240      # pause after a paragraph (same beat — the human didn't cut it longer)
POST_SECTION_MS = 870
POST_FINAL_MS = 1650
TAIL_ONSET_LEAD_S = 0.18     # the next word is audible this long before its reported start (16 hand-trimmed tails)
LOW_CONF = 0.55              # below -> low-confidence marker, never a silent cut
MAX_RESTART_TOKENS = 4       # longest opening/closing run treated as an abortable prefix/suffix
RESTART_SLACK = 4            # filler / untranscribed-gap tokens tolerated between an aborted run and its restart
PAUSE_MAX_S = 0.8            # in-clip silence above this is compressed (FIX 3/4; user tunes)
PAUSE_KEEP_S = 0.35          # silence kept after compression (tail, before speech resumes)
PAUSE_KEEP_PARA_S = 0.5      # paragraph-end spans keep a slightly longer beat
VOICED_DRIFT_S = 0.2         # adjacent voiced words overlapping by up to this = Whisper drift (split it); more = a real span-inside-span (leave to audit)
RETAKE_GAP_S = 1.2           # a wordless gap this large between two adjacent in-window tokens is a superseded in-read retake or mumble (FIX 6/9) — Whisper de-stuttered it, leaving voiced audio no word covers; collapse it (a real read gaps <=~0.7s, and SILENT gaps are already compressed at PAUSE_MAX_S)
RESTART_FALSE_START_GAP_S = 0.8
REDO_PAUSE_S = 0.3           # a re-said single word separated from its first copy by at least this (or a period) is a redo, not delivery
AUDIT_MIN_RUN = 3            # repeated n-gram length that flags "same sentence twice" (also the script-legitimacy n-gram size)
AUDIT_WINDOW_S = 15.0        # output-time window within which such a repeat counts as a defect
BRIDGE_MAX_S = 3.0           # longest neighbour gap absorbed for a short uncovered sentence (FIX 11)
BRIDGE_MAX_TOKENS = 4        # only sentences this short qualify — Whisper eats them whole ('Same tool.')
BRIDGE_MIN_VOICED_S = 0.25   # the gap must hold at least this much VAD speech (evidence it was read)
HEAD_SHAVE_MIN_S = 0.15      # move the in-point only for at least this much dead lead-in
HEAD_SPEECH_FRAC = 0.15      # frame RMS under this fraction of the take's word RMS = not speech
RESTART_RUN_IN_MIN_S = 0.4   # untranscribed voiced lead-in this long = a de-stuttered re-read
RESTART_RUN_IN_FRAC = 0.48   # …and it must cover this fraction of the head it supersedes
RESTART_PREFIX_WORD_S = 0.20
RESTART_SHORT_PREFIX_WORD_S = 0.12
RESTART_LONG_RUN_IN_S = 1.0
RESTART_SINGLE_PREFIX_GAP_S = 3.0
SILENCE_DB = -24.0
LAND_QUIET_S = 0.06
LAND_MAX_S = 0.5
LAND_DB_PER_S = 30.0
BUTT_MAX_S = 0.4


def _overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def _assign_region(words: list[SpokenToken], regions) -> int | None:
    """Index of the speech region these words sit in, by greatest total overlap.
    None when they touch no region — the caller then skips the clamp (Whisper put
    them somewhere VAD heard no speech, so we can't confidently place them)."""
    best_i, best_ov = None, 0.0
    for i, r in enumerate(regions):
        ov = sum(_overlap(w.start, w.end, r[0], r[1]) for w in words)
        if ov > best_ov:
            best_i, best_ov = i, ov
    return best_i


def _speech_onset(ctx, asset_id: str, t0: float, t1: float) -> float | None:
    """Start of the continuous above-floor energy run leading into t1 (the first
    word's start), scanning 20ms RMS frames backward from t1. A quiet frame ends
    the run — so a detached noise blob (breath, throat-clear) earlier in the
    lead-in is excluded along with the silence. None when the whole lead-in is
    speech (nothing to shave) or audio / the take's loudness norm is unavailable."""
    data = ctx.samples(asset_id)
    norm = ctx.take_median_rms(asset_id)
    if data is None or not norm:
        return None
    import numpy as np
    samples, sr = data
    floor = HEAD_SPEECH_FRAC * norm
    hop = max(1, int(0.02 * sr))
    a, b = max(0, int(t0 * sr)), min(len(samples), int(t1 * sr))
    t = b - hop
    while t >= a:
        f = samples[t:t + hop]
        if not len(f) or float(np.sqrt(np.mean(f * f))) < floor:
            return (t + hop) / sr
        t -= hop
    return None


def _opening_run(opening: list[ScriptToken], spoken: list[SpokenToken], j: int, first_min: float) -> int:
    """Length of the contiguous opening-prefix re-read starting at spoken[j]. The
    first word must clear `first_min` (START_MIN to open a real read, MATCH_MIN for a
    possibly-misheard aborted run); each further opening word is matched in order."""
    if j >= len(spoken) or _tok_match(opening[0], spoken, j)[1] < first_min:
        return 0
    k = 0
    while k < len(opening) and j + k < len(spoken) and _tok_match(opening[k], spoken, j + k)[1] >= MATCH_MIN:
        k += 1
    return k


def _restart_trim_start(opening: list[ScriptToken], spoken: list[SpokenToken],
                        lo: int) -> int | None:
    """Start index of an aborted head restart preceding the sustained read, or None
    (FIX 2, hardened in FIX 5). The span's opening run is read, aborted, and re-read;
    the reconciler opens the window on the last (sustained) run, so keep it and drop
    the aborted run that precedes `lo`. Fires when an opening re-read ends at or just
    before `lo`:
      - a MULTI-token run (≥2 opening words), tolerating a few filler / untranscribed
        gap tokens between it and the read ('Warp has gone hard … Warp has gone hard',
        or 'For a medium to large … [ahem] For a medium to large …'); or
      - a SINGLE opening word immediately abutting the read (a true doubling / shared
        boundary word).
    A lone fuzzy/gapped single word is not a restart and never fires (keeps 'it,'≈'I'
    or a distant 'the' from mis-cutting a clean read). Returns the aborted run's start
    so the caller can check it is UNCLAIMED before trimming: a genuine false start is
    unselected, whereas a multi-word prefix that merely fuzzy-matches a neighbour's
    real read ('It was…' vs 'it wasn't…') is that clip's content and must survive (D4)."""
    if not opening or lo <= 0 or _opening_run(opening, spoken, lo, START_MIN) < 1:
        return None
    n = len(opening)
    best: int | None = None                               # start of the closest aborted run
    for p in range(max(0, lo - n - RESTART_SLACK), lo):
        k = _opening_run(opening, spoken, p, MATCH_MIN)   # aborted first word may be misheard
        if k < 1:
            continue
        gap = lo - (p + k)                                # filler / untranscribed tokens before the read
        if gap < 0 or gap > RESTART_SLACK:
            continue
        if k == 1 and gap != 0:                           # a lone word must abut the read to be a restart
            continue
        if best is None or p > best:                      # the run closest to the read wins
            best = p
    return best


def _restart_trim_end(closing: list[ScriptToken], spoken: list[SpokenToken],
                      hi: int) -> int | None:
    """Length of an emphatic tail retake after the sustained read, or None (FIX 4/5).

    The sustained read closes on the span's last token (spoken[hi-1]); fires when the
    spoken tokens immediately after it re-say a suffix of the span's closing run
    ('instead. Instead,' · 'same time. Same time') — the speaker doubled the last
    word(s). Keep the FIRST run: the caller caps src_out at the retake onset. Returns
    the retake length so the caller can check the retake run [hi, hi+len) is UNCLAIMED
    before trimming: a shared boundary word owned by the next span ('…skill.' | 'skill
    knows…') is that span's genuine read and must survive (D4)."""
    if not closing or hi <= 0 or hi >= len(spoken):
        return None
    if _tok_match(closing[-1], spoken, hi - 1)[1] < START_MIN:
        return None
    for m in range(len(closing), 0, -1):        # longest re-said suffix first
        if hi + m <= len(spoken) and all(
                _tok_match(closing[len(closing) - m + k], spoken, hi + k)[1] >= MATCH_MIN
                for k in range(m)):
            return m
    return None


def build_segment(asset_id: str, span: Sentence, spoken: list[SpokenToken],
                  spoken_lo: int, spoken_hi: int, mean_conf: float, assets: dict[str, Asset],
                  regions: list | None = None,
                  reasons: list[str] | None = None,
                  alternates: list[tuple[str, int, int, float]] | None = None,
                  script_tokens: list[ScriptToken] | None = None,
                  claimed_idxs: set[int] | None = None,
                  ctx=None) -> EditSegment:
    """One EditSegment from a spoken word range, with the conservative handles.
    Shared by the selected-take pass (make_segments) and the alternate-take edit
    op (edits.py) so both trim identically (D4). `claimed_idxs` = spoken indices
    owned by an adjacent selected clip on this asset; a restart/retake trim never
    fires on a word another clip genuinely reads (FIX 4 boundary-word guard)."""
    w0, w1 = spoken[spoken_lo], spoken[spoken_hi - 1]
    si = ei = None
    if regions:
        si = _assign_region(spoken[spoken_lo:spoken_lo + 3], regions)
        ei = _assign_region(spoken[max(spoken_lo, spoken_hi - 3):spoken_hi], regions)

    # Pre-roll: when the assigned region's start agrees with the first word (the
    # region does not begin with earlier speech), VAD gives the true onset — use
    # it with a tight 100ms lead-in. Otherwise (continuous speech, no regions)
    # only Whisper's word time is available, which drifts, so keep the wide
    # 300ms accuracy handle.
    before = ACCURACY_HANDLE_MS
    onset = w0.start
    if si is not None and abs(w0.start - regions[si][0]) <= ONSET_ANCHOR_MAX_S:
        onset, before = regions[si][0], PRE_ROLL_MS
    after = (POST_FINAL_MS if span.final else POST_SECTION_MS if span.section_end
             else POST_PARAGRAPH_MS if span.para_end else POST_PERIOD_MS)
    dur = assets[asset_id].duration_s
    src_in = max(0.0, onset - before / 1000)
    src_out = min(dur, w1.end + after / 1000)

    # Clamp handles to VAD speech regions: a handle runs into silence freely but
    # never into a neighbouring region holding none of this segment's words — an
    # untranscribed re-take Whisper heard as nothing (the "…per phase. | phase."
    # leak). Word times drift ~0.5s, so place the segment by max word/region
    # overlap, not one timestamp. No regions (older cache) -> no clamp, as before.
    # The clamp itself must never cross a selected word: when a long in-read
    # struggle puts the span's first/last word in a DIFFERENT region than the
    # majority of its edge words, the neighbouring-region edge lands inside the
    # selected range — flooring at w0.start / w1.end keeps every selected word.
    if si is not None and si > 0:
        src_in = max(src_in, min(regions[si - 1][1], w0.start))
    if ei is not None and ei < len(regions) - 1:
        src_out = min(src_out, max(regions[ei + 1][0], w1.end))

    # A handle must also never swallow a neighbouring UNCLAIMED token (FIX 12): in
    # continuous speech VAD offers no region boundary, so the pre-roll/tail can
    # cover the previous token's tail or the next one's onset (a '…cat' fragment
    # opening the clip, a doubled 'That's' at the cut). Floor/cap at the
    # neighbour's edge, never past this segment's own first/last word. Claimed
    # neighbours are an adjacent selected clip's genuine content — the adjacent-
    # overlap clamp already splits those cuts word-safely.
    claimed = claimed_idxs or set()
    if spoken_lo > 0 and (spoken_lo - 1) not in claimed:
        src_in = max(src_in, min(spoken[spoken_lo - 1].end, w0.start))
    if spoken_hi < len(spoken) and spoken_hi not in claimed:
        src_out = min(src_out, max(spoken[spoken_hi].start - TAIL_ONSET_LEAD_S, w1.end))

    # Trim a within-sentence restart at the head (FIX 2, hardened FIX 5): if the read
    # is preceded by an aborted re-read of its opening, floor src_in at the read's
    # first word so the pre-roll handle can't drag the aborted run into the cut. Only
    # raises src_in (never past the read's first word), so it composes with the VAD
    # clamp above and can never eat selected content — a surviving stutter is
    # reviewable, a wrongly-cut word is not (D4).
    # Claimed guard (FIX 5, replaces FIX 4's single-boundary-token check): the aborted
    # run must be UNCLAIMED. A genuine false start is unselected; a run that merely
    # fuzzy-matches a neighbour's real read — a single shared boundary word
    # ('…argue with it.' | 'It will…') or a whole prefix ('It was…' vs 'it wasn't…') —
    # is that clip's content and must survive. A clip's own [lo,hi) never precedes lo.
    trimmed_restart = False
    if script_tokens is not None:
        p = _restart_trim_start(
            script_tokens[span.lo:min(span.hi, span.lo + MAX_RESTART_TOKENS)],
            spoken, spoken_lo)
        if p is not None and not any(i in claimed for i in range(p, spoken_lo)):
            src_in = max(src_in, min(spoken[spoken_lo - 1].end, w0.start))
            trimmed_restart = True

    # Mirror at the tail (FIX 4/5): if the words just after the read re-say its
    # closing run (an emphatic redo — 'instead. Instead,'), cap src_out at the
    # retake's onset. Same claimed guard: the retake run must be unclaimed; a shared
    # word owned by the next span ('…skill.' | 'skill knows…') is that span's read and
    # survives. Only lowers src_out (never before the read's last word).
    if script_tokens is not None:
        m = _restart_trim_end(
            script_tokens[max(span.lo, span.hi - MAX_RESTART_TOKENS):span.hi],
            spoken, spoken_hi)
        if m is not None and not any(i in claimed for i in range(spoken_hi, spoken_hi + m)):
            src_out = min(src_out, max(spoken[spoken_hi].start, w1.end))
            trimmed_restart = True

    # Shave dead lead-in the fixed pads keep: the onset anchor trusts the VAD
    # region start, but a region can open with a breath or throat-clear well
    # before the first word (the user hand-tightened 23 clip heads, median
    # ~450ms, in the first dogfood project). Walk RMS frames back from the first
    # word and raise src_in to the start of the continuous speech run leading
    # into it, minus the usual pre-roll. Only ever raises src_in; never within
    # PRE_ROLL of the first word, so no voiced content of the read is touched.
    # If reconciliation missed the script prefix, the audio immediately before w0
    # may be that untranscribed opening—not dead lead-in. Keep the conservative pad.
    has_script_opening = (script_tokens is None or
                          _tok_match(script_tokens[span.lo], spoken, spoken_lo)[1] >= MATCH_MIN)
    if ctx is not None and has_script_opening and w0.start - src_in > HEAD_SHAVE_MIN_S:
        onset = _speech_onset(ctx, asset_id, src_in, w0.start)
        if onset is not None:
            new_in = min(max(src_in, onset - PRE_ROLL_MS / 1000),
                         w0.start - PRE_ROLL_MS / 1000)
            if new_in - src_in >= HEAD_SHAVE_MIN_S:
                src_in = new_in

    markers = []
    if trimmed_restart:                # aborted head run dropped — cut, but show the human
        markers.append("trimmed-restart")
    if mean_conf < LOW_CONF:
        markers.append("low-confidence")
    if any(t.label == Label.AD_LIB for t in spoken[spoken_lo:spoken_hi]):
        markers.append("ad-lib")
    if alternates:                     # near-tie rival read(s) — flag for review, never silent
        markers.append("alternates")

    return EditSegment(
        asset_id=asset_id, span_id=span.span_id, source_in_s=src_in, source_out_s=src_out,
        handle_before_ms=before, handle_after_ms=after, confidence=round(mean_conf, 3),
        reasons=list(reasons or []), markers=markers, alternates=list(alternates or []),
        seg_id=str(span.span_id))


def _retake_cut_intervals(spoken: list[SpokenToken], lo: int, hi: int,
                          matched_idxs: list[int], claimed: set[int], keep: float
                          ) -> list[tuple[float, float]]:
    """Source intervals to remove from a selected window: superseded in-read retakes
    the same script sentence was read across (FIX 6). Two token-aligned shapes, both
    keyed on the token structure (never a raw VAD gate — never-cut-policy):

      (1) a large wordless gap between two ADJACENT in-window tokens ('There is a fear
          I have … [2s de-stuttered restart] … that designing with') — Whisper
          tokenized the kept words but de-stuttered the retake/mumble between them,
          leaving voiced audio no word covers (FIX 9 generalized this from
          matched-consecutive tokens to all window adjacencies: the reconciler's
          labels on a chosen later reading are unreliable, the gap is not);
      (2) an interior UNMATCHED token that re-says the matched word right before it,
          period/pause-separated ('immediately. Immediately.') — a single-word redo.

    Every in-window word is kept; only re-said / dead audio strictly between
    two kept words is dropped, so no legit content leaves the timeline (D4/D5). A
    genuinely-scripted double ('very very') is matched twice → both copies stay matched
    → never a redo here. `claimed` = spoken idxs owned by a NEIGHBOURING selected clip."""
    mset = set(i for i in matched_idxs if lo <= i < hi)
    cuts: list[tuple[float, float]] = []
    for i in range(lo, hi - 1):
        threshold = (
            RESTART_FALSE_START_GAP_S
            if i == lo + 1 and spoken[i].label == Label.FALSE_START
            else RETAKE_GAP_S)
        left = voice(spoken[i])[1]
        if spoken[i + 1].start - left > threshold:
            right = spoken[i + 1].start - keep             # keep a breath before the read resumes
            if right > left:
                cuts.append((left, right))
    for u in range(lo + 1, hi - 1):                        # interior only: boundary redos are the head/tail trims
        if u in mset or u in claimed or (u - 1) not in mset:
            continue
        p = spoken[u - 1]
        if normalize(spoken[u].text) != normalize(p.text):
            continue
        if p.text.rstrip()[-1:] in ".!?" or spoken[u].start - p.end >= REDO_PAUSE_S:
            cuts.append((spoken[u].start, spoken[u].end))
    return cuts


def _opening_recurs(opening: list[ScriptToken], tokens: list[ScriptToken],
                    span: Sentence) -> bool:
    """Does the span's opening bigram occur again inside the span? A scripted
    echo ('the app, the app was slow') must never read as a restart."""
    big = (normalize(opening[0].canonical), normalize(opening[1].canonical))
    words = [normalize(t.canonical) for t in tokens[span.lo:span.hi]]
    return any((words[i], words[i + 1]) == big for i in range(1, len(words) - 1))


def _resumed_prefix_words(span_tokens: list[ScriptToken],
                          spoken: list[SpokenToken], j: int) -> int | None:
    best: tuple[int, int] | None = None
    for offset in range(1, len(span_tokens)):
        sp, matched = j, 0
        for token in span_tokens[offset:min(len(span_tokens), offset + MAX_RESTART_TOKENS)]:
            n, score = _tok_match(token, spoken, sp, join_compounds=True)
            if not n or score < MATCH_MIN:
                break
            sp += n
            matched += 1
        if matched >= 2 or (matched == 1 and offset == len(span_tokens) - 1):
            best = max(best or (0, 0), (matched, offset))
    return best[1] if best else None


def tighten_pauses(seg: EditSegment, span: Sentence, spoken: list[SpokenToken],
                   spoken_lo: int, spoken_hi: int, regions: list | None,
                   retake_cuts: list[tuple[float, float]] | None = None,
                   tokens: list[ScriptToken] | None = None) -> list[EditSegment]:
    """Split over-long inner silences into butted clips with ids `<parent>:p<k>`."""
    keep = PAUSE_KEEP_PARA_S if span.para_end else PAUSE_KEEP_S
    sel = spoken[spoken_lo:spoken_hi]
    cuts: list[tuple[float, float, str]] = []     # (left_out, right_in, kind) per removed interval
    if regions:
        for a, b in zip(regions, regions[1:]):
            g0, g1 = a[1], b[0]                    # silence between two speech regions
            if not (seg.source_in_s <= g0 and g1 <= seg.source_out_s):
                continue                          # gap must sit wholly inside the clip
            # Never cut across a selected word — but Whisper times drift, so a word
            # straddling the gap edge shrinks the usable silence rather than vetoing
            # the whole pause. Compress the longest word-free stretch that remains.
            free = [(g0, g1)]
            for w in sel:
                free = [iv for f0, f1 in free
                        for iv in ((f0, max(f0, min(f1, w.start))), (min(f1, max(f0, w.end)), f1))
                        if iv[1] - iv[0] > 0]
            free = [iv for iv in free if iv[1] <= sel[-1].start]
            if not free:
                continue
            g0, g1 = max(free, key=lambda iv: iv[1] - iv[0])
            if g1 - g0 <= PAUSE_MAX_S:
                continue
            right_in = g1 - keep
            if right_in <= g0:                    # keep already spans the gap (mis-tuned) -> skip
                continue
            cuts.append((g0, right_in, "pause"))
    for lft, rgt in (retake_cuts or []):          # superseded in-read retakes (FIX 6)
        if seg.source_in_s <= lft and rgt <= seg.source_out_s and rgt > lft:
            cuts.append((lft, rgt, "retake"))
    if not cuts:
        return [seg]
    cuts.sort()
    merged: list[list] = []                       # union overlapping intervals; retake wins the label
    for lft, rgt, kind in cuts:
        if merged and lft <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], rgt)
            merged[-1][2] = "retake" if "retake" in (merged[-1][2], kind) else "pause"
        else:
            merged.append([lft, rgt, kind])
    if regions:
        safe, uncertain = [], False
        for lft, rgt, kind in merged:
            j = next((i for i in range(spoken_lo, spoken_hi)
                      if spoken[i].start >= rgt), None)
            reg = next(((r0, r1) for r0, r1 in regions
                        if j is not None and r0 <= spoken[j].start <= r1), None)
            if kind == "retake" and reg is not None and reg[0] <= lft:
                uncertain = True
                continue
            safe.append([lft, rgt, kind])
        merged = safe
        if uncertain:
            seg = replace(
                seg,
                markers=list(seg.markers) + ["possible-retake"],
                reasons=list(seg.reasons) + [
                    "possible-retake: continuous speech spans an untranscribed token gap"])
    if not merged:
        return [seg]
    # Superseded head (the user hand-deleted 23 head parts in the first dogfood
    # project): a fumble → pause → restart read must keep only the final
    # sustained attempt, not both. Two evidence shapes, LAST firing gap wins:
    #   (a) transcribed restart — the words resuming after a cut RE-OPEN the
    #       span (read its first words again) instead of continuing it;
    #   (b) de-stuttered restart — Whisper folded the re-read away entirely
    #       (the usual case: the retake gap is wordless), but VAD heard it: the
    #       resumed side's speech region starts well before its first
    #       transcribed word, and the head is only a short prefix of the
    #       window. The untranscribed run-in IS the re-read, so the kept part
    #       starts at the region onset — the fumble is dropped and the restart
    #       plays complete.
    if tokens is not None:
        span_tokens = tokens[span.lo:span.hi]
        opening = span_tokens[:MAX_RESTART_TOKENS]
        legit_echo = len(opening) < 2 or _opening_recurs(opening, tokens, span)
        w_start = spoken[spoken_lo].start
        fired, new_in = None, 0.0
        for gi, (lft, rgt, kind) in enumerate(merged):
            j = next((i for i in range(spoken_lo, spoken_hi)
                      if spoken[i].start >= rgt), None)
            if j is None:
                continue
            # j == spoken_lo would mean the whole read sits after this gap — the
            # read would "match its own opening" and fire a spurious
            # trimmed-restart on lead-in silence; require a head before the gap
            if not legit_echo and j > spoken_lo \
                    and _opening_run(opening, spoken, j, START_MIN) >= 2:
                fired, new_in = gi, rgt
                continue
            if kind != "retake" or not regions:
                continue
            reg = next(((r0, r1) for r0, r1 in regions
                        if r0 <= spoken[j].start <= r1), None)
            if reg is None:
                continue
            run_in = spoken[j].start - reg[0]
            prefix_words = _resumed_prefix_words(span_tokens, spoken, j)
            restart_onset = reg[0] - PRE_ROLL_MS / 1000
            same_restart = fired is not None and abs(restart_onset - new_in) < 0.05
            after_cut = reg[0] > lft or same_restart
            strong_prefix = (
                prefix_words is not None
                and prefix_words >= 2
                and run_in >= RESTART_PREFIX_WORD_S * prefix_words
            )
            short_prefix = (
                prefix_words == 2
                and prefix_words * 2 <= len(span_tokens)
                and run_in >= RESTART_SHORT_PREFIX_WORD_S * prefix_words
            )
            single_prefix = (
                prefix_words == 1
                and rgt - lft >= RESTART_SINGLE_PREFIX_GAP_S
                and run_in >= RESTART_SHORT_PREFIX_WORD_S
            )
            prefix_restart = (
                not legit_echo
                and after_cut
                and (strong_prefix or short_prefix or single_prefix)
            )
            ratio_restart = (
                after_cut
                and run_in >= RESTART_RUN_IN_MIN_S
                and (run_in >= RESTART_RUN_IN_FRAC * (lft - w_start)
                     or (prefix_words is None and run_in >= RESTART_LONG_RUN_IN_S))
            )
            if ratio_restart or prefix_restart:
                new_in = max(new_in, restart_onset)
                fired = gi
        if fired is not None:
            seg = replace(
                seg, source_in_s=new_in,
                markers=list(seg.markers) + (
                    [] if "trimmed-restart" in seg.markers else ["trimmed-restart"]),
                reasons=list(seg.reasons) + [
                    "trimmed-restart: the read restarts after a pause — dropped "
                    "the aborted attempt before it"])
            merged = merged[fired + 1:]
    starts = [seg.source_in_s] + [r for _, r, _ in merged]
    ends = [l for l, _, _ in merged] + [seg.source_out_s]
    parts = []
    for k, (s_in, s_out) in enumerate(zip(starts, ends)):
        head = k == 0
        # Span-level flags (low-confidence, ad-lib, trimmed-restart, alternates)
        # describe the read, not the geometry — keep them once, on the head part, so
        # the span-keyed review queue doesn't double-count. Resumed parts carry only
        # their own geometry marker (pause-tightened, or retake-trimmed for a collapsed retake).
        marker = "retake-trimmed" if not head and merged[k - 1][2] == "retake" else "pause-tightened"
        parts.append(replace(
            seg, source_in_s=s_in, source_out_s=s_out,
            seg_id=seg.seg_id if head else f"{seg.seg_id}:p{k - 1}",
            markers=list(seg.markers) if head else [marker],
            reasons=list(seg.reasons), alternates=list(seg.alternates) if head else []))
    return parts


def clean_segment(seg: EditSegment, span: Sentence, spoken: list[SpokenToken],
                  lo: int, hi: int, matched_idxs: list[int], claimed: set[int],
                  regions: list | None, tokens: list[ScriptToken] | None) -> list[EditSegment]:
    keep = PAUSE_KEEP_PARA_S if span.para_end else PAUSE_KEEP_S
    rcuts = _retake_cut_intervals(spoken, lo, hi, matched_idxs, claimed, keep)
    return tighten_pauses(seg, span, spoken, lo, hi, regions, retake_cuts=rcuts, tokens=tokens)


def resolve_overlaps(chosen: list[Attempt]) -> dict[int, tuple[int, int]]:
    """Split-play defence (FIX 4, headline): two selected clips on one asset whose
    spoken-token ranges overlap emit the SAME source audio twice (the "…running
    another Claude…" double-play). Root cause: a span's window can false-anchor its
    opening onto the previous span's tail, or over-run its own script into the next
    span's opening — either way both clips claim the shared words.

    Fix: give each shared spoken token to exactly one clip. The earlier clip keeps
    its genuinely-matched run (its last matched index); the later clip starts after
    it. Only unmatched tail / spuriously-anchored head tokens are dropped, and each
    is kept by the neighbour, so no voiced word leaves the timeline — it just plays
    once (D4/D5). Returns {id(attempt): (lo, hi)}; degenerate conflicts (a clip fully
    inside another) are left untouched for the audit to surface, never silently cut.
    """
    ranges = {id(a): (a.spoken_lo, a.spoken_hi) for a in chosen}
    by_asset: dict[str, list[Attempt]] = {}
    for a in chosen:
        by_asset.setdefault(a.asset_id, []).append(a)
    for group in by_asset.values():
        order = sorted(group, key=lambda a: ranges[id(a)][0])
        for a, b in zip(order, order[1:]):
            a_lo, a_hi = ranges[id(a)]
            b_lo, b_hi = ranges[id(b)]
            if a_hi <= b_lo:
                continue                              # already disjoint
            cut = max([sp + n for _, sp, n in a.matched_pairs]
                      + [i + 1 for i in a.matched_idxs], default=a_hi)
            if a_lo < cut < b_hi:                     # a clean split exists between them
                ranges[id(a)] = (a_lo, min(a_hi, cut))
                ranges[id(b)] = (max(b_lo, cut), b_hi)
    return ranges


def _audit_repeats(chosen: list[Attempt], ranges: dict[int, tuple[int, int]],
                   spoken_by_asset: dict[str, list[SpokenToken]],
                   span_by_id: dict[int, Sentence],
                   tokens: list[ScriptToken] | None) -> tuple[dict[int, int], dict[int, str]]:
    """Drop reads inside a longer same-take read; return ({dropped: keeper}, flags)."""
    clips = []
    for a in chosen:
        lo, hi = ranges[id(a)]
        sp = spoken_by_asset[a.asset_id]
        clips.append({"id": a.span_id, "asset": a.asset_id, "span": a.span_id,
                      "vin": sp[lo].start, "vout": sp[hi - 1].end,
                      "head": normalize(sp[lo].text), "tail": normalize(sp[hi - 1].text)})

    pairs = audit.contained_reads(clips)
    inside = {inner for inner, _ in pairs}
    keepers: dict[int, int] = {}
    for inner, outer in pairs:
        if outer not in inside:
            keepers.setdefault(inner, outer)
    clips = [c for c in clips if c["id"] not in keepers]

    legit = _legit_boundaries([c["span"] for c in clips], span_by_id, tokens)
    flags: dict[int, str] = {}
    for cid, other in audit.overlapping_source(clips):
        flags[cid] = f"same source audio as span {other} — verify it doesn't play twice"
    for cid, other, word in audit.boundary_echoes(clips, legit):
        flags.setdefault(cid, f"'{word.strip()}' also ends span {other} — verify it isn't repeated")
    for inner, outer in keepers.items():
        note = f"dropped a second copy of \"{span_by_id[inner].text}\" that played inside this read"
        flags[outer] = f"{flags[outer]}; {note}" if outer in flags else note
    return keepers, flags


def _legit_boundaries(span_order: list[int], span_by_id: dict[int, Sentence],
                      tokens: list[ScriptToken] | None) -> set:
    """Pairs of timeline-adjacent spans whose shared boundary word is SCRIPTED
    ('…orchestrate skill.' | 'That skill…') — the audit must not flag those echoes."""
    legit: set = set()
    if tokens is None:
        return legit
    for x, y in zip(span_order, span_order[1:]):
        sa, sb = span_by_id.get(x), span_by_id.get(y)
        if sa is None or sb is None:
            continue
        tail_w = {normalize(t.canonical) for t in tokens[max(sa.lo, sa.hi - 2):sa.hi]}
        head_w = {normalize(t.canonical) for t in tokens[sb.lo:sb.lo + 2]}
        if tail_w & head_w:
            legit.add(frozenset((x, y)))
    return legit


_INDEX_MIN_CLIPS = 16


def _words_inside(segments: list[EditSegment],
                  spoken_by_asset: dict[str, list[SpokenToken]]) -> list[list[SpokenToken]]:
    bounds: dict[str, tuple[list[float], list[float]]] = {}
    for aid, clips in Counter(s.asset_id for s in segments).items():
        if clips < _INDEX_MIN_CLIPS:
            continue
        sp = spoken_by_asset.get(aid) or []
        starts = [w.start for w in sp]
        if all(a <= b for a, b in zip(starts, starts[1:])):
            bounds[aid] = (starts, list(accumulate((w.end for w in sp), max)))
    out = []
    for s in segments:
        sp = spoken_by_asset.get(s.asset_id) or []
        if s.asset_id in bounds:
            starts, max_ends = bounds[s.asset_id]
            sp = sp[bisect_right(max_ends, s.source_in_s):bisect_left(starts, s.source_out_s)]
        out.append([w for w in sp if w.end > s.source_in_s and w.start < s.source_out_s])
    return out


def audit_post_edit(segments: list[EditSegment], spoken_by_asset: dict[str, list[SpokenToken]],
                    span_by_id: dict[int, Sentence], tokens: list[ScriptToken] | None) -> int:
    """Re-run the two output-audit detectors on the POST-edit timeline (FIX 5 item 3).

    The make_segments audit runs before edits.json replays, so a manual slip that
    drags one clip's source over a neighbour's (the id-1 seg-4 −5957ms slip that
    recreated the 0:22 double-play) went unflagged. Rebuild clips from the edited
    geometry — voiced extent + boundary words derived from the words now inside each
    (possibly moved) source window — and append the same `possible-repeat` review
    marker so exports/render surface it, never silently ship it (D5). Edits in place;
    returns the number of clips newly flagged."""
    windows = _words_inside(segments, spoken_by_asset)
    clips = []
    for s, inside in zip(segments, windows):
        if inside:
            vin, vout = max(s.source_in_s, inside[0].start), min(s.source_out_s, inside[-1].end)
            head, tail = normalize(inside[0].text), normalize(inside[-1].text)
        else:                                    # slipped onto silence — flag by raw source span
            vin, vout, head, tail = s.source_in_s, s.source_out_s, "", ""
        clips.append({"id": s.seg_id, "asset": s.asset_id, "span": s.span_id if s.span_id is not None else s.seg_id,
                      "vin": vin, "vout": vout, "head": head, "tail": tail})

    legit = _legit_boundaries([s.span_id for s in segments], span_by_id, tokens)
    flags: dict = {}
    for cid, other in audit.overlapping_source(clips):
        flags[cid] = f"same source audio as span {other} — verify it doesn't play twice"
    for cid, other, word in audit.boundary_echoes(clips, legit):
        flags.setdefault(cid, f"'{word.strip()}' also ends span {other} — verify it isn't repeated")

    for seg_id, detail in _repeat_flags(segments, spoken_by_asset, tokens, windows).items():
        flags.setdefault(seg_id, detail)          # same-sentence-twice sweep on the edited timeline (FIX 6)

    n = 0
    for s in segments:
        if s.seg_id in flags and "possible-repeat" not in s.markers:
            s.markers.append("possible-repeat")
            s.reasons.append(f"possible-repeat (post-edit): {flags[s.seg_id]}")
            n += 1
    return n


def _script_ngram_counts(tokens: list[ScriptToken] | None, n: int = 3) -> dict[tuple, int]:
    """How many times each normalized n-gram occurs in the script — the legitimacy
    key for repeated_runs (a scripted CTA the reader says twice is not a defect)."""
    if not tokens:
        return {}
    words = [normalize(t.canonical) for t in tokens]
    counts: dict[tuple, int] = {}
    for i in range(len(words) - n + 1):
        g = tuple(words[i:i + n])
        counts[g] = counts.get(g, 0) + 1
    return counts


def _repeat_flags(segments: list[EditSegment], spoken_by_asset: dict[str, list[SpokenToken]],
                  tokens: list[ScriptToken] | None,
                  windows: list[list[SpokenToken]] | None = None) -> dict[str, str]:
    """{seg_id: detail} for every clip a same-sentence-twice `possible-repeat` should
    ride. Builds the played token stream (words actually inside each rendered window, in
    output order) with cumulative output times and runs audit.repeated_runs."""
    from .export_xmeml import TIMEBASE
    from .timeutil import snap
    counts = _script_ngram_counts(tokens, AUDIT_MIN_RUN)
    if windows is None:
        windows = _words_inside(segments, spoken_by_asset)
    clips, t = [], 0.0
    for s, inside in zip(segments, windows):
        toks = [n for w in inside if (n := normalize(w.text))]
        clips.append({"id": s.seg_id, "span": s.span_id, "at_s": t, "toks": toks})
        if s.kind == 'source':
            clips[-1]['times'] = [t + max(0, w.start - s.source_in_s) for w in inside if normalize(w.text)]
            clips[-1]['span'] = s.seg_id
        in_f, out_f = snap(s.source_in_s, s.source_out_s, TIMEBASE)
        t += (out_f - in_f) / TIMEBASE
    flags: dict[str, str] = {}
    for cid, other, run in audit.repeated_runs(clips, counts, AUDIT_MIN_RUN, AUDIT_WINDOW_S):
        flags[cid] = f"'{run}' also plays near span {other} — same sentence twice"
    return flags


def _clamp_adjacent_overlaps(built: list[tuple]) -> int:
    """Split-play defence at the CUT (FIX 5 item 2): two timeline-adjacent clips from
    one take whose padded source ranges overlap replay the shared sliver — a post-roll
    handle (300-500ms) plus the next clip's pre-roll (100ms) covering a contiguous
    stretch of the take. The output then plays a doubled breath / boundary-word echo
    ('it. It') at every such cut. Split the overlap at a word-safe point between A's
    last voiced word and B's first, moving both edges there so neither voiced word is
    touched. Voiced-overlapping pairs (the degenerate span-inside-span class) are left
    for the audit. `built` = per-clip (seg, lo, hi, spoken) in timeline order; edits the
    segs in place. Returns the number of pairs clamped."""
    clamped = 0
    for (a_seg, _al, a_hi, a_sp), (b_seg, b_lo, _bh, b_sp) in zip(built, built[1:]):
        if a_seg.asset_id != b_seg.asset_id or a_seg.source_out_s - b_seg.source_in_s <= 0.001:
            continue
        a_vout, b_vin = a_sp[a_hi - 1].end, b_sp[b_lo].start   # last / first voiced word
        if a_vout - b_vin > VOICED_DRIFT_S:                    # a real span-inside-span overlap -> audit, never cut
            continue
        # word-safe split: midpoint of the voiced boundary band (A's last word end /
        # B's first word start), clamped so neither edge extends. Disjoint words -> the
        # gap midpoint; a small drift overlap -> the boundary midpoint (≤ drift/2 trim).
        lo_t = max(min(a_vout, b_vin), b_seg.source_in_s)
        hi_t = min(max(a_vout, b_vin), a_seg.source_out_s)
        t = (lo_t + hi_t) / 2
        a_seg.source_out_s, b_seg.source_in_s = t, t
        clamped += 1
    return clamped


def _bridge_uncovered(out: list[EditSegment], spans: list[Sentence],
                      regions_by_asset: dict[str, list]) -> list[EditSegment]:
    """Absorb a SHORT uncovered sentence whose neighbours were both read from the
    same take (FIX 11). Whisper routinely eats a 2-3 word sentence at a fast
    transition ('Same tool.' → 'tool,'), leaving 1-2 mislabelled tokens that clear
    no coverage gate — but the words are physically on the take, in the gap between
    the neighbouring clips. When that gap is small and VAD hears speech in it, emit
    a butted bridge segment over the gap (marked bridged-gap, reviewable/deletable)
    instead of cutting the sentence out of the video mid-thought."""
    covered = {s.span_id for s in out}
    inserts: list[tuple[EditSegment, EditSegment]] = []   # (after-this-seg, bridge)
    for u in spans:
        if u.span_id in covered or (u.hi - u.lo) > BRIDGE_MAX_TOKENS:
            continue
        prevs = [s for s in out if s.span_id == u.span_id - 1]
        nexts = [s for s in out if s.span_id == u.span_id + 1]
        if not prevs or not nexts or prevs[-1].asset_id != nexts[0].asset_id:
            continue
        a, b = prevs[-1], nexts[0]
        gap0, gap1 = a.source_out_s, b.source_in_s
        if not (0.05 < gap1 - gap0 <= BRIDGE_MAX_S):
            continue
        voiced = sum(_overlap(gap0, gap1, r0, r1)
                     for r0, r1 in regions_by_asset.get(a.asset_id) or [])
        if voiced < BRIDGE_MIN_VOICED_S:
            continue
        inserts.append((a, EditSegment(
            asset_id=a.asset_id, span_id=u.span_id, source_in_s=gap0, source_out_s=gap1,
            handle_before_ms=0, handle_after_ms=0, confidence=0.5,
            reasons=[f"bridged-gap: no confident take for \"{u.text}\" — kept the "
                     f"{gap1 - gap0:.1f}s between its neighbours (likely mistranscribed short sentence)"],
            markers=["bridged-gap"], alternates=[], seg_id=str(u.span_id))))
    for after, bridge in inserts:                          # keep timeline order stable
        # identity scan, not .index(): EditSegment is an eq dataclass, and a
        # value-equal twin earlier in the list would misplace the bridge
        at = next(k for k, s in enumerate(out) if s is after)
        out.insert(at + 1, bridge)
    return out


def _envelope(ctx, asset_id: str):
    data, norm = ctx.samples(asset_id), ctx.take_median_rms(asset_id)
    if data is None or not norm:
        return None
    import numpy as np
    samples, sr = data
    hop = max(1, int(0.01 * sr))
    n = len(samples) // hop
    rms = np.sqrt((samples[:n * hop].reshape(n, hop) ** 2).mean(1))
    return 20 * np.log10(rms / norm + 1e-9)


def _loudness(env, t: float, side: str) -> float:
    lo = {"out": t - LAND_QUIET_S, "in": t, "mid": t - LAND_QUIET_S / 2}[side]
    a = max(0, round(lo * 100))
    frames = env[a:max(a + 1, round((lo + LAND_QUIET_S) * 100))]
    return float(frames.max()) if len(frames) else SILENCE_DB - 1.0


def _quietest(env, lo: float, hi: float, pref: float, side: str) -> float:
    grid = {min(max(f / 100, lo), hi) for f in range(round(lo * 100), round(hi * 100) + 1)}
    return min(grid, key=lambda t: _loudness(env, t, side) + LAND_DB_PER_S * abs(t - pref))


def _quiet(env, t0: float, t1: float) -> bool:
    frames = env[max(0, round(t0 * 100)):max(0, round(t1 * 100))]
    return not len(frames) or float(frames.max()) <= SILENCE_DB


def _land(env, t: float, lo: float, hi: float, side: str) -> float:
    if hi < lo:
        return t
    pref = min(max(t, lo), hi)
    if pref == t and _loudness(env, t, side) <= SILENCE_DB:
        return t
    return _quietest(env, lo, hi, pref, side)


def _butted(a: EditSegment | None, b: EditSegment | None) -> bool:
    return (a is not None and b is not None and a.asset_id == b.asset_id
            and abs(b.source_in_s - a.source_out_s) < 1e-3)


def _mids(spoken_by_asset: dict[str, list[SpokenToken]]) -> dict[str, list[float]]:
    return {aid: [(t.start + t.end) / 2 for t in sp] for aid, sp in spoken_by_asset.items()}


def _seg_words(mids: dict[str, list[float]], seg: EditSegment) -> tuple[int, int] | None:
    m = mids.get(seg.asset_id, [])
    i, j = bisect_right(m, seg.source_in_s), bisect_left(m, seg.source_out_s)
    return (i, j) if i < j else None


def join_flowing(segs: list[EditSegment], spoken_by_asset: dict[str, list[SpokenToken]],
                 ctx) -> None:
    mids = _mids(spoken_by_asset)
    envs = {aid: _envelope(ctx, aid) for aid in {s.asset_id for s in segs}}
    for a, b in zip(segs, segs[1:]):
        if (a.asset_id != b.asset_id or a.kind != "speech" or b.kind != "speech"
                or a.span_id == b.span_id or _butted(a, b)
                or b.source_in_s < a.source_out_s - 1e-3):
            continue
        wa, wb = _seg_words(mids, a), _seg_words(mids, b)
        if not wa or not wb or wb[0] != wa[1]:
            continue
        sp = spoken_by_asset[a.asset_id]
        e, s = sp[wa[1] - 1].end, sp[wb[0]].start
        if not 0 < s - e <= PAUSE_MAX_S:
            continue
        env = envs[a.asset_id]
        if env is None or not _quiet(env, a.source_out_s, b.source_in_s):
            continue
        mid = min(max((a.source_out_s + b.source_in_s) / 2, e), s)
        a.source_out_s = b.source_in_s = _quietest(env, e, s, mid, "mid")


def land_in_silence(segs: list[EditSegment], spoken_by_asset: dict[str, list[SpokenToken]],
                    ctx) -> None:
    """Play short pauses between neighbour clips and move every other cut into quiet."""
    mids = _mids(spoken_by_asset)
    envs = {aid: _envelope(ctx, aid) for aid in {s.asset_id for s in segs}}

    def opener(t: SpokenToken) -> bool:
        return normalize(t.text) in OPENERS

    def butt(a: EditSegment, b: EditSegment, openers_ok: bool) -> None:
        env, wa, wb = envs[a.asset_id], _seg_words(mids, a), _seg_words(mids, b)
        gap = b.source_in_s - a.source_out_s
        if (env is None or a.asset_id != b.asset_id or not wa or not wb or wb[0] < wa[1]
                or gap < -1e-3):
            return
        sp = spoken_by_asset[a.asset_id]
        between = sp[wa[1]:wb[0]]
        if between and not (openers_ok and all(opener(t) for t in between)):
            return
        if gap > BUTT_MAX_S + sum(t.end - t.start for t in between):
            return
        if not between and not _quiet(env, a.source_out_s, b.source_in_s):
            return
        e, s = sp[wa[1] - 1].end, sp[wb[0]].start
        if s > e:
            mid = min(max((a.source_out_s + b.source_in_s) / 2, e), s)
            a.source_out_s = b.source_in_s = _quietest(env, e, s, mid, "mid")

    for a, b in zip(segs, segs[1:]):
        butt(a, b, openers_ok=False)

    for k, seg in enumerate(segs):
        env, w = envs[seg.asset_id], _seg_words(mids, seg)
        if env is None or not w:
            continue
        sp, (i, j) = spoken_by_asset[seg.asset_id], w
        starts = [o.source_in_s for o in segs if o is not seg and o.asset_id == seg.asset_id]
        ends = [o.source_out_s for o in segs if o is not seg and o.asset_id == seg.asset_id]
        if not _butted(seg, segs[k + 1] if k + 1 < len(segs) else None):
            e = sp[j - 1].end
            reach = [st for st in starts if st >= e] + ([sp[j].start] if j < len(sp) else [])
            end = len(env) / 100
            out = _land(env, seg.source_out_s, min(e, seg.source_out_s),
                        min([max(seg.source_out_s, end), max(seg.source_out_s, e + LAND_MAX_S), *reach]),
                        "out")
            if _loudness(env, out, "out") > SILENCE_DB and j < len(sp) and opener(sp[j]) \
                    and sp[j].start - e <= LAND_MAX_S and all(st >= sp[j].end for st in starts if st >= e):
                e2 = sp[j].end
                reach2 = [st for st in starts if st >= e2] + ([sp[j + 1].start] if j + 1 < len(sp) else [])
                glued = _land(env, e2, e2, min([end, e2 + LAND_MAX_S, *reach2]), "out")
                if _loudness(env, glued, "out") <= SILENCE_DB:
                    out = glued
            seg.source_out_s = out
        if not _butted(segs[k - 1] if k else None, seg):
            s = sp[i].start
            reach = [en for en in ends if en <= s] + ([sp[i - 1].end] if i > 0 else [])
            inn = _land(env, seg.source_in_s, max([0.0, min(seg.source_in_s, s - LAND_MAX_S), *reach]),
                        max(s, seg.source_in_s), "in")
            if _loudness(env, inn, "in") > SILENCE_DB and i > 0 and opener(sp[i - 1]) \
                    and s - sp[i - 1].end <= LAND_MAX_S and all(en <= sp[i - 1].start for en in ends if en <= s):
                s2 = sp[i - 1].start
                reach2 = [en for en in ends if en <= s2] + ([sp[i - 2].end] if i > 1 else [])
                glued = _land(env, s2, max([0.0, s2 - LAND_MAX_S, *reach2]), s2, "in")
                if _loudness(env, glued, "in") <= SILENCE_DB:
                    inn = glued
            seg.source_in_s = inn

    for a, b in zip(segs, segs[1:]):
        env = envs[a.asset_id]
        if (env is not None and a.asset_id == b.asset_id and not _butted(a, b)
                and _loudness(env, a.source_out_s, "out") > SILENCE_DB
                and _loudness(env, b.source_in_s, "in") > SILENCE_DB):
            butt(a, b, openers_ok=True)


def _keep_edge_words(segs: list[EditSegment], built: list[tuple], assets: dict[str, Asset]) -> None:
    for base, lo, hi, spoken in built:
        parts = [s for s in segs if (s.asset_id, s.span_id) == (base.asset_id, base.span_id)]

        def lost(word: SpokenToken) -> bool:
            heard = sum(_overlap(*word.voiced, s.source_in_s, s.source_out_s)
                        for s in segs if s.asset_id == base.asset_id)
            return word.voiced[1] - word.voiced[0] - heard > 1e-3

        first, clip = spoken[lo], parts[0]
        # A later start means the whole first try was dropped on purpose.
        if (first.voiced and first.voiced[0] < clip.source_in_s and lost(first)
                and (hi - lo == 1 or clip.source_in_s <= middle(spoken[lo + 1]))):
            ends = [s.source_out_s for s in segs if s.asset_id == base.asset_id and s.source_out_s <= clip.source_in_s]
            before = [voice(spoken[lo - 1])[1]] if lo else []
            clip.source_in_s = max([0.0, first.voiced[0] - PRE_ROLL_MS / 1000, *ends,
                                    *(t for t in before if t <= first.voiced[0])])
        last, clip = spoken[hi - 1], parts[-1]
        if (last.voiced and clip.source_out_s < last.voiced[1] and lost(last)
                and (hi - lo == 1 or middle(spoken[hi - 2]) <= clip.source_out_s)):
            starts = [s.source_in_s for s in segs if s.asset_id == base.asset_id and s.source_in_s >= clip.source_out_s]
            after = [spoken[hi].start] if hi < len(spoken) else []
            clip.source_out_s = min([assets[base.asset_id].duration_s, last.voiced[1] + clip.handle_after_ms / 1000,
                                     *starts, *(t for t in after if t >= last.voiced[1])])


def make_segments(chosen: list[Attempt], spoken_by_asset: dict[str, list[SpokenToken]],
                  spans: list[Sentence], assets: dict[str, Asset],
                  regions_by_asset: dict[str, list] | None = None,
                  tokens: list[ScriptToken] | None = None,
                  ctx=None, smooth: bool = False) -> list[EditSegment]:
    regions_by_asset = regions_by_asset or {}
    span_by_id = {s.span_id: s for s in spans}
    ranges = resolve_overlaps(chosen)
    dropped, flags = _audit_repeats(chosen, ranges, spoken_by_asset, span_by_id, tokens)
    chosen = [a for a in chosen if a.span_id not in dropped]
    claimed_by_asset: dict[str, set[int]] = {}          # spoken idxs owned by a selected clip
    for a in chosen:
        lo, hi = ranges[id(a)]
        claimed_by_asset.setdefault(a.asset_id, set()).update(range(lo, hi))
    # Build every base clip first (handles placed), then clamp adjacent same-asset
    # overlaps before pause-tightening — the clamp works on the padded source range,
    # which pause-splitting only subdivides internally (never re-introduces an overlap).
    built: list[tuple] = []
    for a in chosen:
        span, spoken = span_by_id[a.span_id], spoken_by_asset[a.asset_id]
        lo, hi = ranges[id(a)]
        seg = build_segment(a.asset_id, span, spoken, lo, hi, a.mean_conf,
                            assets, regions=regions_by_asset.get(a.asset_id), reasons=a.reasons,
                            alternates=a.alternates, script_tokens=tokens,
                            claimed_idxs=claimed_by_asset[a.asset_id], ctx=ctx)
        if a.span_id in flags:                # possible-repeat: audited, never silent (D5)
            seg.markers.append("possible-repeat")
            seg.reasons.append(f"possible-repeat: {flags[a.span_id]}")
        if a.rescued:                         # paraphrase rescue (FIX 8): review, never silent
            seg.markers.append("rescued-paraphrase")
        built.append((seg, lo, hi, spoken))
    _clamp_adjacent_overlaps(built)
    out: list[EditSegment] = []
    for (seg, lo, hi, spoken), a in zip(built, chosen):
        span = span_by_id[a.span_id]
        others = claimed_by_asset[a.asset_id] - set(range(lo, hi))    # neighbour-owned spoken idxs
        out.extend(clean_segment(seg, span, spoken, lo, hi, a.matched_idxs, others,
                                 regions_by_asset.get(a.asset_id), tokens))
    out = _bridge_uncovered(out, [s for s in spans if s.span_id not in dropped], regions_by_asset)
    if ctx is not None:
        join_flowing(out, spoken_by_asset, ctx)
    if smooth and ctx is not None:
        land_in_silence(out, spoken_by_asset, ctx)
    _keep_edge_words(out, built, assets)
    # Same-sentence-twice audit (FIX 6): sweep the played timeline for a duplicated
    # matched-token run the script does not itself repeat — surfaced, never silent (D5).
    for seg_id, detail in _repeat_flags(out, spoken_by_asset, tokens).items():
        for s in out:
            if s.seg_id == seg_id and "possible-repeat" not in s.markers:
                s.markers.append("possible-repeat")
                s.reasons.append(f"possible-repeat: {detail}")
    return out
