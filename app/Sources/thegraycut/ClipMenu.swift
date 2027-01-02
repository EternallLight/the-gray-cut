import AppKit

enum ClipCommand: CaseIterable {
    case split, merge, delete
    case nudgeBack, nudgeForward, slower, faster
    case link, fades, sourceAudio, talkingHead
    case selectAtPlayhead, previous, next
    case properties, reveal

    var title: String {
        switch self {
        case .split: "Split at Playhead"
        case .merge: "Merge with Next Clip"
        case .delete: "Delete"
        case .nudgeBack: "Nudge Edge Back One Frame"
        case .nudgeForward: "Nudge Edge Forward One Frame"
        case .slower: "Slower by 0.25×"
        case .faster: "Faster by 0.25×"
        case .link: "Link Audio and Video"
        case .fades: "Add Default Fades"
        case .sourceAudio: "Disable Source Audio"
        case .talkingHead: "Talking Head"
        case .selectAtPlayhead: "Select Clip at Playhead"
        case .previous: "Select Previous Clip"
        case .next: "Select Next Clip"
        case .properties: "Properties"
        case .reveal: "Show in Finder"
        }
    }

    var key: (text: String, modifiers: NSEvent.ModifierFlags)? {
        switch self {
        case .split: ("k", .command)
        case .delete: ("\u{7f}", [])
        case .nudgeBack: ("\u{f702}", [])
        case .nudgeForward: ("\u{f703}", [])
        case .slower: ("[", [])
        case .faster: ("]", [])
        case .link: ("l", .command)
        case .fades: ("d", .command)
        case .talkingHead: ("t", [])
        case .selectAtPlayhead: ("d", [])
        case .previous: ("\u{f700}", .option)
        case .next: ("\u{f701}", .option)
        case .reveal: ("r", [.command, .shift])
        case .merge, .sourceAudio, .properties: nil
        }
    }

    var onlyLooks: Bool { [.selectAtPlayhead, .previous, .next, .properties, .reveal].contains(self) }
    var needsScreencasts: Bool { [.merge, .slower, .faster, .talkingHead].contains(self) }
}

final class ClipMenu: NSMenu, NSMenuDelegate {
    convenience init(target: AppDelegate) {
        self.init(title: "Clip")
        delegate = self
        for command in ClipCommand.allCases {
            if [.nudgeBack, .link, .selectAtPlayhead, .properties].contains(command) { addItem(.separator()) }
            let item = addItem(withTitle: command.title, action: #selector(AppDelegate.clipCommand(_:)), keyEquivalent: "")
            item.representedObject = command
            item.target = target
        }
    }

    // A closed menu with keys would swallow them in text boxes.
    func menuWillOpen(_ menu: NSMenu) {
        for item in items {
            guard let key = (item.representedObject as? ClipCommand)?.key else { continue }
            item.keyEquivalent = key.text
            item.keyEquivalentModifierMask = key.modifiers
        }
    }

    func menuDidClose(_ menu: NSMenu) { items.forEach { $0.keyEquivalent = "" } }
}

extension AppModel {
    func menuTitle(_ command: ClipCommand) -> String {
        switch command {
        case .link where selectedTrackClip?.linkId != nil: "Unlink Audio and Video"
        case .sourceAudio where selectedTrackClip?.suppressed == true: "Enable Source Audio"
        default: command.title
        }
    }

    func canPerform(_ command: ClipCommand) -> Bool {
        guard phase == .review, canEditTimeline || command.onlyLooks, let timeline, let layout = timeline.trackLayout else { return false }
        let clip = selectedTrackClip
        switch command {
        case .split:
            guard selectedTrackGap == nil, selectedClipCount <= 1, let target = clip ?? playingTrackClip else { return false }
            let frame = Int((playheadS*Double(timeline.timebase)).rounded()), ids = layout.linkedClipIDs([target.id])
            return layout.clips.contains { ids.contains($0.id) && $0.startFrame < frame && frame < $0.startFrame+$0.durationFrames }
        case .merge:
            guard selectedClipCount == 1, clip?.kind == "video" else { return false }
            return selectedSegment.map { $0.segId != timeline.segments.last?.segId } ?? (selectedOverlay.map(canMergeOverlay) == true)
        case .delete: return selectedTrackGap != nil || clip != nil
        case .nudgeBack, .nudgeForward: return selectedClipCount == 1
        case .link: return clip != nil
        case .fades: return selectedTrackClips.contains { $0.kind == "video" }
        case .sourceAudio: return clip?.kind == "audio"
        case .slower, .faster: return brollOverlaySelection.count == 1 && brollMutationCount == 0
        case .talkingHead:
            return brollOverlaySelection.count == 1 && brollMutationCount == 0 && selectedOverlay?.isGraphics == false
                && timeline.includeTalkingHead
        case .selectAtPlayhead: return playingTrackClip != nil
        case .previous: return adjacentTrackClip(-1) != nil
        case .next: return adjacentTrackClip(1) != nil
        case .properties: return clip != nil
        case .reveal: return clip.flatMap { timeline.assets[$0.assetId] } != nil
        }
    }

    func perform(_ command: ClipCommand) {
        switch command {
        case .split: splitAtPlayhead()
        case .merge: mergeActiveWithNext()
        case .delete: deleteSelected()
        case .nudgeBack: nudgeSelectedEdge(frames: -1)
        case .nudgeForward: nudgeSelectedEdge(frames: 1)
        case .slower: _ = editSelectedOverlay(key: "[")
        case .faster: _ = editSelectedOverlay(key: "]")
        case .link: selectedTrackClip.map(toggleTrackClipLink)
        case .fades: addDefaultClipFades()
        case .sourceAudio: selectedTrackClip.map(toggleSourceAudio)
        case .talkingHead: _ = editSelectedOverlay(key: "t")
        case .selectAtPlayhead: selectClipAtPlayhead()
        case .previous: selectAdjacentClip(-1)
        case .next: selectAdjacentClip(1)
        case .properties: selectedTrackClip.map { openClipPanel($0) }
        case .reveal: revealSelectedClip()
        }
    }

    func toggleSourceAudio(_ clip: TrackClip) {
        editTracks(["action": "audio_enabled", "clip_id": clip.id, "enabled": clip.suppressed])
    }
}
