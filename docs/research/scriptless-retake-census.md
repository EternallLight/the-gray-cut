# Script-free retake census

Resolves open question 2 of the script-free spec: set
`REPEAT_SIMILARITY` and `REPEAT_WINDOW_S` from measured data instead of the spike's
taste values.

**Answer:** `REPEAT_SIMILARITY = 75`, `REPEAT_WINDOW_S = 30.0`. Derivation in
[Chosen constants](#chosen-constants).

## Fixture

`fixtures/scriptless/` — four unscripted ad-hoc takes from
`/footage/BMAD Loops/talking test/{1,2,3,4}.mp4`.
No media in the repo; the per-take ASR cache is committed under
`fixtures/scriptless/asr/<sha256[:16]>.json`, same convention as `fixtures/cmux/`
and `fixtures/evals-intro/`.

Transcribed with the repo's own local path — `graycut.asr.transcribe`, engine
`local`, model `mlx-community/whisper-large-v3-turbo`, `initial_prompt=""` (there is
no script, so there is no `vocab_prompt`). Engine and model are stamped into
`manifest.json` (`asr_engine`, `asr_model`, `asr_prompt`) because a derived script
is engine-specific. No ElevenLabs spend.

| Take | Duration | Spoken words | VAD regions | Sentences |
|---|---|---|---|---|
| 1 | 76.0 s | 117 | 15 | 9 |
| 2 | 144.7 s | 217 | 26 | 18 |
| 3 | 84.2 s | 149 | 15 | 11 |
| 4 | 365.1 s | 650 | 75 | 61 |
| **total** | **670.0 s** | **1133** | **131** | **99** |

Speech rate 1.69 words/s. Sentence duration p50 4.2 s, p90 10.8 s, max 26.8 s.

This fixture is also the first at 3840×2160, 30000/1001 fps, stereo — the existing
fixtures are all 1080p/30/mono, so it exercises the NTSC timebase too.

Sentences were cut with the splitter rules the spike already proved
(resolved by a spike): a period ends a sentence only when the token before
it has ≥2 alphanumerics, and `...` never ends one. Similarity is `rapidfuzz.fuzz.ratio`
over lowercased, punctuation-stripped text with `reconciler.FILLERS` removed.

## Counts

99 sentences produce 4753 comparable pairs. Classified by hand against the full
transcript:

| Class | Count |
|---|---|
| Retakes (a sentence re-read after a fluff) | **16** |
| Rhetorical repeats (deliberate repetition for effect) | **0** |
| Cross-take content overlap (same material, different take, reworded) | 1 |

Retakes by take: take 1 → 2, take 2 → 1, take 3 → 3, take 4 → 10. That is a retake
every ~6 sentences (16 %), and every 42 s of recording.

Two retakes are invisible to a pure sentence-pair comparison and matter for the
downstream tasks:

- **Intra-sentence retake.** Take 4 @196.3–223.2 is *one* derived sentence:
  `"default mode runs one epic at a time, the intended use case if… The default mode
  runs one epic at a time, the intended use case is you kick it off and go to bed."`
  The ellipsis rule (correctly) refused to split it, so the restart lives inside a
  single sentence. Repeat collapse cannot see it — this is false-start territory
  (`mps-9dn.3`), not near-duplicate collapse.
- **Two-sentence retake.** Take 4 @44.1 `"The command paster has been automated."` +
  @46.9 `"That was my job."` are re-read at @50.5 as one merged sentence. Pairwise
  similarity sees only the first half (82.2).

**Zero rhetorical repeats in 670 s of unscripted speech.** The only repetition for
effect is intra-sentence (`"this is very very early"`), which never reaches the
sentence splitter. This is the census's weakest result: `REPEAT_WINDOW_S` exists to
protect deliberate repeats, and this fixture contains no positive example to
calibrate against. Its lower bound is measured; its upper bound is not.

## Similarity distribution

All 4753 comparable pairs (both sides ≥2 content words; restricting to ≥3 gives an
identical histogram — only one sentence in the fixture, `"Ahem."`, is shorter):

| ratio | pairs | contents |
|---|---|---|
| [0, 50) | 4721 | unrelated |
| [50, 60) | 16 | different sentences, shared topic vocabulary |
| [60, 65) | 1 | cross-take content overlap (take 1 ↔ take 3, 202 s apart) |
| [65, 70) | 2 | **truncated retakes** (first read abandoned mid-sentence) |
| **[70, 75)** | **0** | — |
| **[75, 80)** | **0** | — |
| [80, 85) | 3 | **retakes** |
| [85, 90) | 1 | **retakes** |
| [90, 95) | 2 | **retakes** |
| [95, 100] | 7 | **retakes** (4 byte-identical) |

The 13 full re-reads span **82.1 – 100.0**. The highest non-retake pair is **61.8**
(cross-take, 202 s apart); the highest *same-take* non-retake pair is **56.3**. The
band **[70, 80) contains 0 of 4753 pairs** — a 20-point empty corridor between the
retakes and everything else.

The two pairs at 65–67 are retakes where the speaker abandoned the first read
part-way, so the second read is strictly longer and the ratio is dragged down by
length, not by wording:

```
[66.7] take 3, gap 3.6s   "Green checkmarks everywhere."
                        / "Green checkmarks everywhere, broken code in the browser."
[65.5] take 3, gap 0.5s   "And that worked, stories ran to completion on their own."
                        / "And that worked, stories ran to completion on their own,
                           basically I duct taped an autonomous loop on top of BMAT."
```

## Gap distribution

Gap = start of the second read minus end of the first, on a virtual timeline where
takes are concatenated in order.

For the 13 retakes at ratio ≥ 82:

```
1.1  1.4  1.8  2.0  2.7  2.9  3.7  3.7  4.0  4.3  6.4  6.5  6.6
min 1.1   median 3.7   max 6.6
```

Every one is **same-take** with **0 or 1 intervening sentence** (7 pairs at 0, 6 at 1).
Adding the two truncated retakes (gaps 3.6 s and 0.5 s) does not move the maximum.
No retake in the fixture crosses a take boundary.

Same-take separation by sentence distance, for scale:

| k (sentences apart) | n | min | p50 | p90 | max |
|---|---|---|---|---|---|
| 1 | 95 | 0.0 | 0.5 | 3.8 | 9.9 |
| 2 | 91 | 1.8 | 6.7 | 14.0 | 33.3 |
| 3 | 87 | 6.1 | 14.0 | 22.3 | 38.0 |
| 4 | 83 | 8.6 | 20.5 | 29.2 | 46.7 |
| 5 | 79 | 13.2 | 26.9 | 41.5 | 60.2 |

Gaps of the *non*-retake similar pairs (ratio ≥ 50): 9.1 s (same-take, ratio 56.3),
then 41.9 s, 45.3 s, 59.5 s, and everything else beyond 100 s.

## Chosen constants

```python
REPEAT_SIMILARITY = 75       # rapidfuzz ratio at or above which two reads are the same sentence
REPEAT_WINDOW_S = 30.0       # repeats farther apart than this are treated as deliberate, not retakes
```

**`REPEAT_SIMILARITY = 75`** — midpoint of the empty corridor `[70, 80)`, which holds
0 of 4753 measured pairs. It catches all 13 full re-reads (min 82.1) and none of the
non-retakes (max 61.8). ±5 points in either direction changes nothing on this fixture,
so the value is insensitive to the exact choice — that margin is the point.

It deliberately excludes the two truncated retakes at 65.5 and 66.7. Those are
first-read abandonments, and collapsing them here would silently drop a fragment the
tool has not confidently classified — the never-cut policy. They belong to the
false-start rule (`mps-9dn.3`), which sees the truncation directly instead of
inferring it from a length-depressed ratio.

Rejected: the spike's taste value of 88 would miss 3 real retakes at 82.1–86.5.

**`REPEAT_WINDOW_S = 30.0`** — bracketed from both sides by the data:

- *Lower bound 14.0 s.* Every measured retake sits at ≤ 6.6 s and ≤ 1 intervening
  sentence; 14.0 s is the p90 of that one-intervening-sentence separation, so 14 s is
  the smallest window that covers the observed retake pattern rather than just the
  observed maximum.
- *Upper bound 41.9 s.* The nearest same-take pair that is similar but genuinely a
  different sentence.

30.0 s sits inside `[14.0, 41.9]`, nearer the top because the measured cost of being
generous is zero (no rhetorical repeat exists at any distance in this fixture) while
the cost of being tight is a missed retake, and n = 16 is small.

Rejected: the spike's taste value of 90.0 s spans a p50 separation of five sentences
(26.9 s at k=5) — it would let four unrelated sentences sit between two "adjacent"
reads, with no measurement supporting the exposure.

## Recommendation for `mps-9dn.8` (Review queue)

The band **[65, 75)** holds exactly the two truncated retakes and nothing else. If
`mps-9dn.8` wants a data-backed ambiguity band to route to the Review queue rather
than collapse, that is it: 2 pairs on this fixture, 0 false positives.

## Limitations

- One speaker, one recording session, 670 s. The constants are calibrated, not
  validated.
- `REPEAT_WINDOW_S` has no positive rhetorical-repeat example to calibrate against.
  Re-open this if a fixture with deliberate repetition shows up.
- Whisper transcription errors (`PMAD`/`BMAT`/`BMAD`, `Ralph`/`RELF`) are inside the
  measured text. They depress the ratio of true retakes — 96.0 rather than 100 for the
  `Ralph loop` pair — which pushes the threshold *down*, not up, so the margin above is
  a floor. Re-derive on a different engine and the numbers move.

## Reproducing

The committed cache loads warm — no media, no MLX, no network:

```
uv run python - <<'EOF'
import json, sys
sys.path.insert(0, "src")
from pathlib import Path
from graycut.asr import asr_cache_path, transcribe
FIX = Path("fixtures/scriptless")
m = json.loads((FIX / "manifest.json").read_text())
for e in m["media"]:
    assert asr_cache_path(FIX, e["sha256"], m["asr_engine"]).exists(), e["filename"]
    words, regions = transcribe(Path(e["path"]).stem, "", e["sha256"], "", FIX)
    print(f'{e["filename"]}: {len(words)} words, {len(regions)} regions')
EOF
```

```
1.mp4: 117 words, 15 regions
2.mp4: 217 words, 26 regions
3.mp4: 149 words, 15 regions
4.mp4: 650 words, 75 regions
```

The census analysis itself was throwaway scripting over that cache; the fixture and
this document are the artefacts.
