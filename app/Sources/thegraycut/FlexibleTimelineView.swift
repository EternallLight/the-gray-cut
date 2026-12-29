import AppKit
import SwiftUI
import UniformTypeIdentifiers

struct TrackGap: Equatable {
    let trackId: String
    let startFrame: Int
    let endFrame: Int
}

extension AppModel {
    var selectedTrackClip: TrackClip? { timeline?.trackLayout?.clips.first { $0.id == selectedTrackClipID } }

    func trackGap(on trackID: String, at frame: Int) -> TrackGap? {
        guard frame >= 0, let layout = timeline?.trackLayout, layout.tracks.contains(where: { $0.id == trackID }) else { return nil }
        let lane = layout.clips.filter { $0.trackId == trackID }
        guard !lane.contains(where: { $0.startFrame <= frame && frame < $0.startFrame+$0.durationFrames }),
              let end = lane.map(\.startFrame).filter({ $0 > frame }).min() else { return nil }
        let start = lane.map { $0.startFrame+$0.durationFrames }.filter { $0 <= frame }.max() ?? 0
        return TrackGap(trackId: trackID, startFrame: start, endFrame: end)
    }

    func selectTrackGap(on trackID: String, at frame: Int) {
        clearSelection()
        if let gap = trackGap(on: trackID, at: frame) { timelineSelection = .gap(gap) }
    }

    var playingTrackClip: TrackClip? {
        guard let timeline, let layout = timeline.trackLayout else { return nil }
        let order = Dictionary(uniqueKeysWithValues: layout.tracks.enumerated().filter { $0.element.visible }.map { ($0.element.id, $0.offset) })
        let frame = playheadS*Double(timeline.timebase) + 1e-6
        return layout.clips.filter { $0.kind == "video" && order[$0.trackId] != nil && $0.visible && !$0.suppressed && $0.opacity > 0 && Double($0.startFrame) <= frame && frame < Double($0.startFrame+$0.durationFrames) }
            .max { (order[$0.trackId] ?? 0) < (order[$1.trackId] ?? 0) }
    }

    func selectTrackClip(_ clip: TrackClip, extending: Bool = false, revealInspector: Bool = true) {
        if extending {
            let group = timeline?.trackLayout?.linkedClipIDs([clip.id]) ?? [clip.id]
            let current = timeline?.trackLayout?.linkedClipIDs(selectedClipIDs) ?? selectedClipIDs
            let ids = current.isSuperset(of: group) ? selectedClipIDs.subtracting(group) : selectedClipIDs.union([clip.id])
            setClipSelection(ids, primary: clip.id)
        } else {
            setClipSelection([clip.id], primary: clip.id)
        }
        brollOverlayLaneActive = clip.originKind == "overlay"
        if revealInspector { revealClipPanel() }
    }

    func addDefaultClipFades() {
        let ids = selectedTrackClips.filter { $0.kind == "video" }.map(\.id)
        guard !ids.isEmpty else { return }
        editTracks(["action": "default_fades", "clip_ids": ids], expectedRevision: editRevision)
    }

    func setClipOpacity(_ clip: TrackClip, expectedRevision: Int? = nil, on owner: EngineClient? = nil) {
        editTracks(["action": "clip_opacity", "clip_id": clip.id, "opacity": clip.opacity,
                    "video_fade_in_frames": clip.videoFadeInFrames ?? 0, "video_fade_out_frames": clip.videoFadeOutFrames ?? 0], expectedRevision: expectedRevision, on: owner)
    }

    func trimTrackClip(_ clip: TrackClip, edge: String, deltaSeconds: Double) {
        if let trim = trackTrim(clip, edge: edge) { commit(trim, frames: trim.frames(deltaSeconds)) }
    }

    fileprivate func trackTrim(_ clip: TrackClip, edge: String) -> TrackTrim? {
        guard let timeline, let layout = timeline.trackLayout else { return nil }
        let rate = Double(max(timeline.timebase, 1))
        let clips = layout.clips.map { clip in landingClips.first { $0.id == clip.id } ?? clip }
        guard let clip = clips.first(where: { $0.id == clip.id }) else { return nil }
        let group = clips.filter { $0.id == clip.id || clip.linkId != nil && $0.linkId == clip.linkId }
        let required = Set(layout.tracks.filter(\.required).map(\.id))
        let head = group.first { $0.kind == "video" && $0.originKind == "segment" && required.contains($0.trackId) }
        let trimmed = Set(group.map(\.id))
        let later = head.map { head in Set(clips.filter { $0.trackId == head.trackId && $0.startFrame >= head.startFrame+head.durationFrames }.map(\.id)).subtracting(trimmed) } ?? []
        let links = Set(clips.filter { later.contains($0.id) }.compactMap(\.linkId))
        let slid = clips.filter { !trimmed.contains($0.id) && (later.contains($0.id) || $0.linkId.map(links.contains) == true) }
        let moving = group+slid, movingIDs = trimmed.union(slid.map(\.id))
        let fixed = Dictionary(grouping: clips.filter { !movingIDs.contains($0.id) }, by: \.trackId)
        func room(_ c: TrackClip) -> (before: Int, after: Int) {
            let lane = fixed[c.trackId] ?? [], end = c.startFrame+c.durationFrames
            return (c.startFrame-(lane.map { $0.startFrame+$0.durationFrames }.filter { $0 <= c.startFrame }.max() ?? 0),
                    (lane.map(\.startFrame).filter { $0 >= end }.min() ?? .max)-end)
        }
        var lower = Int.min, upper = Int.max
        for c in group {
            let media = timeline.assets[c.assetId]?.durationS ?? mediaEntries.first { $0.asset.id == c.assetId }?.asset.durationS ?? .infinity
            let source = edge == "in" ? c.sourceIn.seconds : media-c.sourceOut.seconds
            lower = max(lower, 1-c.durationFrames)
            upper = min(upper, Int(min(1e15, (source*rate/clip.speed+1e-9).rounded(.down))), edge == "in" && head == nil ? room(c).before : room(c).after)
        }
        for c in slid { lower = max(lower, -room(c).before); upper = min(upper, room(c).after) }
        return TrackTrim(clip: clip, edge: edge, rate: rate, revision: editRevision, owner: engine, ripple: head != nil, trimmed: trimmed, sliding: movingIDs.subtracting(trimmed), moving: moving,
                         limits: min(lower, 0)...max(upper, 0), lock: layout.tracks.first { track in track.locked && moving.contains { $0.trackId == track.id } })
    }

    fileprivate func commit(_ trim: TrackTrim, frames: Int) {
        if let lock = trim.lock { toast = Toast(kind: .error, title: "Can't trim the clip", detail: lockMessage(lock)); return }
        let landed = trim.live(trim.clip, frames: frames)
        guard frames != 0, let edit = editTracks(["action": "trim", "clip_id": trim.clip.id,
                                                   "source_in_s": landed.sourceIn.seconds, "source_out_s": landed.sourceOut.seconds], expectedRevision: trim.revision, on: trim.owner, basis: .latest) else { return }
        land(trim.moving.map { trim.live($0, frames: frames) }, until: edit)
    }

    func toggleTrackClipLink(_ clip: TrackClip) {
        let linking = clip.linkId == nil
        editTracks(["action": linking ? "link" : "unlink", "clip_id": clip.id]) { _ in
            self.toast = Toast(kind: .success, title: linking ? "Linked video and audio" : "Unlinked video and audio", offersUndo: true)
        }
    }

    @discardableResult
    func editTracks(_ values: [String: Any], expectedRevision: Int? = nil, on owner: EngineClient? = nil, basis: QueuedEditBasis = .saved,
                    then done: @escaping (EditResult) -> Void = { _ in }) -> Task<Void, Never>? {
        guard canEditTimeline, let engine, owner == nil || owner === engine else { return nil }
        let op = values.merging(["kind": "timeline_edit"]) { _, new in new }
        let link = queueEdit(on: engine, expectedRevision: expectedRevision ?? editRevision, basis: basis) { revision in
            let result = await self.sendEdit(op, on: engine, expectedRevision: revision)
            if let result { done(result) }
            return result
        }
        return Task { _ = await link.value }
    }

    func land(_ clips: [TrackClip], until edit: Task<Void, Never>) {
        landingClips = landingClips.filter { old in !clips.contains { $0.id == old.id } } + clips
        Task { await edit.value; landingClips.removeAll(where: clips.contains) }
    }

    func placeMedia(_ entry: MediaEntry, on track: TimelineTrack, at start: Int) -> Bool {
        guard track.kind == "audio" ? entry.role == "audio" : entry.asset.width > 0 else {
            toast = Toast(kind: .error, title: "Can't place the clip here", detail: "Choose a track compatible with this source.")
            return false
        }
        guard !track.locked else {
            toast = Toast(kind: .error, title: "Can't place the clip here", detail: lockMessage(track))
            return false
        }
        let rate = Double(max(timeline?.timebase ?? 30, 1))
        let duration = Int((entry.asset.durationS*rate).rounded(.down))
        guard let edit = editTracks(["action": "place", "asset_id": entry.asset.id, "track_id": track.id, "start_frame": start]) else { return false }
        land([TrackClip(id: "landing:\(UUID().uuidString)", originId: "", originKind: "placed", kind: track.kind, trackId: track.id,
                        assetId: entry.asset.id, startFrame: start, durationFrames: duration, sourceIn: Rational(num: 0, den: Int(rate)), sourceOut: Rational(num: duration, den: Int(rate)),
                        speed: 1, visible: true, opacity: 1, policy: "source", talkingHead: false, suppressed: false)], until: edit)
        return true
    }

    var selectedTrack: TimelineTrack? {
        selectedTrackClip.flatMap { clip in timeline?.trackLayout?.tracks.first { $0.id == clip.trackId } }
    }

    func trackLabel(_ track: TimelineTrack) -> String { "\(trackCode(track.id)) \(track.name)" }

    func lockMessage(_ track: TimelineTrack) -> String { "\(trackLabel(track)) is locked. Unlock it to edit its clips." }

    func perform(_ command: TrackCommand, on track: TimelineTrack) {
        guard canEditTimeline, command.applies(to: track) else { return }
        switch command {
        case .addVideo: addTrack("video", anchor: track)
        case .addAudio: addTrack("audio", anchor: track)
        case .rename: renamingTrackID = track.id
        case .mute: setTrack(track, "muted", !track.muted)
        case .solo: toggleSolo(track)
        case .moveUp: moveTrack(track, "up")
        case .moveDown: moveTrack(track, "down")
        case .delete: deleteTrack(track)
        }
    }

    func addTrack(_ kind: String, anchor: TimelineTrack? = nil) {
        var values: [String: Any] = ["action": "add_track", "track_kind": kind]
        if let anchor, anchor.kind == kind { values["anchor_track_id"] = anchor.id }
        guard let tracks = timeline?.trackLayout?.tracks, let edit = editTracks(values, then: { result in
            guard let id = result.log.last.map({ "track:\($0.id)" }),
                  let track = result.timeline.trackLayout?.tracks.first(where: { $0.id == id }) else { return }
            self.trackRevealID = id
            self.toast = Toast(kind: .success, title: "Added \(self.trackCode(id)) · \(track.name)", offersUndo: true)
        }) else { return }
        let index = anchor.flatMap { anchor in tracks.firstIndex { $0.id == anchor.id && $0.kind == kind } }.map { $0+1 }
            ?? (kind == "video" ? (tracks.lastIndex { $0.kind == "video" }.map { $0+1 } ?? 0) : tracks.count)
        var number = tracks.filter { $0.kind == kind }.count+1
        while tracks.contains(where: { $0.name == "\(kind.capitalized) \(number)" }) { number += 1 }
        let placeholder = TimelineTrack(id: "landing:\(UUID().uuidString)", kind: kind, name: "\(kind.capitalized) \(number)", muted: false, gainDb: 0)
        timeline?.trackLayout?.tracks.insert(placeholder, at: index)
        trackRevealID = placeholder.id
        Task { await edit.value; timeline?.trackLayout?.tracks.removeAll { $0.id == placeholder.id } }
    }

