"""Low-confidence review queue (Phase 7): the "never silently wrong" promise made
navigable. Aggregates everything that wants human eyes into one flat list, each
item with a STABLE key (so mark-as-reviewed persists across reprocess in
reviewed.json) and an optional seek time in timeline seconds.

Pure assembly over already-serialized data (wire segments carry frame-snapped
timeline_start, markers and confidence — no cut math re-derived here), so it unit
-tests without a live engine.

Sources: low-confidence segments, ad-lib markers, trimmed-restart markers
(FIX 2), possible-retake markers, pause-tightened markers (FIX 3),
rescued-paraphrase markers (FIX 8), uncovered sentences, derived-script notes
(script-free mode: ambiguous repeats and abandoned takes; retell mode: sentences
left out and abandoned takes), spoken lines outside the script, orphaned edit ops, the
output-QA report (missing sentences, repeats, silences) — collapsed to a single
staleness warning when the render no longer matches the current edit — pacing
suggestions (optional drops — never auto-applied), and the cut report's hints.
"""
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from .export_screencasts import _clock
from .screen_text import KINDS
from .trim import LOW_CONF


def _at_s(seg: dict) -> float:
    ts = seg.get("timeline_start", {})
    den = ts.get("den") or 1
    return round(ts.get("num", 0) / den, 3)


def _src_s(seg: dict, key: str) -> float:
    v = seg.get(key, {})
    return v.get("num", 0) / (v.get("den") or 1)


def _note_at(segments: list[dict], note: dict) -> float | None:
    """Seek time of the first kept segment covering the note's source range; None
    when nothing survived (a dropped take has no timeline to seek to)."""
    start, end = note.get("start", 0.0), note.get("end", 0.0)
    for s in segments:
        if s.get("asset_id") == note.get("asset_id") \
                and _src_s(s, "source_in") < end and start < _src_s(s, "source_out"):
            return _at_s(s)
    return None


HEARD_SHARE = 0.8


def _heard_at(segments: list[dict], note: dict) -> float | None:
    # The cut may use the earlier read of a close repeat.
    clips = [(_src_s(s, "source_in"), _src_s(s, "source_out"), _at_s(s))
             for s in segments if s.get("asset_id") == note.get("asset_id")]
    heard = [[next((at for lo, hi, at in clips if lo <= word < hi), None) for word in sentence]
             for sentence in note["words"]]
    if any(sum(at is not None for at in sentence) < HEARD_SHARE * len(sentence) for sentence in heard):
        return None
    return next((at for sentence in heard for at in sentence if at is not None), None)


def note_key(note: dict) -> str:
    kind = note.get("kind", "derived-note").replace("_", "-")
    return f"{kind}:{note.get('sha', note.get('asset_id', ''))}:{note.get('start', 0.0):.3f}"


def _repeat_detail(seg: dict) -> str:
    """The audit's specifics ride on the segment's reasons (FIX 4); fall back to a
    generic line if a caller stripped them."""
    for r in seg.get("reasons", []):
        if r.startswith("possible-repeat:"):
            return r.split(":", 1)[1].strip()
    return "possible repeat — check that the same audio does not play twice"


