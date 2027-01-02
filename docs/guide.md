# The Gray Cut guide

How each part of the app works. For a short overview, see the [README](../README.md).

## Picking a template

The switch at the top of the New Project window picks what the project starts with.
**Screencast tutorial** takes a script, a talking head and screencasts. **Blank** is an
empty timeline for any videos and music: name it, create it, then add files in the
media list. Blank has no script, so the script tools and motion graphics are not there.
To make your own, see [How to add a template](templates.md).

## Screencast b-roll

The setup screen accepts talking-head takes, a script, one Intro, and screencasts.
Assign their roles before creating the project. Numbered talking-head sequences
use numeric order; other sets use modification time. Screencasts remain in the
media bin and can be added to existing projects.

Cut the talking head first. With a headed script, the Intro goes after the last
retained hook passage and before the next section. Script headings define the
Fill screencasts checklist; a headingless script shows an empty checklist while
manual V2 placement remains available. Raw AI source clips without script word
associations expose headings but have no timed passages eligible for filling.

Audio-bearing screencasts prepare their full-source transcripts in the background.
Sources without an audio stream can be placed manually but are excluded from
automatic filling. Failed preparation offers Retry. Preparation transcribes source
footage; it does not place clips or replace the accepted timeline. Hosted
transcription may cost money.

Choose an AI provider and model in Settings. Select sections with timed narration,
add **Instructions for this video**, and run **Fill screencasts**. Wait for reference
imports and conflicting work to finish. Matching uses edited narration, selected
reference files, and inspected source frames. Instructions apply across the
selected sections. Unmatched passages and exclusions remain gaps.

**Include small talking head**, beside the section checklist, adds a silent portrait
of the speaker during screencasts. It is checked by default and saved per project.
Fill and manual V2 edits prepare framing automatically from several local frames;
no images are uploaded. The sidebar lists a source only when it needs attention, such
as no face, missing media or stale framing, with **Prepare** or **Retry**.
Turning the checkbox off hides the inset in preview, MP4 and XML without losing framing.

The native timeline has ordered video and audio tracks. Right-click a track header,
or open its **…** menu, to add a track beside it, rename, move or delete it; the
**+** menu above the headers also adds tracks. Scroll vertically to reach more
tracks. Higher video rows appear above lower rows, and media categories do not
decide the track. Drag media from the media bin onto a track, drag clip bodies to
change time or track, and drag their edges to trim. A trim previews live: the clip
resizes, a ghost keeps the removed length and a badge shows the change. Trimming a
talking-head clip ripples the talking-head track, so later talking-head clips and
their narration slide with it while b-roll stays put. The edit bar also trims, splits
and deletes the selected clip and sets a screencast's speed. A drop lands on top, as
in Premiere, and trims, splits or removes the clips beneath it, talking-head clips
included. A video drop leaves the narration under it whole. The drop preview marks
incompatible or locked tracks and drops that overwrite; rejected edits leave the
accepted timeline unchanged. Screencasts and graphics keep their timeline positions
when talking-head cuts change. Video tracks can be hidden or locked; a locked track
refuses hand edits but still follows transcript edits. Deleting a track removes its
clips but keeps their linked partners on other tracks; Undo restores the track and
its clips. V1 and A1 can't be deleted, and original media is never touched.

Audio from narration, screencasts and motion graphics appears as separate clips
with waveforms. Standalone audio can be imported into the media bin's **Audio**
group. A clip's video and audio start linked and move, trim and split together; a
track-only move keeps their time relationship. Press ⌘L, or choose **Unlink audio
and video** in the clip's menu, to edit their timing independently; ⌘L again links
them back. Screencast audio stays off until its audio clip is enabled or moved.
Previously silent retimed graphics also keep their accepted audio policy until
explicitly enabled. Transcript words and subtitles follow the narration audio, even
when it moves apart from its picture or outlives a deleted picture. Waveforms load
asynchronously; unavailable waveforms do not mean a source is silent.

