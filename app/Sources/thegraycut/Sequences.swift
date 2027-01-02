import AppKit
import AVFoundation
import SwiftUI

enum MainSequence { static let id = "main" }

struct OpenSequences: Codable, Equatable {
    var tabs: [String]
    var active: String
}

struct SequenceInfo: Decodable, Identifiable, Equatable {
    let id: String
    let name: String
    var width: Int?
    var height: Int?
    var captions: SequenceCaptions?
    var shortsLayout: ShortsLayout?
    var tall: Bool { (height ?? 0) > (width ?? 0) }
}

struct SequenceCaptions: Decodable, Equatable {
    let on: Bool
    let style: String
}

struct CaptionLookChoice: Decodable, Identifiable, Equatable {
    let id: String
    let name: String
}

struct SequencesReply: Decodable {
    let sequences: [SequenceInfo]
    let open: String
    var captionLooks: [CaptionLookChoice]?
    var defaultLook: String?
}

struct SequenceCreated: Decodable { let sequence: SequenceInfo }

struct SequenceDeleted: Decodable { let warnings: [String] }

struct SequenceOpened: Decodable {
    let summary: AlignSummary
    let warnings: [String]
    let seconds: Double
}

struct SequencePreview {
    var timeline: Timeline?
    var item: AVPlayerItem?
    weak var owner: EngineClient?
    var video: AVVideoComposition?
    var sources: [AVURLAsset] = []
    var audioTrackIDs: [String: CMPersistentTrackID] = [:]
    var captionStyle: ShortsCaptionStyle?
    var greenScreen: GreenScreenConfiguration?
}

struct SequenceSnapshot {
    weak var engine: EngineClient?
    var player: AVPlayer?
    var timeline: Timeline?
    var spans: [ScriptSpan] = []
    var summary: AlignSummary?
    var autoScript: AutoScript?
    var words: [OutputWord] = []
    var transcriptCues: [TranscriptCue] = []
    var originalCues: [TranscriptCue] = []
    var feedbackNotes: [FeedbackNote] = []
    var keepConstraints: [KeepConstraint] = []
    var aiRuns: [AIRunInfo] = []
    var runReview: AIRunDetails?
    var aiSummary = ""
    var editLog: [OpRecord] = []
    var canUndo = false
    var canRedo = false
    var editRevision = 0
    var transcriptRevision = 0
    var reviewItems: [ReviewItem] = []
    var reviewCounts: [String: Int] = [:]
    var cutNumbers = ""
    var brollSections: [ScriptSection] = []
    var estimatedSectionRanges: [String: [SpokenRange]] = [:]
    var sectionScriptName: String?
    var capabilities: [String: String] = [:]
    var brollNotes = ""
    var includeTalkingHead = true
    var hideHeadOnZooms = false
    var brollSelection: Set<String> = []
    var brollResult: BrollRunResult?
    var insetSources: [InsetSourceInfo] = []
    var sequenceWarnings: [String] = []
    var playheadS = 0.0
    var preview = SequencePreview()
}

struct FetchedSequence {
    let snapshot: SequenceSnapshot
    let media: BrollMediaReply?
    let problem: String?
}

extension AppModel {
    static let wrongSequence = -32012
    static let duplicateText = "The copy gets the same clips, word fixes and tracks, with a fresh undo history. Motion graphics clips are left out, because they belong to the first sequence."
    static let deleteText = "Its folder moves to the Trash. You can put it back from the Trash by hand."

    var sequenceBlocker: String? {
        if switchingSequence { return "A sequence is opening." }
        if phase != .review { return "Wait for the project to open." }
        if aiBusy { return "The AI edit is running. Wait for it to finish." }
        if cameraRunning { return "The camera is framing the short. Wait for it to finish." }
        if brollBusy || coveragePlanning { return "A Fill or Plan Coverage run is going. Wait for it to finish." }
        if footageMapping { return "Footage mapping is running. Wait for it to finish." }
        if isExporting { return "An export is running. Wait for it to finish." }
        if graphicsRun?.isActive == true { return "A graphics render is running. Wait for it to finish." }
        if chat.turn != nil { return "A chat answer is running. Wait for it to finish." }
        if brollMutationCount > 0 || !mediaSwitchPending.isEmpty { return "Wait for the current edit to finish." }
        if engine?.operationBesidesMediaPreparation != nil { return "The engine is busy. Wait for it to finish." }
        return nil
    }