def assemble(segments: list[dict], spans: list[dict], edit_log: list[dict],
             reviewed: set[str],
             qa_report: dict | None = None, qa_sig: str | None = None,
             pacing: Sequence[dict] = (), dropped_spans: frozenset = frozenset(),
             derived_notes: Sequence[dict] = (),
             edit_covered: frozenset = frozenset(),
             private_text: Sequence[dict] = (),
             cut_items: Sequence[dict] = ()) -> dict:
    """segments = serialize_timeline(...)["segments"]; spans = [{span_id, text}];
    edit_log = per-op status records.
    Returns {"items": [...], "counts": {kind: unreviewed, "total": n}}."""
    span_text = {sp["span_id"]: sp.get("text", "") for sp in spans}
    items: list[dict] = []

    def add(key, kind, text, detail, span_id=None, at_s=None):
        items.append({"key": key, "kind": kind, "span_id": span_id, "at_s": at_s,
                      "text": text, "detail": detail, "reviewed": key in reviewed})

    covered = set()
    for s in segments:
        sid = s["span_id"]
        covered.add(sid)
        identity = sid if sid is not None else s["seg_id"]
        text, at = span_text.get(sid, s.get("asset_id", "")), _at_s(s)
        conf = s.get("confidence", 1.0)
        markers = s.get("markers", [])
        if "low-confidence" in markers or conf < LOW_CONF:
            add(f"low-confidence:{identity}", "low-confidence", text,
                f"confidence {conf:.2f} — verify the cut", sid, at)
        if "ad-lib" in markers:
            add(f"ad-lib:{identity}", "ad-lib", text,
                "words that are not in the script were kept — check that they belong", sid, at)
        if "trimmed-restart" in markers:
            add(f"trimmed-restart:{identity}", "trimmed-restart", text,
                "false start removed — check the cut", sid, at)
        if "retake-trimmed" in markers:             # keyed by seg_id: a span may hold several
            add(f"retake-trimmed:{s['seg_id']}", "retake-trimmed", text,
                "long gap or repeated word inside this sentence removed — check the join", sid, at)
        if "possible-retake" in markers:
            add(f"possible-retake:{identity}", "possible-retake", text,
                "possible second try left in this clip — listen before you trim it", sid, at)
        if "pause-tightened" in markers:            # keyed by seg_id: a span may hold several
            add(f"pause-tightened:{s['seg_id']}", "pause-tightened", text,
                "long pause made shorter — check the join", sid, at)
        if "possible-repeat" in markers:            # audit (FIX 4) — never silently shipped
            add(f"possible-repeat:{identity}", "possible-repeat", text,
                _repeat_detail(s), sid, at)
        if "rescued-paraphrase" in markers:         # FIX 8: paraphrased read auto-recovered, same eyeball path as uncovered
            add(f"rescued-paraphrase:{identity}", "rescued-paraphrase", text,
                "found in a second, looser search — check that it matches the script",
                sid, at)
        if "bridged-gap" in markers:                # FIX 11: short sentence Whisper ate, kept via the neighbour gap
            add(f"bridged-gap:{identity}", "bridged-gap", text,
                "no clear take found — the sound between its neighbours was kept so the sentence "
                "still plays — listen to check", sid, at)

    first_at: dict[int, float] = {}             # span -> its first clip's seek time
    for s in segments:
        first_at.setdefault(s["span_id"], _at_s(s))

    keep_exactly = {s["span_id"] for s in segments if "keep-exactly" in s.get("markers", [])}
    for sug in pacing:
        sid = sug["span_id"]
        if sid not in covered or sid in dropped_spans or sid in keep_exactly:
            continue                            # dropped already, or user said keep-exactly
        add(f"pacing:{sid}", "pacing-suggestion", span_text.get(sid, ""),
            f"{sug['reason']} — optional drop for pace; the cut is yours to make",
            sid, first_at.get(sid))

    for sp in spans:
        if sp["span_id"] not in covered and sp["span_id"] not in dropped_spans \
                and sp["span_id"] not in edit_covered:
            add(f"uncovered:{sp['span_id']}", "uncovered", sp.get("text", ""),
                "no confident take found — fill manually", sp["span_id"], None)

    for n in derived_notes:
        kind = n.get("kind", "derived-note").replace("_", "-")
        aid, start = n.get("asset_id", ""), n.get("start", 0.0)
        if kind == "extra-line":
            if _heard_at(segments, n) is None:
                add(note_key(n), kind, n["reason"], f"Take {aid}, {_clock(start)} to {_clock(n['end'])}. "
                    "Not in the script, so it was left out.")
                items[-1].update(asset_id=aid, source_s=start,
                                 can_put_back=any(s.get("asset_id") == aid for s in segments))
            continue
        text, detail = f"take {aid} · {start:.1f}–{n.get('end', 0.0):.1f}s", n.get("reason", "")
        at = _heard_at(segments, n) if kind == "left-out" else _note_at(segments, n)
        if kind == "left-out":
            text, detail = detail, text + ("" if at is None else " · plays in the cut")
        add(note_key(n), kind, text, detail, None, at)
        if kind == "left-out":
            items[-1]["ids"] = n.get("ids", [])

    for hit in private_text:
        add(hit["key"], "private-text", KINDS[hit["kind"]],
            f"In {hit['file']}. Check it before you publish.", None, hit["at_s"])

    for e in edit_log:
        if e.get("status") == "orphaned":
            add(f"orphaned-op:{e['id']}", "orphaned-op", f"edit #{e['id']} · {e.get('kind','')}",
                e.get("note", "target no longer exists after reprocess"))

    if qa_report:
        stale = qa_sig and qa_report.get("timeline_sig") != qa_sig
        unverified = qa_report.get("stamp_verified") is False
        if stale or unverified:                 # never present doubtful rows as fresh
            add(f"qa-stale:{qa_report.get('mp4_sha', '')[:8]}", "qa-stale",
                Path(qa_report.get("mp4", "")).name,
                "edits changed since this QA ran — re-run Output QA" if stale
                else "this QA ran against an unverified render — "
                     "re-render and re-run Output QA")
        else:
            for m in qa_report.get("coverage", {}).get("missing", []):
                add(f"qa-missing:{m['span_id']}", "qa-missing", m.get("text", ""),
                    f"covered by the timeline but not heard in the render "
                    f"(match {m.get('best', 0):.2f}) — listen and fix",
                    m["span_id"], first_at.get(m["span_id"]))
            for r in qa_report.get("census", {}).get("phrase-repeat", []):
                add(f"qa-repeat:{r['t']}", "qa-repeat", f"“{r['run']}…”",
                    "phrase plays twice in the render and the script doesn't repeat it",
                    None, r["t"])
            for r in qa_report.get("census", {}).get("word-repeat", []):
                add(f"qa-repeat:w{r['t']}", "qa-repeat", f"“{r['word']} {r['word']}…”",
                    "word stutters across a cut in the render and the script "
                    "doesn't double it", None, r["t"])
            for t0, dur in qa_report.get("census", {}).get("silence", []):
                add(f"qa-silence:{t0}", "qa-silence", "",
                    f"{dur:.1f}s of silence in the render — intended?", None, t0)

    for item in cut_items:
        add(f"cut-report:{item['key']}", "cut-report", item["text"], item["detail"], None, item["at_s"])

    counts: dict[str, int] = {}
    for it in items:
        if not it["reviewed"]:
            counts[it["kind"]] = counts.get(it["kind"], 0) + 1
    counts["total"] = sum(1 for it in items if not it["reviewed"])
    return {"items": items, "counts": counts}