    func setTrack(_ track: TimelineTrack, _ setting: String, _ value: Any) {
        editTracks(["action": "track_settings", "track_id": track.id, setting: value], basis: .latest)
    }

    func renameTrack(_ track: TimelineTrack, to name: String) {
        let name = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !name.isEmpty, name != track.name else { return }
        guard name.count <= 60 else { toast = Toast(kind: .error, title: "Track names need 1 to 60 characters"); return }
        setTrack(track, "name", name)
    }

    func toggleSolo(_ track: TimelineTrack) {
        soloTrackIDs.formSymmetricDifference([track.id])
        if let timeline { Task { await applyInsetTimeline(timeline) } }
    }

    func moveRefusal(_ track: TimelineTrack, _ direction: String) -> Toast? {
        guard let peers = timeline?.trackLayout?.tracks.filter({ $0.kind == track.kind }),
              let index = peers.firstIndex(where: { $0.id == track.id }) else { return nil }
        let next = index + ((direction == "up") == (track.kind == "video") ? 1 : -1)
        let neighbor = peers.indices.contains(next) ? peers[next] : nil
        if let fixed = [track, neighbor].compactMap({ $0 }).first(where: \.required) {
            return Toast(kind: .error, title: "\(trackLabel(fixed)) can't be moved",
                         detail: "It stays the \(fixed.kind == "video" ? "bottom video" : "top audio") track.")
        }
        guard neighbor == nil else { return nil }
        return Toast(kind: .error, title: "\(trackLabel(track)) can't move \(direction)",
                     detail: "It is already the \(direction == "up" ? "top" : "bottom") \(track.kind) track.")
    }

    func moveTrack(_ track: TimelineTrack, _ direction: String) {
        if let refusal = moveRefusal(track, direction) { toast = refusal; return }
        editTracks(["action": "move_track", "track_id": track.id, "direction": direction])
    }

    func deleteTrack(_ track: TimelineTrack) {
        guard !track.required else {
            toast = Toast(kind: .error, title: "\(trackLabel(track)) can't be deleted",
                          detail: "Every project needs one \(track.kind == "video" ? "talking-head" : "narration") track.")
            return
        }
        let title = "Deleted \(trackCode(track.id)) · \(track.name)"
        let count = timeline?.trackLayout?.clips.filter { $0.trackId == track.id }.count ?? 0
        editTracks(["action": "remove_track", "track_id": track.id, "delete_contents": count > 0]) { _ in
            self.toast = Toast(kind: .success, title: title, detail: count == 0 ? nil : "\(count) clip\(count == 1 ? "" : "s") removed with it", offersUndo: true)
        }
    }
}

enum TrackCommand: Int, CaseIterable {
    case addVideo, addAudio, rename, mute, solo, moveUp, moveDown, delete

    init?(_ event: NSEvent, modifiers: NSEvent.ModifierFlags) {
        let typed = event.keyCode == 51 ? KeyEquivalent.delete.character : event.charactersIgnoringModifiers?.lowercased().first
        guard let command = Self.allCases.first(where: { $0 != .addVideo && $0.key.character == typed && $0.modifiers == modifiers }) else { return nil }
        self = command
    }

    var key: KeyEquivalent {
        switch self {
        case .addVideo: "v"
        case .addAudio: "a"
        case .rename: .return
        case .mute: "m"
        case .solo: "s"
        case .moveUp: .upArrow
        case .moveDown: .downArrow
        case .delete: .delete
        }
    }

    var modifiers: NSEvent.ModifierFlags {
        switch self {
        case .addVideo, .addAudio: [.command, .shift]
        case .moveUp, .moveDown: [.command, .option]
        case .delete: .command
        case .rename, .mute, .solo: []
        }
    }

    // A disabled NSMenu item still swallows its key, breaking text fields.
    var menuBarKey: String { [.addVideo, .rename, .mute, .solo, .delete].contains(self) ? "" : String(key.character) }

    var menuBarTitle: String {
        switch self {
        case .addVideo: "Add Video Track"
        case .addAudio: "Add Audio Track"
        case .rename: "Rename Track…"
        case .mute: "Mute Track"
        case .solo: "Solo Track"
        case .moveUp: "Move Track Up"
        case .moveDown: "Move Track Down"
        case .delete: "Delete Track"
        }
    }

    func applies(to track: TimelineTrack) -> Bool { ![.mute, .solo].contains(self) || track.kind == "audio" }
}

private extension View {
    func shortcut(_ command: TrackCommand) -> some View {
        var modifiers: EventModifiers = []
        if command.modifiers.contains(.command) { modifiers.insert(.command) }
        if command.modifiers.contains(.shift) { modifiers.insert(.shift) }
        if command.modifiers.contains(.option) { modifiers.insert(.option) }
        return keyboardShortcut(command == .addVideo ? nil : KeyboardShortcut(command.key, modifiers: modifiers))
    }
}

@MainActor
func trackMenu(_ track: TimelineTrack?, model: AppModel) -> NSMenu {
    let menu = NSMenu()
    menu.autoenablesItems = false
    @discardableResult
    func add(_ title: String, _ symbol: String, _ command: TrackCommand? = nil, enabled: Bool = true, action: @escaping () -> Void) -> NSMenuItem {
        let item = TrackMenuItem(title: title, action: #selector(TrackMenuItem.invoke), keyEquivalent: command.flatMap { $0 == .addVideo ? nil : String($0.key.character) } ?? "")
        item.target = item
        item.handler = action
        item.keyEquivalentModifierMask = command?.modifiers ?? []
        item.image = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)
        item.isEnabled = model.canEditTimeline && enabled
        menu.addItem(item)
        return item
    }
    if let track {
        menu.addItem(withTitle: "\(model.trackCode(track.id)) · \(track.name)", action: nil, keyEquivalent: "").isEnabled = false
    }
    add(track?.kind == "video" ? "Add video track above" : "Add video track", "film", .addVideo) {
        if let track { model.perform(.addVideo, on: track) } else { model.addTrack("video") }
    }
    add(track?.kind == "audio" ? "Add audio track below" : "Add audio track", "waveform", .addAudio) {
        if let track { model.perform(.addAudio, on: track) } else { model.addTrack("audio") }
    }
    guard let track else { return menu }
    menu.addItem(.separator())
    add("Rename…", "pencil", .rename) { model.perform(.rename, on: track) }
    if track.kind == "video" {
        add("Visible", "eye") { model.setTrack(track, "visible", !track.visible) }.state = track.visible ? .on : .off
        add("Lock", "lock") { model.setTrack(track, "locked", !track.locked) }.state = track.locked ? .on : .off
    } else {
        add("Mute", "speaker.slash", .mute) { model.perform(.mute, on: track) }.state = track.muted ? .on : .off
        add("Solo", "headphones", .solo) { model.perform(.solo, on: track) }.state = model.soloTrackIDs.contains(track.id) ? .on : .off
    }
    menu.addItem(.separator())
    add("Move up", "arrow.up", .moveUp, enabled: model.moveRefusal(track, "up") == nil) { model.perform(.moveUp, on: track) }
    add("Move down", "arrow.down", .moveDown, enabled: model.moveRefusal(track, "down") == nil) { model.perform(.moveDown, on: track) }
    menu.addItem(.separator())
    add("Delete track", "trash", .delete, enabled: !track.required) { model.perform(.delete, on: track) }
    if track.required {
        menu.addItem(withTitle: track.kind == "video" ? "The talking-head track is required." : "Narration is required.", action: nil, keyEquivalent: "").isEnabled = false
    }
    return menu
}

private final class TrackMenuItem: NSMenuItem {
    var handler: (() -> Void)?
    @objc func invoke() { handler?() }
}

private struct TrackMenuButton: NSViewRepresentable {
    let track: TimelineTrack?
    let model: AppModel
    let code: String?
    let enabled: Bool

    func makeNSView(context: Context) -> MenuButton {
        let button = MenuButton()
        button.isBordered = false
        button.imagePosition = .imageOnly
        button.sendAction(on: .leftMouseDown)
        button.target = button
        button.action = #selector(MenuButton.showMenu)
        return button
    }

    func updateNSView(_ button: MenuButton, context: Context) {
        button.image = NSImage(systemSymbolName: track == nil ? "plus" : "ellipsis", accessibilityDescription: nil)
        button.setAccessibilityLabel(code.map { "\($0) track options" } ?? "Add track")
        button.isEnabled = enabled
        button.buildMenu = { trackMenu(track, model: model) }
    }

    final class MenuButton: NSButton {
        var buildMenu: (() -> NSMenu)?
        @objc func showMenu() {
            buildMenu?().popUp(positioning: nil, at: NSPoint(x: 0, y: bounds.maxY + 2), in: self)
        }
    }
}

struct FlexibleTimelineView: View {
    #if DEBUG
    static var benchBodyEvaluations = 0
    static var benchInputEvaluations = 0
    static var benchClipViewEvaluations = 0
    static var benchFilmstripEvaluations = 0
    static var benchBuiltClips: [String: Set<String>] = [:]
    static var benchBuiltLabels: Set<Int> = []
    static var benchSlide = 0.0
    static var benchVisibilityEvaluations = 0
    #endif
    @EnvironmentObject var model: AppModel
    var body: some View {
        #if DEBUG
        let _ = { Self.benchInputEvaluations += 1 }()
        #endif
        TrackTimeline(model: model, inputs: TimelineInputs(model), zoom: model.timelineZoom).equatable()
    }
}

private struct TimelineInputs: Equatable {
    let tool: TimelineTool
    let tracks: [TimelineTrack]
    let clips: [TrackClip]
    let overlays: [OverlayClip]
    let segments: [Segment]
    let assetNames: [String: String]
    let mediaRoles: [String: String]
    let mediaStamps: [String: String]
    let timebase: Int
    let totalSeconds: Double
    let selection: TimelineSelection
    let gestureGeneration: Int
    let revision: Int
    let landingClips: [TrackClip]
    let waveformRates: [String: Int]
    let waveformPeaks: [String: [Double]]
    let brollSections: [ScriptSection]
    let soloTrackIDs: Set<String>
    let renamingTrackID: String?
    let trackRevealID: String?
    let trackDropTarget: String?
    let brollPlacementSeconds: Double?
    let brollDragMediaID: String?
    let dragDuration: Double?
    let dragWidth: Int?
    let dragRole: String?
    let canEdit: Bool
    let revealGen: Int
    let aiEditMode: Bool
    let draftAssetIDs: Set<String>

    @MainActor init(_ model: AppModel) {
        tool = model.timelineTool
        tracks = model.timeline?.trackLayout?.tracks ?? []
        clips = model.timeline?.trackLayout?.clips ?? []
        overlays = model.timeline?.overlays ?? []
        segments = model.timeline?.segments ?? []
        assetNames = model.timeline?.assets.mapValues(\.filename) ?? [:]
        mediaRoles = Dictionary(model.mediaEntries.map { ($0.asset.id, $0.role) }, uniquingKeysWith: { first, _ in first })
        mediaStamps = Dictionary(model.mediaEntries.map { ($0.asset.id, "\($0.available) \($0.asset.size) \($0.asset.mtime)") }, uniquingKeysWith: { first, _ in first })
        timebase = model.timeline?.timebase ?? 30
        totalSeconds = model.timeline?.totalSeconds ?? 0
        selection = model.timelineSelection
        gestureGeneration = model.timelineGestureGeneration
        revision = model.editRevision
        landingClips = model.landingClips
        waveformRates = model.waveforms.mapValues(\.rate)
        waveformPeaks = model.waveforms.mapValues(\.peaks)
        brollSections = model.brollSections
        soloTrackIDs = model.soloTrackIDs
        renamingTrackID = model.renamingTrackID
        trackRevealID = model.trackRevealID
        trackDropTarget = model.trackDropTarget
        brollPlacementSeconds = model.brollPlacementSeconds
        brollDragMediaID = model.brollDragMediaID
        let dragMedia = model.mediaEntries.first { $0.id == model.brollDragMediaID }
        dragDuration = dragMedia?.asset.durationS
        dragWidth = dragMedia?.asset.width
        dragRole = dragMedia?.role
        canEdit = model.canEditTimeline
        revealGen = model.revealGen
        aiEditMode = model.aiEditMode
        draftAssetIDs = graphicsDraftAssetIDs(model.timeline?.assets ?? [:], drafts: model.graphicsDraftPaths)
    }
}

