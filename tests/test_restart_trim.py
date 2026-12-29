"""FIX 2 head trim + FIX 4 tail trim — drop a within-sentence restart/stutter at the
HEAD, and its mirror, an emphatic retake at the TAIL, of a selected window.

Synthetic tokens + explicit word times, no media, no MLX. Each case runs the real
reconciler to get the selected window (so the aborted attempt is excluded exactly as
in production), then build_segment with the script tokens to exercise the trims.

    uv run python tests/test_restart_trim.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from graycut.models import Asset, Sentence, ScriptToken, SpokenToken, normalize
from graycut.reconciler import reconcile
from graycut.trim import ACCURACY_HANDLE_MS, POST_PERIOD_MS, TAIL_ONSET_LEAD_S, build_segment


def _script(words, variants=None):
    variants = variants or {}
    tokens = [ScriptToken(idx=i, section_idx=0, sent_idx=0, original=w, canonical=normalize(w),
                          display=w, spoken_variants=variants.get(w, []))
              for i, w in enumerate(words)]
    span = Sentence(span_id=0, section_idx=0, lo=0, hi=len(tokens), text=" ".join(words))
    return span, tokens


def _spoken(rows):
    """rows: list of (text, start, end)."""
    return [SpokenToken(idx=i, asset_id="1", start=s, end=e, text=t, confidence=0.9)
            for i, (t, s, e) in enumerate(rows)]


def _assets():
    return {"1": Asset(id="1", path="/m/1.mp4", filename="1.mp4", duration_s=30.0,
                       r_frame_rate="30/1", avg_frame_rate="30/1", timebase=30, width=1920,
                       height=1080, audio_sample_rate=48000, audio_channels=1, sha256="x")}


def _segment(span, tokens, spoken, claimed=None):
    """Reconcile -> take the one full attempt -> build its segment (FIX 1 off: no
    regions, so we isolate the head/tail trim from the VAD clamp). `claimed` = spoken
    idxs a neighbouring clip owns (FIX 4 boundary-word guard)."""
    attempts = reconcile([span], tokens, spoken)
    assert len(attempts) == 1, [(a.spoken_lo, a.spoken_hi) for a in attempts]
    a = attempts[0]
    return build_segment("1", span, spoken, a.spoken_lo, a.spoken_hi, a.mean_conf,
                         _assets(), script_tokens=tokens, claimed_idxs=claimed)


def _build(span, tokens, spoken, lo, hi, claimed=None):
    """Build a segment for an EXPLICIT selected window [lo, hi) — isolates the trim
    from the reconciler so a multi-run restart (aborted run(s) before the sustained
    read) can be laid out exactly. `claimed` = spoken idxs a neighbouring clip owns."""
    return build_segment("1", span, spoken, lo, hi, 0.9, _assets(),
                         script_tokens=tokens, claimed_idxs=claimed)


def test_a_doubled_first_word():
    """'The The planning came first' -> segment starts at the SECOND 'The'."""
    span, tokens = _script(["the", "planning", "came", "first"])
    spoken = _spoken([("the", 0.10, 0.30), ("the", 0.30, 0.38), ("planning", 0.38, 0.62),
                      ("came", 0.62, 0.90), ("first", 0.90, 1.20)])
    seg = _segment(span, tokens, spoken)
    assert abs(seg.source_in_s - 0.30) < 1e-6, seg.source_in_s   # 2nd 'The', not 0.30−handle
    assert "trimmed-restart" in seg.markers


def test_b_prefix_restart_with_gap():
    """'I was … [250ms] It was one claude session' -> starts at the restart."""
    span, tokens = _script(["it", "was", "one", "claude", "session"])
    spoken = _spoken([("i", 0.00, 0.20), ("was", 0.20, 0.45),          # aborted false start
                      ("it", 0.70, 0.90), ("was", 0.90, 1.10), ("one", 1.10, 1.30),
                      ("claude", 1.30, 1.60), ("session", 1.60, 2.00)])
    seg = _segment(span, tokens, spoken)
    assert seg.source_in_s >= 0.45 - 1e-6, seg.source_in_s          # after aborted 'I was' (ends 0.45)
    assert seg.source_in_s < 0.70, seg.source_in_s                 # still before the real 'it'
    assert "trimmed-restart" in seg.markers


def test_c_script_legit_repetition_survives():
    """Script really says 'very very good' -> NOT a restart, no trim, no marker."""
    span, tokens = _script(["very", "very", "good"])
    spoken = _spoken([("very", 0.50, 0.80), ("very", 0.80, 1.10), ("good", 1.10, 1.50)])
    seg = _segment(span, tokens, spoken)
    assert abs(seg.source_in_s - (0.50 - ACCURACY_HANDLE_MS / 1000)) < 1e-6, seg.source_in_s
    assert "trimmed-restart" not in seg.markers


def test_d_no_duplication_untouched():
    """A clean read after unrelated prior speech -> no restart trim, no marker.
    The pre-handle stops at the unrelated word's end (FIX 12) instead of
    replaying its tail, but never fires the restart machinery."""
    span, tokens = _script(["the", "planning", "came", "first"])
    spoken = _spoken([("hello", 0.00, 0.30), ("the", 0.40, 0.60), ("planning", 0.60, 0.90),
                      ("came", 0.90, 1.20), ("first", 1.20, 1.50)])
    seg = _segment(span, tokens, spoken)
    assert abs(seg.source_in_s - 0.30) < 1e-6, seg.source_in_s      # floored at 'hello' end
    assert "trimmed-restart" not in seg.markers


def test_e_doubled_last_word():
    """'came first. First' -> segment ENDS after the first 'first', not the retake."""
    span, tokens = _script(["the", "planning", "came", "first"])
    spoken = _spoken([("the", 0.10, 0.30), ("planning", 0.30, 0.62), ("came", 0.62, 0.90),
                      ("first", 0.90, 1.20), ("first", 1.30, 1.55)])   # emphatic redo of 'first'
    seg = _segment(span, tokens, spoken)
    assert abs(seg.source_out_s - 1.20) < 1e-6, seg.source_out_s     # the retake's onset lead reaches back to the word end
    assert "trimmed-restart" in seg.markers


def test_f_tail_retake_within_handle():
    """'…still cheap. Cheap.' -> the post-roll handle would swallow the redo (starts
    1.10, within the 300ms handle off 1.00); cap src_out at the retake instead."""
    span, tokens = _script(["while", "its", "still", "cheap"])
    spoken = _spoken([("while", 0.00, 0.20), ("its", 0.20, 0.40), ("still", 0.40, 0.70),
                      ("cheap", 0.70, 1.00), ("cheap", 1.10, 1.40)])   # redo inside the handle
    seg = _segment(span, tokens, spoken)
    assert abs(seg.source_out_s - 1.00) < 1e-6, seg.source_out_s     # the retake's onset lead reaches back to the word end
    assert "trimmed-restart" in seg.markers


def test_g_script_legit_tail_repetition_survives():
    """Script really ends 'good good' -> both matched INSIDE the window, no tail trim."""
    span, tokens = _script(["so", "good", "good"])
    spoken = _spoken([("so", 0.20, 0.40), ("good", 0.40, 0.70), ("good", 0.70, 1.00)])
    seg = _segment(span, tokens, spoken)
    assert abs(seg.source_out_s - (1.00 + POST_PERIOD_MS / 1000)) < 1e-6, seg.source_out_s
    assert "trimmed-restart" not in seg.markers


def test_h_boundary_word_owned_by_neighbour_not_trimmed():
    """Next sentence opens on the same word ('…to it.' | 'It …'): the shared word is
    the NEIGHBOUR's read (claimed), so it is NOT read as a tail retake."""
    span, tokens = _script(["next", "to", "it"])
    spoken = _spoken([("next", 0.00, 0.30), ("to", 0.30, 0.50), ("it", 0.50, 0.80),
                      ("it", 1.00, 1.30)])                            # 'It' = next span's first word
    seg = _segment(span, tokens, spoken, claimed={3})                # spoken idx 3 owned by neighbour
    assert seg.source_out_s > 0.80 + 1e-6, seg.source_out_s          # handle kept, no premature cap
    assert "trimmed-restart" not in seg.markers


