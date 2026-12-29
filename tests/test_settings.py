"""Per-project tuning settings: load/clamp/apply/restore (settings.py)."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from graycut import autoscript, render, rescue, trim  # noqa: E402
from graycut.models import SpokenToken  # noqa: E402
from graycut.scorer import ScorerWeights  # noqa: E402
from graycut.settings import EngineSettings, load  # noqa: E402

DEFAULTS = EngineSettings()


def _restore():
    DEFAULTS.apply()


def test_no_file_is_pure_defaults(tmp_path=None):
    tmp_path = tmp_path or Path("/nonexistent-project-dir")
    assert load(tmp_path, log=lambda *_: None) == EngineSettings()
    EngineSettings().apply()
    assert trim.POST_PERIOD_MS == 240 and trim.POST_PARAGRAPH_MS == 240
    assert trim.PRE_ROLL_MS == 100 and trim.ACCURACY_HANDLE_MS == 300
    assert trim.PAUSE_MAX_S == 0.8 and trim.PAUSE_KEEP_S == 0.35 and trim.PAUSE_KEEP_PARA_S == 0.5
    assert trim.RESTART_SLACK == 4 and trim.RETAKE_GAP_S == 1.2 and trim.REDO_PAUSE_S == 0.3
    assert trim.AUDIT_MIN_RUN == 3 and trim.AUDIT_WINDOW_S == 15.0
    assert rescue.R_COVERAGE == 0.70 and rescue.R_DENSITY == 0.85 and rescue.R_RARE_RECALL == 0.76
    assert render.MICROFADE_FRAMES == 3
    assert autoscript.REPEAT_SIMILARITY == 75.0 and autoscript.REPEAT_WINDOW_S == 30.0


def test_partial_file_and_ms_conversion(tmp_path=None):
    d = _mkdir(tmp_path)
    (d / "settings.json").write_text(json.dumps(
        {"pause_after_sentence_ms": 120, "retake_gap_ms": 3000}))
    s = load(d, log=lambda *_: None)
    try:
        s.apply()
        assert trim.POST_PERIOD_MS == 120
        assert trim.RETAKE_GAP_S == 3.0                  # ms -> s conversion
        assert trim.POST_PARAGRAPH_MS == 240             # untouched fields stay default
        assert rescue.R_DENSITY == 0.85
    finally:
        _restore()


def test_unknown_key_bad_type_and_clamps(tmp_path=None):
    d = _mkdir(tmp_path)
    warnings = []
    (d / "settings.json").write_text(json.dumps(
        {"bogus_key": 1, "pre_roll_ms": True, "rescue_coverage": 0.1,
         "kept_pause_ms": 2000, "max_pause_ms": 900}))
    s = load(d, log=warnings.append)
    assert s.pre_roll_ms == 100                          # bool rejected, default kept
    assert s.rescue_coverage == 0.5                      # range-clamped up
    assert s.kept_pause_ms == 900                        # cross-clamped to max_pause
    assert any("bogus_key" in w for w in warnings)


def test_all_defaults_file_roundtrips(tmp_path=None):
    d = _mkdir(tmp_path)
    from dataclasses import asdict
    (d / "settings.json").write_text(json.dumps(asdict(EngineSettings())))
    assert load(d, log=lambda *_: None) == EngineSettings()


def test_edits_sees_rebound_paragraph_pause(tmp_path=None):
    # edits.py must read trim.POST_PARAGRAPH_MS at call time, not import time
    from graycut import edits as edits_mod
    d = _mkdir(tmp_path)
    (d / "settings.json").write_text(json.dumps({"pause_after_paragraph_ms": 999}))
    try:
        load(d, log=lambda *_: None).apply()
        assert edits_mod.trim.POST_PARAGRAPH_MS == 999
    finally:
        _restore()


def test_merge_weights_replaces_frozen(tmp_path=None):
    d = _mkdir(tmp_path)
    (d / "settings.json").write_text(json.dumps(
        {"alternate_margin": 0.2, "hesitation_gap_ms": 1500}))
    s = load(d, log=lambda *_: None)
    base = ScorerWeights()
    w = s.merge_weights(base)
    assert w.alt_margin == 0.2 and w.max_intra_gap_s == 1.5
    assert base.alt_margin == 0.06                       # base untouched (frozen)
    assert EngineSettings().merge_weights(base) == base


def test_corrupt_file_falls_back(tmp_path=None):
    d = _mkdir(tmp_path)
    (d / "settings.json").write_text("{not json")
    assert load(d, log=lambda *_: None) == EngineSettings()


def test_derived_repeat_overrides_rebind_autoscript(tmp_path=None):
    # collapse_repeats must read the module globals at call time, not at import time
    d = _mkdir(tmp_path)
    (d / "settings.json").write_text(json.dumps(
        {"derived_repeat_similarity": 95, "derived_repeat_window_ms": 5000}))
    try:
        load(d, log=lambda *_: None).apply()
        assert autoscript.REPEAT_SIMILARITY == 95
        assert autoscript.REPEAT_WINDOW_S == 5.0      # ms -> s conversion
        assert trim.AUDIT_WINDOW_S == 15.0            # the trim-side repeat window is separate
    finally:
        _restore()
    assert autoscript.REPEAT_SIMILARITY == 75.0 and autoscript.REPEAT_WINDOW_S == 30.0


def _sent(text, t0=0.0):
    return [SpokenToken(idx=i, asset_id="1", start=t0 + i, end=t0 + i + 0.4,
                        text=" " + w, confidence=0.9)
            for i, w in enumerate(text.split())]


def test_rebound_similarity_changes_the_collapse(tmp_path=None):
    a = _sent("the ralph loop is simple")
    b = _sent("the ralph loop is really simple", 10.0)
    assert len(autoscript.collapse_repeats([a, b])[0]) == 1, "87.3 collapses at the default 75"

    d = _mkdir(tmp_path)
    (d / "settings.json").write_text(json.dumps({"derived_repeat_similarity": 95}))
    try:
        load(d, log=lambda *_: None).apply()
        assert len(autoscript.collapse_repeats([a, b])[0]) == 2, "the raised bar now keeps both"
    finally:
        _restore()
    assert len(autoscript.collapse_repeats([a, b])[0]) == 1, "restore brings the collapse back"


def test_rebound_window_changes_the_collapse(tmp_path=None):
    a = _sent("we shipped the whole thing")
    b = _sent("we shipped the whole thing", 20.0)
    assert len(autoscript.collapse_repeats([a, b])[0]) == 1, "16s apart is inside the 30s window"

    d = _mkdir(tmp_path)
    (d / "settings.json").write_text(json.dumps({"derived_repeat_window_ms": 5000}))
    try:
        load(d, log=lambda *_: None).apply()
        assert len(autoscript.collapse_repeats([a, b])[0]) == 2, "now outside the window"
    finally:
        _restore()


def test_derived_repeat_clamps(tmp_path=None):
    d = _mkdir(tmp_path)
    (d / "settings.json").write_text(json.dumps(
        {"derived_repeat_similarity": 140, "derived_repeat_window_ms": 10}))
    s = load(d, log=lambda *_: None)
    assert s.derived_repeat_similarity == 100
    assert s.derived_repeat_window_ms == 1000


def test_missing_derived_keys_leave_defaults(tmp_path=None):
    d = _mkdir(tmp_path)
    (d / "settings.json").write_text(json.dumps({"pause_after_sentence_ms": 120}))
    s = load(d, log=lambda *_: None)
    assert s.derived_repeat_similarity == 75.0 and s.derived_repeat_window_ms == 30000.0


def test_non_finite_values_rejected(tmp_path=None):
    d = _mkdir(tmp_path)
    (d / "settings.json").write_text(
        '{"derived_repeat_window_ms": NaN, "derived_repeat_similarity": Infinity,'
        ' "pause_after_sentence_ms": 120}')
    s = load(d, log=lambda *_: None)
    assert s.derived_repeat_window_ms == DEFAULTS.derived_repeat_window_ms
    assert s.derived_repeat_similarity == DEFAULTS.derived_repeat_similarity
    assert s.pause_after_sentence_ms == 120


_seq = 0


def _mkdir(tmp_path):
    if tmp_path is not None:
        return tmp_path
    global _seq
    import tempfile
    _seq += 1
    return Path(tempfile.mkdtemp(prefix=f"gc-settings-{_seq}-"))


if __name__ == "__main__":
    test_no_file_is_pure_defaults()
    test_partial_file_and_ms_conversion()
    test_unknown_key_bad_type_and_clamps()
    test_all_defaults_file_roundtrips()
    test_edits_sees_rebound_paragraph_pause()
    test_merge_weights_replaces_frozen()
    test_corrupt_file_falls_back()
    test_derived_repeat_overrides_rebind_autoscript()
    test_rebound_similarity_changes_the_collapse()
    test_rebound_window_changes_the_collapse()
    test_derived_repeat_clamps()
    test_missing_derived_keys_leave_defaults()
    test_non_finite_values_rejected()
    print("ok")