private struct TimelineRow: Identifiable {
    let track: TimelineTrack
    let code: String
    let index: Int
    let y: Double
    var id: String { track.id }
    var height: Double { timelineRowHeight(kind: track.kind, code: code) }
}

func timelineRowHeight(kind: String, code: String) -> Double { kind == "audio" ? 40 : code == "V1" ? 56 : 52 }

private struct RowTable {
    static let ruler = 26.0, band = 5.0
    let video: [TimelineRow]
    let audio: [TimelineRow]
    let height: Double
    var rows: [TimelineRow] { video + audio }

    init(tracks: [TimelineTrack], code: (String) -> String) {
        var y = 0.0, index = 0
        func place(_ tracks: [TimelineTrack]) -> [TimelineRow] {
            tracks.map { track in
                let row = TimelineRow(track: track, code: code(track.id), index: index, y: y)
                y += row.height
                index += 1
                return row
            }
        }
        video = place(tracks.filter { $0.kind == "video" }.reversed())
        y += Self.band
        audio = place(tracks.filter { $0.kind == "audio" })
        height = y
    }

    func row(atY y: Double) -> TimelineRow? { rows.last { $0.y <= y } ?? rows.first }
}

struct TrackSnapIndex {
    struct Edge {
        let frame: Int
        let order: Int
    }
    let offsets: [Edge]
    let candidates: [Edge]

    init(offsets: [Int], candidates: [Int]) {
        func edges(_ values: [Int]) -> [Edge] {
            Dictionary(values.enumerated().map { ($0.element, $0.offset) }, uniquingKeysWith: { min($0, $1) })
                .map { Edge(frame: $0.key, order: $0.value) }.sorted { $0.frame < $1.frame }
        }
        self.offsets = edges(offsets)
        self.candidates = edges(candidates)
    }

    func snap(_ frame: Int, tolerance: Double) -> (frame: Int, candidate: Int?) {
        var best: (adjustment: Int, candidate: Edge, offsetOrder: Int)?
        for offset in offsets {
            let target = frame+offset.frame
            var low = 0, high = candidates.count
            while low < high {
                let middle = low+(high-low)/2
                if candidates[middle].frame < target { low = middle+1 } else { high = middle }
            }
            for index in [low-1, low] where candidates.indices.contains(index) {
                let candidate = candidates[index]
                let adjustment = candidate.frame-target
                guard Double(abs(adjustment)) <= tolerance else { continue }
                if let current = best {
                    if abs(adjustment) > abs(current.adjustment) { continue }
                    if abs(adjustment) == abs(current.adjustment) && (candidate.order > current.candidate.order
                        || candidate.order == current.candidate.order && offset.order >= current.offsetOrder) { continue }
                }
                best = (adjustment, candidate, offset.order)
            }
        }
        return (frame+(best?.adjustment ?? 0), best?.candidate.frame)
    }
}

func snapTrackFrame(_ frame: Int, offsets: [Int], candidates: [Int], tolerance: Double) -> (frame: Int, candidate: Int?) {
    var best: (target: Int, adjustment: Int)?
    for target in candidates {
        for offset in offsets {
            let adjustment = target-frame-offset
            if Double(abs(adjustment)) <= tolerance && (best == nil || abs(adjustment) < abs(best!.adjustment)) {
                best = (target, adjustment)
            }
        }
    }
    return (frame+(best?.adjustment ?? 0), best?.target)
}

private struct TrackTrim {
    let clip: TrackClip
    let edge: String
    let rate: Double
    let revision: Int
    let owner: EngineClient?
    let ripple: Bool
    let trimmed: Set<String>
    let sliding: Set<String>
    let moving: [TrackClip]
    let limits: ClosedRange<Int>
    let lock: TimelineTrack?

    func frames(_ seconds: Double) -> Int {
        lock == nil ? min(max(Int((seconds*rate).rounded())*(edge == "in" ? -1 : 1), limits.lowerBound), limits.upperBound) : 0
    }

    func reaches(_ other: TrackClip, within seconds: Double) -> Bool {
        sliding.contains(other.id) && Double(other.startFrame+limits.lowerBound-clip.startFrame-clip.durationFrames) < seconds*rate
    }

    func live(_ other: TrackClip, frames: Int) -> TrackClip {
        var live = other
        if sliding.contains(other.id) { live.startFrame += frames }
        guard trimmed.contains(other.id) else { return live }
        if other.id == clip.id {
            live.durationFrames += frames
            let length = Double(live.durationFrames)/rate*live.speed
            if edge == "out" { live.sourceOut = rational(live.sourceIn.seconds+length) }
            else { live.sourceIn = rational(live.sourceOut.seconds-length) }
        } else {
            let sent = self.live(clip, frames: frames)
            if edge == "out" { live.sourceOut = rational(live.sourceOut.seconds+sent.sourceOut.seconds-clip.sourceOut.seconds) }
            else { live.sourceIn = rational(live.sourceIn.seconds+sent.sourceIn.seconds-clip.sourceIn.seconds) }
            live.durationFrames = Int(((live.sourceOut.seconds-live.sourceIn.seconds)*rate/live.speed).rounded())
        }
        if edge == "in", !ripple { live.startFrame -= frames }
        return live
    }

    private func rational(_ seconds: Double) -> Rational {
        let den = Int(Int32.max)/Int(rate)*Int(rate)
        return Rational(num: Int((seconds*Double(den)).rounded()), den: den)
    }
}

@MainActor
private final class TrimFrames: ObservableObject {
    @Published var frames = 0
    @Published var snap: Int?
}

@MainActor
private final class ClipViewport: ObservableObject {
    @Published private(set) var range = 0.0..<0.0
    @Published var ahead = 0.0

    func show(_ seconds: Range<Double>) {
        let held = NSEvent.pressedMouseButtons & 1 != 0
        let next = held ? min(seconds.lowerBound, range.lowerBound)..<max(seconds.upperBound, range.upperBound) : seconds
        if range != next { range = next }
    }
}

private extension View {
    // A task would act one frame late and show missing clips.
    func inFrame<Value: Equatable>(_ value: Value, _ action: @escaping (Value) -> Void) -> some View {
        onAppear { action(value) }.onChange(of: value, perform: action)
    }
}

private struct CulledClips<Content: View>: View {
    @ObservedObject var viewport: ClipViewport
    let clips: [TrackClip]
    let rate: Double
    @ViewBuilder let content: ([TrackClip]) -> Content

    var body: some View {
        let nearby = clips.filter { Double($0.startFrame+$0.durationFrames)/rate >= viewport.range.lowerBound && Double($0.startFrame)/rate < viewport.range.upperBound+viewport.ahead }
        #if DEBUG
        let _ = FlexibleTimelineView.benchBodyEvaluations += 1
        let _ = clips.first.map { FlexibleTimelineView.benchBuiltClips[$0.trackId] = Set(nearby.map(\.id)) }
        #endif
        content(nearby)
    }
}

private struct Ghost: Equatable {
    struct Move: Equatable {
        let clip: TrackClip
        let track: String
        let frame: Int
    }
    let moves: [Move]
    let valid: Bool
    let message: String
    let snap: Int?
    var displaced: [TrackClip] = []
    var replacedIDs: Set<String> = []
}

@MainActor
private final class HiddenClips: ObservableObject {
    @Published var ids: Set<String> = []
}

@MainActor
private final class GhostStore: ObservableObject {
    let hidden = HiddenClips()
    @Published var ghost: Ghost? {
        didSet {
            let ids = ghost?.replacedIDs ?? []
            if hidden.ids != ids { hidden.ids = ids }
        }
    }
}

private struct InsertSourceVisibility<Content: View>: View {
    @ObservedObject var hidden: HiddenClips
    let id: String
    let content: Content

    var body: some View {
        #if DEBUG
        let _ = FlexibleTimelineView.benchVisibilityEvaluations += 1
        #endif
        content.opacity(hidden.ids.contains(id) ? 0 : 1)
    }
}

private struct SnapLine: View {
    @ObservedObject var ghosts: GhostStore
    @ObservedObject var trim: TrimFrames
    let height: Double
    let scale: Double
    let rate: Double

    var body: some View {
        if let frame = trim.snap ?? ghosts.ghost?.snap {
            Rectangle().fill(GC.accent).frame(width: 1, height: height)
                .offset(x: Double(frame)/rate*scale-0.5)
                .allowsHitTesting(false)
        }
    }
}

private struct GhostLayer: View {
    @ObservedObject var store: GhostStore
    let table: RowTable
    let scale: Double
    let rate: Double

    var body: some View {
        if let ghost = store.ghost {
            ForEach(Array(ghost.moves.enumerated()), id: \.offset) { position, move in
                if let row = table.rows.first(where: { $0.id == move.track }) {
                    GhostBox(valid: ghost.valid, message: position == 0 ? ghost.message : "",
                             width: Double(move.clip.durationFrames)/rate*scale, height: row.height-6)
                        .offset(x: Double(move.frame)/rate*scale, y: row.y+3)
                }
            }
            ForEach(ghost.displaced) { clip in
                if let row = table.rows.first(where: { $0.id == clip.trackId }) {
                    GhostBox(valid: ghost.valid, message: "Insert", width: Double(clip.durationFrames)/rate*scale, height: row.height-6)
                        .offset(x: Double(clip.startFrame)/rate*scale, y: row.y+3)
                }
            }
        }
    }
}

private struct GhostBox: View {
    let valid: Bool
    let message: String
    let width: Double
    let height: Double

    var body: some View {
        let tint = valid ? GC.accent : GC.danger
        RoundedRectangle(cornerRadius: 4).fill(tint.opacity(0.16))
            .overlay(RoundedRectangle(cornerRadius: 4).strokeBorder(tint, lineWidth: 1.5))
            .frame(width: max(4, width), height: height)
            .overlay(alignment: .topLeading) {
                if !message.isEmpty {
                    Text(message).font(.system(size: 10.5, weight: .semibold)).foregroundColor(valid ? GC.onAccent : .white)
                        .padding(.horizontal, 5).padding(.vertical, 1)
                        .background(RoundedRectangle(cornerRadius: 3).fill(tint))
                        .fixedSize().padding(4)
                }
            }
            .allowsHitTesting(false)
    }
}

private struct Sliding<Content: View>: View {
    @ObservedObject var store: TrimFrames
    let x: (Int) -> Double
    let content: Content

    init(store: TrimFrames, x: @escaping (Int) -> Double, @ViewBuilder content: () -> Content) {
        self.store = store
        self.x = x
        self.content = content()
    }

    var body: some View {
        let offset = x(store.frames)
        #if DEBUG
        let _ = FlexibleTimelineView.benchSlide = offset
        #endif
        ZStack(alignment: .topLeading) { content }.transformEffect(CGAffineTransform(translationX: offset, y: 0))
    }
}

private struct TrimLayer<Clip: View>: View {
    @ObservedObject var store: TrimFrames
    let trim: TrackTrim?
    let table: RowTable
    let scale: Double
    let lockMessage: (TimelineTrack) -> String
    let fill: (TrackClip) -> Color
    @ViewBuilder let clip: (TrackClip, TrackClip, TimelineRow) -> Clip

