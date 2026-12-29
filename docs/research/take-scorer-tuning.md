# Take-scorer tuning against multi-video take labels

**Status:** measured 2026-07-07 · branch `feat/take-scorer` · fixtures
`fixtures/{cmux,evals-intro,gray-cat-os,gsd-deep,gsd-openspec,openspec-speckit}/`

Take choice is the engine's stated frontier: 14–23% of the human's reference clips
play a different read than the engine picks.
This pass rebuilt the ground-truth label set from six committed Premiere exports,
built a multi-video take-agreement eval (`evals/take_agreement.py`), added two inert
speaker-relative delivery factors (`energy`, `pace`), and tuned `ScorerWeights` by
deterministic coordinate search (`evals/tune_weights.py`) with explicit percentage
gates, a held-out video, and cmux as the never-regress taste anchor.

**Verdict: gates PASSED → adopted.** The search moved exactly one weight —
`recency: 0.3 → 0.0` — lifting training contested-span agreement +5.0 pp (65.0 → 70.0%),
entirely by recovering the one gsd-deep pick the recency term was misordering. Both
new delivery factors tuned to **0.0** (no measurable gain on these labels; they remain
shipped and inert). See the caveat: the informational cmux benchmark regressed in the
same change (below), a real tension between the span-level eval objective and the
clip-level benchmark.

## Objective and gates

The tuner optimizes **contested** span agreement — spans where ≥2 takes compete, the
only spans a scorer can move — summed across the four TRAIN videos, and never touches
the two HOLDOUTs. Adoption is mechanical off `evals/tuning_result.json`:

| gate | rule | measured | pass |
|---|---|---|---|
| train contested delta | ≥ +2.0 pp | **+5.0 pp** | ✅ |
| gsd-openspec (holdout) contested drop | ≤ 1.0 pp | 0.0 pp | ✅ |
| cmux (anchor) overall drop | ≤ 0.0 pp | 0.0 pp | ✅ |

TRAIN = evals-intro, gray-cat-os, gsd-deep, openspec-speckit.
HOLDOUT = gsd-openspec, cmux (cmux is the most recent taste signal — the human's head
handles flipped sign between the five older edits and cmux, overnight report lines 79-84,
so it is protected at zero-drop rather than optimized).

## Adopted weights

Coordinate search (fixed grid, fixed sweep order, no RNG — byte-identical stdout across
two runs) changed a single literal in `src/graycut/scorer.py`:

| weight | before | after |
|---|---|---|
| `recency` | 0.3 | **0.0** |
| `energy` | 0.0 | 0.0 (unchanged — no gain) |
| `pace` | 0.0 | 0.0 (unchanged — no gain) |
| all others (`coverage` 4.0, `confidence` 2.0, `term` 1.5, `fluency` 1.0, `audio` 0.5, `false_start` 2.0, `filler` 1.5, `pause` 1.0, `clipping` 1.0) | — | unchanged |