# ── FIX 5 regression cases (built from the export2 double-plays + source ASR) ──
# The reconciler opens the window on the LAST (sustained) run, so a genuine restart
# reaches build_segment as aborted run(s) BEFORE lo; these lay that out explicitly.

def test_i_medium_to_large_filler_between_runs():
    """Case 1 (export 3:14/3:17 'For a medium to large task…' twice with a throat-clear
    between). A multi-token restart separated from the read by filler must still trim —
    keep only the sustained run."""
    span, tokens = _script(["for", "a", "medium", "to", "large", "task", "the", "workflow"])
    spoken = _spoken([
        ("for", 0.00, 0.20), ("a", 0.20, 0.35), ("medium", 0.35, 0.70), ("to", 0.70, 0.95),  # aborted
        ("ahem", 1.30, 1.70),                                                                  # throat-clear
        ("for", 2.10, 2.30), ("a", 2.30, 2.45), ("medium", 2.45, 2.80), ("to", 2.80, 3.05),   # sustained
        ("large", 3.05, 3.40), ("task", 3.40, 3.80), ("the", 3.80, 4.00), ("workflow", 4.00, 4.40)])
    seg = _build(span, tokens, spoken, lo=5, hi=13)
    assert seg.source_in_s >= 1.70 - 1e-6, seg.source_in_s   # past aborted run + 'ahem'
    assert seg.source_in_s < 2.10, seg.source_in_s           # before the sustained 'for'
    assert "trimmed-restart" in seg.markers