if __name__ == "__main__":               # ponytail self-check: no fixtures, no framework
    segs = [
        {"span_id": 0, "confidence": 0.42, "markers": ["low-confidence"],
         "timeline_start": {"num": 0, "den": 30}},
        {"span_id": 1, "confidence": 0.95, "markers": ["ad-lib"],
         "timeline_start": {"num": 90, "den": 30}},
        {"span_id": 2, "confidence": 0.95, "markers": ["trimmed-restart"],
         "timeline_start": {"num": 180, "den": 30}},
        {"span_id": 2, "seg_id": "2:p0", "confidence": 0.95, "markers": ["pause-tightened"],
         "timeline_start": {"num": 270, "den": 30}},                     # split part of span 2
        {"span_id": 4, "seg_id": "4", "confidence": 0.95,
         "markers": ["possible-repeat", "possible-retake"],
         "reasons": ["possible-repeat: same source audio as span 3 — verify it doesn't play twice"],
         "timeline_start": {"num": 360, "den": 30}},                     # audit flag (FIX 4)
    ]
    spans = [{"span_id": i, "text": f"sentence {i}"} for i in range(5)]  # span 3 uncovered
    edit_log = [{"id": 7, "kind": "adjust", "status": "orphaned", "note": "no segment 9"}]
    out = assemble(segs, spans, edit_log, reviewed={"ad-lib:1"})
    kinds = sorted(i["kind"] for i in out["items"])
    assert kinds == ["ad-lib", "low-confidence",
                     "orphaned-op", "pause-tightened", "possible-repeat", "possible-retake",
                     "trimmed-restart", "uncovered"], kinds
    lc = next(i for i in out["items"] if i["kind"] == "low-confidence")
    assert lc["at_s"] == 0.0 and lc["span_id"] == 0
    ad = next(i for i in out["items"] if i["kind"] == "ad-lib")
    assert ad["reviewed"] is True and ad["at_s"] == 3.0              # 90/30 = 3.0s
    tr = next(i for i in out["items"] if i["kind"] == "trimmed-restart")
    assert tr["span_id"] == 2 and tr["at_s"] == 6.0                 # 180/30 = 6.0s
    pt = next(i for i in out["items"] if i["kind"] == "pause-tightened")
    assert pt["key"] == "pause-tightened:2:p0" and pt["at_s"] == 9.0  # 270/30 = 9.0s, seg_id key
    pr = next(i for i in out["items"] if i["kind"] == "possible-repeat")
    assert pr["span_id"] == 4 and pr["at_s"] == 12.0 and "span 3" in pr["detail"]  # 360/30
    assert out["counts"]["total"] == 7, out["counts"]
    assert out["counts"].get("ad-lib", 0) == 0

    pout = assemble(segs, spans, [], reviewed=set(),
                    pacing=[{"span_id": 1, "reason": "aside"}], dropped_spans=frozenset({3}))
    ps = next(i for i in pout["items"] if i["kind"] == "pacing-suggestion")
    assert ps["key"] == "pacing:1" and ps["at_s"] == 3.0, ps          # 90/30 = 3.0s
    assert not any(i["kind"] == "uncovered" for i in pout["items"]), \
        "deliberately dropped span resurfaced as uncovered"

    eout = assemble(segs, spans, [], reviewed=set(), edit_covered=frozenset({3}))
    assert not any(i["kind"] == "uncovered" for i in eout["items"]), \
        "span read inside an extended clip still flagged uncovered"

    qa = {"timeline_sig": "SIG", "mp4": "/x/cut.mp4", "mp4_sha": "ab" * 32,
          "stamp_verified": True,
          "census": {"word-repeat": [{"t": 3.4, "word": "plan"}],
                     "phrase-repeat": [{"t": 12.5, "run": "the reconciliation can grind"}],
                     "silence": [[100.0, 2.3]]},
          "coverage": {"sentences": 5, "spoken_in_output": 4,
                       "missing": [{"span_id": 0, "text": "sentence 0", "best": 0.41}]}}
    qout = assemble(segs, spans, [], reviewed=set(), qa_report=qa, qa_sig="SIG")
    qkinds = {i["kind"] for i in qout["items"]}
    assert {"qa-missing", "qa-repeat", "qa-silence"} <= qkinds, qkinds
    assert len([i for i in qout["items"] if i["kind"] == "qa-repeat"]) == 2
    assert not any(i["kind"] == "qa-stale" for i in qout["items"])
    stale = assemble(segs, spans, [], reviewed=set(), qa_report=qa, qa_sig="MOVED")
    assert [i["kind"] for i in stale["items"] if i["kind"].startswith("qa")] == ["qa-stale"]
    print("review self-check ok")