    var body: some View {
        if let trim, let row = table.rows.first(where: { $0.id == trim.clip.trackId }) {
            let frames = store.frames
            let x = { (clip: TrackClip) in Double(trim.edge == "in" ? clip.startFrame : clip.startFrame+clip.durationFrames)/trim.rate*scale }
            let removed = Double(-frames)/trim.rate*scale
            ForEach(trim.moving.filter { trim.trimmed.contains($0.id) }) { original in
                if let lane = table.rows.first(where: { $0.id == original.trackId }) {
                    let live = trim.live(original, frames: frames)
                    clip(original, live, lane).offset(y: lane.y).allowsHitTesting(false).accessibilityHidden(true)
                    if frames < 0 {
                        RoundedRectangle(cornerRadius: 4).fill(fill(original).opacity(0.35))
                            .overlay(RoundedRectangle(cornerRadius: 4).strokeBorder(.white.opacity(0.6), style: StrokeStyle(lineWidth: 1, dash: [3, 2])))
                            .frame(width: removed, height: lane.height-6)
                            .offset(x: trim.edge == "in" && !trim.ripple ? x(live)-removed : Double(live.startFrame+live.durationFrames)/trim.rate*scale, y: lane.y+3)
                    }
                }
            }
            let cut = x(trim.live(trim.clip, frames: frames))
            Rectangle().fill(GC.playhead).frame(width: 2, height: table.height).offset(x: cut-1)
            Text(trim.lock.map(lockMessage) ?? String(format: "%+.2fs", Double(frames)/trim.rate))
                .font(.system(size: 10, weight: .semibold).monospacedDigit()).foregroundColor(.white)
                .padding(.horizontal, 5).padding(.vertical, 2)
                .background(Capsule().fill(GC.playhead))
                .fixedSize()
                .offset(x: cut+5, y: row.y+3)
        }
    }
}

private struct PlayheadFollower: NSViewRepresentable {
    @ObservedObject var transport: Transport
    let model: AppModel
    let blocked: () -> Bool

    func makeNSView(context: Context) -> PassthroughView {
        let view = PassthroughView()
        NotificationCenter.default.addObserver(view, selector: #selector(PassthroughView.scrolled(_:)), name: NSScrollView.didLiveScrollNotification, object: nil)
        return view
    }

    func updateNSView(_ view: PassthroughView, context: Context) { follow(in: view) }

    private func follow(in view: PassthroughView) {
        let mark = (transport.playheadS, model.revealGen), seen = view.lastMark
        view.lastMark = mark
        guard mark != seen, let scroll = view.enclosingScrollView, let catcher = model.timelineZoom.anchor, !blocked(), NSEvent.pressedMouseButtons & 1 == 0,
              ProcessInfo.processInfo.systemUptime-view.lastHandScroll > 1 else { return }
        let lane = scroll.contentView.bounds.width, (level, left) = catcher.shown
        let x = transport.playheadS*level
        let (slack, anchor) = model.isPlaying ? (24.0, 0.1) : (0.0, 0.5)
        guard x < left || x >= left+lane-slack else { return }
        if catcher.zoomWaiting {
            view.lastMark = seen
            DispatchQueue.main.async { catcher.applyWaiting(); follow(in: view) }
        } else { catcher.scroll(toX: x-lane*anchor) }
    }

    static func dismantleNSView(_ view: PassthroughView, coordinator: ()) { NotificationCenter.default.removeObserver(view) }

    final class PassthroughView: NSView {
        var lastHandScroll = -Double.infinity
        var lastMark = (Double.nan, -1)
        override func hitTest(_ point: NSPoint) -> NSView? { nil }
        @objc func scrolled(_ notification: Notification) {
            if notification.object as? NSScrollView === enclosingScrollView {
                lastHandScroll = ProcessInfo.processInfo.systemUptime
            }
        }
    }
}

private struct BackgroundDraft {
    let tool: TimelineTool
    let owner: EngineClient?
    let revision: Int
    let generation: Int
    let modifiers: NSEvent.ModifierFlags
    let scale: Double
    let rate: Double
}

private struct MarqueeDraft {
    let start: CGPoint
    var end: CGPoint
    let initial: Set<String>
    let extending: Bool
    var ids: Set<String>
    var dragged: Bool { hypot(end.x-start.x, end.y-start.y) >= 4 }
    var rectangle: CGRect {
        CGRect(x: min(start.x, end.x), y: min(start.y, end.y), width: abs(end.x-start.x), height: abs(end.y-start.y))
    }
}

@MainActor
private final class MarqueeStore: ObservableObject {
    @Published var draft: MarqueeDraft?
}

private struct MarqueeBox: View {
    @ObservedObject var store: MarqueeStore

    var body: some View {
        if let draft = store.draft, draft.dragged {
            Rectangle().fill(GC.accent.opacity(0.12))
                .overlay(Rectangle().strokeBorder(GC.accent, lineWidth: 1))
                .frame(width: draft.rectangle.width, height: draft.rectangle.height)
                .offset(x: draft.rectangle.minX, y: draft.rectangle.minY-RowTable.ruler)
                .allowsHitTesting(false)
        }
    }
}

private struct TrackTimeline: View, Equatable {
    let model: AppModel
    let inputs: TimelineInputs
    @ObservedObject var zoom: TimelineZoom
    @State private var ghosts = GhostStore()
    @State private var trimming: TrackTrim?
    @State private var moving: ClipMoveDraft?
    @State private var stretching: RateStretchDraft?
    @State private var marquee = MarqueeStore()
    @State private var marqueeIDs: Set<String>?
    @State private var draftGeneration: Int?
    @State private var backgroundCancelled = false
    @State private var background: BackgroundDraft?
    @GestureState private var backgroundActive = false
    @State private var trimFrames = TrimFrames()
    @State private var viewport = ClipViewport()
    private var scale: Double { zoom.pointsPerSecond }
    private var layout: TrackLayout? { model.timeline?.trackLayout }
    private var table: RowTable { RowTable(tracks: layout?.tracks ?? [], code: model.trackCode) }
    private var rate: Double { Double(max(model.timeline?.timebase ?? 30, 1)) }
    private var totalSeconds: Double { model.timeline?.totalSeconds ?? 0 }
    private var width: Double { zoom.stripWidth(totalSeconds: totalSeconds, at: scale) }

    static func == (a: Self, b: Self) -> Bool { a.model === b.model && a.zoom === b.zoom && a.inputs == b.inputs }

    var body: some View {
        #if DEBUG
        let _ = FlexibleTimelineView.benchBodyEvaluations += 1
        #endif
        let table = table
        let clips = Dictionary(grouping: placedClips, by: \.trackId)
        let segments = Dictionary((model.timeline?.segments ?? []).map { ($0.segId, $0) }, uniquingKeysWith: { first, _ in first })
        let roles = Dictionary(model.mediaEntries.map { ($0.asset.id, $0.role) }, uniquingKeysWith: { first, _ in first })
        let type = { (clip: TrackClip) in ClipType(clip, segment: segments[clip.originId], mediaRole: roles[clip.assetId]) }
        let ids = layout?.linkedClipIDs(marqueeIDs ?? model.selectedClipIDs) ?? []
        let selected = { (clip: TrackClip) in ids.contains(clip.id) }
        let sections = sections
        let width = width
        ScrollViewReader { vertical in
            ScrollView(.vertical) {
                HStack(alignment: .top, spacing: 0) {
                    VStack(spacing: 0) {
                        pinned { corner(table) }
                        stack(table) { row in
                            TrackHeader(model: model, row: row, color: barColor(row, clips: clips[row.id] ?? [], type: type),
                                        renaming: inputs.renamingTrackID == row.id, soloed: inputs.soloTrackIDs.contains(row.id), canEdit: inputs.canEdit)
                                .frame(height: row.height).id(row.id)
                        }
                    }.frame(width: 232).hairline(.trailing)
                    ScrollView(.horizontal) {
                        VStack(alignment: .leading, spacing: 0) {
                            pinned {
                                Ruler(width: width, scale: scale, sections: sections, viewport: viewport).equatable()
                                    .contentShape(Rectangle())
                                    .gesture(DragGesture(minimumDistance: 0).onChanged { seek(atX: $0.location.x) })
                            }
                            stack(table) { row in lane(row, clips: clips[row.id] ?? [], segments: segments, type: type, selected: selected) }
                                .overlay {
                                    ZStack(alignment: .topLeading) {
                                        VerticalLines(xs: sections.map(\.x).filter { $0 > 0 })
                                            .stroke(GC.borderStrong, style: StrokeStyle(lineWidth: 1, dash: [3, 3])).opacity(0.55)
                                            .allowsHitTesting(false)
                                        GhostLayer(store: ghosts, table: table, scale: scale, rate: rate)
                                        MarqueeBox(store: marquee)
                                        TrimLayer(store: trimFrames, trim: trimming, table: table, scale: scale, lockMessage: model.lockMessage,
                                                  fill: { type($0).fill(confidence: segments[$0.originId]?.confidence ?? 1) }) { clip, live, row in
                                            clipView(clip, live: live, row: row, segments: segments, type: type, selected: selected(clip))
                                        }
                                    }
                                }
                        }
                        .frame(width: width)
                        .overlay(alignment: .topLeading) {
                            GeometryReader { strip in
                                let pageWidth = max(zoom.laneWidth, 1)
                                let offset = -strip.frame(in: .named("trackViewport")).minX
                                // A zoom scrolls later in the same frame.
                                let page = max(0, min(zoom.anchor?.view?.pendingOrigin?.x ?? offset, width-pageWidth))/pageWidth
                                let range = max(0, (floor(page*4)/4-0.5)*pageWidth/scale)..<((ceil(page*4)/4+(model.isPlaying ? 2 : 1.5))*pageWidth/scale)
                                Color.clear.inFrame(range, viewport.show)
                                PlayheadOverlay(transport: model.line, xFor: { $0*scale }, trackH: RowTable.ruler+table.height-9,
                                                handleW: 10.5, handleH: 11, isScrubbing: .constant(false)) { seek(atX: $0) }
                                    .offset(y: 9-strip.frame(in: .named("tracks")).minY)
                            }
                        }
                        .overlay(alignment: .topLeading) {
                            SnapLine(ghosts: ghosts, trim: trimFrames, height: RowTable.ruler+table.height, scale: scale, rate: rate)
                        }
                        .coordinateSpace(name: "strip")
                        .overlay(ScrollZoomCatcher(zoom: zoom) { zoom.pointsPerSecond = $0 })
                        .overlay(PlayheadFollower(transport: model.transport, model: model,
                                                  blocked: { trimming != nil || ghosts.ghost != nil || model.brollDragMediaID != nil }))
                    }
                    .coordinateSpace(name: "trackViewport")
                    .background(GeometryReader { lane in
                        Color.clear.inFrame(lane.size.width) { zoom.laneWidth = $0 }
                            .task(id: [lane.size.width, totalSeconds]) { zoom.fit(laneWidth: lane.size.width, totalSeconds: totalSeconds) }
                    })
                }
            }.coordinateSpace(name: "tracks")
                .frame(minHeight: 120, maxHeight: max(120, RowTable.ruler+table.height))
                .hairline(.top)
                .onChange(of: backgroundActive) { active in if !active && NSEvent.pressedMouseButtons & 1 == 0 { backgroundCancelled = false; background = nil; setMarquee(nil) } }
                .onChange(of: inputs.gestureGeneration) { value in if draftGeneration != value { cancelDrafts() } }
                .onChange(of: inputs.revision) { _ in cancelDrafts() }
                .onReceive(NotificationCenter.default.publisher(for: NSWindow.didResignKeyNotification)) { _ in model.cancelTimelineGesture(); cancelDrafts() }
                .onDisappear { cancelDrafts() }
                .onChange(of: model.trackRevealID) { identity in if let identity { vertical.scrollTo(identity, anchor: .center) } }
        }
    }

    private func pinned<Content: View>(@ViewBuilder _ content: () -> Content) -> some View {
        let content = content()
        return GeometryReader { top in content.background(GC.mainBg).offset(y: -top.frame(in: .named("tracks")).minY) }
            .frame(height: RowTable.ruler).zIndex(1)
    }

    private var placedClips: [TrackClip] {
        let landing = Set(model.landingClips.map(\.id))
        return (layout?.clips ?? []).filter { !landing.contains($0.id) } + model.landingClips
    }