Audio tracks have mute (**M**) and solo (**S**) buttons and a volume field in
decibels. Press Return to apply a value between −60 and +12 dB. Gain applies to the
whole track, including clips added later. Mute preserves gain. Solo affects only
the preview and is not saved. Track settings, arrangements and clip edits persist
and participate in Undo/Redo.

Click the redo arrow beside a completed section to describe what went wrong and
what to show instead. You can name a screencast file or a source timestamp.
Command-Return submits; Return adds a line. **Rerun without feedback** sends no
correction. Failed or cancelled attempts keep the entered text for retry. Feedback
is saved with that attempt's evidence and does not become a global instruction for
later fills.

Redo replaces every generated clip owned by that section, including ones you
trimmed, split or moved. Manual clips and other sections stay. A validated no-match
result removes that section's generated clips. Each completed fill or redo is one
undo step, and Undo and Redo (⌘Z, ⇧⌘Z) restore the whole affected result.
Cancellation, failure, or a stale target leaves the previously accepted clips
unchanged. Removing a source also removes its timeline uses; undo restores both.
Original recordings remain unchanged.

Choose **Clip** in the toolbar to see the selected clip's timing, source range,
size, frame rate, and file. For a screencast clip you can also hide it, hide the
small talking head for that clip only, type or step its speed, and set its
opacity. Each change is one undo step. Fill can hide the talking head on a clip
when the corner it covers shows something important. XML keeps hidden clips
disabled and carries opacity; OTIO marks hidden clips but does not apply opacity.
XML writes screencast zooms as plain linear Scale and Center keyframes, one per
frame while a zoom moves, so Premiere shows the same soft start and stop.

Yellow highlights dim the visible picture outside their regions with black at
50% opacity when the highlighted clip is fully visible. Dimming fades with the
clip's visible opacity. They follow the picture's zoom on every frame, and their
yellow treatment, glow and timing stay in place. XML carries the light that travels
around the border, in step with the preview. A highlight whose content is covered by
a clip above it adds nothing, and simultaneous highlights share one dimming pass.

Video clips show an opacity line. Drag the line up or down to change opacity,
and drag its end handles to adjust fade-in and fade-out. Command-D adds one-second
fades to the selected video's exposed ends; a touching active clip on the same
track prevents a default fade on that side. Short clips use shorter fades that
do not overlap. Audio microfades stay unchanged. Fades stay at clip edges after
trims and export as editable opacity keyframes in Premiere XML.

The app's Premiere XML export keeps separate source video and audio tracks,
positions, opacity, zooms, links, track visibility and locks, and the selected
audio mix with its gains, mutes and fades. Original videos stay linked to their
current locations. The sound is linked to the original files too. Highlights and dimming
are small movies that the app keeps in `export-assets/highlights/` inside the project.
When captions are on, a caption movie is saved next to the XML. Keep the originals, the
project and the files next to the XML available to Premiere. The export window shows
progress while preparing effects and media. These movies are baked from the exported
arrangement, including the clips that cover each highlight. Moving, trimming or
restacking pictures in Premiere, talking-head cuts included, can leave them out of date,
so finish those edits in the app and export again. Talking-head clips sit inside
numbered section nests. Audio that crosses a section boundary stays on its original
track.

The DaVinci Resolve XML export writes the same arrangement as a second file with
`Resolve` in its name. Import it in Resolve with File > Import > Timeline…. Clips
arrive flat instead of nested, and the small talking head is a row of cropped clips
on its own track, without a spare. Resolve does not keep track names. The Premiere
XML does not change. Both files need the originals, the project and the files next to
the XML. Import each file into a new Resolve project, because an import can change the
size of the timelines already in the project. To give a timeline its own size, switch
off Use Project Settings in its Timeline Settings.

The MP4 shows the same picture and sound as the preview: every track, screencasts,
motion graphics, zooms, highlights, the small talking head, captions and green screen.

