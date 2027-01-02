# Flexible tracks and focused highlights

The native editor and Premiere handoff now consume a shared track layout. The
existing segment and overlay identities remain available to script, review and
inspector workflows. New layout operations use the existing edit-history
transaction, revision, Undo and Redo machinery. Legacy history retains its
original overwrite semantics; new track edits overwrite occupied destinations the
way Premiere does, trimming, splitting or removing the clips beneath, talking-head
clips included.

Option-drag copies can overwrite their originals. The copy keeps its full source
range, speed, fades and effects. Uncovered original intervals remain; fully
covered originals are removed. One Undo restores the whole edit.

A selects forward and Shift-A selects backward across all unlocked tracks.
Pointer Shift limits selection to the clicked track and its linked components.
A selection that reaches a locked linked component is rejected. Razor still
uses pointer Shift to split across unlocked tracks.

## Editing

Video and audio tracks have stable IDs and an ordered position. Video displays
from highest to lowest; composition and export use that same order. Clip positions
and durations use timeline frames. Audio components carry their own source ranges,
track assignments, links and suppression state. Unlinked audio survives subsequent
video trims, splits and deletion.

Video and audio components start linked. Track-only moves preserve time.
Horizontal moves and trims update linked components together and validate all
affected destinations before accepting the operation. A trim of a talking-head
clip on V1 ripples V1: the clip keeps its start, and every later V1 clip slides by
the change in length together with its linked partners. Other tracks stay put.
Other trims stop at the neighbouring clip. A trim never overwrites: one that would
slide a partner onto a clip that does not slide is refused. A drop cuts clips only on the
tracks its components land on. Linked components that a drop cuts unevenly become
independent. `unlink` and `link` toggle a pair without moving either component; the
app binds them to ⌘L. V1 and A1 are required and cannot be removed or moved.
Removing a populated track requires `delete_contents`; the app sends it and offers
Undo. Linked components on other tracks survive as independent clips. A locked track
rejects hand edits of its clips, while transcript edits still apply. Original media
is never deleted.

`batch` runs up to 256 clip edits (`place`, `move_clips`, `delete_clips`, `split_clips`, `trim`,
`speed`, `audio_enabled`, `ripple_delete`) as one history step: one step that cannot be done
refuses them all, and one Undo takes them all back. `ripple_delete` takes the stretch of one
clip's footage out of every track: clips inside it are removed, clips across it lose that part,
and every later clip on every track moves up and counts as hand-placed. A locked track that
would change refuses it. `place` takes an optional source range, `source_in_s` and `source_out_s`.

Transcript words, cues and caption exports follow the narration audio components.
Narration moved apart from its picture, or kept after its picture is deleted, keeps
its words at its own position.

Each audio track stores mute and a finite gain from −60 to +12 dB. Positive gain
uses one cached float copy at +12 dB, and the playback mix turns it down to the
chosen gain. The preview is rebuilt only when a track first needs louder copies.
Attenuation and mute use the playback mix. A replacement preview pauses playback while rebuilding
and rejects obsolete results. Waveforms use the existing asynchronous source cache.

`clip_sound` sets the sound of one audio clip: `gain_db` from −60 to +12 dB, and
`sound_fade_in_frames` and `sound_fade_out_frames`, which together fit in the clip.
Values left out of the edit stay as they are. Track gain and clip gain add up and
stop at +12 dB. An own fade replaces the tiny automatic fade on its side, and 0
brings the automatic one back. A cut inside the clip drops the fade at the cut.

## Highlights and export

Highlight masks use transformed source alpha, clip opacity and the accumulated
alpha of foreground layers. Each highlight's rectangle uses the zoom evaluated at
the current frame, so it follows zoom entrance, hold and exit. A highlight
contributes only while some of its unpadded content is visible; exposed padding
alone does not keep it alive. A single dimming pass uses the union of visible
regions; hidden highlights cannot create bright openings or outlines. Yellow
treatment and glow use the same visibility masks and existing animation timing.

Premiere XML preserves source tracks and separate audio clips. Volume effects and
disabled audio tracks carry the mix without flattening audio. An own sound fade
becomes a few level keys that follow the straight fade of the movie. XML links original
video and audio files, preserving their mono or stereo channels and sample rates.
Stereo narration stays stereo in XML; the preview mixes narration to mono.
Talking-head insets use nested sequences and source crop and motion instructions.
Numbered section nests remain editable.

Only highlight multiply and glow passes need generated movies. Native export stores
them in `export-assets/highlights/` inside the Gray Cut project and links them
without copying media into the exports folder. Unchanged exports reuse validated
assets. Changed pictures, effects, inset geometry or source file metadata generate
new assets without replacing files referenced by earlier XML exports. Glow uses
premultiplied black alpha; multiply carries highlight color and 50% background
dimming. Original media and the project’s generated assets must stay available to
Premiere. Later Premiere timing edits do not regenerate these masks or update the
independent inset sequence.