    var shortsStartBlocker: String? {
        sequenceBlocker ?? (brollPreparationInFlight || engine?.runsOperation == true
            ? "Screencasts are still being transcribed. Wait for them to finish." : nil)
    }

    var firstSequenceBlocker: String? {
        activeSequenceID == MainSequence.id ? nil : "Works only in the first sequence (\(sequenceName(MainSequence.id)))."
    }

    var exportName: String {
        activeSequenceID == MainSequence.id ? projectName
            : sequenceName(activeSequenceID).replacingOccurrences(of: "/", with: "-").replacingOccurrences(of: ":", with: "-")
    }

    func sequenceName(_ id: String) -> String {
        sequences.first { $0.id == id }?.name ?? (id == MainSequence.id ? "Main" : id)
    }

    @discardableResult
    func switchSequence(to id: String) async -> Bool {
        if id == activeSequenceID { return true }
        if shortsBuilder.building.contains(id) { errorMessage = buildingShortText(id); return false }
        if let blocker = sequenceBlocker {
            errorMessage = "Could not switch sequences: \(blocker)"
            return false
        }
        guard let engine else { return false }
        switchingSequence = true
        defer { switchingSequence = false; openingSequenceID = nil }
        if brollSettingsUnsaved {
            do { try await sendBrollSettings(on: engine) }
            catch { if self.engine === engine { errorMessage = "Could not save the Plan Coverage settings: \(error)" } }
            guard self.engine === engine else { return false }
        }
        let start = DispatchTime.now()
        func elapsed() -> Double { Double(DispatchTime.now().uptimeNanoseconds - start.uptimeNanoseconds) / 1e9 }
        let previous = activeSequenceID
        sequenceSnapshots[previous] = captureSequence()
        sequenceEpoch += 1
        let epoch = sequenceEpoch
        func current() -> Bool { self.engine === engine && sequenceEpoch == epoch }
        func restartShownWork() {
            scheduleBrollWork()
            prepareShownAudio()
            refreshStaleCaptions()
            if timeline?.tall != nil { Task { await prepareUnpreparedInsets() } }
        }
        func showPrevious() {
            if let back = sequenceSnapshots.removeValue(forKey: previous) { showSequence(back) }
            activeSequenceID = previous
            restartShownWork()
        }
        resetSequenceTransients()
        var shown = 0.0
        let cached = sequenceSnapshots.removeValue(forKey: id)
        let kept = cached.flatMap { $0.engine === engine && $0.preview.greenScreen == currentGreenScreen ? $0 : nil }
        if let kept {
            showSequence(kept)
            activeSequenceID = id
            shown = elapsed()
        } else {
            openingSequenceID = id
        }
        let opened: SequenceOpened
        do { opened = try await engine.call("sequences.open", ["id": id], as: SequenceOpened.self) }
        catch {
            guard current() else { return false }
            if kept != nil { sequenceSnapshots[id] = captureSequence() }
            showPrevious()
            errorMessage = "Could not switch sequences: \(error)"
            return false
        }
        guard current() else { return false }
        engine.setSequence(id)
        if kept != nil {
            async let log = try? engine.call("edits.list", as: EditLog.self)
            async let fresh = try? engine.call("timeline.get", as: Timeline.self)
            let (revision, latest) = await (log?.revision, fresh)
            guard current() else { return false }
            if revision != editRevision || !Self.sameContent(latest, timeline) {
                do {
                    let fetched = try await fetchSequence(summary: opened.summary, using: engine, waitForAudio: false)
                    guard current() else { return false }
                    var snapshot = fetched.snapshot
                    snapshot.playheadS = min(playheadS, snapshot.timeline?.totalSeconds ?? 0)
                    showSequence(snapshot)
                    adoptFetched(fetched)
                } catch {
                    guard current() else { return false }
                    errorMessage = "Could not refresh “\(sequenceName(id))”: \(error)"
                }
            } else {
                await refreshBroll()
                guard current() else { return false }
                if let settings = try? await engine.call("broll.settings.get", as: BrollSettings.self) {
                    guard current() else { return false }
                    brollNotes = settings.notes
                    includeTalkingHead = settings.includeTalkingHead ?? true
                    hideHeadOnZooms = settings.hideHeadOnZooms ?? false
                    assignIfChanged(\.brollSelection, Set(settings.selectedSectionIds).intersection(Set(brollSections.map { $0.id })))
                }
            }
        } else {
            do {
                let fetched = try await fetchSequence(summary: opened.summary, using: engine, waitForAudio: false)
                guard current() else { return false }
                var snapshot = fetched.snapshot
                if let cached, cached.engine === engine {
                    snapshot.playheadS = min(cached.playheadS, snapshot.timeline?.totalSeconds ?? 0)
                }
                showSequence(snapshot)
                activeSequenceID = id
                shown = elapsed()
                adoptFetched(fetched)
            } catch {
                guard current() else { return false }
                if (try? await engine.call("sequences.open", ["id": previous])) != nil, current() {
                    engine.setSequence(previous)
                    showPrevious()
                    errorMessage = "Could not open “\(sequenceName(id))”: \(error)"
                    return false
                }
                guard current() else { return false }
                showSequence(SequenceSnapshot(engine: engine))
                activeSequenceID = id
                errorMessage = "The sequence opened but could not be shown: \(error)"
            }
        }
        guard current() else { return false }
        sequenceWarnings = opened.warnings
        restartShownWork()
        if !sequenceTabs.contains(id) { sequenceTabs.append(id) }
        saveOpenSequences()
        let wall = elapsed()
        lastSequenceSwitch = (opened.seconds, wall, shown)
        NSLog("sequence switch %@ engine %.3f s app %.3f s shown %.3f s", id, opened.seconds, wall, shown)
        return true
    }

