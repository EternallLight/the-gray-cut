import SwiftUI

struct HelpView: View {
    @Environment(\.dismiss) private var dismiss
    @State private var topic: Topic

    init(topic: Topic = .overview) {
        _topic = State(initialValue: topic)
    }

    enum Topic: String, CaseIterable, Identifiable {
        case overview = "How it works"
        case setup = "Setup & references"
        case transcription = "Transcription engine"
        case screencasts = "Plan Coverage"
        case editing = "Editing the timeline"
        case flags = "Review flags"
        case chat = "Chat"
        case tuning = "Tuning & lexicon"
        case export = "Exporting"
        case shortcuts = "Shortcuts"
        var id: String { rawValue }
    }

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text("The Gray Cut — Help").font(.system(size: 16, weight: .semibold))
                    .foregroundColor(GC.text)
                Spacer()
                Button("Done") { dismiss() }.buttonStyle(GCButtonStyle(variant: .sm))
                    .keyboardShortcut(.defaultAction)
            }
            .padding(.horizontal, 18).padding(.vertical, 12)
            Divider()
            HStack(spacing: 0) {
                VStack(alignment: .leading, spacing: 2) {
                    ForEach(Topic.allCases) { t in
                        Button {
                            topic = t
                        } label: {
                            Text(t.rawValue)
                                .font(.system(size: 13, weight: topic == t ? .semibold : .regular))
                                .foregroundColor(topic == t ? GC.text : GC.muted)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .padding(.vertical, 6).padding(.horizontal, 10)
                                .background(RoundedRectangle(cornerRadius: 6)
                                    .fill(topic == t ? GC.selRow : Color.clear))
                        }
                        .buttonStyle(.plain)
                    }
                    Spacer()
                }
                .padding(10)
                .frame(width: 190)
                Divider()
                ScrollView {
                    content
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(20)
                }
                .id(topic)                       // fresh scroll position per topic
            }
        }
        .frame(width: 780, height: 520)
        .onExitCommand { dismiss() }
        .background(GC.winBg)
    }

    @ViewBuilder private var content: some View {
        switch topic {
        case .overview: overview
        case .setup: setup
        case .transcription: transcription
        case .screencasts: screencasts
        case .editing: editing
        case .flags: flags
        case .chat: chat
        case .tuning: tuning
        case .export: export
        case .shortcuts: shortcuts
        }
    }

    // MARK: sections

    private var overview: some View {
        section {
            h("What the app does")
            p("Add talking-head takes and a script to build a script-guided rough cut. Script-free setup can derive a script from the recording, or use Edit with AI to cut from a saved source transcript. Add screencasts to cover the edited narration with matching visuals.")
            p("Local transcription keeps transcription audio on this Mac. ElevenLabs uploads audio for transcription. AI editing and Plan Coverage use the separately chosen AI provider, which may receive transcript text, selected references, and inspected source images. Review the provider settings before running them.")
            h("How the cut is made")
            p("The script is the ground truth. Each take is transcribed with word timestamps — on this Mac by default — and the transcript is matched against the script sentence by sentence — including restarts and re-reads, so several attempts at the same sentence are all found and scored. The best attempt wins (fluency, completeness, confidence); the rest become alternates you can swap in later. Cuts get small safety handles, snap to real frames, and pauses are compressed conservatively rather than chopped. When two sentences in a row were read in one flow from the same take, the pause between them plays and there is no cut. The timeline and the XML files still show one clip per sentence, with no gap between them, while OTIO exports each such run as one clip.")
            h("Review the result")
            p("The Review queue flags uncertain matches and automatic changes. Click a row to listen at that point and check it off when you finish reviewing it. Flags and automated checks cannot prove that every cut is correct. Watch and listen to the result.")
            p("Output QA (in the toolbar, after you export an MP4 of a plain narration cut) listens to the render itself: it re-transcribes the finished cut locally in independent chunks and flags script sentences that never made it into the audio, phrases that play twice without the script repeating them, and long silences — each as a seekable Review item. If you edit after running it, the stale report collapses to a single \u{201C}re-run Output QA\u{201D} reminder.")
            h("Typical session")
            p("1. Add media, optional dictionary terms, and reference files. Create the project, or use Script-free setup.\n2. Run the talking-head edit and review it.\n3. Wait for screencast preparation, then open Plan Coverage and choose what to add to the sections you want. Use Redo for a section correction.\n4. Review both video lanes. Export Premiere XML for an editable timeline, or MP4 for the preview picture and audio mix.")
        }
    }

    private var transcription: some View {
        section {
            h("Two ways to transcribe")
            p("The transcription engine turns audio into timed words. Script matching and manual timeline edits run here. Optional AI editing and screencast matching use separate provider settings and can send context and inspected images to that provider.")
            p("Choose in Settings (⌘,) under Application ▸ Transcription. The choice belongs to this Mac, not to a project, and it takes effect on the next run — no restart.")
            h("Local (MLX Whisper) — the default")
            p("Runs entirely on this Mac. Your audio is never uploaded anywhere, there is nothing to pay for, and it works with no network. The one cost is a one-time model download of about 1.6 GB on first use.")
            h("ElevenLabs")
            p("Sends the audio of each take to ElevenLabs, a third-party service, and gets the transcript back. Your takes leave this machine. It needs an internet connection and an ElevenLabs API key, and it costs whatever your ElevenLabs plan charges. In exchange it is usually faster and needs no model download.")
            p("Choose Local before transcription to keep that transcription audio on this Mac. This does not change the separate AI provider used for editing or Plan Coverage.")
            h("Your API key")
            p("The key is stored in your macOS Keychain, the same place Safari keeps passwords. You enter it once, in Settings under Application ▸ API key, and the app puts it straight into the Keychain.")
            p("After that it is never shown again. The app can tell whether a key is stored, but it has no way to read one back out to display it — so if you lose the key, replace it rather than trying to recover it from here.")
            p("To replace it, paste the new key into the same field and press Save key; it overwrites the old one. To remove it, press Remove key — the next run with ElevenLabs selected then stops and tells you no key is stored, rather than transcribing.")
            p("The key is never written into your project, the diagnostics, the progress log or any other file the app produces, and it is never passed on a command line. The Keychain is the only place it lives, and there is deliberately no setting or file that holds it.")
            h("When something goes wrong")
            p("A missing key, connection failure, or rejected request stops transcription. Fix the reported cause and run again. Completed valid caches can be reused; changing the engine, model, dictionary, or source can require another transcription and another hosted charge. A failed screencast shows Retry in Media. Preparation does not replace an accepted edit.")
        }
    }

    private var setup: some View {
        section {
            h("Choose the inputs")
            p("Add talking-head recordings and one Markdown script, then choose Create project. Screencasts and one Intro are optional. To work without a script, use Script-free setup. Enable Edit with AI and choose a model to use AI editing, or leave it off to derive a script and align to it. A project can also start from a script and screencasts alone and get its takes later from the media bin. Hide takes a file out of the media tab and every picker; clips already placed keep playing, and adding the same file again brings it back.")
            h("Retold takes")
            p("If you read a part of the script and then say it on camera in your own words, tick I retold the script in my own words next to the script. You can tick it until the first cut is built. Build cut then sends the script and the transcript to the AI model chosen in Settings. It puts the sentences you said under the script’s headings and keeps the last complete telling of each idea. Review lists what was left out, with the words, the take and the time. The cut follows that text, saved in the project as script.retold.md. Your own script does not change. Record in the order of the script. Takes named 1, 2, 3 and so on, with no gaps, play in number order. Any other names play oldest file first. If you record a part again later, renumber the files so that it comes right after the try it replaces. After the first cut the retold script stays as it is. New sentences in takes you add later are not put into the cut. To sort the takes again, delete script.retold.md in the project and build the cut again.")
            h("Sequences")
            p("A project can hold several sequences. Each has its own edits, undo and word fixes; the media tab is shared. Open one from the Sequences group; its tab appears above the timeline. To choose the size of a new one, use File > New Sequence…. Wide sizes are 16:9 with even sides, up to 3840 × 2160; the tall size is 1080 × 1920. Every sequence runs at 30 frames per second, like the project. Closing a tab does not delete the sequence. Build cut, the AI edit, the Plan Coverage plan and Keep and add, and the graphics tools work only in the first sequence. Fill works in every sequence; outside the first it treats the whole sequence as one section and picks only switched-on screencasts. Zooms and highlights work in wide sequences.")
            h("Plan before the talking head")
            p("While screencasts prepare, the toolbar shows how many are ready, and the plan uses only ready ones. Plan Coverage opens the sheet. Choose Start over for a paid AI run over the ticked sections. It places the matched screencasts at times estimated from the script, with their audio off, and writes motion-graphics-brief.md. One Undo removes the clips, and planning again replaces them. Export Premiere XML or MP4 to review this rough arrangement; OTIO needs the cut. Until there are takes, Replace script… in the media bin replaces the project script, and the next plan and cut use it. After Build cut it matches the new script’s sections to the narration already in the cut. A project made without a script shows Add script… there instead: the cut, its clips and Undo stay exactly as they are, and the script is used for Plan Coverage, the motion-graphics brief, Generate and the chat. Numbers and money match however they are written, so “a hundred dollars” in the script finds “$100” in the transcript.")
            p("Plan Coverage keeps motion graphics to at most 30% of the narration, counted over the whole script, including each graphic’s hold and pauses; narration seconds exclude pauses; full-screen graphics and overlays both count. The last video made before this limit was 63.5% graphics. A passage whose screencast only roughly fits keeps that screencast or the talking head and gets no graphics. After a plan the toolbar shows the share next to the cap, for example 11% graphics, cap 30%. If it also says a section was cut short, that section kept an earlier draft because its last one went over the cap; plan again to repair it. The cap applies to graphics in motion-graphics-brief.md at the estimated script times. The recorded cut can go over that share and still write the brief.")
            p("Where a sentence talks about something that can be shown on screen and no screencast shows it well, the plan asks you to record it. The requests are saved as record-this.md in the project: a checklist with the exact page, command or app screen, the sentence each recording serves and about how long it should be. With a linked video folder the app also copies the list into that folder, next to script.md. If the list there was changed by hand, the app asks first; Keep leaves your version and the new list stays in the project. The Record list card in the media bin’s Screencasts group opens the list. Say what you show while you record: the next plan finds new footage through its speech, and a recording without sound only once it has a footage map. Then add the files as screencasts and choose Keep what is placed, add from new footage in Plan Coverage. Every plan writes the list new, so ticks made in the old file are lost when it is replaced. Write Motion-Graphics Brief refreshes the list using the current cut when available. It waits while a Plan Coverage run or another long task runs.")
            p("The brief for the graphics is two files: motion-graphics-brief.md to read, and motion-graphics-brief.json, the list of scenes for the scripts in the video repository. A scene starts at a sentence the plan marked for a graphic. It holds for at least 4 seconds, or 6 seconds for more than four labelled parts, unless the next scene starts or the section ends sooner. It can reserve following sentences, which get no other planned visual. Graphics are built only for the scenes in that list. With a linked video folder the app copies both files into that folder after a plan, after Write Motion-Graphics Brief, and each time Align and Render Graphics runs. If one of them was changed there by hand, the app asks first; Keep leaves both older files in the folder and both new files stay in the project. The Motion-graphics brief card in the media bin says how many scenes are planned and where the brief is. A video folder that holds visual-plan.md stays on the old flow: the app copies no brief into it. After the cut, open Plan Coverage, choose Start over and tick Plan the graphics again too to plan the graphics again.")
            p("After recording, click + in the media bin's Talking head group and choose the takes. Build cut in the toolbar transcribes them with the engine chosen in Settings, aligns them to the script and builds the cut. It does not run Plan Coverage. The project saves the takes once alignment succeeds. Takes that you add but never build are not saved.")
            p("After Build cut, any Plan Coverage choice first moves clips still at estimated times to the real times of their sentences, without an AI call. The sheet names clips that stay. Clips placed by hand never move. Build graphics from the brief, then bring them in with Import Motion Graphics… once the cut exists.")
            h("Video folder")
            p("Choose the video's folder on the New project screen to load its script.md and transcription-dictionary.txt. The project remembers the folder. The app reads the two files when you choose the folder, and again only when you click Refresh in the media bin's Video folder group. Refresh shows what changed and asks first. It adds new dictionary terms and never removes one. A project without a video folder works as before.")
            h("Dictionary")
            p("Add names and technical terms with Return or commas. Paste a list or drop a supported text file to import terms. Dictionary terms are saved with the project and guide talking-head and screencast transcription, with or without a script. They are spelling hints, not automatic replacements.")
            p("Changing terms can require another transcription and hosted charge. Saved talking-head source transcripts remain unchanged. Start a new project to transcribe those takes again. In a scripted project, a run stops if new words no longer match saved cue corrections; restore the earlier dictionary or start a new project.")
            h("Reference files")
            p("Use Add files or Choose from folder to select research material. Supported files are Markdown, text, SRT, and JSON up to 2 MB, or PNG and JPEG up to 8 MB. The app copies selected files into the project. A chosen folder is not kept in sync.")
            p("Selected content may be sent to your AI provider during AI editing or Plan Coverage. References explain the subject; they do not change transcription spelling or replace your instructions. Remove an unwanted reference before running. After a failed import, read the error, correct the file or choose it again, and wait for imports to finish before running.")
        }
    }

    private var screencasts: some View {
        section {
            h("Preparation")
            p("Media prepares full-source transcripts for screencasts with audio. This does not place clips. Wait for Ready before matching. Retry restarts failed preparation. A screencast without audio can be placed manually. Plan Coverage can pick from it only when it has a complete footage map.")
            p("Plan Coverage opens a sheet with three choices, a section checklist, instructions and reference files. Choose an AI model in Settings. Each run is paid. Run and Redo wait for preparation and are unavailable during conflicting work or reference imports.")
            p("When a switched-on screencast has a complete footage map, Plan Coverage send that map to the AI provider next to the transcripts. The map says what is on screen second by second, so the AI can also find moments where nobody speaks. It only tells the AI where to look: a pick still needs inspected frames. A screencast without a map is known from its speech alone, and a partly made map is not used. The whole map goes to every section, so a run with maps reads more text. If the maps together are over 180,000 characters, the run refuses; switch off screencasts you do not need.")
            h("Three choices")
            p("Start over before the talking head plans the ticked sections against the script, places clips at estimated times and writes the motion-graphics brief and record list. After the cut it picks the ticked sections again at real times. Tick Plan the graphics again too to plan their graphics first. When the script changed after a plan, planning again covers every section; the sheet ticks them all and says why.")
            p("Keep what is placed, add from new footage offers each ticked section only files no finished run has considered for that section. Unticked sections can still use those files later. It places new clips only in weak spots and record-list gaps, never over hand changes, clips placed by hand or graphics. It trims an untouched weak clip where a new clip overlaps it and removes any leftover pieces shorter than half a second. The sheet names the new files for the ticked sections and says why the choice is unavailable when there are none.")
            p("Only add zooms and highlights works after the cut, on selected screencast clips or ticked sections. It skips clips that already have an effect or motion set by hand. It keeps the clips and adds effects where they are missing.")
            p("After the cut, any choice first moves screencasts still at estimated times to their sentences’ real times, without an AI call. The sheet counts and names clips it leaves where they are. Clips placed by hand never move. If the script changed after the plan, use Start over.")
            p("Each run is one Undo. Undo and Redo also rewrite the brief and record list; copying them to the video folder asks before replacing a version edited by hand. Older builds cannot open a project after a screencast update, even after Undo. To go back, restore history/revision-N.json from before that run.")
            h("Switch a screencast off")
            p("Every screencast in the media bin has a switch. Off means the AI does not get that file. It is left out when footage is mapped. Plan Coverage cannot pick from it, read its transcript or look at its frames, and a saved plan passage about it is not shown to Plan Coverage. AI editing cannot look at its frames. It is not transcribed while it is off, so switch a file off before its transcription starts to keep its sound from a hosted transcription service. Screencast transcripts (TXT) leaves it out and says how many files it left out.")
            p("Clips of that file that are already on the timeline stay, play, export and can be edited by hand. A later Start over for their section replaces them with picks from the other files. The AI can still see which file and which seconds those clips and the passages of a saved plan use, but no picture, no transcript line and no reason text. A transcript or a map made before the file was switched off is kept and comes back when you switch it on. The switch waits for a running transcription to finish, and it cannot be changed during Plan Coverage, AI editing or an export.")
            p("Two limits. The switches are saved with the Plan Coverage settings in the project’s broll.json. If that file is damaged, the app falls back to its defaults and every screencast is on again. A copy of The Gray Cut from before the switch existed drops the switches the next time it saves Plan Coverage settings. After either, look at the switches before you start an AI run.")
            h("Map footage")
            p("Map footage, in the media bin’s Screencasts header, lets the AI watch every switched-on screencast once, silent stretches and files without sound included, and saves a timed map of what is on screen in the project’s cache. Before it starts it shows how many screencasts it will map. With Claude it also shows about what that costs and how long it takes. Nothing is mapped until you confirm. Editing waits while it runs, and a card in the media bin shows the parts done and, with Claude, the cost so far. Cancel keeps every finished part, and the next press continues from there. Each screencast row says Mapped, Partly mapped or Not mapped, and a mapped file is not mapped again unless its content changes, also when you switch the AI provider.")
            p("Mapping uses the AI provider from Settings, but always the same small model: Claude Haiku 5.5 through the claude tool, or GPT-6.1 Terra through the codex tool. One frame every two seconds of every switched-on screencast goes to the company behind that tool: Anthropic for Claude, OpenAI for Codex. To keep a file’s picture from being sent, switch it off before you press Map footage. The map quotes text that is on screen, so a secret shown in a recording can end up in the map. The tool must be installed and signed in. If it stops in the middle, for example at a usage limit, the finished parts stay saved and Map footage continues with the rest.")
            p("With Claude, the cost shown is the claude tool’s own figure at API prices. On a Claude plan nothing is billed per run; the figure shows how much of the plan the run used. The figure in the question before the run is an estimate. Codex reports no cost, so no figure is shown; the run counts toward your Codex plan.")
            h("Video instructions and references")
            p("Instructions for this video apply to every selected section and are saved with the project. Reference files supply background. Both can reach the selected provider, along with narration and inspected frames. A validated result can still be an editorial mistake; review it in the player.")
            h("Correct one section")
            p("Choose Redo beside a completed section. Describe what went wrong and what to show instead. You can name a screencast or a source timestamp. Command-Return submits the correction; Return adds a line. Rerun without feedback sends no correction. Cancel closes the form, or cancels its running attempt. Failed and cancelled attempts keep the text for retry.")
            p("Redo replaces every generated clip owned by that section, including trimmed, split, or moved fragments. Manual clips and other sections stay. A valid no-match result removes that section's generated clips. One Undo restores the whole previous result. Feedback applies only to this attempt and is saved in its run evidence.")
            h("Manual clips and cancellation")
            p("The media bin’s + buttons accept multiple files or a folder. Motion graphics go on V3, above screencasts on V2. Placing or moving a clip only overwrites clips on its own layer, so graphics keep the screencast below. Trimming or moving a generated screencast keeps its section ownership, so Redo can replace it. Both layers keep their absolute output times when V1 changes; check their alignment after editing V1.")
            p("Finished sections appear on the timeline while other sections keep working. You can preview them, but editing stays locked until the run finishes. A section that fails, for example when the provider reaches a usage limit, keeps its previous clips and shows Failed; hold the pointer over it to see why. A section with no earlier clips whose AI stopped after a valid draft keeps that draft and shows Stopped early. Retry runs those sections again. Cancellation, the run time limit, or a stale section or edit leaves the previous accepted lane unchanged. Keep the project open until the run finishes or cancellation completes.")
            h("Align and render graphics")
            p("Align and Render Graphics, in the File menu and as Render All on the card of the media bin’s Motion graphics group, prepares the graphics in one step. It needs a linked video folder inside the video repository, next to its motion-graphics folder. It writes the brief’s scene list again from the current cut, exports the words of the cut, times every planned scene to them, checks the scenes, renders the scenes that changed and copies the rest, and then places the graphics on the timeline as one undoable step. You can keep editing while it renders. A card in the media bin shows the progress, and Cancel throws the render away without touching the timeline.")
            p("It changes files in the video’s repository: words.srt and the brief’s two files in the video folder (the app asks before it replaces a version it did not write), and the two timing files that the timing script rewrites. After a failed check or render those keep the new timing, so you can fix the scene and run again. Rendered files are published only when the whole set is complete.")
            p("It stops with the reason, before anything is rendered, when the coverage plan is missing or out of date, when the plan has no graphics, when a scene file is not in the brief’s list, when a planned scene is not built yet or was built for another sentence or as the other kind, and when a planned sentence with a built scene is not found in the cut. A sentence that is in the cut in more than one piece gets its graphic on the first piece only, and the note at the end names it. A video folder that holds visual-plan.md runs as before: its scenes are timed from that plan, the timing script rewrites the plan’s timestamps, and the brief is not used.")
            p("A graphics clip you changed by hand, in place, trim, track, fade, size or sound, keeps your edits. An untouched clip follows its voiceover. Across an uncovered gap shorter than 0.4 seconds, the importer first tries to extend an untouched AI screencast using spare source frames. It needs room for the picture and any linked sound, even if the sound is muted. Otherwise it extends the new graphic if there is room for its picture and sound, slightly slowing its playback. Graphic sound stays on for a stretch under 5% of its original length; stretches of 5% or more stay silent. Hand-placed and hand-edited screencasts keep their timing. A fresh clip trims whatever it lands on on the Graphics track, also sound on the Graphics sound track. A scene that left the plan loses its clips. If you are in the middle of an Undo when the render ends, the card waits with Place on Timeline, because placing clears the redo steps.")
            p("Undo brings the clips back to where they were, with the pictures that are on disk now. A graphics clip marked Draft is a quick quarter-size preview. Render All renders it again at full size under the same file name, so a draft you moved or trimmed keeps its place and trim. A removed scene’s clip does not come back, and a shortened scene’s clip is cut to the new length. While the timeline is behind the disk, the media bin says so, and Plan Coverage and AI edit wait until you redo, edit, or align again. Render All Graphics Again, in the File menu, renders every scene and reuses nothing; use it when a reused picture looks stale.")
            h("Clip properties")
            p("Choose Clip in the toolbar to see the selected clip's timing, source range, size, frame rate and file. For a screencast clip you can also hide it, hide the talking head for that clip only, type or step its speed, and set its opacity. Each change is one undo step. Start over can hide the talking head on a clip when the corner it covers shows something important, or when the recording already shows your face.")
            p("Video clips have an opacity line. Drag the line to change opacity or drag its end handles to fade in and out. Command-D adds one-second fades to the selected video clips at ends that do not touch another active clip on the same track. Short clips use shorter fades. Linked audio keeps its existing microfades. Premiere XML keeps these fades as editable opacity keyframes.")
            p("Scale, Position and Opacity have a diamond button. Click it to add a keyframe at the playhead, or to remove the one there. A setting with keyframes moves in a straight line from key to key; its field shows the value at the playhead, and a new value adds or changes the key there. The field is off while the playhead is outside the clip. Small diamonds on a clip mark its keys. On a clip with opacity keys the opacity line follows the keys and only its fade handles can be dragged. Talking-head clips have no keyframes. The chat can set and clear keyframes too.")
            h("Talking-head inset")
            p("Include small talking head is a project checkbox in the Plan Coverage sheet after the cut. When checked, Plan Coverage and manual V2 edits automatically prepare a stable 3:4 crop from several local frames. Nothing is uploaded for inset framing. The sheet lists a source only when it needs attention, such as no face, missing media or stale framing, with Prepare or Retry. Unchecking hides every inset in preview, MP4 and XML while keeping saved framing for later.")
            p("The inset has square corners and no border, so it works immediately after XML import. Open Talking Head Inset to key, grade or reposition its single Talking Head Edit clip on V2; place a background on its empty V1. Later V1 timing edits in Premiere do not update the independent inset: finish timing in the app and export XML again.")
            h("Export both lanes")
            p("The player shows V2 over V1 with continuous V1 audio. XML and OTIO include both video lanes and overlay speed. MP4 uses the preview picture and audio mix, including screencasts, highlights, motion graphics and the inset. See Exporting for audio and cancellation limits.")
        }
    }

    private var editing: some View {
        section {
            h("Moving around")
            p("Space plays and pauses; J/K/L shuttle. Drag the playhead handle, the scrub bar at the bottom, or anywhere on the waveform lane to scrub. Clicking a clip or a sentence in the script panel selects it and jumps the playhead — the timeline, script panel and review queue all follow one playhead.")
            p("Before talking-head takes are added, the Transcript tab shows script sentences marked ≈ at the same estimated times as Plan Coverage; click a line to jump there. These rough lines cannot be edited or exported as subtitles; after Build cut, the tab uses the recorded transcript.")
            h("Trimming")
            p("Hover a clip edge until the resize cursor appears, then drag. The clip resizes under the pointer, a see-through ghost keeps the length you are removing, a red line marks the moving edge, and a badge shows the change in seconds. Trimming a talking-head clip ripples the talking-head track: the clip keeps its start, and every later talking-head clip slides by the change together with its narration. B-roll, screencasts and other tracks stay put. Other clips stop at their neighbours. A trim also stops at the ends of the media and where a sliding clip would run into one that does not slide, so it never overwrites anything. Release to apply; the timeline shows the result at once. The In−/In+/Out−/Out+ buttons nudge by 100 ms; ←/→ nudge the selected boundary (in/out toggle above) by one frame.")
            h("Restructuring")
            p("V selects the Selection tool. Shift-click adds clips, and dragging empty space selects a rectangle. Drag a clip body to move the selected group and its linked components. Drag edges to trim. Double-click a clip to open its Clip panel. Backspace deletes selected clips.")
            p("A selects Track Select Forward. Shift-A selects Track Select Backward and keeps that direction until you change tools. Click to select clips after or before the pointer across every unlocked track. Hold Shift during the pointer gesture to select only the clicked track and its linked components. Drag to slide the group while keeping its spacing. Sliding stops at fixed clips.")
            p("R selects Rate Stretch. Drag a clip's right edge to change its whole-frame duration and speed while keeping its source range and start. Linked audio and video stretch together. C selects Razor. Click a clip to split it and its linked group at the pointer. Shift-click splits all eligible unlocked groups in one edit. Command-K or the Split button splits at the playhead. Exact clip boundaries make no cut. Merge→ joins adjacent compatible pieces.")
            p("Click a gap before or between clips to select it. Delete or Backspace closes the gap by moving later clips on that track and their linked audio or video to the left. Other tracks stay in place. Locked tracks and clips that would overlap prevent the edit. Undo restores the gap.")
            h("Takes and marks")
            p("If a sentence has other scored reads, the Alt menu lists them (take · score) — pick one to swap the whole sentence. Mark flags a sentence “Keep exactly” or “Needs review”; marks survive reprocessing and export as Premiere markers, next to a marker at the start of each script section. ⇧-click adds or removes clips from a multi-selection for bulk marking or merging a run.")
            h("Undo, and what an edit is")
            p("Every gesture becomes one named operation in an edit log stored in the project bundle. ⌘Z / ⇧⌘Z walk that log. Edits survive closing the app and even reprocessing — if a reprocess makes an edit's target disappear, the edit is kept but flagged “orphaned” in the review queue instead of being applied blind.")
        }
    }

    private var flags: some View {
        section {
            p("Everything in the review queue is one of these. The first group needs a decision from you; the second group is the engine showing its work — automatic trims that are usually right but worth an ear. Click any row to jump there; tick it off once you're happy.")
            h("Needs a decision")
            flag("Low confidence",
                 "The matcher wasn't sure this clip is the right read — its score fell below the confidence bar.",
                 "Play it. If it's wrong, swap the take via Alt, trim it, or re-record.")
            flag("Uncovered sentences",
                 "No confident take was found for this script sentence, so it's missing from the cut.",
                 "Check whether you actually read it. If you did and it's still missing, the transcriber may have mangled a technical word — add it to the Lexicon and reprocess, or fill the gap manually.")
            flag("Left out: not in the script",
                 "You said a whole line that isn't in the script, so it was left out of the cut. The row shows the words you said. The same line said several times is listed once. Lines with fewer than three new words, most second reads and talk like “let me do that again” are not listed.",
                 "Click Hear to play the line from your recording. Click Put back to add it to the cut (⌘Z undoes that). A line that was put back has no subtitle and no row in the transcript. If you need those, add the line to the script and reprocess. If you don't need the line, tick it off.")
            flag("Bridged sentences (verify by ear)",
                 "The transcriber routinely swallows very short sentences (“Same tool.”). The words are usually still on the take, in the gap between the neighbouring clips — so that gap was kept and marked instead of cutting the sentence out mid-thought.",
                 "Listen to the join. If the sentence really is there, tick it off; if the gap is junk, trim it away or delete it.")
            flag("Possible repeats (verify)",
                 "An audit of the final cut heard the same run of script words twice within a short window. Script-intended repeats (a repeated CTA) trip this too — the flag's note says which sentence it collided with.",
                 "Play both spots. If the same audio genuinely plays twice, delete or trim one copy; if the repetition is in the script, just tick it off.")
            flag("Rescued paraphrases (confirm wording)",
                 "No take matched this sentence's exact wording, but an unclaimed stretch of audio matched it loosely — you likely paraphrased. It was recovered rather than dropped.",
                 "Confirm the recovered read says what the script means. If not, treat it like an uncovered sentence.")
            flag("Orphaned edits",
                 "A manual edit's target clip no longer exists after reprocessing (the new cut chose different clips), so the edit couldn't be re-applied.",
                 "Redo the edit against the new timeline if it still matters; otherwise ignore it.")
            flag("Private text on screen",
                 "Something in a screencast looks like a key, a password, an email address or a secret code. The app keeps only the kind, the time and the place, never the text itself.",
                 "Look at that moment. If it is private, cut it out or cover it; if it is harmless, tick it off.")
            h("Automatic trims to confirm")
            flag("Ad-libs (kept & marked)",
                 "You said one or two extra words inside a script sentence. They were kept in place. With three or more, the cut can stop in the middle of the sentence or leave it out. A whole extra line is left out too. “Left out: not in the script” shows what was left out.",
                 "Decide whether they belong. Cut them out if not.")
            flag("Trimmed restarts (confirm)",
                 "A false start at the head of a sentence (“So the— So the point is…”) was trimmed, keeping the complete read.",
                 "Confirm the join sounds clean.")
            flag("Collapsed retakes (confirm)",
                 "Inside one selected read there was a wordless gap big enough to mean a mid-sentence redo or mumble — superseded audio that would have played as a hang. It was collapsed.",
                 "Confirm nothing you wanted is gone; restore with Pause or a trim if the join is too tight.")
            flag("Tightened pauses (confirm)",
                 "A silence longer than the maximum pause was compressed down to a natural length. The audio wasn't touched — only the dead air shortened.",
                 "If you wanted the dramatic pause, the Pause button gives it back.")
            h("Worth a look before export")
            flag("Cut report (worth a look)",
                 "The app read the clips, zooms, highlights, graphics and script sections. It lists stretches over 20 seconds with no change, clips under 15 frames, and chapter names or places a viewer may miss. Time under a full-screen graphic does not count. The line at the top of Review shows four numbers about the cut.",
                 "Click a row to watch that moment. These are hints: nothing is changed or blocked, so tick off what you meant.")
        }
    }

    private var chat: some View {
        section {
            h("What the chat is")
            p("Chat is a panel on the right, in the place of the Clip or AI edit panel. Open it with the Chat button in the toolbar or with Command-J. Ask about the open project in plain words. The AI looks up what it needs: the clips on the timeline, the narration and the screencast transcripts, the script, the files in the media bin and the footage map. It can look at stills of any file with video. It can move the playhead, play a stretch and stop it, zoom the timeline to a stretch and change the selection, and it changes the timeline when you ask for a change.")
            p("While the chat is open, a click on a clip, a drag or a paste keeps it open. The Clip panel opens from its toolbar button, from Properties, or with a double-click on a clip.")
            h("Asking")
            p("Return sends the message. Shift-Return makes a new line. Command-Return also sends while the cursor is in the message box. Stop ends an answer and keeps the text written so far; a change the answer already made stays. You can keep editing while the chat answers. Send is off while Plan Coverage, an AI edit or Build cut runs, because the chat cannot read the project then; the line under the message box says why.")
            p("You can paste or drop up to four PNG or JPEG pictures into the message box, or paste a screenshot from the clipboard. Each picture is made at most 1568 pixels on its long side and saved with the project; one that is still over 8 MB is refused. The AI opens the pictures of your newest message before it answers, so they go to your AI provider. Click a picture to see it large in Quick Look; its cross removes it before you send.")
            p("Each answer shows the model, the time it took, and its cost (Claude Code) or its token count (Codex). The answer itself may take up to 30 minutes and 150 look-ups. During that time a waiting Plan Coverage run does not start and the Lexicon window cannot save. Stop ends the answer at once.")
            h("Pointing at a moment or a clip")
            p("A message can point at a moment or at clips on the timeline. Type @ and a time, like @3:42, @1:02:03 or @3:42.5, and then a space. Or press Shift-Command-J (Add to Chat in the Edit menu): it adds the selected clips, or the playhead when nothing is selected. The + button in the message box does the same, and a clip's right-click menu has Add to Chat for that clip. Each reference shows as a pill above the text. Its cross removes it, and so does deleting its @ word from the text. A message holds up to 20 references. A plain 3:42 without the @ is understood by the AI but is not a reference.")
            p("A reference follows its footage. A time points at the talking head under it; a clip points at that clip. In a sent message and in an answer a reference is a chip: click it to move the playhead to where that footage is now. If the footage is gone, or is on the timeline more than once, the chip turns grey and a line says so. A chip keeps the words it had when it was sent. If you edit the timeline while an answer is written, the times in that answer stay plain text.")
            p("An answer can show small pictures of a file at a moment, with the file name and time under each one. Several in a row form a strip. Click a picture to open that file in the player at that moment, paused. The pictures are drawn on this Mac from your files. If the file is gone, the picture shows File not found.")
            p("The chat can look at the finished picture of the timeline, as the viewer shows it with zooms, highlights, graphics and the talking-head card. A picture of the timeline in an answer shows the timeline as it is now. Click it to move the playhead there. The chat can add and change zooms and highlights. Each change is one Undo step and shows in the Clip panel. Its zooms and highlights keep the sizes and lengths of the automatic ones, and a highlight under the talking-head card switches the card off for that clip. When a screencast that is switched off for the AI is on screen at a moment, the chat does not look there.")
            h("Changing the timeline")
            p("Ask for a change in plain words, like \"At 3:42 use the screencast instead of the graphic\" or \"Cut this sentence\". The chat applies a clear edit request without asking you to confirm. A box in the answer shows what was changed: the AI's one-sentence summary and, under it, the editor's own count of the clips that were removed, added, shortened or moved, with the tracks and the time range, or notes describing a track change or transcript fix. One answer may make several changes, and the box shows one row for each as it lands. Every timeline change is one step in the history. When available, Undo in the box takes back every timeline change of that answer. The Undo button in the toolbar, or Command-Z with the cursor outside the message box, takes back one change. Redo brings that change back. The box keeps its Undo button until the timeline changes again, then stays as a record. If you changed the timeline by hand between two changes of the answer, the box refuses Undo and tells you why. Use Undo in the Edit menu.")
            p("When two or more choices fit equally well, the chat can ask you to choose. It shows the question and a card for each choice, with pictures when available. Clicking a card sends a message like \"Option 2: The settings page\". You can also type a different answer. Once a newer message is sent, the cards stop responding.")
            p("The chat can offer a job instead of doing it: redo a section with a note, add zooms and highlights, map footage, export the Premiere XML, or process the project again after a Lexicon change. The answer shows a card with a Run button. Nothing runs until you click it, and the app’s usual checks apply. A card stops working once the timeline changes or you send a newer message. When the job ends, the card shows one line, and the chat hears about it with your next message.")
            p("The chat can put a stretch of any file of the project on a track, delete clips or a part of them, move, trim and split clips, change their speed, and switch a clip's sound off or on. It cannot change opacity, fades, position, choose another read of a sentence, or change the script, the media bin or Settings, and it never starts an export, a render or a paid run. It puts no footage onto V1 or A1 and does not change the speed of narration.")
            p("The chat can also add, rename, mute, lock, hide, move and delete tracks, set a track's gain, close a gap on one track, fix a word in the narration transcript, and read and change the Lexicon. Ask to undo or redo steps, for example \"Undo the last two changes\". This uses the same history as Command-Z, including changes you made by hand. The answer names each step and has no Undo button of its own. Lexicon changes are saved immediately, outside Undo. The answer lists the old and new values and offers to process the project again. Wait for jobs to finish before asking the chat to change the Lexicon. If a chat change makes an open Lexicon draft stale, close the window and open it again before saving.")
            p("Cutting narration works as in a text editor. When the chat deletes a clip on V1 or A1, or makes one shorter, that stretch of time goes on every track and everything after it moves up, so screencasts, graphics and sound stay in sync with the voice. A clip on another track that lies across the cut loses only the cut part. The box then reads, for example, \"Cut 3.9 s from every track at 2:04\". Deleting a screencast, a graphic or a sound clip leaves a hole and moves nothing. The chat cannot make a narration clip longer.")
            p("A locked track protects its clips. Ask the chat to unlock the track before changing its clips. A cut needs every track that has clips in the cut stretch or after it to be unlocked. One request holds up to 12 steps, names up to 50 clips, removes or shortens at most 50 clips in all, and places stretches of up to 120 seconds. If you edit by hand while the chat answers, your edit is kept and the chat reads the timeline again first. While an export, a render, a quality check, a transcription or footage mapping runs, a change waits up to 15 seconds and is then refused with the reason; ask again when the job is done. No new background transcription starts while an answer is being written.")
            p("Stop does not take a change back. When an answer is stopped, fails or runs out of time after it changed the timeline, its changes stay, the answer shows \"The timeline was changed\" and offers Undo when available, and the button under it reads \"Ask again (changes the timeline again)\".")
            h("What is sent, and to whom")
            p("The chat uses the model chosen in the menu next to Send. It starts with the model from Settings and then keeps its own choice. Changing it does not change the model for Plan Coverage or the AI edit. Your messages and the parts of the project the AI looks up go to the company behind that tool: Anthropic for Claude Code, OpenAI for Codex. This includes clip lists, transcripts, the script, file names, footage map lines, history steps, Lexicon entries and the stills the chat looks at. The chat can send up to 24 stills per answer, up to 512 pixels wide, or up to 1280 pixels wide for a close-up of part of the frame. The chat sends no sound. A screencast that is switched off gives the AI its name and length only. Its transcript, footage map and pictures stay on this Mac. If a Codex model cannot read pictures, the answer says so.")
            h("Memory and history")
            p("Each chat has its own memory. The AI gets all its messages and edit summaries since the last compaction, without a message-count or character cap. Tool results are not replayed; the AI can look them up again. Failed or stopped answers are marked as unfinished. Longer chats cost more and can reach the model's context limit.")
            p("The title at the top opens the chat list, newest first. New chat and /clear start a fresh conversation and keep the old one in that list. You can switch, read and type while another chat answers. Only one chat answers at a time; its answer stays in the chat that started it. Open that chat to Stop it.")
            p("Type /compact to sum up what was asked, what changed and what is still open. A Claude chat uses Claude Haiku (claude-haiku-5-5) for it. A Codex chat uses its own model at the lowest effort. Earlier messages stay visible; open the Compacted line to read the summary. Future turns use that summary, all messages after it and the current state and references of earlier edits. Nothing changes if compaction fails. Other slash commands show help and are never sent to the AI.")
            p("The bar above the message box shows how full the model's memory (its context window) is. While an answer runs it shows the AI company's own count. Between answers it shows an estimate for the next answer, marked ~. The bar turns amber at 70% and red at 85%. Between answers it says \"Start a new chat soon\" at 70% or more. At 85% the next answer starts by summing up the chat. If that fails, the chat shows a warning and still answers. Right after a summary the bar estimates the summary, retained edit lines and messages after it, so it can rise at the next answer. After switching models, the bar shows tokens only until that model has answered once. If the new model's window is too small and the answer fails as too long, use /compact or start a new chat.")
            p("Chats are saved as separate files in the project's chats folder, outside Undo. Existing chat.json history is split at New chat lines and the original is kept as chat.json.migrated-… . No messages are silently dropped. Drafts stay in memory while switching chats and are not saved when the project closes. Start a new chat before changing the AI tool or switching a screencast off if earlier quoted footage should not be sent again.")
            p("If the app quits or another project is opened in the middle of an answer, the engine tries to save the words written so far as a stopped answer. A crash can leave only the question, shown with “No answer was saved for this message.” and Try again. Try again sends the same question once more. If the engine stops, open the project again before trying again.")
        }
    }

    private var tuning: some View {
        section {
            h("Engine tuning (gear button, or ⌘,)")
            p("The knobs behind the cut live per-project: pause lengths kept after sentences and paragraphs, breath handles around cuts, how aggressive restart/retake detection is, rescue thresholds. Defaults are tuned against real edits; change them when the feel is consistently off — e.g. cuts feel rushed → raise the pause after sentences. Save & Reprocess re-runs the cut with the new values (the transcription cache makes this fast). Only values you changed are stored (settings.json in the bundle); Reset to Defaults removes the file.")
            h("Lexicon (Lexicon button in the toolbar)")
            p("The Lexicon sheet lists dictionary words and their spoken forms together. Click a row to rename a word, change whether it is sent to transcription, or add and remove spoken forms. Dictionary words stay saved even without spoken forms. Save only keeps your changes without running anything. Spoken forms use free matching when transcripts are cached. A dictionary change can transcribe recordings again: the sheet names the engine and file count, marks ElevenLabs work as paid, and names that work on the run button. Silent and switched-off screencasts are excluded. Saved talking-head source transcripts in raw AI projects stay unchanged; start a new project to transcribe those takes again.")
            h("Force a take")
            p("An overrides.json in the bundle can pin specific sentences to a specific take. Usually the Alt menu is the better tool; overrides exist for scripted, repeatable choices.")
        }
    }

    private var export: some View {
        section {
            h("Export (⌘E)")
            p("Choose one or more formats and click Export. Files are saved in the project’s exports folder. Existing files are kept; new copies get (1), (2), and so on. The completion dialog lists the files that were written with their warnings, names every format that was not exported and why, and can reveal the files in Finder. A flexible track arrangement cannot be exported to OTIO; the Export window shows why before you start.")
            h("Chapter times")
            p("Chapter times (TXT) writes chapters.txt: one line per script section, with the time of the section’s first spoken word in the current cut, rounded to the nearest second. The first chapter is always 0:00, sections with no narration on the timeline are left out, and chapters follow the order of the video. It needs a script with headings. When the project is linked to a video folder, the first sequence’s file is also saved there as chapters.txt, for the video description; other sequences keep theirs only in the exports folder. If that file was changed outside The Gray Cut, the app asks before it replaces it, and Keep leaves it alone.")
            h("Screencast transcripts")
            p("Screencast transcripts (TXT) writes screencasts.txt: one block per screencast, headed by the file name, with a timed line for each sentence. The words come from the transcription made with the project dictionary, so add a missing name to the dictionary and export again instead of fixing the file by hand. A screencast without sound is listed with a note. The export waits until every screencast is transcribed, and it works in a project that has only screencasts. When the project is linked to a video folder, the first sequence’s file is also saved there as input/screencasts.txt, where the script workflow reads it; other sequences keep theirs only in the exports folder. If that file was changed outside The Gray Cut, the app asks before it replaces it, and Keep leaves it alone.")
            h("Subtitles and words")
            p("Subtitles splits each sentence of the current transcript into short pieces; Word-by-word subtitles uses one word per cue. A piece never runs past the end of a sentence or a cut. Both SRT and TXT include start and end timestamps for the current cut. TXT puts one piece or word per line, preceded by its timestamps.")
            p("When Subtitles is ticked, the Export window shows Subtitle pieces. Max characters per line caps each line (42 by default). Lines picks one or two lines per piece; SRT keeps the line break and TXT joins the lines with a space. Breaks land after punctuation or a pause when they can, and pieces are kept close in length. Minimum duration stretches a short piece, but never into the next piece or past its clip. Gap between pieces leaves that many frames empty before the next piece when there is room. These settings apply to every project.")
            p("Captions: the Captions button under the player draws the words of the open sequence over the picture, in the player, in the MP4 and, as a movie on its own track, in the XML. Each sequence has its own switch and look; a new short starts with captions on. Captions follow cuts and word fixes by themselves. In a tall sequence they sit in one place, just below the middle of the phone screen, while a screencast or the face plays.")
            h("Premiere XML")
            p("Exports the cut as an FCP7-dialect XML that Premiere imports as a sequence with your clips, cuts and markers (from Mark, and at the start of each script section). The clips reference your original take files — your footage is not re-encoded, so you finish with full quality. The app makes small movies only for highlights and captions, so such an export takes longer. This is the intended path: rough cut here, finesse in Premiere.")
            p("XML keeps the original inset footage editable in Talking Head Edit, with one common speaker clip in Talking Head Inset for finishing across all cuts. The inset has square corners and no border; add a stroke in Premiere if you want one. On V1, the talking-head clips of each script section arrive nested as 1, 2, 3 and so on. Later V1 timing edits in Premiere do not update the independent inset; finish timing in the app and export XML again.")
            h("DaVinci Resolve XML")
            p("Exports the same cut for DaVinci Resolve, as a second file with Resolve in its name. In Resolve, choose File > Import > Timeline… and pick that file. Import each file into a new Resolve project, because an import can change the size of the timelines already in the project. Zooms, positions, crops, fades, links and sound levels come along. The Premiere XML stays as it is, so you can export both.")
            p("Resolve gets a flat timeline: script sections arrive as plain clips instead of nests. The small talking head is a row of cropped clips on its own track, one for each cut, without a spare. Resolve does not keep track names. Grade and key the clips in Resolve, and finish timing in the app first.")
            h("Private text on screen")
            p("Before an XML or MP4 export, the app reads the screencasts on the timeline and looks for keys, passwords, email addresses and long secret codes. This happens on your Mac, four times for each second of footage, and only once for footage it has already checked. You can cancel it; the next export continues where it stopped.")
            p("Each hit is listed in Review, and the export warns you about the ones you have not reviewed. The export never stops because of a hit. An XML export also lists the hits, with their time and place, in the redactions file next to it. The check can miss text that is very small, blurred or on screen for less than a quarter of a second, so watch the video yourself before you publish it.")
            h("OTIO")
            p("OpenTimelineIO includes talking head, screencasts, and motion graphics on separate video tracks, with graphics above screencasts. It includes overlay speed but no audio track. XML also keeps those layers separate. OTIO has no fades, opacity, zooms, highlights, captions or small talking head. XML carries sound levels and fades as settings that you can edit. Check the result in your NLE.")
            h("Rendered MP4")
            p("Output QA can listen to the MP4 of a plain narration cut in the first sequence. It does not work for an MP4 with screencasts, graphics, the small talking head, captions, green screen, HDR video or any change on the tracks. The app makes those from the preview picture and audio mix. Rendering uses a temporary output and replaces the destination on completion. Cancellation removes the unfinished render. Completed files from an earlier format in the same export remain if a later format fails or is cancelled.")
            h("Reprocessing and recovery")
            p("Reprocessing replays saved edits over the new cut. An edit whose target disappeared is flagged as orphaned. Saved source-generation transcripts remain fixed. If history cannot be read or validated, use the recovery options or restore a project backup; do not remove history files to force a reset. Project saves and exports are not one transaction across every file.")
        }
    }

    private var shortcuts: some View {
        section {
            h("Keyboard")
            ForEach(shortcutRows, id: \.0) { r in
                HStack(alignment: .top, spacing: 14) {
                    Text(r.0).font(.system(size: 12.5, design: .monospaced)).bold()
                        .foregroundColor(GC.text).frame(width: 110, alignment: .leading)
                    Text(r.1).font(.system(size: 13)).foregroundColor(GC.muted)
                }
                .padding(.vertical, 1)
            }
            h("Mouse")
            ForEach(mouseRows, id: \.0) { r in
                HStack(alignment: .top, spacing: 14) {
                    Text(r.0).font(.system(size: 12.5)).bold()
                        .foregroundColor(GC.text).frame(width: 150, alignment: .leading)
                    Text(r.1).font(.system(size: 13)).foregroundColor(GC.muted)
                }
                .padding(.vertical, 1)
            }
        }
    }

    private let shortcutRows = [
        ("Space", "Play / pause"),
        ("J / K / L", "Reverse · pause · play (tap again to speed up)"),
        ("← / →", "Nudge the selected boundary one frame"),
        ("↑ / ↓", "Hop back or forward to the nearest cut"),
        ("⇧⌘C", "Copy the playhead time, like 3:42.633"),
        ("V / A / R / C", "Selection / Track Select Forward / Rate Stretch / Razor"),
        ("⇧A", "Track Select Backward; pointer Shift limits selection to one track"),
        ("⌘K", "Split the clip at the playhead"),
        ("D", "Select the clip at the playhead"),
        ("⌫ / ⌦", "Delete the selected clip(s)"),
        ("⌘Z / ⇧⌘Z", "Undo / redo an edit"),
        ("⌘E", "Export…"),
        ("⌘L", "Link or unlink the selected clip's video and audio"),
        ("⌘C / ⌘X / ⌘V", "Copy, cut, or paste the selected clips"),
        ("⇧⌘V", "Paste Insert and make room on every track"),
        ("⇧⌘A", "Add an audio track below the selected clip's track"),
        ("↩", "Rename the selected clip's track"),
        ("M / S", "Mute / solo the selected clip's audio track"),
        ("⌥⌘↑ / ⌥⌘↓", "Move the selected clip's track up / down"),
        ("⌘⌫", "Delete the selected clip's track"),
        ("⌘I / ⇧⌘I", "Add media / import motion graphics"),
        ("T", "Clip panel: toggle Talking head; use the Visible switch for visibility"),
        ("[ / ]", "Clip panel: slower / faster by 0.25×"),
        ("⌥↑ / ⌥↓", "Clip panel: previous / next clip on the lane"),
        ("⇧⌘R", "Clip panel: show the clip's file in Finder"),
        ("⌘J", "Open the chat and put the cursor in its message box"),
        ("⇧⌘J", "Add the selected clips, or the playhead, to the chat message"),
        ("↩ / ⇧↩", "Chat message box: send / new line"),
        ("⌘,", "Engine tuning"),
        ("⌘?", "This help"),
    ]

    private let mouseRows = [
        ("Click clip / sentence", "Select and jump the playhead there"),
        ("Double-click clip", "Open the Clip panel"),
        ("Drag clip edge", "Trim (ghost previews the change)"),
        ("Drag clip body", "Slip the source window"),
        ("⇧-click / drag empty space", "Toggle clips / select clips in a rectangle"),
        ("Pinch / ⌥-scroll", "Zoom the timeline"),
        ("Drag waveform / scrub bar", "Scrub the playhead"),
    ]

    // MARK: building blocks

    private func section(@ViewBuilder _ body: () -> some View) -> some View {
        VStack(alignment: .leading, spacing: 10, content: body)
    }

    private func h(_ s: String) -> some View {
        Text(s).font(.system(size: 14, weight: .semibold)).foregroundColor(GC.text)
            .padding(.top, 6)
    }

    private func p(_ s: String) -> some View {
        Text(s).font(.system(size: 13)).foregroundColor(GC.muted)
            .fixedSize(horizontal: false, vertical: true)
            .lineSpacing(2.5)
    }

    private func flag(_ name: String, _ meaning: String, _ action: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(name).font(.system(size: 13, weight: .semibold)).foregroundColor(GC.text)
            Text(meaning).font(.system(size: 13)).foregroundColor(GC.muted)
                .fixedSize(horizontal: false, vertical: true).lineSpacing(2)
            (Text("What to do: ").bold() + Text(action))
                .font(.system(size: 12.5)).foregroundColor(GC.muted)
                .fixedSize(horizontal: false, vertical: true).lineSpacing(2)
        }
        .padding(10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 8).fill(GC.surface))
        .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(GC.border, lineWidth: 0.5))
    }
}

@MainActor
extension AppModel {
    func openHelp(_ topic: HelpView.Topic) {
        helpTopic = topic
        showHelp = true
    }
}
