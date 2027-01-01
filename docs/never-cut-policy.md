# What thegraycut will never cut automatically

> A slightly slower rough cut is acceptable. A harsh or semantically wrong cut is not.

That one sentence governs every default in this tool. `thegraycut` is built to
save you the hour of teleprompter-cleanup in Premiere — **not** to make the final
creative decisions for you. When it isn't sure, it leaves the material in and
flags it, so the worst case is "I had to delete one clip myself," never "it
silently cut a word I needed." This page is the contract.

## Never, automatically

- **Never cuts inside a word.** Every cut boundary snaps to a word edge with a
  conservative handle (~300 ms of lead-in absorbs alignment error). You will never
  get a clipped syllable. *(D4)*
- **Never removes a pause at punctuation.** Sentence-final and paragraph pauses
  (300–700 ms) are preserved as breathing room. A trimmed pause always keeps a
  **restore handle** — one click gives it back. *(D4)*
- **Never silently deletes something you said outside the script.** One or two extra words
  inside a sentence stay in the cut and are **marked** as an ad-lib. With three or more, the
  cut can stop in the middle of the sentence or leave the sentence out. A whole extra line
  is left out of the cut. **Review** lists what was left out with the words you said. Click
  **Hear** to play the line from your recording, or **Put back** to add it to the cut. The
  list has limits; see [the end of this page](#how-to-see-everything-it-flagged). *(D5)*
- **Never silently makes a low-confidence cut.** When alignment confidence is low,
  the segment is **flagged** (and it becomes a Premiere marker on export), never
  quietly trimmed to a guess. *(criterion 6)*
- **Never drops a sentence it couldn't place.** A script sentence with no confident
  take becomes an **uncovered** item in the review queue for you to fill manually —
  it is never omitted without telling you.
- **Never throws away a close alternate read.** When two takes score near-equal,
  the runner-up is **kept as an alternate** you can swap to, not discarded.
- **Never picks a retake without showing its rivals.** Every selection and every
  rejected read, with its reasons, is in the diagnostics report.
- **Never edits from the audio detector.** Voice-activity detection only *chunks*
  audio for transcription; it never decides a cut. Silence is removed only as part
  of a scored, script-aligned trim — not by a raw silence gate.
- **Never touches your source files.** Originals are read-only. All cuts are
  source-time ranges in the project bundle; nothing is re-encoded over your media.

## What it *does* cut (all reviewable)

- **Superseded retakes** — when you read a line several times, the best read is
  selected and the others collapse away (their reads remain available as alternates).
- **Whole lines that are not in the script** — Review lists them under **Left out: not in
  the script**. You can put a line back while the cut still has a clip from its take.
- **Confident filler and false starts** — "um", "uh", a false start you clearly
  abandoned — only when labelled with confidence; anything uncertain is kept.
- **Dead air between takes** — trimmed down to the preserved punctuation pause, with
  a restore handle.

## When there is no script

If you record without a script, the engine transcribes the takes and **derives** the
script from what you actually said (`<project>/script.auto.md`), then runs the normal
pipeline against it. Derivation is the one place the tool decides what the ground truth
*is*, so the same contract applies, harder: **anything it cannot confidently classify is
kept and flagged, never dropped.** Every drop below is a rule with a measured threshold;
everything else survives into the derived script and is decided by the normal
selection/trim pass, where you can still see and undo it.

The thresholds come from a census over 670 s of real unscripted takes — 99 sentences,
4753 sentence pairs, 16 hand-classified retakes — in
[docs/research/scriptless-retake-census.md](research/scriptless-retake-census.md), not
from taste. Both are tunable (`derived_repeat_similarity`, `derived_repeat_window_ms`).

### Never, automatically

- **Never drops a filler mid-sentence.** Only leading and trailing filler runs are
  stripped from a derived sentence; an "um" between two content words stays in the
  ground truth and is handled by the normal filler pass.
- **Never guesses at a false start.** A run is dropped only when the speaker
  demonstrably re-read it from the top: 3–24 tokens, matched word-for-word against the
  re-read, with at most one word of new lead-in and at most one abandoned word left
  hanging. A shorter echo ("very very early") is rhetorical, and is kept.
- **Never collapses an uncertain repeat.** Two reads collapse only at similarity ≥ 75,
  within the same take, and within 30 s. The measured corridor between 70 and 80 holds
  0 of 4753 pairs — real re-reads scored 82–100, the highest non-retake 61.8 — so the
  bar sits in empty space rather than on a judgement call.
- **Never drops a near-miss silently.** A pair scoring 65–75 — too similar to ignore, too
  far apart to call — is **kept, both reads**, and raised as an `ambiguous_repeat` note
  for the Review queue naming both timestamps and the score. On the census fixture that
  band contained exactly the two retakes the speaker abandoned part-way, and nothing else.
- **Never collapses across takes or across a long gap.** Comparison stops at a take
  boundary and at 30 s of separation; a sentence you deliberately repeat later in the
  recording survives twice.
- **Never compares what carries no signal.** A derived sentence with fewer than two
  content words is never collapsed and never used to collapse something else.

### What derivation *does* cut (all noted)

- **Edge fillers** on a derived sentence, as above.
- **Abandoned re-reads** — the run you gave up on and started over, as above.
- **Superseded reads** — when a sentence is read several times inside 30 s, the reads
  above the 75 bar collapse onto the **last** one, which is the read you meant to keep.
- **A wholly superseded take** — a take whose *every* sentence is re-read in one single
  later take is dropped whole, with an `abandoned_take` note giving its span and the take
  that replaced it. A take only partly repeated is never dropped this way; its sentences
  go through per-sentence collapse instead.

### The derived script is yours to overrule

`script.auto.md` is a normal file in the project bundle. Edit it — fix an ASR
misspelling, delete a paragraph, restore a line derivation collapsed — and the project
becomes an ordinary scripted project that follows your text exactly. That is the escape
hatch for every rule above: no derivation decision is final.

A derived script is also **engine-specific**. The local and hosted transcription engines
produce different words from the same audio, so a script derived under one is re-derived
when you switch to the other.

## When you retell the script

In retell mode you say the script in your own words, and an AI model decides which
spoken sentences stay. The engine splits the takes into sentences with the script-free
rules above. The AI then reads your written script and the numbered sentences, and
answers with sentence numbers only. The engine copies each kept sentence from the
transcript into `<project>/script.retold.md`, so the AI cannot change a word.

The drops below are a judgement by the AI, not a measured threshold. **Review** lists
them as **left out**, with the words you said, the take and the time. The list also holds
the close repeats and the whole takes that the script-free rules dropped before the AI saw
the sentences. It does not hold edge fillers or the words of a sentence you broke off.
When the cut uses the earlier of two close repeats, that item says **plays in the cut**.
`script.retold.md` holds every sentence that stays. After you edit that file by hand,
Review shows no left-out list.

### What retell drops

- **Earlier tellings of the same idea.** When you tell one idea several times, the last
  complete telling stays and the earlier ones go, even when the words differ.
- **Talk not meant for the video.** Notes to yourself and remarks to someone off camera
  go.

### What retell keeps

- **On-topic extras.** A sentence that is not in the script but belongs to the video
  stays, under the heading it fits.
- **Anything the AI is unsure about.** The AI is told to keep a sentence when it cannot
  decide.

### What the engine checks

The engine refuses an answer from the AI in these cases, and the AI must answer again:

- The answer names a heading or a sentence that does not exist.
- The heading numbers or the sentence numbers do not rise through the whole answer. This
  rule stops a repeated or reordered sentence.
- The answer puts a sentence under a heading that is never spoken, such as Sources.
- The answer keeps no sentence.

If the AI never gives a valid answer, the engine writes no file and the build stops.

### The retold script is yours to overrule

`script.retold.md` is a normal file in the project bundle. The engine sorts the takes
when the first cut is built. After that it keeps the file as it is. A take you add
later can only replace a sentence that is already there. To sort again, for new
material or reordered takes, delete the file and build the cut again, before you fix
any words. You can also edit it. The engine then keeps your text, matches it by words,
as in any scripted project, and no longer pins each sentence to the place you said it.

## Pacing suggestions (optional, never automatic)

The Review tab may also list **pacing suggestions** — scripted asides and
parentheticals a human editor often drops for pace.
These are *kept by default*: a suggestion changes nothing until you click **Drop**,
the drop is a normal undoable edit (⌘Z / the edit log), and a span you dropped on
purpose is remembered — it will not nag you as "uncovered". Dismiss a suggestion
with its checkbox to keep the sentence and silence the item.

## How to see everything it flagged

The app's **Review** tab aggregates every item that wants human eyes — low-confidence
cuts, kept ad-libs, uncovered sentences, extra lines that were left out because the script
does not have them, sentences that retell left out, orphaned edits,
any assist request the engine declined, **Output-QA findings** on a rendered export
(sentences not heard in the render, unscripted repeats, long silences, and a staleness
warning when edits
moved after the QA ran), and **pacing suggestions** (see below). Click an item to
jump there; check it off when you've looked. The
**diagnostics report** (`diagnostics/report.html`) explains every selection decision,
and low-confidence spans export as **Premiere markers** so they survive the round-trip.

The group **Left out: not in the script** lists whole extra lines. It also shows what was
left out when you said three or more extra words inside a script sentence. The same line
said several times is listed once. The group does not list:

- A line with fewer than three words that the closest script sentence does not have.
- Fillers, such as "um".
- Talk about a retake, such as "let me do that again".

Most false starts and second reads of a script sentence are not listed, but one can show
up. Other talk to yourself can show up too. Tick it off when you do not need it. The group
belongs to the first cut; other sequences do not show it.

A line that you put back has no subtitle and no row in the transcript, because both follow
the script. When you need them, put the line into the script and run the cut again. The
line belongs to the clip next to it: when you swap the read of that sentence or drop that
sentence, the line goes too and comes back to the list.

A project without a script has no such group, because it keeps every line except the
repeats, false starts and fillers described above. Retell has its own list. An AI edit
decides for itself what to leave out, and it has no such list.

Nothing here is a hard limit you can't override — you can always trim tighter by hand.
The point is that the *automatic* pass is conservative by default, and everything it
was unsure about is one glance away.