    static func sameContent(_ a: Timeline?, _ b: Timeline?) -> Bool {
        var a = a, b = b
        a?.audioPaths = nil
        b?.audioPaths = nil
        return a == b
    }

    func refreshSequences() async {
        guard let engine, let reply = try? await engine.call("sequences.list", as: SequencesReply.self),
              self.engine === engine else { return }
        sequences = reply.sequences
        captionLooks = reply.captionLooks ?? []
        defaultCaptionLook = reply.defaultLook ?? ""
        let ids = Set(reply.sequences.map(\.id))
        var tabs = sequenceTabs.filter { ids.contains($0) }
        if ids.contains(activeSequenceID), !tabs.contains(activeSequenceID) { tabs.append(activeSequenceID) }
        sequenceTabs = tabs.isEmpty ? [MainSequence.id] : tabs
        forgetSequences(except: Set(sequenceTabs))
        if OpenSequences(tabs: sequenceTabs, active: activeSequenceID) != savedOpenSequences { saveOpenSequences() }
    }

    @discardableResult
    func openSequenceTab(_ id: String) async -> Bool {
        let added = !sequenceTabs.contains(id)
        if added { sequenceTabs.append(id) }
        if await switchSequence(to: id) { return true }
        if added { sequenceTabs.removeAll { $0 == id } }
        return false
    }

    func closeSequenceTab(_ id: String) async {
        guard !switchingSequence, sequenceTabs.count > 1, let index = sequenceTabs.firstIndex(of: id) else { return }
        if id == activeSequenceID {
            guard await switchSequence(to: sequenceTabs[index > 0 ? index - 1 : index + 1]) else { return }
        }
        sequenceTabs.removeAll { $0 == id }
        forgetSequences(except: Set(sequenceTabs))
        saveOpenSequences()
    }

    var newSequenceName: String {
        let names = Set(sequences.map(\.name))
        return "Sequence \(((sequences.count + 1)...).first { !names.contains("Sequence \($0)") }!)"
    }

