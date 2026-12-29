# Benchmark: auto-cut vs. the user's real Premiere edit

**Status:** measured 2026-07-04 · branch `phase-0-derisk` · fixture `fixtures/cmux/`

The user exported his final hand edit of the cmux talking-head video from Premiere
(`fixtures/cmux/reference-edit.xml`, xmeml v4, talking-head track only, sources
`1.mp4`–`9.mp4` = engine assets `1`–`9`). This is the ground truth for what the
engine *should* produce. It reflects the editor's **taste, not correctness**, so the
benchmark scores similarity and never gates the suite — it runs as an informational
line in `./scripts/regression.sh`.

## What it measures (`src/graycut/benchmark.py`, `graycut benchmark`)

Both sides are reduced to kept **source intervals** per asset, on the same clock: the
engine golden stores raw Whisper seconds on an exact-30fps clock, so reference source
frames are read at the sequence timebase (`frame / 30`). That clock reproduces the
editor's own measured runtime (732.5 s = 12.2 min) to the decimal; the per-file
`29`/`30` ntsc flags in the XML are Premiere's rounding of the ~29.999 avg fps and
would inject a fake engine-vs-reference drift.

1. **Kept-source diff** — per asset, interval union math:
   *engine-only* = seconds the engine keeps that the human cut; *reference-only* =
   seconds the human keeps that the engine cut.
2. **Take-choice agreement** — fraction of the 86 reference clips whose engine
   counterpart covers the same source region (overlap ≥ 50 %) vs. a different take.