    private func stack<Cell: View>(_ table: RowTable, @ViewBuilder cell: @escaping (TimelineRow) -> Cell) -> some View {
        VStack(spacing: 0) {
            ForEach(table.video, content: cell)
            Rectangle().fill(GC.sideBg).frame(height: RowTable.band).hairline(.bottom)
            ForEach(table.audio, content: cell)
        }
    }

    private var sections: [RulerSection] {
        model.brollSections.enumerated().compactMap { index, section in
            section.spokenRanges.map(\.startFrame).min().map { RulerSection(number: index+1, title: section.title, x: Double($0)/rate*scale) }
        }.sorted { $0.x < $1.x }
    }

    private func corner(_ table: RowTable) -> some View {
        HStack(spacing: 6) {
            Text("\(table.video.count) video · \(table.audio.count) audio").font(.system(size: 11)).foregroundColor(GC.muted)
            Spacer(minLength: 0)
            TrackMenuButton(track: nil, model: model, code: nil, enabled: inputs.canEdit)
                .frame(width: 22, height: 20)
        }
        .padding(.leading, 12).padding(.trailing, 6).frame(height: RowTable.ruler)
    }

    private func barColor(_ row: TimelineRow, clips: [TrackClip], type: (TrackClip) -> ClipType) -> Color {
        guard row.track.kind == "video" else { return GC.audio }
        let counts = Dictionary(clips.map { (type($0), 1) }, uniquingKeysWith: +)
        return counts.max { ($0.value, $0.key.rawValue) < ($1.value, $1.key.rawValue) }?.key.color ?? GC.muted
    }

    private func seek(atX x: Double) { model.seek(toSeconds: max(0, x/scale), scrubbing: true) }

    private func lane(_ row: TimelineRow, clips: [TrackClip], segments: [String: Segment], type: @escaping (TrackClip) -> ClipType, selected: @escaping (TrackClip) -> Bool) -> some View {
        let track = row.track
        return ZStack(alignment: .topLeading) {
            Rectangle().fill(row.index.isMultiple(of: 2) ? GC.lane : GC.laneAlt)
                .gesture(DragGesture(minimumDistance: 0, coordinateSpace: .named("strip"))
                    .updating($backgroundActive) { _, state, _ in state = true }
                    .onChanged { value in
                        guard !backgroundCancelled else { return }
                        if background == nil {
                            let tool = model.timelineTool
                            let modifiers = NSEvent.modifierFlags
                            if case .trackSelect(let direction) = tool {
                                guard model.selectTrackGroup(on: track.id, at: Int((value.startLocation.x/scale*rate).rounded()),
                                                             direction: direction, allTracks: !modifiers.contains(.shift)),
                                      let primary = model.selectedTrackClip else { return }
                                beginMove(primary, modifiers: modifiers)
                            }
                            draftGeneration = model.timelineGestureGeneration
                            background = BackgroundDraft(tool: tool, owner: model.engine, revision: model.editRevision,
                                generation: model.timelineGestureGeneration, modifiers: modifiers, scale: scale, rate: rate)
                        }
                        guard let background, background.generation == model.timelineGestureGeneration,
                              background.revision == model.editRevision, background.owner === model.engine,
                              background.tool == model.timelineTool else { cancelDrafts(); return }
                        if case .trackSelect = background.tool {
                            if let draft = moving, abs(value.translation.width) >= 4 {
                                ghosts.ghost = propose(draft.primary, dx: value.translation.width, dy: 0)
                            }
                            return
                        }
                        guard background.tool == .selection else { return }
                        var draft = marquee.draft ?? MarqueeDraft(start: value.startLocation, end: value.startLocation,
                            initial: model.selectedClipIDs, extending: background.modifiers.contains(.shift), ids: model.selectedClipIDs)
                        draft.end = value.location
                        if draft.dragged {
                            let rows = Dictionary(uniqueKeysWithValues: table.rows.map { ($0.id, CGRect(x: 0, y: RowTable.ruler+$0.y, width: width, height: $0.height)) })
                            let ids = marqueeClipIDs(in: draft.rectangle, clips: layout?.clips ?? [], rows: rows,
                                                     pointsPerFrame: background.scale/background.rate)
                            draft.ids = draft.extending ? draft.initial.union(ids) : ids
                        }
                        setMarquee(draft)
                    }
                    .onEnded { value in
                        defer { background = nil; backgroundCancelled = false; setMarquee(nil); moving = nil; ghosts.ghost = nil }
                        guard !backgroundCancelled, let background, background.generation == model.timelineGestureGeneration,
                              background.revision == model.editRevision, background.owner === model.engine,
                              background.tool == model.timelineTool else { return }
                        if case .trackSelect = background.tool, let draft = moving {
                            if abs(value.translation.width) >= 4 { finishMove(draft.primary, dx: value.translation.width, dy: 0, mode: "slide") }
                        } else if background.tool == .razor, background.modifiers.contains(.shift), let clip = layout?.clips.first {
                            model.razor(clip, at: Int((value.location.x/background.scale*background.rate).rounded()), allTracks: true)
                        } else if background.tool == .selection {
                            if let draft = marquee.draft, draft.dragged { model.setClipSelection(draft.ids); model.revealClipPanel() }
                            else {
                                model.seek(toSeconds: max(0, value.location.x/background.scale))
                                model.selectTrackGap(on: track.id, at: Int(floor(value.location.x/background.scale*background.rate)))
                            }
                        }
                    })
            if let gap = model.selectedTrackGap, gap.trackId == track.id {
                Rectangle().fill(GC.accent.opacity(0.18))
                    .overlay(Rectangle().strokeBorder(GC.accent, lineWidth: 1.5))
                    .frame(width: Double(gap.endFrame-gap.startFrame)/rate*scale, height: row.height-6)
                    .offset(x: Double(gap.startFrame)/rate*scale, y: 3)
                    .allowsHitTesting(false)
                    .accessibilityLabel("Selected gap on \(row.code)")
            }
            let reach = zoom.laneWidth > 0 ? zoom.laneWidth/scale : .infinity
            CulledClips(viewport: viewport, clips: clips, rate: rate) { nearby in
                ForEach(nearby.filter { trimming?.reaches($0, within: reach) != true }) { clip in
                    InsertSourceVisibility(hidden: ghosts.hidden, id: clip.id, content:
                        clipView(clip, live: clip, row: row, segments: segments, type: type, selected: selected(clip)))
                        .opacity(trimming?.trimmed.contains(clip.id) == true ? 0.3 : 1)
                        .zIndex(selected(clip) ? 1 : 0).id(clip.id)
                }
                Sliding(store: trimFrames, x: { Double($0)/rate*scale }) {
                    ForEach(nearby.filter { trimming?.reaches($0, within: reach) == true }) { clip in
                        clipView(clip, live: clip, row: row, segments: segments, type: type, selected: selected(clip)).id(clip.id)
                    }
                }
            }
            if model.trackDropTarget == track.id, let seconds = model.brollPlacementSeconds,
               let entry = model.mediaEntries.first(where: { $0.id == model.brollDragMediaID }) {
                let frame = max(0, Int((seconds*rate).rounded()))
                let count = Int((entry.asset.durationS*rate).rounded(.down))
                let compatible = track.kind == "audio" ? entry.role == "audio" : entry.asset.width > 0
                let beneath = clips.filter { frame < $0.startFrame+$0.durationFrames && $0.startFrame < frame+count }
                let valid = compatible && !track.locked
                GhostBox(valid: valid, message: !compatible ? "Choose a compatible track" : track.locked ? model.lockMessage(track) : "\(row.code) · \(String(format: "%.3f", Double(frame)/rate)) s" + (beneath.isEmpty ? "" : " · overwrites"),
                         width: Double(count)/rate*scale, height: row.height-6)
                    .offset(x: Double(frame)/rate*scale, y: 3)
            }
        }.frame(width: width, height: row.height)
            .hairline(.bottom)
            .onDrop(of: [.utf8PlainText], delegate: TrackMediaDrop(model: model, track: track, scale: scale, rate: rate))
    }

    private func clipView(_ clip: TrackClip, live: TrackClip, row: TimelineRow, segments: [String: Segment], type: (TrackClip) -> ClipType, selected: Bool) -> some View {
        var shown = live
        shown.startFrame = clip.startFrame
        let asset = model.timeline?.assets[clip.assetId]
        return FlexibleClipView(clip: shown, type: type(clip), confidence: segments[clip.originId]?.confidence ?? 1,
            name: asset?.filename ?? clip.assetId, waveform: clip.kind == "audio" ? model.waveforms[clip.assetId] : nil,
            overlay: clip.kind == "video" && clip.originKind == "overlay" ? inputs.overlays.first { $0.id == clip.originId } : nil,
            path: clip.kind == "video" ? asset?.path : nil,
            aspect: asset.map { FilmstripLayout.aspect(width: $0.width, height: $0.height, rotation: $0.rotation ?? 0) } ?? 16/9,
            stamp: inputs.mediaStamps[clip.assetId] ?? "",
            scale: scale, rate: rate, height: row.height-6, stripY: RowTable.ruler+row.y+3, selected: selected, dimmed: row.track.muted || !row.track.visible, draft: inputs.draftAssetIDs.contains(clip.assetId), notes: model.clipFeedbackItems(clip), model: model,
            tool: inputs.tool,
            select: { model.selectTrackClip(clip, extending: NSEvent.modifierFlags.contains(.shift)) },
            begin: { edge in
                guard edge != "none" else { return }
                model.prepareClipDrag(clip)
                draftGeneration = model.timelineGestureGeneration
                if edge == "stretch" { stretching = RateStretchDraft(clip, model: model) }
                if edge == "move" || edge == "slide" { beginMove(clip, modifiers: NSEvent.modifierFlags) }
            },
            update: { edge, dx, dy in
                guard edge != "none" else { return }
                if edge == "stretch" { ghosts.ghost = stretchGhost(dx: dx); return }
                guard edge != "move" && edge != "slide" else { ghosts.ghost = propose(clip, dx: dx, dy: dy); return }
                guard let trim = trimming ?? model.trackTrim(clip, edge: edge) else { return }
                if trimming == nil { trimming = trim }
                let snapped = snappedTrim(trim, dx: dx)
                let quarter = max(zoom.laneWidth, 1)/4/scale
                let ahead = trim.ripple ? max(0, ceil(Double(-snapped.frames)/rate/quarter)*quarter) : 0
                if viewport.ahead != ahead { viewport.ahead = ahead }
                if trimFrames.frames != snapped.frames { trimFrames.frames = snapped.frames }
                if trimFrames.snap != snapped.candidate { trimFrames.snap = snapped.candidate }
            },
            cancel: { cancelDrafts() },
            finish: { edge, dx, dy in
                guard edge != "none" else { return }
                defer { model.revealClipPanel() }
                ghosts.ghost = nil
                if edge == "stretch" {
                    defer { stretching = nil }
                    guard let draft = stretching, draft.generation == model.timelineGestureGeneration,
                          draft.revision == model.editRevision, draft.owner === model.engine else { return }
                    let count = draft.duration(delta: Int((dx/scale*rate).rounded()))
                    guard count != draft.clip.durationFrames,
                          let edit = model.editTracks(["action": "rate_stretch", "clip_id": draft.clip.id, "duration_frames": count],
                                                      expectedRevision: draft.revision, on: draft.owner) else { return }
                    model.land(draft.live(duration: count, timebase: rate), until: edit)
                    return
                }
                if edge != "move" && edge != "slide" {
                    if let trim = trimming { model.commit(trim, frames: snappedTrim(trim, dx: dx).frames) }
                    endTrim()
                    return
                }
                finishMove(clip, dx: dx, dy: dy, mode: edge == "slide" ? "slide" : "overwrite")
            })
            .equatable()
            .offset(x: Double(live.startFrame)/rate*scale+1, y: 3)
    }

    private func setMarquee(_ draft: MarqueeDraft?) {
        marquee.draft = draft
        if marqueeIDs != draft?.ids { marqueeIDs = draft?.ids }
    }