    func createSequence(tall: Bool) async {
        if let id = await createSequence(newSequenceName, ["shape": tall ? "tall" : "wide"]) { renamingSequenceID = id }
    }

    func createSequence(_ name: String, _ size: [String: Any]) async -> String? {
        if let blocker = sequenceBlocker { errorMessage = "Could not create the sequence: \(blocker)"; return nil }
        guard let engine else { return nil }
        do {
            let created = try await engine.call("sequences.create", size.merging(["name": name]) { $1 }, as: SequenceCreated.self)
            await refreshSequences()
            guard self.engine === engine else { return nil }
            await openSequenceTab(created.sequence.id)
            return created.sequence.id
        } catch {
            showError("Could not create the sequence: \(error)", from: engine)
            return nil
        }
    }

    func duplicateActiveSequence() async {
        if let blocker = sequenceBlocker { errorMessage = "Could not duplicate the sequence: \(blocker)"; return }
        guard confirmSequenceChange("Duplicate “\(sequenceName(activeSequenceID))”?", Self.duplicateText, "Duplicate"),
              let engine else { return }
        do {
            let copy = try await engine.call("sequences.duplicate", ["id": activeSequenceID], as: SequenceCreated.self)
            await refreshSequences()
            guard self.engine === engine else { return }
            await openSequenceTab(copy.sequence.id)
        } catch { showError("Could not duplicate the sequence: \(error)", from: engine) }
    }

    func renameSequence(_ id: String, to name: String) async {
        let name = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !name.isEmpty, name != sequenceName(id), let engine else { return }
        do {
            _ = try await engine.call("sequences.rename", ["id": id, "name": name])
            await refreshSequences()
        } catch { showError("Could not rename the sequence: \(error)", from: engine) }
    }

    func deleteSequence(_ id: String) async {
        guard id != MainSequence.id, id != activeSequenceID else { return }
        if shortsBuilder.building.contains(id) { errorMessage = buildingShortText(id); return }
        if let blocker = sequenceBlocker { errorMessage = "Could not delete the sequence: \(blocker)"; return }
        guard confirmSequenceChange("Delete “\(sequenceName(id))”?", Self.deleteText, "Delete"), let engine else { return }
        do {
            let deleted = try await engine.call("sequences.delete", ["id": id], as: SequenceDeleted.self)
            guard self.engine === engine else { return }
            sequenceTabs.removeAll { $0 == id }
            forgetSequences(except: Set(sequenceTabs))
            saveOpenSequences()
            await refreshSequences()
            if !deleted.warnings.isEmpty { showError("Deleted, but: \(deleted.warnings.joined(separator: " "))", from: engine) }
        } catch { showError("Could not delete the sequence: \(error)", from: engine) }
    }
}

struct SequencePreset: Identifiable {
    let id: String
    let width: String
    let height: String

    static let all = [SequencePreset(id: "Wide 1080p", width: "1920", height: "1080"),
                      SequencePreset(id: "Wide 4K", width: "3840", height: "2160"),
                      SequencePreset(id: "Tall 1080 × 1920", width: "1080", height: "1920")]
    static let blank = all + [SequencePreset(id: "Square 1080 × 1080", width: "1080", height: "1080"),
                              SequencePreset(id: "4:5 1080 × 1350", width: "1080", height: "1350")]
}

struct NewSequenceSheet: View {
    @EnvironmentObject private var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @State var name: String
    @State private var width = SequencePreset.all[0].width
    @State private var height = SequencePreset.all[0].height
    @State private var creating = false
    @State private var refused = false

    private var tutorial: Bool { model.has("talking_head") }
    private var presets: [SequencePreset] { tutorial ? SequencePreset.all : SequencePreset.blank }

