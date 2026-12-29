"""Diagnostics (Oracle findings §I / M1): the primary debugging surface.

report.html — script vs aligned words, chosen/rejected attempts with reasons,
confidence heatmap, cut list. Plus tokens.csv / attempts.csv / segments.json."""
from __future__ import annotations

import csv
import html
import json
from dataclasses import asdict
from pathlib import Path

from .export_safety import validate_export_paths
from .models import (Asset, Attempt, EditSegment, Label, Sentence, SpokenToken,
                     speech_segments)

DIAGNOSTIC_FILES = ("tokens.csv", "attempts.csv", "segments.json", "report.html")

_COLOR = {
    Label.MATCH: "#1a7f37", Label.FILLER: "#8b8b8b", Label.FALSE_START: "#bf8700",
    Label.AD_LIB: "#8250df", Label.REPEATED_READ: "#0969da", Label.UNCERTAIN: "#cf222e",
}


def _conf_color(c: float) -> str:
    c = max(0.0, min(1.0, c))
    return f"hsl({int(120 * c)},70%,45%)"      # red->green


def _esc(s) -> str:
    return html.escape(str(s))


def write_diagnostics(diag_dir: str, spans: list[Sentence], attempts: list[Attempt],
                      segments: list[EditSegment], spoken_by_asset: dict[str, list[SpokenToken]],
                      assets: dict[str, Asset], mfa_stats: dict | None = None) -> None:
    d = Path(diag_dir)
    validate_export_paths([d / name for name in DIAGNOSTIC_FILES], assets)
    d.mkdir(parents=True, exist_ok=True)
    span_by_id = {s.span_id: s for s in spans}
    by_span: dict[int, list[Attempt]] = {}
    for a in attempts:
        by_span.setdefault(a.span_id, []).append(a)

    # ---- CSVs / JSON ----
    with (d / "tokens.csv").open("w", newline="") as f:
        w = csv.writer(f); w.writerow(["asset", "idx", "start", "end", "text", "label", "confidence"])
        for aid, spoken in spoken_by_asset.items():
            for t in spoken:
                w.writerow([aid, t.idx, f"{t.start:.3f}", f"{t.end:.3f}", t.text.strip(),
                            t.label.value, f"{t.confidence:.3f}"])
    with (d / "attempts.csv").open("w", newline="") as f:
        w = csv.writer(f); w.writerow(["asset", "span_id", "spoken_lo", "spoken_hi",
                                       "coverage", "mean_conf", "score", "selected", "forced"])
        for a in attempts:
            w.writerow([a.asset_id, a.span_id, a.spoken_lo, a.spoken_hi,
                        f"{a.coverage:.3f}", f"{a.mean_conf:.3f}", f"{a.score:.3f}",
                        a.selected, a.forced])
    (d / "segments.json").write_text(json.dumps([asdict(s) for s in segments], indent=2))

    # ---- HTML ----
    p: list[str] = ["<h1>thegraycut diagnostics</h1>"]
    label_counts: dict[str, int] = {}
    for spoken in spoken_by_asset.values():
        for t in spoken:
            label_counts[t.label.value] = label_counts.get(t.label.value, 0) + 1
    covered = {s.span_id for s in speech_segments(segments)}
    uncovered = [s for s in spans if s.span_id not in covered]
    n_numeral = sum(1 for sp in spoken_by_asset.values() for t in sp if t.via_numeral)
    n_alt = sum(1 for s in segments if s.alternates)
    # takes = transcribed sources; the registry may also carry external Assets
    # (dropped-in clips with no Take), so the two are reported separately
    take_ids = sorted(spoken_by_asset)
    p.append("<div class=summary><b>%d</b> takes (%s) · <b>%d</b> assets · "
             "<b>%d</b> script sentences · "
             "<b>%d</b> selected segments · <b>%d</b> uncovered · <b>%d</b> numeral bridges · "
             "<b>%d</b> spans with alternates · labels: %s</div>" % (
                 len(take_ids), _esc(", ".join(take_ids)), len(assets),
                 len(spans), len(segments), len(uncovered), n_numeral, n_alt,
                 " ".join(f"<span style='color:{_COLOR[Label(k)]}'>{k}:{v}</span>"
                          for k, v in sorted(label_counts.items()))))
    vfr_takes = [aid for aid, a in assets.items() if a.is_vfr]
    if vfr_takes:
        p.append("<div class=vfr>⚠ VFR sources detected: <b>%s</b> — conformed to CFR in "
                 "the render cache before cutting (originals untouched). Nominal "
                 "r≠avg jitter under tolerance is not flagged here.</div>"
                 % _esc(", ".join(sorted(vfr_takes))))

    if mfa_stats:
        if mfa_stats.get("used"):
            p.append("<div class=summary>MFA precision: refined <b>%d/%d</b> spans · "
                     "median |shift| in=<b>%.1f</b>ms out=<b>%.1f</b>ms (overall <b>%.1f</b>ms)</div>" % (
                         mfa_stats.get("spans_refined", 0), mfa_stats.get("spans_total", 0),
                         mfa_stats.get("median_in_shift_ms", 0), mfa_stats.get("median_out_shift_ms", 0),
                         mfa_stats.get("median_shift_ms", 0)))
        else:
            p.append(f"<div class=summary>MFA precision: off — {_esc(mfa_stats.get('reason',''))} "
                     "(Whisper timestamps + wider handles)</div>")

    if uncovered:
        p.append("<h2>⚠ Uncovered sentences — no confident take found (fill manually)</h2>"
                 "<p>Not silently dropped: these produced no segment. Common cause in v1: "
                 "numerals spoken as digits vs spelled in the script (Phase-2 number "
                 "normalization).</p><ul class=warn>")
        for s in uncovered:
            p.append(f"<li>#{s.span_id}: {_esc(s.text[:120])}</li>")
        p.append("</ul>")

    p.append("<h2>Cut list &amp; confidence heatmap</h2><table>"
             "<tr><th>#</th><th>span</th><th>sentence</th><th>take</th>"
             "<th>source in→out (s)</th><th>dur</th><th>conf</th><th>handles</th><th>markers</th></tr>")
    for i, seg in enumerate(segments, 1):
        ext = seg.kind == "external"
        span = None if ext else span_by_id.get(seg.span_id)
        a = assets.get(seg.asset_id)
        sent = f"{a.filename if a else seg.asset_id} (external)" if ext \
            else (span.text[:70] if span else "")
        p.append("<tr><td>%d</td><td>%s</td><td class=sent>%s</td><td>%s</td>"
                 "<td>%.2f→%.2f</td><td>%.2f</td>"
                 "<td style='background:%s;color:#fff'>%.2f</td><td>%d/%d ms</td>"
                 "<td class=mk>%s</td></tr>" % (
                     i, "" if ext else seg.span_id, _esc(sent), _esc(seg.asset_id),
                     seg.source_in_s, seg.source_out_s, seg.source_out_s - seg.source_in_s,
                     _conf_color(seg.confidence), seg.confidence,
                     seg.handle_before_ms, seg.handle_after_ms, _esc(", ".join(seg.markers))))
    p.append("</table>")

    p.append("<h2>Attempts per span — weighted scorer breakdown (chosen vs rejected)</h2>")
    for span in spans:
        group = by_span.get(span.span_id, [])
        if not group:
            continue
        p.append(f"<div class=span><b>#{span.span_id}</b> {_esc(span.text[:110])}</div><ul>")
        for a in sorted(group, key=lambda a: (not a.selected, -a.score)):
            cls = "chosen" if a.selected else "reject"
            tag = ("✓ CHOSEN (forced)" if a.selected and a.forced
                   else "✓ CHOSEN" if a.selected else "rejected")
            bd = " ".join(f"{k}={v:+.2f}" for k, v in a.breakdown.items() if v)
            p.append("<li class=%s>%s · <b>score %.2f</b> · take %s · cov %.2f · conf %.2f · "
                     "spoken[%d:%d]<br><span class=bd>%s</span></li>"
                     % (cls, tag, a.score, _esc(a.asset_id), a.coverage, a.mean_conf,
                        a.spoken_lo, a.spoken_hi, _esc(bd)))
            source_drop = next(
                (reason for reason in a.reasons if reason.startswith("source-order drop:")), None)
            if source_drop:
                p.append(f"<li class=alt>↳ {_esc(source_drop)}</li>")
            if a.selected and a.alternates:
                alts = ", ".join(f"take {aid} spoken[{lo}:{hi}] score {sc:.2f}"
                                 for aid, lo, hi, sc in a.alternates)
                p.append(f"<li class=alt>↳ near-tie alternate(s), review: {_esc(alts)}</li>")
        p.append("</ul>")

    p.append("<h2>Aligned words by take (label colours)</h2>")
    p.append("<div class=legend>%s</div>" % " ".join(
        f"<span style='color:{v}'>■ {k.value}</span>" for k, v in _COLOR.items()))
    p.append("<p class=legendnote>Underlined = matched through numeral bridging "
             "(spelled↔digit).</p>")
    for aid, spoken in spoken_by_asset.items():
        p.append(f"<h3>take {_esc(aid)}</h3><div class=words>")
        for t in spoken:
            num = " class=num" if t.via_numeral else ""
            p.append("<span%s style='color:%s' title='%s %.2f-%.2f conf=%.2f%s'>%s</span> "
                     % (num, _COLOR[t.label], t.label.value, t.start, t.end, t.confidence,
                        " · numeral" if t.via_numeral else "", _esc(t.text.strip())))
        p.append("</div>")

    style = ("body{font:14px/1.5 -apple-system,sans-serif;margin:2rem;max-width:1100px}"
             "table{border-collapse:collapse;width:100%;margin:1rem 0}"
             "td,th{border:1px solid #ddd;padding:4px 8px;text-align:left;font-size:13px}"
             ".sent{max-width:340px}.summary{padding:.6rem;background:#f6f8fa;border-radius:6px}"
             ".span{margin-top:.6rem}ul{margin:.2rem 0}.chosen{color:#1a7f37;font-weight:600}"
             ".reject{color:#666}.words span{white-space:nowrap}.legend{margin:.5rem 0}"
             ".mk{color:#bf8700}.words{background:#fafbfc;padding:.6rem;border-radius:6px}"
             ".warn li{color:#cf222e}.bd{color:#555;font-size:12px;font-family:ui-monospace,monospace}"
             ".alt{color:#8250df;font-size:12px;list-style:none}.num{text-decoration:underline}"
             ".legendnote{color:#666;font-size:12px}"
             ".vfr{padding:.6rem;background:#fff3cd;border:1px solid #e0b000;border-radius:6px;margin:.5rem 0}")
    (d / "report.html").write_text(
        f"<!doctype html><meta charset=utf-8><title>thegraycut diagnostics</title>"
        f"<style>{style}</style>{''.join(p)}")
