"""Pacing-suggestion precision vs the human reference edits (informational).

Per fixture with BOTH reference_xml and golden_segments.json committed:
precision = suggested spans the human actually dropped / suggested spans judged,
where "human dropped" = the span's golden source intervals are <50% covered by
the reference edit's kept ranges (same interval math as graycut.benchmark).
Media-free: script + golden + reference xml only. NOTE: cmux legitimately yields
zero suggestions (no parentheticals/markers in that script). This eval measured
the removed near-duplicate class at 0/4 — the reason it is gone from pacing.py.

    uv run python evals/pacing_precision.py            # all fixtures
    uv run python evals/pacing_precision.py cmux       # one slug
"""
from __future__ import annotations

import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))          # sibling eval helpers

from take_agreement import parse_reference                        # evals/take_agreement.py:127
from graycut.benchmark import _merge, _overlap_total, load_golden_segments
from graycut.pacing import suggest
from graycut.script_norm import normalize_script

REPO = Path(__file__).resolve().parent.parent
DROPPED_MAX_COVER = 0.5      # <50% of the span's source kept by the human = dropped


def run_fixture(slug: str) -> tuple[int, int] | str:
    """(dropped, judged) for one fixture, or a skip-reason string."""
    mpath = REPO / "fixtures" / slug / "manifest.json"
    m = json.loads(mpath.read_text())
    if "reference_xml" not in m:
        return "no reference edit committed"
    ref = REPO / "fixtures" / slug / m["reference_xml"]
    golden = REPO / "fixtures" / slug / "golden_segments.json"
    if not ref.exists():
        return f"missing {ref.name}"
    if not golden.exists():
        return "no golden_segments.json committed"
    if not Path(m["script_path"]).exists():
        return f"script not present ({m['script_path']})"

    spans, _ = normalize_script(Path(m["script_path"]).read_text())
    sugg = suggest(spans)
    if not sugg:
        return "no suggestions on this script (fine — e.g. cmux has none)"

    stems = {Path(e["path"]).stem for e in m["media"]}
    tb = ET.parse(ref).getroot().findtext("sequence/rate/timebase")   # take_agreement.py:207
    kept = parse_reference(ref, stems, float(tb) if tb else 30.0)     # stem -> [(in_s, out_s)]
    kept = {k: _merge(v) for k, v in kept.items()}

    rows = load_golden_segments(str(golden))          # (asset_id=stem, span, in, out)
    dropped = judged = 0
    for s in sugg:
        ivals: dict[str, list] = {}
        for asset, span_id, in_s, out_s in rows:
            if span_id == s["span_id"]:
                ivals.setdefault(asset, []).append((in_s, out_s))
        if not ivals:
            continue                                  # engine never kept it — no signal
        judged += 1
        total = sum(o - i for v in ivals.values() for i, o in v)
        covered = sum(_overlap_total(v, kept.get(asset, [])) for asset, v in ivals.items())
        is_drop = total > 0 and covered / total < DROPPED_MAX_COVER
        dropped += is_drop
        print(f"  span {s['span_id']:>4}  human_dropped={is_drop}  {s['reason']}")
    return dropped, judged


def main() -> int:
    only = sys.argv[1] if len(sys.argv) > 1 else None
    slugs = [only] if only else sorted(p.parent.name for p in REPO.glob("fixtures/*/manifest.json"))
    tot_d = tot_j = 0
    for slug in slugs:
        print(f"{slug}:")
        res = run_fixture(slug)
        if isinstance(res, str):
            print(f"  SKIP — {res}")
            continue
        d, j = res
        tot_d += d
        tot_j += j
        print(f"  precision {d}/{j}" if j else "  no judged suggestions (engine kept none)")
    if tot_j:
        print(f"\nAGGREGATE precision: {tot_d}/{tot_j} = {100 * tot_d / tot_j:.0f}% "
              f"of suggestions match a human drop")
    else:
        print("\nno judged suggestions across fixtures — nothing to score")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