    private var preset: Binding<String?> {
        Binding(get: { presets.first { $0.width == width && $0.height == height }?.id },
                set: { id in
                    guard let picked = presets.first(where: { $0.id == id }) else { return }
                    (width, height) = (picked.width, picked.height)
                })
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("New Sequence").font(.system(size: 18, weight: .bold))
            TextField("Name", text: $name).textFieldStyle(GCFieldStyle())
            Picker("Preset", selection: preset) {
                ForEach(presets) { Text($0.id).tag(Optional($0.id)) }
                if preset.wrappedValue == nil { Text("Custom").tag(String?.none) }
            }
            HStack(spacing: 10) {
                TextField("Width", text: $width).textFieldStyle(GCFieldStyle())
                Text("×").foregroundColor(GC.muted)
                TextField("Height", text: $height).textFieldStyle(GCFieldStyle())
            }
            Text(tutorial ? "Wide sequences are 16:9 with even sides, from 640 × 360 to 3840 × 2160. Tall sequences are always 1080 × 1920."
                 : "Use even numbers from 360 to 3840. One side must be 2160 or less.")
                .font(.caption).foregroundColor(GC.muted).fixedSize(horizontal: false, vertical: true)
            if refused { ErrorNotice(inSheet: true) }
            HStack {
                Button("Cancel") { clearRefusal(); dismiss() }.keyboardShortcut(.cancelAction).disabled(creating)
                Spacer()
                Button("Create") {
                    creating = true
                    clearRefusal()
                    Task {
                        refused = await model.createSequence(name, ["width": number(width), "height": number(height)]) == nil
                        creating = false
                        if !refused { dismiss() }
                    }
                }
                .buttonStyle(GCButtonStyle(variant: .primary)).keyboardShortcut(.defaultAction)
                .disabled(creating || name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
        }
        .padding(28).frame(width: 460).foregroundColor(GC.text).background(GC.surface)
        .buttonStyle(GCButtonStyle())
    }

    private func number(_ text: String) -> Int { Int(text.trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0 }

    private func clearRefusal() {
        if refused { model.errorMessage = nil }
        refused = false
    }
}

struct SequenceRow: View {
    @EnvironmentObject var model: AppModel
    let info: SequenceInfo
    @State private var draft = ""
    @FocusState private var focused: Bool

    var body: some View {
        HStack(spacing: 9) {
            Image(systemName: info.tall ? "rectangle.portrait" : "rectangle").font(.system(size: 13)).foregroundColor(GC.muted)
                .frame(width: 22, height: 22)
            BuildingShortSpinner(builder: model.shortsBuilder, id: info.id)
            VStack(alignment: .leading, spacing: 1) {
                if model.renamingSequenceID == info.id {
                    TextField("Sequence name", text: $draft).textFieldStyle(.plain).font(.system(size: 12.5)).focused($focused)
                        .padding(.horizontal, 3)
                        .overlay(RoundedRectangle(cornerRadius: 3).strokeBorder(GC.accent, lineWidth: 1))
                        .onAppear { draft = info.name; DispatchQueue.main.async { focused = true } }
                        .onSubmit { finishRename(draft) }
                        .onExitCommand { finishRename(nil) }
                } else {
                    Text(info.name).font(.system(size: 12.5)).foregroundColor(GC.text).lineLimit(1)
                }
                Text(subtitle).font(.system(size: 11)).foregroundColor(GC.muted).lineLimit(1)
            }
            Spacer(minLength: 0)
            if info.id == MainSequence.id {
                Image(systemName: "lock").font(.system(size: 10)).foregroundColor(GC.dim).help("The first sequence cannot be deleted")
            }
            if model.sequenceTabs.contains(info.id) {
                Circle().fill(GC.muted).frame(width: 5, height: 5).help("Open in a tab")
            }
        }
        .padding(.horizontal, 6).frame(height: 34)
        .background(RoundedRectangle(cornerRadius: 6).fill(info.id == model.activeSequenceID ? GC.selRow : .clear))
        .contentShape(Rectangle())
        .onTapGesture(count: 2) { Task { await model.openSequenceTab(info.id) } }
        .contextMenu {
            Button("Open in Tab") { Task { await model.openSequenceTab(info.id) } }
            Button("Rename") { model.renamingSequenceID = info.id }
            Button("Duplicate…") { Task { await model.duplicateActiveSequence() } }
                .disabled(info.id != model.activeSequenceID)
                .help("Open the sequence to duplicate it.")
            Button("Delete…") { Task { await model.deleteSequence(info.id) } }
                .disabled(info.id == MainSequence.id || info.id == model.activeSequenceID)
                .help(info.id == MainSequence.id ? "The first sequence cannot be deleted." : "Switch to another sequence before deleting this one.")
        }
    }

    private var subtitle: String {
        guard let width = info.width, let height = info.height else { return info.tall ? "Tall" : "Wide" }
        return "\(info.tall ? "Tall" : "Wide") · \(width)×\(height)"
    }

    private func finishRename(_ name: String?) {
        guard model.renamingSequenceID == info.id else { return }
        model.renamingSequenceID = nil
        if let name { Task { await model.renameSequence(info.id, to: name) } }
    }
}

struct SequenceTabStrip: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        HStack(spacing: 2) {
            ForEach(model.sequenceTabs, id: \.self) { SequenceTab(id: $0) }
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 8).frame(height: 28)
        .background(GC.mainBg)
        .overlay(alignment: .bottom) { Rectangle().fill(GC.border2).frame(height: 0.5) }
    }
}

