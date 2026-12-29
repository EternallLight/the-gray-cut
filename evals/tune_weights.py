"""Coordinate-search ScorerWeights tuning against the multi-video take labels.

Dev-time ONLY (D6: the shipped engine stays deterministic — the outcome of this
script is a human editing literal defaults in scorer.ScorerWeights, nothing else).
Deterministic: fixed grids, fixed sweep order, no RNG, no timestamps.

    uv run python evals/tune_weights.py

TRAIN videos drive the objective; HOLDOUT (gsd-openspec + cmux) is never optimized
(cmux is the most recent taste signal — overnight report, heads-flipped-sign
finding). ABORTS unless every TRAIN and HOLDOUT video loads: gates without holdout
numbers are meaningless, and a partial training set silently overfits.

Writes evals/tuning_result.json — baseline/tuned {agree,total,pct} per video plus
explicit gate verdicts. NEVER commit that file; it feeds Step 5/6 and the research
note only.
"""
from __future__ import annotations

import json
import sys
from dataclasses import asdict, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from graycut.scorer import ScorerWeights
from take_agreement import agreement, load_video

TRAIN = ["evals-intro", "gray-cat-os", "gsd-deep", "openspec-speckit"]
HOLDOUT = ["gsd-openspec", "cmux"]
RESULT = Path(__file__).resolve().parent / "tuning_result.json"

GRID = {
    "confidence": [1.0, 2.0, 3.0],
    "term": [1.0, 1.5, 2.0],
    "fluency": [0.5, 1.0, 2.0],
    "audio": [0.0, 0.5, 1.0],
    "recency": [0.0, 0.3, 0.6, 1.0],
    "false_start": [1.0, 2.0, 3.0],
    "filler": [0.75, 1.5, 3.0],
    "pause": [0.5, 1.0, 2.0],
    "energy": [0.0, 0.5, 1.0, 2.0],
    "pace": [0.0, 0.5, 1.0, 2.0],
    # coverage stays fixed at 4.0: it is the anchor scale — tuning every weight
    # relative to a moving anchor makes the search degenerate.
}
MAX_ROUNDS = 5

# Adoption gates (Step 5 reads these from tuning_result.json):
GATE_TRAIN_MIN_DELTA_PP = 2.0     # train contested pct must rise at least this much
GATE_HOLDOUT_MAX_DROP_PP = 1.0    # gsd-openspec contested pct may drop at most this
GATE_CMUX_MAX_DROP_PP = 0.0       # cmux overall pct may not drop at all


def contested_pct(videos: list, w: ScorerWeights) -> tuple[float, int, int]:
    ca = ct = 0
    for st, human in videos:
        r = agreement(st, human, w)
        ca += r["contested_agree"]
        ct += r["contested_total"]
    return round(100 * ca / max(1, ct), 2), ca, ct


def coordinate_search(train: list, weights: ScorerWeights = ScorerWeights(),
                      grid: dict = GRID, max_rounds: int = MAX_ROUNDS,
                      log=lambda m: None) -> tuple[ScorerWeights, float]:
    """Greedy coordinate ascent on train contested pct. Deterministic: fixed grid
    (dict insertion order), fixed value order, first strict improvement wins, no
    RNG — so the same train set yields byte-identical output every run."""
    best = weights
    best_pct, _, _ = contested_pct(train, best)
    for rnd in range(max_rounds):
        improved = False
        for name, values in grid.items():
            for val in values:
                if getattr(best, name) == val:
                    continue
                cand = replace(best, **{name: val})
                pct, _, _ = contested_pct(train, cand)
                if pct > best_pct:
                    best, best_pct, improved = cand, pct, True
                    log(f"  round {rnd + 1}: {name}={val} -> train contested {pct}%")
        if not improved:
            break
    return best, best_pct


def _require(slug: str, kind: str):
    """load_video or abort. A missing TRAIN/HOLDOUT video makes the gates
    meaningless: a partial training set silently overfits, and gates without
    holdout numbers are vibes. Hard exit, not a warning."""
    v, reason = load_video(slug)
    if v is None:
        hint = ("a partial training set silently overfits" if kind == "training"
                else "adoption gates need holdout numbers; fix the preflight and rerun")
        sys.exit(f"ABORT: {kind} video {slug} unavailable ({reason}) — {hint}")
    return v


def main() -> None:
    train = [_require(slug, "training") for slug in TRAIN]
    hold = {slug: _require(slug, "holdout") for slug in HOLDOUT}

    baseline_w = ScorerWeights()
    baseline_train_pct, _, _ = contested_pct(train, baseline_w)
    print(f"start: train contested {baseline_train_pct}%")
    best, best_pct = coordinate_search(train, baseline_w, log=print)

    per_video = {}
    for slug, v in list(zip(TRAIN, train)) + list(hold.items()):
        per_video[slug] = {"baseline": agreement(v[0], v[1], baseline_w),
                           "tuned": agreement(v[0], v[1], best)}

    train_delta = round(best_pct - baseline_train_pct, 2)
    ho = per_video["gsd-openspec"]
    ho_drop = round(ho["baseline"]["contested_pct"] - ho["tuned"]["contested_pct"], 2)
    cm = per_video["cmux"]
    cmux_drop = round(cm["baseline"]["pct"] - cm["tuned"]["pct"], 2)
    gates = {
        "train_contested_delta_pp": train_delta,
        "train_gate_pass": train_delta >= GATE_TRAIN_MIN_DELTA_PP,
        "gsd_openspec_contested_drop_pp": ho_drop,
        "holdout_gate_pass": ho_drop <= GATE_HOLDOUT_MAX_DROP_PP,
        "cmux_overall_drop_pp": cmux_drop,
        "cmux_gate_pass": cmux_drop <= GATE_CMUX_MAX_DROP_PP,
    }
    gates["adopt"] = all(v for k, v in gates.items() if k.endswith("_pass"))

    RESULT.write_text(json.dumps({
        "baseline_weights": asdict(baseline_w),
        "tuned_weights": asdict(best),
        "train_contested_pct": {"baseline": baseline_train_pct, "tuned": best_pct},
        "per_video": per_video,
        "gates": gates,
    }, indent=2, default=list) + "\n")

    print(f"\nwrote {RESULT}")
    print("GATES:")
    for k, v in gates.items():
        print(f"  {k}: {v}")
    print("\nTUNED WEIGHTS (edit into scorer.ScorerWeights literals ONLY if adopt=True):")
    for name in GRID:
        cur, default = getattr(best, name), getattr(baseline_w, name)
        mark = "  <-- changed" if cur != default else ""
        print(f"  {name} = {cur}{mark}")


if __name__ == "__main__":
    main()