    private func cancelDrafts() {
        if background != nil || backgroundActive { backgroundCancelled = true }
        ghosts.ghost = nil
        moving = nil
        stretching = nil
        setMarquee(nil)
        draftGeneration = nil
        endTrim()
    }

    private func beginMove(_ clip: TrackClip, modifiers: NSEvent.ModifierFlags) {
        guard let layout else { return }
        let ids = layout.linkedClipIDs(model.selectedClipIDs)
        let companions = layout.clips.filter { ids.contains($0.id) }
        let candidates = [Int((model.playheadS*rate).rounded()), 0]
            + layout.clips.filter { !ids.contains($0.id) }.flatMap { [$0.startFrame, $0.startFrame+$0.durationFrames] }
            + sections.map { Int(($0.x/scale*rate).rounded()) }
        let snapping = TrackSnapIndex(offsets: companions.flatMap { [$0.startFrame-clip.startFrame, $0.startFrame+$0.durationFrames-clip.startFrame] },
                                      candidates: candidates)
        moving = ClipMoveDraft(selection: model.clipSelection, primary: clip, layout: layout, revision: model.editRevision,
                               owner: model.engine, generation: model.timelineGestureGeneration, modifiers: modifiers,
                               pointsPerSecond: scale, timebase: rate, tool: model.timelineTool, snapping: snapping)
    }

    private func finishMove(_ clip: TrackClip, dx: Double, dy: Double, mode: String) {
        defer { moving = nil; ghosts.ghost = nil }
        guard let draft = moving, draft.generation == model.timelineGestureGeneration,
              draft.revision == model.editRevision, draft.owner === model.engine else { return }
        guard let proposal = propose(clip, dx: dx, dy: dy) else { return }
        guard proposal.valid else {
            model.toast = Toast(kind: .error, title: "Can't move these clips here", detail: proposal.message)
            return
        }
        let delta = (proposal.moves.first { $0.clip.id == clip.id }?.frame ?? clip.startFrame)-clip.startFrame
        let targets = Dictionary(uniqueKeysWithValues: proposal.moves.filter { draft.selection.ids.contains($0.clip.id) }.map { ($0.clip.id, $0.track) })
        let cloning = mode == "overwrite" && draft.cloning
        let insertion = mode == "overwrite" && draft.inserting
        let componentsOnly = cloning && delta == 0 && proposal.moves.contains { $0.track != $0.clip.trackId }
        var operation: [String: Any] = ["action": cloning ? "clone_clips" : "move_clips", "clip_ids": draft.selection.ids.sorted(),
                                        "delta_frames": delta, "track_targets": targets, "mode": insertion ? "insert" : mode]
        if componentsOnly { operation["components_only"] = true }
        guard delta != 0 || proposal.moves.contains(where: { $0.track != $0.clip.trackId }),
              let edit = model.editTracks(operation, expectedRevision: draft.revision, on: draft.owner, then: { result in
                  if cloning { model.setClipSelection(Set(result.createdClipIds), primary: result.createdClipIds.first) }
              }) else { return }
        if !cloning {
            model.land(proposal.moves.map { var clip = $0.clip; clip.trackId = $0.track; clip.startFrame = $0.frame; return clip } + proposal.displaced, until: edit)
        }
    }

    private func endTrim() {
        guard trimming != nil else { return }
        trimming = nil
        viewport.ahead = 0
        trimFrames.frames = 0
        trimFrames.snap = nil
    }

    private func snapCandidates(excluding ids: Set<String>) -> [Int] {
        guard !NSEvent.modifierFlags.contains(.option) else { return [] }
        return [Int((model.playheadS*rate).rounded()), 0]
            + placedClips.filter { !ids.contains($0.id) }.flatMap { [$0.startFrame, $0.startFrame+$0.durationFrames] }
            + sections.map { Int(($0.x/scale*rate).rounded()) }
    }

    private func snappedTrim(_ trim: TrackTrim, dx: Double) -> (frames: Int, candidate: Int?) {
        let frames = trim.frames(dx/scale)
        guard trim.lock == nil else { return (frames, nil) }
        let leading = trim.edge == "in" && !trim.ripple
        let direction = leading ? -1 : 1
        let edge = leading ? trim.clip.startFrame-frames : trim.clip.startFrame+trim.clip.durationFrames+frames
        let candidates = snapCandidates(excluding: Set(trim.moving.map(\.id))).filter { trim.limits.contains(frames+($0-edge)*direction) }
        let snapped = snapTrackFrame(edge, offsets: [0], candidates: candidates, tolerance: 6/scale*rate)
        return (frames+(snapped.frame-edge)*direction, snapped.candidate)
    }

    private func propose(_ clip: TrackClip, dx: Double, dy: Double) -> Ghost? {
        guard let draft = moving, draft.generation == model.timelineGestureGeneration, draft.revision == model.editRevision,
              let source = table.rows.first(where: { $0.id == draft.primary.trackId }) else { return nil }
        if case .trackSelect = draft.tool {
            let limits = draft.layout.slideLimits(for: draft.clips)
            let delta = min(max(Int((dx/draft.pointsPerSecond*draft.timebase).rounded()), limits.lowerBound), limits.upperBound)
            let lock = draft.layout.tracks.first { lane in lane.locked && draft.clips.contains { $0.trackId == lane.id } }
            return Ghost(moves: draft.clips.map { Ghost.Move(clip: $0, track: $0.trackId, frame: $0.startFrame+delta) },
                         valid: lock == nil, message: lock.map(model.lockMessage) ?? String(format: "%+.3f s", Double(delta)/draft.timebase), snap: nil)
        }
        let y = source.y+source.height/2+dy
        guard let target = table.row(atY: y) else { return nil }
        var companions = draft.clips
        var ids = Set(companions.map(\.id))
        let (frame, snap) = abs(dx) < 4 ? (clip.startFrame, nil)
            : draft.snapping.snap(clip.startFrame+Int((dx/draft.pointsPerSecond*draft.timebase).rounded()),
                                  tolerance: 6/draft.pointsPerSecond*draft.timebase)
        let delta = frame-clip.startFrame
        let peers = draft.layout.tracks.filter { $0.kind == clip.kind }.map(\.id)
        let trackDelta = (peers.firstIndex(of: target.id) ?? 0)-(peers.firstIndex(of: source.id) ?? 0)
        let componentsOnly = draft.cloning && delta == 0 && trackDelta != 0
        if componentsOnly {
            companions = companions.filter { draft.selection.ids.contains($0.id) }
            ids = Set(companions.map(\.id))
        }
        var valid = (0..<table.height).contains(y) && target.track.kind == clip.kind
        var moves: [Ghost.Move] = []
        for component in companions {
            var track = component.trackId
            if draft.selection.ids.contains(component.id), component.kind == clip.kind,
               let index = peers.firstIndex(of: component.trackId) {
                if peers.indices.contains(index+trackDelta) { track = peers[index+trackDelta] }
                else { valid = false }
            }
            moves.append(Ghost.Move(clip: component, track: track, frame: component.startFrame+delta))
        }
        var message = "\(target.code) · \(String(format: "%.3f", Double(frame)/draft.timebase)) s"
        if !valid { message = "Choose compatible tracks for the whole selection." }
        if moves.contains(where: { $0.frame < 0 }) { valid = false; message = "A selected component would move before zero." }
        if draft.cloning && draft.inserting {
            return Ghost(moves: moves, valid: false, message: "Option and Command cannot be combined for this drag.", snap: snap)
        }
        let beneath = draft.layout.clips.filter { other in
            (draft.cloning || !ids.contains(other.id)) && moves.contains { move in
                other.trackId == move.track && move.frame < other.startFrame+other.durationFrames && other.startFrame < move.frame+move.clip.durationFrames
            }
        }
        var touched = Set(moves.flatMap { [$0.clip.trackId, $0.track] })
        if !draft.inserting {
            let affected = draft.layout.linkedClipIDs(Set(beneath.map(\.id)))
            touched.formUnion(draft.layout.clips.filter { affected.contains($0.id) }.map(\.trackId))
        }
        if let lock = draft.layout.tracks.first(where: { $0.locked && touched.contains($0.id) }) {
            valid = false
            message = model.lockMessage(lock)
        }
        if draft.inserting {
            let start = moves.map(\.frame).min() ?? frame
            let span = (moves.map { $0.frame+$0.clip.durationFrames }.max() ?? start)-start
            let changed = draft.layout.clips.filter { !ids.contains($0.id) && $0.startFrame+$0.durationFrames > start }
            let changedIDs = Set(changed.map(\.id)), changedLinks = Set(changed.compactMap(\.linkId))
            let affected = draft.layout.clips.filter { changedIDs.contains($0.id) || $0.linkId.map(changedLinks.contains) == true }
            if let lock = draft.layout.tracks.first(where: { track in track.locked && affected.contains(where: { $0.trackId == track.id }) }) {
                valid = false
                message = model.lockMessage(lock)
            }
            if valid { message += " · Insert · shifts all tracks" }
            return Ghost(moves: moves, valid: valid, message: message, snap: snap,
                         displaced: insertPreview(changed, at: start, span: span, timebase: draft.timebase), replacedIDs: changedIDs)
        }
        if valid { message += draft.cloning ? (componentsOnly ? " · Copy selected components" : " · Copy") : ""; if !beneath.isEmpty { message += " · overwrites" } }
        return Ghost(moves: moves, valid: valid, message: message, snap: snap)
    }

    private func stretchGhost(dx: Double) -> Ghost? {
        guard let draft = stretching else { return nil }
        let count = draft.duration(delta: Int((dx/scale*rate).rounded()))
        let live = draft.live(duration: count, timebase: rate)
        return Ghost(moves: live.map { Ghost.Move(clip: $0, track: $0.trackId, frame: $0.startFrame) }, valid: true,
                     message: String(format: "%.3f× · %d frames", live.first?.speed ?? 1, count), snap: nil)
    }

}

private extension View {
    func hairline(_ edge: Alignment) -> some View {
        overlay(alignment: edge) {
            Rectangle().fill(GC.border2).frame(width: edge == .trailing ? 0.5 : nil, height: edge == .trailing ? nil : 0.5)
        }
    }
}

private struct TrackHeader: View {
    private enum Field { case name, gain }
    let model: AppModel
    let row: TimelineRow
    let color: Color
    let renaming: Bool
    let soloed: Bool
    let canEdit: Bool
    @State private var draft = ""
    @State private var gain = ""
    @State private var editingGain = false
    @State private var hovering = false
    @FocusState private var focus: Field?
    private var track: TimelineTrack { row.track }

    var body: some View {
        HStack(spacing: 7) {
            RoundedRectangle(cornerRadius: 1.5).fill(color).frame(width: 3).padding(.vertical, 4)
            Text(row.code).font(.system(size: 10.5, weight: .semibold, design: .monospaced)).foregroundColor(GC.muted)
                .frame(width: 20, alignment: .leading)
            if renaming {
                TextField("Track name", text: $draft).textFieldStyle(.plain).font(.system(size: 12))
                    .focused($focus, equals: .name)
                    .onAppear { draft = track.name; focus = .name }
                    .onSubmit(commitName)
                    .onExitCommand { model.renamingTrackID = nil }
                    .accessibilityLabel("\(row.code) track name")
            } else {
                Text(track.name).font(.system(size: 12)).foregroundColor(track.muted || !track.visible ? GC.muted : GC.text).lineLimit(1)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .contentShape(Rectangle())
                    .onTapGesture(count: 2) { model.perform(.rename, on: track) }
            }
            HStack(spacing: 2) {
                Group { if track.kind == "audio" { audioControls } else { videoControls } }.disabled(!canEdit)
                TrackMenuButton(track: track, model: model, code: row.code, enabled: canEdit)
                    .frame(width: 22, height: 20)
                    .opacity(hovering ? 1 : 0)
            }
        }
        .padding(.trailing, 6)
        .frame(maxHeight: .infinity)
        .background(GC.mainBg)
        .contentShape(Rectangle())
        .onHover { hovering = $0 }
        .contextMenu { menuItems }
        .onChange(of: focus) { field in
            if field != .name { commitName() }
            if field != .gain { editingGain = false }
        }
    }