private struct SequenceTab: View {
    @EnvironmentObject var model: AppModel
    let id: String
    @State private var hover = false

    var body: some View {
        let active = id == model.activeSequenceID
        let blocker = active ? nil : model.sequenceBlocker
        HStack(spacing: 5) {
            Button { Task { await model.switchSequence(to: id) } } label: {
                HStack(spacing: 5) {
                    if model.openingSequenceID == id { ProgressView().controlSize(.mini) }
                    if model.sequences.first(where: { $0.id == id })?.tall == true {
                        Image(systemName: "rectangle.portrait").font(.system(size: 10))
                    }
                    Text(model.sequenceName(id)).font(.system(size: 12)).lineLimit(1)
                }.frame(maxHeight: .infinity).contentShape(Rectangle())
            }
            .buttonStyle(.plain).disabled(blocker != nil).help(blocker ?? model.sequenceName(id))
            if model.sequenceTabs.count > 1 {
                Button { Task { await model.closeSequenceTab(id) } } label: {
                    Image(systemName: "xmark").font(.system(size: 8, weight: .semibold))
                }
                .buttonStyle(.plain).opacity(hover ? 1 : 0)
                .help("Close the tab. The sequence stays in the Sequences group.")
            }
        }
        .foregroundColor(active ? GC.text : GC.muted)
        .padding(.horizontal, 10)
        .background(active ? GC.surface : .clear)
        .overlay(alignment: .bottom) { if active { Rectangle().fill(GC.accent).frame(height: 2) } }
        .onHover { hover = $0 }
    }
}

struct SequenceWarningsBar: View {
    @EnvironmentObject var model: AppModel
    @State private var expanded = false

    var body: some View {
        let count = model.sequenceWarnings.count
        VStack(alignment: .leading, spacing: 3) {
            HStack(spacing: 6) {
                Button { expanded.toggle() } label: {
                    HStack(spacing: 6) {
                        Image(systemName: "chevron.down").font(.system(size: 8, weight: .semibold))
                            .rotationEffect(.degrees(expanded ? 0 : -90))
                        Text("⚠ \(count) \(count == 1 ? "note" : "notes") when this sequence opened")
                    }.contentShape(Rectangle())
                }.buttonStyle(.plain)
                Spacer(minLength: 0)
                Button("Dismiss") { model.sequenceWarnings = [] }.buttonStyle(.plain).foregroundColor(GC.muted)
            }
            if expanded {
                ForEach(Array(model.sequenceWarnings.enumerated()), id: \.offset) { Text("•  \($0.element)").padding(.leading, 14) }
            }
        }
        .font(.system(size: 11.5)).foregroundColor(GC.text)
        .padding(.horizontal, 12).padding(.vertical, 5)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(GC.warn.opacity(0.12))
    }
}

private struct BuildingShortSpinner: View {
    @EnvironmentObject var model: AppModel
    @ObservedObject var builder: ShortsBuilder
    let id: String

    var body: some View {
        if builder.building.contains(id) { ProgressView().controlSize(.mini).help(model.buildingShortText(id)) }
    }
}
