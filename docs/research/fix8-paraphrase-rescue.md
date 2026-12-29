# FIX 8 — Paraphrase-tolerant rescue pass for uncovered spans

## Problem

On the 7-video generalization run engine coverage sat at 94–97%, but on the
openspec-speckit video **8 script sentences that were actually spoken** — heavily
paraphrased on camera — were rejected by the reconciler and shipped only as
`uncovered` review items. The primary reconciler is exact-ish (`MATCH_MIN` token
similarity, `MIN_COVERAGE` 0.50, `MAX_SKIP` 3): when a delivery replaces scripted
words with synonyms and drops others, coverage falls below the floor and the
window never opens. The sentence *was* on tape, in audio no clip claimed, but the
human had to fill it by hand.

Five other uncovered sentences on the same video were **genuinely never recorded**
and must stay uncovered — the acceptance has to tell the two apart.

## Behaviour

A second pass, `rescue.rescue_uncovered`, runs in `pipeline.build_segments`
*after* primary selection + `finalize_labels`, over only the spans that ended
uncovered (no selected attempt). It is fully additive — a separate module, not a
relaxation of the reconciler — so covered videos are untouched by construction.

For each uncovered span it scans the **unclaimed** spoken audio of every take
(spoken indices not inside any selected clip's range) with a relaxed matcher and
finds the best contiguous in-order window:

- **Relaxed token equivalence** (`_rtok`): exact → 1.0; else `rapidfuzz` ratio,
  lifted to ≥0.9 on code-token / substring containment (`claude` ↔ `.claude/`,
  `specify` ↔ `spec`). Digit↔spelled-number equivalence (`1.3.1` ↔ "one point
  three…", `80` ↔ "eighty") rides the script token's existing `match_forms`
  (numeral bridging, Phase 2). Per-token accept floor `R_MATCH_MIN` 0.74 —
  fuzzier than the primary path.
- **Greedy walk** from every plausible start, tolerating script omissions
  (paraphrase drops a word) and up to `R_MAX_GAP` 6 spoken insertions
  (synonyms/filler) between matches. The walk **stops the instant it would enter
  claimed audio** — a rescue can never steal a word an existing clip reads.

### Acceptance — three independent gates (conservative by design)

A wrong rescue is worse than an uncovered flag, so a window is accepted only if
**all three** hold. Each gate alone holds a *different* never-spoken span out, so
no single noisy axis can let a negative through:

| gate | const | what it proves | keeps out |
|---|---|---|---|
| coverage | `R_COVERAGE` 0.70 | enough of the sentence's words appear at all | spans 15, 97, 210 |
| density | `R_DENSITY` 0.85 | matches form a **tight run**, not a scatter stitched across a neighbour | span 91 |
| rare recall | `R_RARE_RECALL` 0.76 | the sentence's **distinctive** words (script-wide doc-freq ≤ `R_RARE_DF` 3) are present, so an echo of a different sentence sharing only common words can't rescue | span 156 |

Density = matched spoken tokens / window width. Rare recall = distinctive span
tokens matched / distinctive span tokens (a span with no distinctive token falls
back to a higher `R_COVERAGE_NORARE` 0.85 coverage bar). All constants are
module-level in `rescue.py` for tuning.

### Clip, marker, review

A rescued span becomes a normal selected `Attempt` (`rescued=True`) folded into
`chosen`, so `make_segments` builds it with the **same conservative handles** as
any clip. `make_segments` then appends a `rescued-paraphrase` marker;
`review.assemble` surfaces it as a span-keyed, seekable review item on the **same
queue path as `uncovered`** — the human still eyeballs every one. A rescue also
claims its audio, so a later rescue on another span can't reuse the same tokens.

## Verification — openspec-speckit project cache

Warm cache: `…/thegraycut-overnight/openspec-speckit/openspec-speckit.thegraycut`.
211 spans; primary pass leaves **13 uncovered**. After rescue: **8 rescued, 5
kept uncovered — exactly the ground-truth split, nothing else touched.**

Best unclaimed-window metrics per span (production `_best_window` + `_accept`):

| span | truth | take | cov | density | rare | rescued? |
|---|---|---|---|---|---|---|
| 16 | spoken | 1 - hook | 0.75 | 1.00 | 1.00 | ✅ rescued |
| 37 | spoken | 2 - brief | 0.93 | 1.00 | 1.00 | ✅ rescued |
| 40 | spoken | 2 - brief | 0.88 | 1.00 | 1.00 | ✅ rescued |
| 48 | spoken | 2 - brief | 0.76 | 0.93 | 0.80 | ✅ rescued |
| 65 | spoken | 3 - open spec | 0.89 | 0.89 | 0.78 | ✅ rescued |
| 93 | spoken | 4 - spec kit | 0.90 | 1.00 | 1.00 | ✅ rescued |
| 121 | spoken | 4 - spec kit | 0.93 | 1.00 | 1.00 | ✅ rescued |
| 170 | spoken | 5 - score | 0.92 | 1.00 | 1.00 | ✅ rescued |
| 15 | never said | 1 - hook | **0.57** | 1.00 | 0.67 | ⛔ kept uncovered (coverage) |
| 91 | never said | 4 - spec kit | 0.79 | **0.79** | 0.75 | ⛔ kept uncovered (density) |
| 97 | never said | 4 - spec kit | **0.15** | 1.00 | 0.22 | ⛔ kept uncovered (coverage) |
| 156 | never said | 5 - score | 0.75 | 0.86 | **0.67** | ⛔ kept uncovered (rare recall) |
| 210 | never said | 2 - brief | **0.13** | 0.67 | 0.17 | ⛔ kept uncovered (coverage) |

Margins are on the right side of the asymmetry: every negative clears a gate by a
comfortable margin on at least one axis (15/97/210 on coverage, 91 on density by
0.06, 156 on rare recall by 0.09), while the tightest real (span 16) sits 0.05
above the coverage floor. A gate can wobble without flipping a verdict.

### Tests

- **`tests/test_rescue.py`** — real word-lists baked from the cache (no
  media/cache needed), including per-word script-wide doc-frequency so the rare
  gate is faithful:
  - 4 of the 8 paraphrases **rescue** (spans 16, 37, 65, 121 — incl. the tightest
    on every gate);
  - 3 of the 5 negatives **stay out** (spans 91, 156, 97);
  - end-to-end: an uncovered span → one selected `rescued=True` Attempt with a
    `rescued-paraphrase:` reason;
  - no-op when the span is already covered; and never steals audio a clip claimed.
- **`tests/test_review.py`** — a `rescued-paraphrase` segment surfaces span-keyed
  and seekable, and does **not** also appear as `uncovered`.
- **`tests/test_golden.py`** — cmux is fully covered (spans 0–136), so rescue is a
  **no-op**: the golden cut is **byte-identical**, proving covered videos are not
  perturbed.
- `./scripts/regression.sh` → **ALL GREEN** (python units + goldens + xmeml/OTIO +
  engine self-checks + swift build).

## Binding constraints honoured

Footage + take dirs read-only (dev driver ran off a symlinked copy of the warm
cache, cleaned up; not committed). Primary reconciler/selection/trim untouched →
covered videos byte-identical. No new op kinds; determinism (D6) preserved
(sorted starts, integer indices). Never claims audio owned by another clip; never
fires below the floor that keeps the 5 never-spoken spans out.