3. **Boundary deltas** — for each reference clip, the signed distance
   (engine − reference) from its head to the nearest engine segment head on the same
   asset, and from its tail to the nearest engine tail, each kept only within 1.5 s
   (a matched boundary). Split by boundary class (sentence vs. paragraph end, derived
   from the script spans' `para_end`). A clip whose take the engine dropped/chose
   elsewhere has no edge within 1.5 s and drops out — so the deltas describe only
   where both agreed on the read, which is exactly what the tail handles govern.
4. **Headline scalar** (printed last) — total mismatched seconds = engine-only +
   reference-only.

Command (media-free, runs off the committed golden + reference fixtures):

```bash
graycut benchmark --reference fixtures/cmux/reference-edit.xml \
  --golden fixtures/cmux/golden_segments.json \
  --script .../cmux-workflow/script.md      # optional: enables the class split
```

The pure math (xmeml parse, interval diff, agreement, boundary matching) is unit-
tested on a synthetic fixture in `tests/test_benchmark.py` (7 cases, no media).

## Constants tuning (from the per-class tail deltas)

The head delta was **−92 ms** (engine starts *earlier*) — within pre-roll tolerance,
left untouched per the task. The tail overshot the human edit, and the per-class
split localised it: **sentence-end +60 ms** (handle was `POST_PERIOD_MS = 300`),
**paragraph-end +300 ms** (handle was `POST_PARAGRAPH_MS = 500`). The editor does
**not** preserve a longer paragraph pause — he cuts paragraph ends as tight as
sentence ends. So both handles converge to a single conservative **240 ms** tail
(rather than the data-literal 300→240 / 500→200, which would invert the
paragraph<sentence semantic for a sub-frame gain). This lands both tail medians
inside the ±50 ms target with no inversion.

### Before → after (`POST_PERIOD_MS` / `POST_PARAGRAPH_MS`: 300 / 500 → 240 / 240)

| metric | before | after |
|---|---|---|
| engine kept | 869.9 s (14.5 min) | 858.5 s (14.3 min) |
| reference kept | 732.5 s (12.2 min) | 732.5 s (12.2 min) |
| engine-only | 205.0 s | 197.5 s |
| reference-only | 67.5 s | 71.4 s |
| take-choice agreement | 77/86 (89.5 %) | 77/86 (89.5 %) |
| head median (all) | −92 ms | −92 ms *(untouched)* |
| **tail median (all)** | **+140 ms** | **+20 ms** |
| tail median — sentence-end | +60 ms | **+7 ms** |
| tail median — paragraph-end | +300 ms | **+40 ms** |
| **headline mismatched seconds** | **272.5 s** | **268.9 s** |

Full before output (constants 300 / 500):

```
kept-source diff:
  engine kept 869.9s (14.5 min) vs reference 732.5s (12.2 min)
  engine-only (kept, human cut):    205.0s
  reference-only (cut, human kept): 67.5s
take-choice agreement: 77/86 reference clips = 89.5% same take/region
boundary head deltas (engine - reference):
    all: n=63  median -92ms  mean -41ms  IQR [-279, +56]ms
    sentence-end: n=49  median -49ms  mean -20ms  IQR [-235, +52]ms
    paragraph-end: n=14  median -319ms  mean -111ms  IQR [-369, +68]ms
boundary tail deltas (engine - reference):
    all: n=62  median +140ms  mean +202ms  IQR [+7, +313]ms
    sentence-end: n=37  median +60ms  mean +147ms  IQR [-95, +171]ms
    paragraph-end: n=25  median +300ms  mean +282ms  IQR [+208, +360]ms
HEADLINE mismatched seconds (engine-only + reference-only): 272.5s
```

Full after output (constants 240 / 240):

```
kept-source diff:
  engine kept 858.5s (14.3 min) vs reference 732.5s (12.2 min)
  engine-only (kept, human cut):    197.5s
  reference-only (cut, human kept): 71.4s
take-choice agreement: 77/86 reference clips = 89.5% same take/region
boundary head deltas (engine - reference):
    all: n=63  median -92ms  mean -41ms  IQR [-279, +56]ms
    sentence-end: n=49  median -49ms  mean -20ms  IQR [-235, +52]ms
    paragraph-end: n=14  median -319ms  mean -111ms  IQR [-369, +68]ms
boundary tail deltas (engine - reference):
    all: n=62  median +20ms  mean +83ms  IQR [-73, +93]ms
    sentence-end: n=37  median +7ms  mean +109ms  IQR [-110, +111]ms
    paragraph-end: n=25  median +40ms  mean +45ms  IQR [-52, +100]ms
HEADLINE mismatched seconds (engine-only + reference-only): 268.9s
```

### Golden regeneration sanity-check

Regenerating `fixtures/cmux/golden_segments.json` after the change (via
`uv run python tests/test_golden.py generate`, off the warm cache) is **boundary-only**:

- segment count **176 → 176** (unchanged);
- **(span_id, asset_id) sequence identical** — coverage and take selection unchanged;
- 106/176 tails (`source_out_s`) moved, essentially all reductions of 10–260 ms
  (the two handle cuts, damped where the VAD region clamp already bound the tail);
- 17/176 heads (`source_in_s`) shifted ≤ 215 ms — the `_clamp_adjacent_overlaps`
  midpoint recomputing (or ceasing to fire) once a neighbour's tail no longer
  overlaps: a tighter tail means *less* artificial butting, so a clip reverts to its
  natural pre-roll head. Benign geometry, not a selection change.

`./scripts/regression.sh` is **ALL GREEN** with the tuned goldens.

## Reading the numbers

- **Take selection is strong** (89.5 % of the human's clips land on the same take/
  region). The remaining ~10 % are the different-take choices — each paired with an
  engine-only chunk covering the same sentence elsewhere.
- **The engine still keeps ~198 s the human cut** (mostly whole-sentence retake/
  restart chunks — the FIX 5 class) and **drops ~71 s the human keeps** (different-
  take choices). This is the taste gap, not a boundary gap; it is the headline the
  future best-take scorer (Phase 2, Δ4) should move, and this benchmark is how we'll
  know if it does.
- **Boundaries now sit tight to the human edit**: tails within ~40 ms, heads 92 ms
  early (a preserved breath onset, deliberately not chased).