def test_j_throwaway_triple_keeps_last():
    """Case 2 (export 'If it's a throw… If it's a throwaway… If it's a throwaway…'). A
    run re-said more than twice keeps only the LAST complete run."""
    span, tokens = _script(["if", "its", "a", "throwaway", "or", "a", "brand", "new"])
    spoken = _spoken([
        ("if", 0.00, 0.20), ("its", 0.20, 0.40), ("a", 0.40, 0.55),                 # run A
        ("if", 0.90, 1.10), ("its", 1.10, 1.30), ("a", 1.30, 1.45),                 # run B
        ("if", 1.80, 2.00), ("its", 2.00, 2.20), ("a", 2.20, 2.35), ("throwaway", 2.35, 2.95),  # run C
        ("or", 2.95, 3.15), ("a", 3.15, 3.30), ("brand", 3.30, 3.60), ("new", 3.60, 3.90)])
    seg = _build(span, tokens, spoken, lo=6, hi=14)
    assert seg.source_in_s >= 1.45 - 1e-6, seg.source_in_s   # past run A AND run B (ends 1.45)
    assert seg.source_in_s < 1.80, seg.source_in_s           # before run C's 'if'
    assert "trimmed-restart" in seg.markers


def test_k_mis_requirement_restart():
    """Case 3 (export 6:25/6:30 'If the plan is subtly wrong, a mis-requirement,' twice).
    A clean multi-token head restart trims to the sustained read."""
    span, tokens = _script(["if", "the", "plan", "is", "subtly", "wrong", "a", "mis"])
    spoken = _spoken([
        ("if", 0.00, 0.20), ("the", 0.20, 0.35), ("plan", 0.35, 0.65), ("is", 0.65, 0.85),  # aborted
        ("if", 1.00, 1.20), ("the", 1.20, 1.35), ("plan", 1.35, 1.65), ("is", 1.65, 1.85),  # sustained
        ("subtly", 1.85, 2.25), ("wrong", 2.25, 2.60), ("a", 2.60, 2.75), ("mis", 2.75, 3.20)])
    seg = _build(span, tokens, spoken, lo=4, hi=12)
    assert abs(seg.source_in_s - 0.85) < 1e-6, seg.source_in_s   # floored at aborted 'is' end, not 1.00−handle
    assert "trimmed-restart" in seg.markers