    private func commitName() {
        guard model.renamingTrackID == track.id else { return }
        model.renamingTrackID = nil
        model.renameTrack(track, to: draft)
    }

    private var menuItems: some View {
        Group { trackMenu }.disabled(!canEdit)
    }

    @ViewBuilder private var trackMenu: some View {
        Section("\(row.code) · \(track.name)") {
            Button { model.perform(.addVideo, on: track) } label: { Label(track.kind == "video" ? "Add video track above" : "Add video track", systemImage: "film") }.shortcut(.addVideo)
            Button { model.perform(.addAudio, on: track) } label: { Label(track.kind == "audio" ? "Add audio track below" : "Add audio track", systemImage: "waveform") }.shortcut(.addAudio)
        }
        Divider()
        Button { model.perform(.rename, on: track) } label: { Label("Rename…", systemImage: "pencil") }.shortcut(.rename)
        if track.kind == "video" {
            Toggle("Visible", isOn: Binding(get: { track.visible }, set: { model.setTrack(track, "visible", $0) }))
            Toggle("Lock", isOn: Binding(get: { track.locked }, set: { model.setTrack(track, "locked", $0) }))
        } else {
            Toggle("Mute", isOn: Binding(get: { track.muted }, set: { _ in model.perform(.mute, on: track) })).shortcut(.mute)
            Toggle("Solo", isOn: Binding(get: { soloed }, set: { _ in model.perform(.solo, on: track) })).shortcut(.solo)
        }
        Divider()
        Button { model.perform(.moveUp, on: track) } label: { Label("Move up", systemImage: "arrow.up") }
            .shortcut(.moveUp).disabled(model.moveRefusal(track, "up") != nil)
        Button { model.perform(.moveDown, on: track) } label: { Label("Move down", systemImage: "arrow.down") }
            .shortcut(.moveDown).disabled(model.moveRefusal(track, "down") != nil)
        Divider()
        Button(role: .destructive) { model.perform(.delete, on: track) } label: { Label("Delete track", systemImage: "trash") }
            .shortcut(.delete).disabled(track.required)
        if track.required { Text(track.kind == "video" ? "The talking-head track is required." : "Narration is required.") }
    }

    @ViewBuilder private var videoControls: some View {
        toggle(track.visible ? "eye" : "eye.slash", on: track.visible, "\(track.visible ? "Hide" : "Show") \(row.code)") {
            model.setTrack(track, "visible", !track.visible)
        }
        toggle(track.locked ? "lock" : "lock.open", on: track.locked, "\(track.locked ? "Unlock" : "Lock") \(row.code)") {
            model.setTrack(track, "locked", !track.locked)
        }
    }

    private func toggle(_ symbol: String, on: Bool, _ label: String, _ action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: symbol).font(.system(size: 11.5)).foregroundColor(on ? GC.muted : GC.dim)
                .frame(width: 22, height: 20).contentShape(Rectangle())
        }
        .buttonStyle(.plain).help(label).accessibilityLabel(label)
    }

    private func pill(_ letter: String, on: Bool, fill: Color, ink: Color, _ label: String, _ action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Text(letter).font(.system(size: 9.5, weight: .bold)).foregroundColor(on ? ink : GC.muted)
                .frame(width: 19, height: 17)
                .background(RoundedRectangle(cornerRadius: 4).fill(on ? fill : .clear))
                .overlay(RoundedRectangle(cornerRadius: 4).strokeBorder(on ? .clear : GC.border, lineWidth: 0.5))
        }
        .buttonStyle(.plain)
        .accessibilityLabel("\(label) \(row.code)")
        .accessibilityAddTraits(on ? .isSelected : [])
    }

    @ViewBuilder private var audioControls: some View {
        pill("M", on: track.muted, fill: GC.warn, ink: GC.onWarn, "Mute") { model.perform(.mute, on: track) }
        pill("S", on: soloed, fill: GC.solo, ink: GC.onSolo, "Solo") { model.perform(.solo, on: track) }
        if editingGain {
            TextField("dB", text: $gain).textFieldStyle(.plain).multilineTextAlignment(.trailing)
                .font(.system(size: 11, design: .monospaced)).foregroundColor(GC.text).frame(width: 38)
                .focused($focus, equals: .gain)
                .onAppear { gain = String(format: "%g", track.gainDb); focus = .gain }
                .onSubmit(commitGain)
                .onExitCommand { editingGain = false }
                .accessibilityLabel("\(row.code) volume in decibels")
        } else {
            Button { editingGain = true } label: {
                Text(String(format: "%g dB", track.gainDb)).font(.system(size: 11, design: .monospaced)).foregroundColor(GC.muted)
                    .lineLimit(1).fixedSize().frame(minWidth: 38, alignment: .trailing).padding(.leading, 3).contentShape(Rectangle())
            }
            .buttonStyle(.plain).help("Track volume")
            .accessibilityLabel("\(row.code) volume \(String(format: "%g", track.gainDb)) dB")
        }
    }

    private func commitGain() {
        editingGain = false
        guard let value = Double(gain), value.isFinite, (-60...12).contains(value) else {
            model.toast = Toast(kind: .error, title: "Volume must be between −60 and +12 dB.")
            return
        }
        if value != track.gainDb { model.setTrack(track, "gain_db", value) }
    }
}

private struct RulerSection: Equatable, Identifiable {
    let number: Int
    let title: String
    let x: Double
    var id: Int { number }
}

private struct RulerLabels: View {
    @ObservedObject var viewport: ClipViewport
    let width: Double
    let scale: Double
    let major: Double

    var body: some View {
        let step = major*scale
        let first = max(1, Int((viewport.range.lowerBound*scale-43)/step))
        let last = Int(min(viewport.range.upperBound*scale, width-40)/step)
        let marks = first..<max(first, last+1)
        #if DEBUG
        let _ = FlexibleTimelineView.benchBuiltLabels = Set(marks.map { $0*Int(major) })
        #endif
        ForEach(marks, id: \.self) { mark in
            let seconds = mark*Int(major)
            Text(String(format: "%d:%02d", seconds/60, seconds%60)).font(.system(size: 10, design: .monospaced)).foregroundColor(GC.dim)
                .offset(x: Double(mark)*step+3, y: 13)
        }
    }
}

private struct Ruler: View, Equatable {
    static let steps: [(major: Double, minor: Double)] = [(1, 0.5), (5, 1), (10, 2), (30, 5), (60, 10), (300, 60), (600, 120)]
    let width: Double
    let scale: Double
    let sections: [RulerSection]
    let viewport: ClipViewport

    static func == (a: Self, b: Self) -> Bool { a.width == b.width && a.scale == b.scale && a.sections == b.sections }

    var body: some View {
        let step = Self.steps.first { $0.major*scale >= 64 } ?? Self.steps[Self.steps.count-1]
        ZStack(alignment: .topLeading) {
            VerticalLines(xs: Array(stride(from: 0, through: width, by: step.minor*scale)), length: 5).stroke(GC.border, lineWidth: 1)
            VerticalLines(xs: Array(stride(from: 0, through: width, by: step.major*scale)), length: 9).stroke(GC.borderStrong, lineWidth: 1)
            RulerLabels(viewport: viewport, width: width, scale: scale, major: step.major)
            ForEach(Array(zip(sections, sections.dropFirst().map(\.x)+[width])), id: \.0.id) { section, next in
                HStack(spacing: 4) {
                    Text("\(section.number)").font(.system(size: 10, weight: .medium, design: .monospaced)).foregroundColor(GC.muted)
                    Text(section.title).font(.system(size: 11, weight: .semibold)).foregroundColor(GC.text2)
                }
                .lineLimit(1).padding(.leading, 5)
                .frame(width: max(0, next-section.x), alignment: .leading).clipped()
                .offset(x: section.x, y: 3)
            }
        }
        .frame(width: width, height: RowTable.ruler, alignment: .topLeading)
        .hairline(.bottom)
    }
}

private struct VerticalLines: Shape {
    let xs: [Double]
    var length: Double?

    func path(in rect: CGRect) -> Path {
        Path { path in
            for x in xs {
                path.move(to: CGPoint(x: x+0.5, y: rect.maxY))
                path.addLine(to: CGPoint(x: x+0.5, y: rect.maxY-(length ?? rect.height)))
            }
        }
    }
}

private extension ClipType {
    func fill(confidence: Double) -> Color {
        switch self {
        case .talkingHead: clipColor(confidence)
        case .audio: GC.audioClip
        default: color
        }
    }

    var ink: Color {
        switch self {
        case .graphics, .intro: .white.opacity(0.95)
        case .audio: .black.opacity(0.72)
        default: .black.opacity(0.68)
        }
    }
}

private struct FlexibleClipView: View, Equatable {
    let clip: TrackClip
    let type: ClipType
    let confidence: Double
    let name: String
    let waveform: Waveform?
    let overlay: OverlayClip?
    let path: String?
    let aspect: Double
    let stamp: String
    let scale: Double
    let rate: Double
    let height: Double
    let stripY: Double
    let selected: Bool
    let dimmed: Bool
    let draft: Bool
    let notes: [ClipFeedbackItem]
    let model: AppModel
    let tool: TimelineTool
    let select: () -> Void
    let begin: (String) -> Void
    let update: (String, Double, Double) -> Void
    let cancel: () -> Void
    let finish: (String, Double, Double) -> Void
    @State private var trimEdge: String?
    @State private var opacityDraft: TrackClip?
    @State private var gestureGeneration: Int?
    @State private var gestureRevision: Int?
    @State private var gestureOwner: EngineClient?
    @GestureState private var dragging = false
    private var width: Double { max(4, Double(clip.durationFrames)/rate*scale-2) }

    private var editableOpacity: Bool {
        clip.kind == "video" && clip.visible && !clip.suppressed && model.canEditTimeline
            && model.timeline?.trackLayout?.tracks.contains { $0.id == clip.trackId && $0.visible && !$0.locked } == true
    }
    private var envelope: ClipOpacityEnvelope { ClipOpacityEnvelope(clip: clip, width: width, height: height, rate: rate) }

    static func == (a: Self, b: Self) -> Bool {
        a.clip == b.clip && a.type == b.type && a.confidence == b.confidence && a.name == b.name
            && a.waveform?.peaks == b.waveform?.peaks && a.waveform?.rate == b.waveform?.rate
            && a.overlay == b.overlay && a.path == b.path && a.aspect == b.aspect && a.stamp == b.stamp
            && a.scale == b.scale && a.rate == b.rate && a.height == b.height && a.stripY == b.stripY && a.selected == b.selected && a.dimmed == b.dimmed && a.draft == b.draft && a.notes == b.notes && a.tool == b.tool
    }