OTIO is video-only. It leaves out the inset, zooms and highlights and reports the
omission. After any edit on the track timeline, OTIO cannot reproduce the arrangement.
The Export window then shows it as unavailable with that reason; use Premiere or DaVinci
Resolve XML instead. When some formats are written and others are refused or fail, the
dialog lists the written files and their warnings, then names each format that was not
exported and why. A cancelled export lists the files it had already saved. Subtitle and
text exports follow the narration audio. Real Premiere import and listening checks
remain necessary; structural XML checks alone do not prove the handoff.

The app chooses new export names to keep existing files. MP4 rendering stages its
output and replaces the destination when complete. A cancelled or failed
multi-format export can leave formats that already finished; it does not roll
back the whole batch. Review and listen to the result. Automated tests do not
prove provider editorial quality or Premiere import quality.

## Plan before recording the talking head

You can start a project from the script and the screencasts, before any takes
exist. Screencasts with audio prepare their transcripts first. While they prepare,
the toolbar shows **Waiting for screencasts: 2 of 4 ready**. The count leaves out
screencasts without audio, missing files and failed preparations. The plan uses
only ready screencasts, so wait for the count to finish.

**Plan Coverage** is a paid AI run over the whole script. It places the matched
screencast clips on the timeline at times estimated from the script, with their
audio off, and writes `motion-graphics-brief.md` into the project. One Undo removes
the placed clips. Planning again replaces them. Graphics spots stay empty, and the
brief lists them with their times. **Write Motion-Graphics Brief** in the media
bin rewrites the brief after a script change.

Next to the brief the project gets `motion-graphics-brief.json`, the list of
scenes: one for every sentence the plan marked for a graphic. Graphics are built
only for the scenes in that list. With a linked video folder the app copies both
files into that folder after a plan, after **Write Motion-Graphics Brief** and
during **Align and Render Graphics**, and asks before it replaces one you changed
there. Keep leaves both older files in that folder. A video folder that holds
`visual-plan.md` stays on the old flow and gets no copy.

The plan keeps motion graphics to at most 30% of the narration, and the toolbar
shows the share after a plan. Where no screencast fits and footage could be
recorded, the plan asks for it: `record-this.md` in the project lists what to
record, where, for which sentence and for about how long. With a linked video
folder the app copies the list into that folder and asks before it replaces a
list you changed there. The **Record list** card in the media bin opens it.

Until takes exist, V1 and A1 stay empty for the talking head, and the timeline
refuses clips there. Export **Premiere XML** or **MP4** to review this rough
arrangement. OTIO stays unavailable until the cut exists.

To change the script before recording, choose **Replace script…** in the media
bin. Without takes it replaces the project script and refreshes the sections, and
the next Plan Coverage and Build cut use the new script. Plan again to move the
screencasts to it.

After recording, click **+** in the media bin's **Talking head** group and choose
the takes. Numbered takes (`1.mp4`, `2.mp4`, …) keep their number order; other
files use modification time. Then click **Build cut** in the toolbar. It
transcribes the takes with the engine chosen in Settings, aligns them to the
script and builds the rough cut. It does not run Fill. The project saves the takes
once alignment succeeds. Takes that you add but never build are not saved, so
quitting before Build cut loses them. After the cut, the Talking head group locks
again. If the project has an Intro, the first cut places it after the hook.

Planned screencast clips keep their estimated times over the real cut until Fill
replaces them. On the first **Fill screencasts** after Build cut, select every
section. The default selection skips the hook and outro-style sections, and their
planned clips would otherwise stay at estimated times. Fill uses the saved plan
when the script is unchanged. If you change the script's headings after Build
cut, Fill cannot replace clips owned by removed sections; delete those by hand.