def test_l_prefix_matching_neighbour_read_not_trimmed():
    """Case 4-class false positive guard: a span opening ('It was one claude…') whose
    first words fuzzy-match the PREVIOUS span's genuine, claimed read ('…it wasn't a
    single agent either.'). The neighbour's words are claimed, so no restart trims."""
    span, tokens = _script(["it", "was", "one", "claude", "session"])
    spoken = _spoken([
        ("it", 0.00, 0.20), ("wasnt", 0.20, 0.50), ("a", 0.50, 0.65),
        ("single", 0.65, 0.95), ("either", 0.95, 1.30),                 # prev span's real read
        ("it", 1.60, 1.80), ("was", 1.80, 2.00), ("one", 2.00, 2.20),
        ("claude", 2.20, 2.55), ("session", 2.55, 2.95)])               # this span's read
    seg = _build(span, tokens, spoken, lo=5, hi=10, claimed={0, 1, 2, 3, 4})
    assert abs(seg.source_in_s - (1.60 - ACCURACY_HANDLE_MS / 1000)) < 1e-6, seg.source_in_s
    assert "trimmed-restart" not in seg.markers


def test_g_tail_stops_before_next_word_onset():
    """The next (unscripted, unclaimed) word starts inside the post-roll: end the clip
    TAIL_ONSET_LEAD_S before its reported start, never before the read's last word."""
    span, tokens = _script(["while", "its", "still", "cheap"])
    spoken = _spoken([("while", 0.00, 0.20), ("its", 0.20, 0.40), ("still", 0.40, 0.70),
                      ("cheap", 0.70, 1.00), ("so", 1.15, 1.40)])
    seg = _segment(span, tokens, spoken)
    assert abs(seg.source_out_s - 1.00) < 1e-6, seg.source_out_s      # 1.15 - lead < word end
    spoken = _spoken([("while", 0.00, 0.20), ("its", 0.20, 0.40), ("still", 0.40, 0.70),
                      ("cheap", 0.70, 1.00), ("so", 1.30, 1.50)])
    seg = _segment(span, tokens, spoken)
    assert abs(seg.source_out_s - (1.30 - TAIL_ONSET_LEAD_S)) < 1e-6, seg.source_out_s
    spoken = _spoken([("while", 0.00, 0.20), ("its", 0.20, 0.40), ("still", 0.40, 0.70),
                      ("cheap", 0.70, 1.00), ("so", 1.60, 1.80)])
    seg = _segment(span, tokens, spoken)
    assert abs(seg.source_out_s - (1.00 + POST_PERIOD_MS / 1000)) < 1e-6, seg.source_out_s


def test_m_overlapping_timestamps_keep_kept_words_whole():
    """Overlapping ASR word times never let a restart trim cut into a kept word."""
    span, tokens = _script(["the", "planning", "came", "first"])
    spoken = _spoken([("the", 0.10, 0.35), ("the", 0.30, 0.38), ("planning", 0.38, 0.62),
                      ("came", 0.62, 0.90), ("first", 0.90, 1.20)])
    seg = _segment(span, tokens, spoken)
    assert "trimmed-restart" in seg.markers
    assert seg.source_in_s <= 0.30 + 1e-6, seg.source_in_s
    spoken = _spoken([("the", 0.10, 0.30), ("planning", 0.30, 0.62), ("came", 0.62, 0.90),
                      ("first", 0.90, 1.20), ("first", 1.10, 1.40)])
    seg = _segment(span, tokens, spoken)
    assert "trimmed-restart" in seg.markers
    assert seg.source_out_s >= 1.20 - 1e-6, seg.source_out_s


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