    var body: some View {
        #if DEBUG
        let _ = FlexibleTimelineView.benchClipViewEvaluations += 1
        #endif
        let shape = RoundedRectangle(cornerRadius: 4)
        ZStack(alignment: .topLeading) {
            if clip.suppressed {
                shape.fill(GC.audioOffB)
                Hatch().stroke(GC.audioOffA, lineWidth: 5)
                shape.strokeBorder(GC.audio.opacity(0.45), lineWidth: 1)
            } else {
                shape.fill(type.fill(confidence: confidence))
                Rectangle().fill(.white.opacity(0.25)).frame(height: 0.5)
                if type == .audio { wave.frame(height: height*0.62).frame(maxHeight: .infinity, alignment: .bottom).padding(.bottom, 2) }
                if let path, FilmstripLayout.showsPictures(width: width) {
                    ClipPicture(path: path, stamp: stamp, second: FilmstripLayout.second(sourceIn: clip.sourceIn.seconds, sourceOut: clip.sourceOut.seconds, rate: rate),
                                height: max(0, FilmstripLayout.pictureHeight(blockHeight: height)), aspect: aspect)
                        .frame(width: width-4, alignment: .leading)
                        .clipped()
                        .offset(x: 2, y: 14)
                        .allowsHitTesting(false)
                }
            }
            let marked = draft && !clip.suppressed
            if marked {
                shape.inset(by: 1.5).stroke(type.ink.opacity(0.85), style: StrokeStyle(lineWidth: 1, dash: [4, 3]))
            }
            if FilmstripLayout.showsName(width: width) {
                HStack(spacing: 4) {
                    Text((clip.suppressed ? "Audio off · " : "") + name)
                        .font(.system(size: 10.5, weight: clip.suppressed ? .medium : .semibold))
                        .foregroundColor(clip.suppressed ? GC.muted : type.ink)
                        .lineLimit(1)
                    Spacer(minLength: 0)
                    if marked && width >= 70 {
                        Text("Draft").font(.system(size: 9.5, weight: .semibold)).foregroundColor(type.ink)
                            .padding(.horizontal, 4)
                            .background(RoundedRectangle(cornerRadius: 3).fill(.black.opacity(0.28)))
                    }
                }.padding(.horizontal, 6).padding(.top, 1)
            }
            if selected {
                shape.strokeBorder(GC.accent, lineWidth: 2)
                HStack(spacing: 0) {
                    Rectangle().fill(GC.accent).frame(width: 6)
                    Spacer(minLength: 0)
                    Rectangle().fill(GC.accent).frame(width: 6)
                }
            }
        }
        .frame(width: width, height: height)
        .overlay(alignment: .bottomTrailing) {
            if let overlay {
                ViewThatFits(in: .horizontal) {
                    EffectDots(clip: overlay, muted: !clip.visible || dimmed)
                        .padding(.horizontal, selected ? 9 : 4).padding(.bottom, 4)
                    Color.clear.frame(width: 0, height: 0)
                }.allowsHitTesting(false)
            }
        }
        .clipShape(shape)
        .overlay { if selected { shape.inset(by: -0.5).stroke(.black.opacity(0.3), lineWidth: 1) } }
        .saturation(clip.visible && !dimmed ? 1 : 0.15).opacity(clip.visible && !dimmed ? 1 : 0.45)
        .contentShape(Rectangle())
        .onContinuousHover { phase in
            guard trimEdge == nil else { return }
            switch phase {
            case .active(let p):
                if tool == .selection { (model.canEditTimeline && (p.x < 6 || p.x > width-6) ? NSCursor.resizeLeftRight : NSCursor.arrow).set() }
                else if tool == .rateStretch { (p.x > width-6 ? NSCursor.resizeLeftRight : NSCursor.operationNotAllowed).set() }
                else { tool.cursor.set() }
            case .ended: NSCursor.arrow.set()
            }
        }
        .simultaneousGesture(SpatialTapGesture(coordinateSpace: .named("strip")).onEnded { value in
            let frame = Int((value.location.x/scale*rate).rounded())
            switch tool {
            case .selection: select()
            case .trackSelect(let direction):
                if model.selectTrackGroup(on: clip.trackId, at: frame, direction: direction, allTracks: !NSEvent.modifierFlags.contains(.shift)) { model.revealClipPanel() }
            case .rateStretch: model.selectTrackClip(clip)
            case .razor: model.razor(clip, at: frame, allTracks: NSEvent.modifierFlags.contains(.shift))
            }
        })
        .simultaneousGesture(SpatialTapGesture(count: 2).onEnded { _ in
            if tool == .selection { model.openClipPanel(clip) }
        })
        .gesture(DragGesture(minimumDistance: 4, coordinateSpace: .named("strip")).updating($dragging) { _, state, _ in state = true }.onChanged { value in
            guard model.canEditTimeline else { return }
            let x = value.startLocation.x-Double(clip.startFrame)/rate*scale-1
            let part = editableOpacity ? envelope.part(at: CGPoint(x: x, y: value.startLocation.y-stripY)) : nil
            let edge: String
            if let trimEdge { edge = trimEdge }
            else {
                switch tool {
                case .selection: edge = x < 6 ? "in" : x > width-6 ? "out" : part ?? "move"
                case .trackSelect: edge = "slide"
                case .rateStretch: edge = x > width-6 ? "stretch" : "none"
                case .razor: edge = "none"
                }
            }
            if trimEdge == nil {
                if case .trackSelect(let direction) = tool {
                    guard model.selectTrackGroup(on: clip.trackId, at: Int((value.startLocation.x/scale*rate).rounded()),
                                                 direction: direction, allTracks: !NSEvent.modifierFlags.contains(.shift)) else { return }
                }
                begin(edge)
                gestureGeneration = model.timelineGestureGeneration
                gestureRevision = model.editRevision
                gestureOwner = model.engine
            }
            guard gestureGeneration == model.timelineGestureGeneration, gestureRevision == model.editRevision,
                  gestureOwner === model.engine else { cancel(); return }
            trimEdge = edge
            if edge.hasPrefix("opacity-") {
                opacityDraft = envelope.dragged(edge, dx: value.translation.width, dy: value.translation.height)
            } else { update(edge, value.translation.width, value.translation.height) }
        }.onEnded { value in
            defer { trimEdge = nil; gestureGeneration = nil; gestureRevision = nil; gestureOwner = nil; opacityDraft = nil; NSCursor.arrow.set() }
            guard model.canEditTimeline, let edge = trimEdge, gestureGeneration == model.timelineGestureGeneration,
                  gestureRevision == model.editRevision, gestureOwner === model.engine else { cancel(); return }
            if edge.hasPrefix("opacity-") {
                let changed = envelope.dragged(edge, dx: value.translation.width, dy: value.translation.height)
                if editableOpacity, changed != clip { model.setClipOpacity(changed, expectedRevision: gestureRevision, on: gestureOwner) }
                opacityDraft = nil
            } else { finish(edge, value.translation.width, value.translation.height) }
        })
        .onChange(of: dragging) { active in if !active { cancel(); trimEdge = nil; opacityDraft = nil; gestureGeneration = nil; gestureRevision = nil; gestureOwner = nil } }
        .contextMenu {
            Button("Split at playhead") { select(); model.splitAtPlayhead() }
            Button(clip.linkId == nil ? "Link audio and video" : "Unlink audio and video") { model.toggleTrackClipLink(clip) }
            if clip.kind == "audio" {
                Button(clip.suppressed ? "Enable source audio" : "Disable source audio") { model.editTracks(["action": "audio_enabled", "clip_id": clip.id, "enabled": clip.suppressed]) }
            }
            if clip.originKind == "overlay" {
                Button("Properties") { if let overlay = model.timeline?.overlays.first(where: { $0.id == clip.originId }) { model.openClipPanel(overlay) } }
            }
            Button("Add to Chat") { model.addToChat(.clip(clip.id)) }
            Button("Delete") { model.prepareClipDrag(clip); model.deleteSelected() }
            if !notes.isEmpty {
                Divider()
                ForEach(notes) { item in
                    Button(item.title) { model.beginFeedback(item.kind, on: clip) }.disabled(!item.enabled)
                }
            }
        }
        .overlay {
            if clip.kind == "video" {
                ClipOpacityControl(envelope: ClipOpacityEnvelope(clip: opacityDraft ?? clip, width: width, height: height, rate: rate), selected: selected)
            }
        }
        .overlay {
            if clip.kind == "video", let plan = clip.keyframePlan {
                KeyMarks(plan: plan, start: Double(clip.startFrame)/rate, scale: scale, width: width, height: height,
                         muted: !clip.visible || dimmed)
                    .allowsHitTesting(false)
            }
        }
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("timeline.clip.\(clip.id)")
        .accessibilityValue(clip.kind == "video" ? "\(Int((clip.opacity*100).rounded())) percent opacity" : "")
        .accessibilityAdjustableAction { direction in
            guard editableOpacity, clip.keyframePlan?.opacity == nil else { return }
            var changed = clip
            changed.opacity = min(1, max(0, clip.opacity+(direction == .increment ? 0.05 : -0.05)))
            model.setClipOpacity(changed)
        }
    }

    private var wave: some View {
        Group {
            if let waveform {
                Canvas { context, size in
                    var path = Path()
                    for x in stride(from: 0.0, to: size.width, by: 2) {
                        let index = Int((clip.sourceIn.seconds+x/scale*clip.speed)*Double(waveform.rate))
                        guard waveform.peaks.indices.contains(index) else { continue }
                        let height = waveform.peaks[index]*size.height
                        path.move(to: CGPoint(x: x, y: (size.height-height)/2))
                        path.addLine(to: CGPoint(x: x, y: (size.height+height)/2))
                    }
                    context.stroke(path, with: .color(.black.opacity(0.42)), lineWidth: 1.5)
                }
            } else { Text("Waveform unavailable or loading").font(.system(size: 9)).foregroundColor(type.ink).lineLimit(1).padding(.horizontal, 6) }
        }.clipped()
    }
}

private struct ClipPicture: View {
    private struct Request: Hashable {
        let path: String
        let stamp: String
        let second: Double
    }
    let path: String
    let stamp: String
    let second: Double
    let height: Double
    let aspect: Double
    @Environment(\.filmstripSource) private var source
    @State private var loaded: CGImage??

    var body: some View {
        #if DEBUG
        let _ = FlexibleTimelineView.benchFilmstripEvaluations += 1
        #endif
        let shown = loaded ?? source.ready(path: path, second: second)
        Group {
            if let shown {
                Image(decorative: shown, scale: 1).resizable().background(.black)
                    .frame(width: height*Double(shown.width)/Double(shown.height), height: height)
            } else {
                Rectangle().fill(.white.opacity(0.16)).frame(width: height*aspect, height: height)
            }
        }
        .task(id: Request(path: path, stamp: stamp, second: second)) {
            let picture = await source.picture(path: path, second: second)
            if !Task.isCancelled, loaded != nil || picture !== shown { loaded = .some(picture) }
        }
        .onChange(of: second) { [second] _ in
            if loaded == nil { loaded = .some(source.ready(path: path, second: second)) }
        }
    }
}

private struct Hatch: Shape {
    func path(in rect: CGRect) -> Path {
        var path = Path()
        for x in stride(from: rect.minX-rect.height, to: rect.maxX, by: 10*2.squareRoot()) {
            path.move(to: CGPoint(x: x, y: rect.maxY))
            path.addLine(to: CGPoint(x: x+rect.height, y: rect.minY))
        }
        return path
    }
}

private struct TrackMediaDrop: DropDelegate {
    let model: AppModel
    let track: TimelineTrack
    let scale: Double
    let rate: Double
    func validateDrop(info: DropInfo) -> Bool { model.canEditTimeline && model.brollDragMediaID != nil }
    func dropUpdated(info: DropInfo) -> DropProposal? {
        model.trackDropTarget = track.id
        model.brollPlacementSeconds = info.location.x/scale
        return DropProposal(operation: .copy)
    }
    func dropExited(info: DropInfo) { model.trackDropTarget = nil; model.brollPlacementSeconds = nil }
    func performDrop(info: DropInfo) -> Bool {
        guard validateDrop(info: info), let entry = model.mediaEntries.first(where: { $0.id == model.brollDragMediaID }) else { return false }
        defer { model.brollDragMediaID = nil; model.trackDropTarget = nil; model.brollPlacementSeconds = nil }
        return model.placeMedia(entry, on: track, at: max(0, Int((info.location.x/scale*rate).rounded())))
    }
}

private struct KeyMarks: View {
    let plan: KeyframePlan
    let start: Double
    let scale: Double
    let width: Double
    let height: Double
    let muted: Bool

    private var times: [Double] {
        Set([plan.scale, plan.position, plan.opacity].compactMap { $0 }.flatMap { $0.map { $0[0] } }).sorted()
    }

    var body: some View {
        ZStack(alignment: .topLeading) {
            ForEach(times, id: \.self) { time in
                let x = (time-start)*scale
                if x >= 0 && x <= width {
                    Rectangle().fill(muted ? GC.muted : .white)
                        .overlay(Rectangle().stroke(.black.opacity(0.45), lineWidth: 1))
                        .frame(width: 7, height: 7).rotationEffect(.degrees(45))
                        .position(x: x, y: height-6)
                }
            }
        }.frame(width: width, height: height)
    }
}