Once the cut exists, Plan Coverage plans on the real cut. It places its
confident picks right away and leaves weak picks for Fill. A later Fill keeps
those picks without asking the AI again. It opens an AI session only for a
section's weak, unmatched or overlay-graphics parts, or for a whole section when
its part of the cut or the set of screencasts changed since the plan.

To build the graphics, press **Set Up Motion Graphics** in the media bin once. Then
**Generate Motion Graphics** builds the scenes of the brief and places them. See
[motion graphics](motion-graphics.md). Graphics made elsewhere come in with **Import
Motion Graphics…**, which works once the cut exists.

## Script-free takes

Choose **Script-free setup** and add takes. With **Edit with AI** enabled, choose
an AI model. The app prepares a source transcript, then AI editing builds a
validated cut from it. The saved source transcript stays fixed across later edits.

With **Edit with AI** disabled, script-free alignment derives
`<project>/script.auto.md` from the recorded words and runs script-guided alignment
against that file. The CLI uses this path when `--script` is omitted. The
derivation behavior below describes this path.

Derivation drops what it can prove: edge fillers, a run you abandoned and re-read from
the top, re-reads of the same sentence (collapsed onto the last read), and a take wholly
superseded by a later one. Everything it cannot classify confidently is kept and raised
in the Review queue instead — see
[docs/never-cut-policy.md](never-cut-policy.md#when-there-is-no-script) for the exact
rules and the [census](research/scriptless-retake-census.md) the thresholds were
measured from.

`script.auto.md` is a plain file you can edit. Fix an ASR misspelling or delete a
paragraph and the project is simply a normal scripted project that follows your text.
A derived script is engine-specific — switching transcription engine re-derives it.

## Retold takes

Use this mode when you read a script paragraph and then say it on camera in your
own words. A scripted cut matches word by word, so it finds few retold sentences.

In the app, tick **I retold the script in my own words** next to the script, and
choose an AI model in Settings. **Build cut** then does four things:

1. It transcribes the takes and splits them into the sentences you said.
2. It asks the AI once to put each sentence under a heading of your script, and to
   keep only the last complete telling of each idea.
3. It writes `<project>/script.retold.md`, which holds your headings over your
   spoken words.
4. It cuts against that file like any scripted project.

Sections, **Fill screencasts**, the brief and Review then work as they do in a
scripted project. The app never changes your written `script.md`.

The AI answers with sentence numbers only, so every word in `script.retold.md`
comes from the transcript. For what the AI may drop, see
[docs/never-cut-policy.md](never-cut-policy.md#when-you-retell-the-script).

The CLI runs the same two steps:

```bash
uv run graycut retell --script script.md --inputs 1.mp4 2.mp4 3.mp4 \
  --project out.thegraycut --provider claude --model <model>
uv run graycut align --script out.thegraycut/script.retold.md --inputs 1.mp4 2.mp4 3.mp4 \
  --project out.thegraycut --out exports/premiere.xml --otio exports/timeline.otio \
  --diagnostics diagnostics/
```

This first version has limits:

- It keeps or drops whole sentences. A stumble inside a sentence stays, so trim it
  by hand.
- Record in script order. Takes named 1, 2, 3 and so on, with no gaps, play in
  number order. Any other names play oldest file first. If you record a part again
  later, renumber the files so that it comes right after the try it replaces.
- Clips planned before recording stay at their guessed times until you plan or fill
  again.
- The takes are sorted when the first cut is built. Until that cut exists, a change of
  takes, script, dictionary or transcription engine sorts them again. After that the
  retold script is kept as it is, so edits and word fixes keep pointing at the same
  sentences. A take you add later can only replace a sentence that is already in the
  retold script. Its new sentences are not added. If you add new material or reorder
  the takes after the first cut, delete `script.retold.md` and build the cut again,
  before you fix any words.
- `script.retold.md` is a plain file you can edit. After an edit the engine matches
  it by words and no longer pins each sentence to the place you said it.

## A project that lost its script

The app warns that the first cut used a script but the project now opens without
it, and clips can sit over the wrong words. To line them up again:

1. Quit the app and copy the project folder for safety.
2. Copy the script the first cut was made with into the project folder as `script.md`.
3. Add `"script": "script.md"` to `project.json` in that folder.
4. Open the project again.

## Dictionary and reference files

Use **Dictionary** in either setup mode to enter names and technical terms before
running. Return or commas add terms; pasted lists split at commas, semicolons,
tabs, and newlines. You can also import a text list. Terms are saved per project
and guide both talking-head and screencast transcription, with or without a script.
They are spelling hints, not automatic replacements. The CLI accepts
`--vocab "cmux, Herdr"`.

Changing terms can require a new transcription and another hosted charge. Saved
talking-head source-generation transcripts stay unchanged; start a new project to
transcribe those takes again. Ordinary scripted runs stop if a changed transcript
would invalidate saved cue corrections. Restore the earlier dictionary or start
a new project in that case. Screencast preparation uses the new terms without
replacing an accepted fill.

Use **Reference files** in setup or Fill screencasts to add research material with
**Add files…** or **Choose from folder…**. Supported formats are Markdown, text,
SRT, and JSON up to 2 MB, or PNG and JPEG up to 8 MB. The app copies chosen files
into the project; moving the original does not remove the copy. A chosen folder
is a selection source, not a live synced folder.

Selected reference content may be sent to your AI provider during AI editing or
screencast matching. It explains the subject; the dictionary supplies spelling
hints. References do not override user instructions or media validation. Wait for
imports to finish before running. If an import fails, read its error, fix or
reselect the file, and retry. Remove references you do not want used in later runs.

## AI editing

**AI edit** can read source transcripts, selected references, and inspected images
through the provider chosen in Settings. It commits a validated result as an
undoable edit. **Fill screencasts** uses that provider to match visuals to selected
script sections and replace their generated V2 clips.

## Transcription engines

Takes can be transcribed two ways. The choice is per-machine, not per-project, and
it applies to the next run — no restart.

| | **Local (MLX Whisper)** — the default | **ElevenLabs** |
|---|---|---|
| Where the audio goes | nowhere; it never leaves this machine | **uploaded to ElevenLabs**, a third-party service |
| Needs | a one-time ~1.6 GB model download | an ElevenLabs API key, and a network connection |
| Costs | nothing | whatever your ElevenLabs plan charges |

Choose in the app under **Settings ▸ Application ▸ Transcription** (⌘, — reachable
from the home screen before any project is open). From the CLI, pass
`--engine local` or `--engine elevenlabs` to `align`, `render` or `qa`.

Nothing else about the cut changes: the script is still the ground truth, the same
selection, trimming and review logic runs on top of whichever transcript you get,
and transcription caches distinguish the engine, model, dictionary, and source.
An unchanged valid cache can be reused. Saved source-generation transcripts remain
fixed; changing transcription settings does not rewrite them.

### The API key

The key is stored in the **macOS Keychain**, under service
`com.eternalllight.thegraycut.elevenlabs`. Enter it once in Settings.

- **It is never shown again.** The app can check whether a key is stored, but has
  no way to read one back out for display — so if you lose it, replace it rather
  than trying to recover it.
- **To replace it:** paste the new key into the same field and press **Save key**.
  It overwrites the old one.
- **To remove it:** press **Remove key**. The next run with ElevenLabs selected
  then stops with "no key stored" instead of transcribing.
- It is never written into the project bundle, the diagnostics, the progress log
  or any file the app produces, and it is never passed on a command line.

There is deliberately **no** setting, config file or command-line flag for the
key: the Keychain is the only place it belongs. (The engine does honour an
`ELEVENLABS_API_KEY` environment variable when run headlessly, because a CLI
process has no Keychain access — but a variable exported in a shell is inherited
by every child process the engine spawns, so treat that as a development
convenience, not as a way to store your key.)
