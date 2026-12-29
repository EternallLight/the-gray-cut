import AppKit
import Foundation

struct ClipProvenance: Codable, Equatable {
    let kind: String
    let originId: String
    let spanId: Int?
}

struct ClipClipboardReceipt {
    let changeCount: Int
    let cutRevision: Int?
}

extension TrackClip {
    func overlayValue(timebase: Int) -> OverlayClip {
        OverlayClip(clipId: id, assetId: assetId, sourceIn: sourceIn, sourceOut: sourceOut,
                    timelineStart: Rational(num: startFrame, den: timebase), duration: Rational(num: durationFrames, den: timebase),
                    speed: speed, ownerSectionId: nil, runId: nil, talkingHead: talkingHead, visible: visible,
                    opacity: opacity, effects: effects ?? [], effectPlan: effectPlan, kind: policy)
    }
}

enum ClipClipboardCommand {
    case copy, cut, paste, pasteInsert

    init?(_ event: NSEvent) {
        let modifiers = event.modifierFlags.intersection([.command, .control, .option, .shift])
        switch (event.charactersIgnoringModifiers?.lowercased(), modifiers) {
        case ("c", .command): self = .copy
        case ("x", .command): self = .cut
        case ("v", .command): self = .paste
        case ("v", [.command, .shift]): self = .pasteInsert
        default: return nil
        }
    }
}

extension AppModel {
    static let clipPasteboardType = NSPasteboard.PasteboardType("com.thegraycat.thegraycut.clips.v1")

    func performClipboard(_ command: ClipClipboardCommand, in window: NSWindow?) -> Bool {
        guard let window, window.isKeyWindow, window.attachedSheet == nil,
              !(window.firstResponder is NSTextView), !(window.firstResponder is NSText),
              timeline?.trackLayout != nil else { return false }
        switch command {
        case .copy, .cut: copyClips(cutting: command == .cut)
        case .paste, .pasteInsert: pasteClips(inserting: command == .pasteInsert)
        }
        return true
    }

    func copyClips(cutting: Bool, pasteboard: NSPasteboard = .general) {
        guard let owner = engine, !selectedClipIDs.isEmpty, !cutting || canEditTimeline else { return }
        clipboardRequestGeneration += 1
        let generation = clipboardRequestGeneration
        let revision = editRevision
        let sequence = activeSequenceID
        let selection = clipSelection
        let changeCount = pasteboard.changeCount
        clipboardWriteTask = Task<ClipClipboardReceipt?, Never> {
            defer { if generation == clipboardRequestGeneration { clipboardWriteTask = nil } }
            do {
                let data = try await owner.call("clipboard.copy", ["clip_ids": selection.ids.sorted(), "expected_revision": revision, "sequence": sequence])
                guard owner === engine, generation == clipboardRequestGeneration,
                      pasteboard.changeCount == changeCount else { return nil }
                guard let raw = try JSONSerialization.jsonObject(with: data) as? [String: Any],
                      let records = raw["clips"] as? [[String: Any]],
                      let project = raw["project"] as? String else { throw AppError("Invalid clip snapshot") }
                let ids = records.compactMap { $0["id"] as? String }
                guard ids.count == records.count, !ids.isEmpty else { throw AppError("Invalid clip snapshot") }
                pasteboard.clearContents()
                guard pasteboard.setData(data, forType: Self.clipPasteboardType) else { throw AppError("Could not copy clips to the clipboard") }
                let publishedCount = pasteboard.changeCount
                if cutting {
                    guard sequence == activeSequenceID, let result = await sendEdit(["kind": "timeline_edit", "action": "delete_clips", "clip_ids": ids,
                                        "clipboard_context": ["project": project, "source_generation": raw["source_generation"] ?? NSNull()]],
                                       on: owner, expectedRevision: revision) else { return nil }
                    return ClipClipboardReceipt(changeCount: publishedCount, cutRevision: result.revision)
                }
                return ClipClipboardReceipt(changeCount: publishedCount, cutRevision: nil)
            } catch {
                if owner === engine, generation == clipboardRequestGeneration { errorMessage = "Could not copy clips: \(error)" }
                return nil
            }
        }
    }

    func pasteClips(inserting: Bool, pasteboard: NSPasteboard = .general) {
        guard canEditTimeline || clipboardWriteTask != nil, let owner = engine, let timeline else { return }
        let pending = clipboardWriteTask
        let generation = clipboardRequestGeneration
        let revision = editRevision
        let changeCount = pasteboard.changeCount
        let start = max(0, Int((playheadS*Double(timeline.timebase)).rounded()))
        Task {
            var expectedRevision = revision
            var expectedChangeCount = changeCount
            if let pending {
                guard let receipt = await pending.value, pasteboard.changeCount == receipt.changeCount else { return }
                expectedRevision = receipt.cutRevision ?? revision
                expectedChangeCount = receipt.changeCount
            } else if pasteboard.changeCount != changeCount { return }
            guard owner === engine, generation == clipboardRequestGeneration else { return }
            do {
                guard let data = pasteboard.data(forType: Self.clipPasteboardType) else { throw AppError("Copy clips from this project before pasting.") }
                guard pasteboard.changeCount == expectedChangeCount else { return }
                guard let snapshot = try JSONSerialization.jsonObject(with: data) as? [String: Any] else { throw AppError("Invalid clip clipboard") }
                editTracks(["action": "paste_clips", "snapshot": snapshot, "start_frame": start, "mode": inserting ? "insert" : "overwrite"],
                           expectedRevision: expectedRevision, on: owner) { result in
                    self.setClipSelection(Set(result.createdClipIds), primary: result.createdClipIds.first)
                    self.revealClipPanel()
                }
            } catch { errorMessage = "Could not paste clips: \(error)" }
        }
    }

    func selectTranscriptClip(_ segID: String) {
        guard let layout = timeline?.trackLayout else { return }
        if let clip = layout.clips.first(where: { $0.kind == "audio" && ($0.id == "audio:segment:"+segID || $0.originKind == "placed" && $0.originId == segID) }) {
            selectTrackClip(clip)
        }
    }
}