The additive `track_layout` timeline field contains versioned tracks and resolved
components. Component source bounds travel as exact `{num, den}` seconds in
`source_in` and `source_out`; saved layouts and edit operations keep their float
second fields. `edits.apply` accepts `timeline_edit` operations that add, remove,
reorder and configure tracks, and that place, move, trim, split, retime, delete,
link and unlink components or enable their source audio. Preview audio preparation
additionally accepts a positive `gain_db` per request. Native XML export supplies
`track_export` and its generated `effect_media`.

The first accepted `timeline_edit` gives the project a stored layout. From then on
MP4 and OTIO refuse it, because they cannot reproduce the arrangement or audio mix.
The timeline's `export_refusals` field maps each refused format to its reason, so
the Export window disables it before anything is written. When one export writes
some files and other formats are refused, fail or are cancelled, the outcome lists
the written files with their warnings and the reason for each missing format.
Existing legacy exports retain their documented behavior. This change adds no
Final Cut exporter, composed MP4 renderer, transcription or AI service dependency.

## Verification

Run these from the repository root. Prefix every native check with
`lockf -k /private/tmp/claude-501/thegraycut-selfcheck.lock` to protect the shared
UserDefaults domain.

- `uv run python tests/test_tracks.py` covers layout edits, linking, overwrite
  drops, locks, Undo/Redo, reopening, the rational timeline wire, the narration
  transcript and caption paths, and track XML export. It builds its own media in a
  temporary folder.
- `tests/test_broll_server.py` covers resumed replay checkpoints, and
  `tests/test_alternate_cleanup.py` covers unavailable sources.
  `tests/test_server.py` checks that the timeline RPC carries no float source
  seconds; it needs the cmux fixture and skips without it.
- `./app/.build/debug/thegraycut --inset-selfcheck` renders track highlights through
  the production compositor, including zoom transitions and padding-only occlusion.
  Set `GRAYCUT_INSET_EVIDENCE_DIR` to keep its frames.
- `./app/.build/debug/thegraycut --xml-export-selfcheck <project-copy> <engine>`
  exports a cached project twice through the native coordinator and checks that
  the second export reuses every highlight movie. Use a disposable project copy
  with no `first.xml` or `second.xml` export. It uses no saved API credentials.
- `./app/.build/debug/thegraycut --edit-pipeline-selfcheck` covers 32 edit and
  audio preparation cases, including refresh order and superseded previews.
- `./app/.build/debug/thegraycut --track-mix-selfcheck <evidence>` generates its
  own media and checks playing solo, mute, gain, rendered audio levels, fades,
  composition reuse and the rebuild when a track needs louder copies. The evidence directory is
  required; omitting it prints usage to stderr and exits with status 2 without opening the app.
- `./app/.build/debug/thegraycut --track-look-selfcheck <evidence>` checks the
  native timeline and Clip panel with synthetic tracks.
- `./app/.build/debug/thegraycut --zoom-selfcheck <evidence>` checks that pinch,
  Option + scroll and the zoom slider keep their place and that every other action
  sees the real zoom. It writes pictures of the timeline to the evidence directory.
- `./app/.build/debug/thegraycut --edit-latency-selfcheck <project>` needs a
  disposable project copy and is excluded from the media-free regression gate.
- `./app/.build/debug/thegraycut --tracks-selfcheck <project> <evidence>` drives the
  native editor: track creation, edits, rejected drops, gain, mute, Undo/Redo,
  landing clips, preview frames, export outcomes and reopening.

`scripts/regression.sh` runs the edit-pipeline and track-mix checks under the shared
lock. `--timeline-bench <evidence>` writes timeline metrics and exits non-zero on a
failed check.

The tracks self-check needs a copy of the prepared fixture project, because it
edits and exports into the project it opens. Its frame and pixel checks assume that
project's clips: a talking-head take with its transcript cache, the `focus-grid.mov`
screencast (`overlay:arena-grid`) with a zoom and a yellow highlight, `silent.mov`
on the timeline, the motion graphic `overlay:mg:1:1`, and `sync.mov` and
`stereo.mov` in the media bin. The check generates its own standalone tone in the
evidence folder and starts the engine the same way the app does, so run it from
the repository root or set `GRAYCUT_ENGINE_PY`. The evidence folder receives native
captures, preview frames, timeline JSON and the text and screenshots of each
export outcome.

Premiere import is a separate acceptance check: valid XML and native rendering do
not establish successful Premiere import or playback.
