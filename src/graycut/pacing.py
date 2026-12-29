"""Pacing suggestions: scripted spans a human editor plausibly drops.

The 7-video generalization run showed the biggest engine-vs-human gap is whole
scripted asides the human cuts for pace (engine-only 171-295s/video). This module
only *suggests* — detection is deterministic and script-derived (D6: no LLM in the
align path), the queue surfaces each with a reason, and a drop happens exclusively
through an explicit drop_span edit op. Never-cut policy: default is KEPT.

Called once per align (server caches the result on the align state) — NOT per
review.get, which runs after every edit and must stay cheap.
"""
from __future__ import annotations

from .models import Sentence

# settings.py-style module constants (import the MODULE to read them, trim.py:14)
ASIDE_MARKERS = ("by the way", "side note", "as an aside", "quick tangent",
                 "fun fact", "full disclosure", "for what it's worth")


def suggest(spans: list[Sentence]) -> list[dict]:
    """[{"span_id", "reason"}] — at most one suggestion per span, script order.
    Two classes, both cheap and deterministic:
      parenthetical  — the whole sentence is scripted in parentheses ('(I tried
                       that.)' is spoken per script_norm._DIRECTION, so it survives
                       normalization and lands on the timeline);
      aside marker   — the sentence opens with a discourse marker.
    A near-duplicate class shipped briefly and was removed: 0/4 measured precision
    against the human reference edits — every flagged repeat was scripted
    redundancy the human kept (evals/pacing_precision.py)."""
    out: list[dict] = []
    for s in spans:
        t = s.text.strip()
        if t.startswith("(") and t.rstrip(".!?").endswith(")"):
            out.append({"span_id": s.span_id,
                        "reason": "parenthetical aside — the whole sentence is scripted in parentheses"})
            continue
        low = t.lower()
        for m in ASIDE_MARKERS:
            if low.startswith(m):
                out.append({"span_id": s.span_id, "reason": f"aside — opens with '{m}'"})
                break
    return out


if __name__ == "__main__":               # ponytail self-check: no fixtures, no framework
    def _sp(i, text):
        return Sentence(span_id=i, section_idx=0, lo=0, hi=8, text=text)

    spans = [
        _sp(0, "The reconciler maps every spoken word back to the script."),
        _sp(1, "(I tried building this in Premiere first.)"),
        _sp(2, "By the way, the cat is named after my actual cat."),
        _sp(3, "Same tool."),
    ]
    got = {d["span_id"]: d["reason"] for d in suggest(spans)}
    assert set(got) == {1, 2}, got
    assert "parenthetical" in got[1] and "by the way" in got[2], got
    assert suggest([_sp(0, "One clean sentence with no aside whatsoever.")]) == []
    print("pacing self-check ok")