**Why recency → 0 is the whole story.** `_asset_key` (src/graycut/selection.py:38-39)
sorts non-digit asset ids lexicographically, so for takes named `"10 outro"`,
`"2 rename"`, … the group-relative recency rank inverts once a video has 10+ named
takes (plan edge case #7). gsd-deep is the only labeled video with 11 named takes;
the recency term was down-ranking a later, human-kept take there. Zeroing recency
neutralizes the mis-ranking without an intrusive selection-code change mid-experiment.
Fixing the sort key itself is a cleaner follow-up (below).

## Per-video agreement (baseline → tuned)

Overall = all labeled spans; contested = spans with ≥2 competing takes.
Source: `evals/baseline.json` (recency 0.3) vs `evals/tuned.json` (recency 0.0).

| video | role | overall before→after | contested before→after |
|---|---|---|---|
| evals-intro | train | 99.3% → 99.3% | 4/5 (80.0%) → 4/5 (80.0%) |
| gray-cat-os | train | 98.9% → 98.9% | 1/2 (50.0%) → 1/2 (50.0%) |
| **gsd-deep** | train | 97.3% → **98.0%** | 8/12 (66.7%) → **9/12 (75.0%)** |
| openspec-speckit | train | 99.4% → 99.4% | 0/1 (0.0%) → 0/1 (0.0%) |
| gsd-openspec | holdout | 98.4% → 98.4% | 5/8 (62.5%) → 5/8 (62.5%) |
| cmux | holdout/anchor | 95.5% → 95.5% | 1/6 (16.7%) → 1/6 (16.7%) |
| **TRAIN contested** | | | **65.0% → 70.0% (+5.0 pp)** |

Every video except gsd-deep is flat; the entire gain is gsd-deep recovering one
contested pick (and with it, one overall pick: 145 → 146 of 149). Adopting recency=0
as the default also cleared the baseline `GUARDRAIL FAIL` on gsd-deep, where the shipped
weighted scorer had been picking one span worse than the naive v0 control.

## cmux benchmark before/after (informational — NOT a gate)

`graycut benchmark` (src/graycut/benchmark.py:3-5) scores the full pipeline output
against `fixtures/cmux/reference-edit.xml` at clip/region granularity. It is
informational by design and never gates the suite.

| metric | before (recency 0.3) | after (recency 0.0) | direction |
|---|---|---|---|
| take-choice agreement | 74/86 = 86.0% | 72/86 = 83.7% | ⬇ worse (−2.3 pp) |
| reference-only (human-kept, engine cut) | 134.3 s | 147.5 s | ⬇ worse (+13.2 s) |
| engine-only (engine-kept, human cut) | 164.6 s | 177.4 s | +12.8 s |
| headline mismatched seconds | 298.9 s | 324.9 s | ⬇ worse (+26.0 s) |

**This is the honest caveat of the pass.** The plan's stated success picture wanted
both +2 pp train contested *and* a drop in cmux `reference-only` seconds; only the
first landed. The two metrics disagree because they measure different things:

- The **eval** scores span-level take *identity* on the talking-head reference. cmux's
  6 contested spans do not move under recency=0 (0 chosen-take flips — confirmed in the
  golden below), so the gated cmux number is genuinely flat.
- The **benchmark** matches clip *regions* off the final segments after boundary
  building, trimming, and merging. Recency fed the near-tie margin (`alt_margin=0.06`),
  so zeroing it re-sorted cmux's alternate/runner-up sets and shifted a few region
  boundaries — enough to drop 2 clips out of "same region" and cut ~13 s more
  human-kept audio, without ever changing which take won a span.

Net: recency was doing quiet good work on cmux's region boundaries that the span-level
eval objective cannot see. The mechanical gates (span-level, the metric the tuner
optimizes) pass; the benchmark regression is real and is the top follow-up.

## Golden regeneration (`make golden`, all four seeded fixtures)

A selection change legitimately moves every seeded fixture's segments and pinned
censuses. Per-pin audit against the plan's Step 6.3 rules:

| fixture | segments | chosen-take flips | `uncovered_span_ids` | `residual_overlap_count` | `alternates` |
|---|---|---|---|---|---|
| cmux | 180 → 179 | 0 / 137 spans | `[]` (identical) | 1 → 1 | 11 → 12 |
| evals-intro | 230 → 230 | 0 / 181 | `[108]` (identical) | 1 → 2 | 14 → 16 |
| grill-me-codex | 214 → 214 | 2 / 165 (1.2%) | `[131]` (identical) | 4 → 1 | 25 → 24 |
| openspec-speckit | 250 → 251 | 0 / 206 | `[15,91,97,156,210]` (identical) | 5 → 4 | 11 → 13 |

- **`uncovered_span_ids` identical on all four** — the negative-test invariant holds.
  openspec-speckit's 5 never-recorded spans and grill-me-codex's 1 survive; no rescue
  mis-fired a covered span into the pins.
- **`residual_overlap_count`** moves ≤ +1 anywhere (bound is +2); grill-me-codex and
  openspec-speckit shrink.
- **`alternates`** shifts ±2 — expected: recency was a near-tie contributor, so the
  runner-up sets re-sort even where the winner does not. `possible-repeat` ticks +1 on
  evals-intro (1→2) and grill-me-codex (6→7), each traceable to a changed alternate set.
- **cmux chosen-take flips = 0%** (≪ 15% stop threshold): the weights are not reshaping
  cmux wholesale, consistent with the flat gated cmux number. grill-me-codex's 2 flips
  (it has no human reference, so directionally unscorable) and openspec-speckit's
  one-segment split are within tolerance.

## Delivery factors: shipped, inert, no gain

`energy` (attempt loudness vs the take's own median word RMS) and `pace` (articulation
rate vs the take's own rate) are speaker-relative — never absolute thresholds — and
degrade to neutral `1.0` when a take's norm is unknown. The tuner's grid searched both
at {0.0, 0.5, 1.0, 2.0}; both stayed at 0.0, so neither improved contested agreement on
this label set. They remain in `ScorerWeights` at 0.0 (bit-identical behavior) and are
re-tunable when more references or a pacing-cut label set land.

## Follow-ups

1. **cmux benchmark regression is the headline debt.** recency=0 helped gsd-deep's take
   order but hurt cmux's region boundaries. Options: (a) fix `_asset_key`
   (selection.py:38-39) to natural-sort named stems so recency can stay positive without
   the 10+-take inversion, then re-tune; (b) split recency into a take-order factor that
   is robust to named stems. (a) is the clean root-cause fix — deferred here because it
   changes selection mid-experiment and would contaminate this baseline.

   **RESOLVED (measured 2026-07-07, follow-up pass): hypothesis (a) is falsified.**
   `_asset_key` now natural-sorts (a no-op while recency=0.0), but re-running the tuner
   and a direct recency=0.3 probe under the fixed key shows train contested *still*
   drops 70.0% → 65.0%: gsd-deep span 117's takes are named `6 part 2` (human's pick,
   recorded later) vs `6. part 1`, and the stray `.` makes the earlier read sort later —
   punctuation-inconsistent human naming defeats any sort key, not just lexicographic
   order. Recording order inferred from stem names is unreliable, so recency stays 0.0
   and the cmux benchmark numbers above stand as an accepted span-eval-vs-region-boundary
   tradeoff. Reviving recency needs a real recording-order signal (file mtime / capture
   timecode), i.e. option (b) with better data, not a smarter sort.
2. **Delivery factors need a delivery-labeled signal.** Take *identity* labels can't
   credit "same take, better read"; a within-take read-quality label (or the pacing-cut
   follow-up) would give `energy`/`pace` something to optimize against.
3. **cmux contested set is tiny** (6 spans). Its span-level flatness is weak evidence;
   the benchmark is the richer cmux signal and it regressed — weight follow-up (1)
   accordingly.

😸 Generated with The Gray Cat
