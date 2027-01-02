import SwiftUI
import AppKit

struct ClipInspector: View {
    @EnvironmentObject var model: AppModel

    static func scaleHint(_ clip: TrackClip, tall: TallFacts?) -> String {
        let fit: String
        if let tall {
            let layout = tall.shortsLayout
            if tall.panelClips.contains(clip.id) {
                switch layout {
                case .talkingHeadBelow: fit = "fills the top panel"
                case .wideSlice: fit = "fills the square window"
                case .faceCard, .headless: fit = "fills the frame height around the middle of the phone screen"
                }
            } else if isTalkingHead(clip), layout != .headless {
                fit = layout == .talkingHeadBelow ? "fills the full frame, or fits the bottom panel height while a screencast plays"
                    : "fills the full frame, or the face card while a screencast plays"
            } else {
                return "This clip is hidden in the tall layout."
            }
        } else {
            fit = "fits the sequence"
        }
        return "Drag values to adjust. 100% \(fit). The anchor stays centered."
    }

    private var trackClip: TrackClip? {
        model.inspectedTrackClip
    }
    private var overlay: OverlayClip? { model.selectedClipCount == 1 && model.brollOverlaySelection.count == 1 ? model.selectedOverlay : nil }
    private var segment: Segment? {
        model.selectedClipCount == 1 && model.selection.count == 1 ? model.selectedSegment : nil
    }
    private var selectedCount: Int { model.selectedClipCount }

    var body: some View {
        VStack(spacing: 0) {
            header
            if let clip = trackClip {
                panel(trackClipContent(clip), keys: [("⇧⌘R", "Show in Finder")])
            } else if let clip = overlay {
                panel(overlayContent(clip), keys: [("T", "Talking head"), ("[ ]", "Speed"), ("⌥↑↓", "Prev/next")])
            } else if let seg = segment {
                panel(segmentContent(seg), keys: [("⌥↑↓", "Prev/next"), ("⇧⌘R", "Show in Finder")])
            } else if selectedCount > 1 {
                panel(multiContent, keys: [("Esc", "Clear selection")])
            } else {
                empty
            }
        }.foregroundColor(GC.text).frame(width: 380).background(GC.sideBg)
            .overlay(alignment: .leading) { Rectangle().fill(GC.border).frame(width: 0.5) }
    }

    private var header: some View {
        HStack(spacing: 10) {
            Image(systemName: "slider.horizontal.3").font(.system(size: 13)).foregroundColor(GC.accent)
                .frame(width: 26, height: 26).background(RoundedRectangle(cornerRadius: 6).fill(GC.accent.opacity(0.18)))
            Text("Clip").font(.system(size: 14, weight: .semibold))
            Spacer(minLength: 0)
            if overlay != nil || segment != nil {
                iconButton("chevron.up", "Previous clip on lane") { model.selectAdjacentClip(-1) }
                iconButton("chevron.down", "Next clip on lane") { model.selectAdjacentClip(1) }
            }
            iconButton("xmark", "Close Clip panel") { model.sidePanel = nil }
        }.padding(.leading, 16).padding(.trailing, 12).frame(height: 52)
            .overlay(alignment: .bottom) { Rectangle().fill(GC.border2).frame(height: 0.5) }
    }

    private func panel<Content: View>(_ content: Content, keys: [(String, String)]) -> some View {
        VStack(spacing: 0) {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) { content }
                    .padding(.horizontal, 16).padding(.top, 14).padding(.bottom, 20)
            }
            HStack(spacing: 10) {
                ForEach(keys, id: \.0) { item in HStack(spacing: 5) { Kbd(item.0); Text(item.1) } }
                Spacer(minLength: 0)
            }.font(.system(size: 11)).foregroundColor(GC.muted).lineLimit(1).padding(.horizontal, 16).frame(height: 34)
                .gcRowDivider()
        }
    }

    @ViewBuilder private func trackClipContent(_ clip: TrackClip) -> some View {
        if clip.kind == "video", clip.originKind == "placed", clip.provenance?.kind == "overlay" || !(clip.effects ?? []).isEmpty {
            overlayContent(clip.overlayValue(timebase: model.timeline?.timebase ?? 30), trackClip: clip)
        } else if clip.kind == "video", clip.originKind == "overlay", let overlay {
            overlayContent(overlay, trackClip: clip)
        } else if clip.originKind == "segment", clip.kind == "video", let segment {
            segmentContent(segment, trackClip: clip)
        } else {
            componentContent(clip)
        }
    }

    @ViewBuilder private func componentContent(_ clip: TrackClip) -> some View {
        let rate = Double(max(model.timeline?.timebase ?? 30, 1))
        let audio = clip.kind == "audio"
        identity(name: model.timeline?.assets[clip.assetId]?.filename ?? clip.assetId,
                 symbol: audio ? "waveform" : "film", tint: audio ? GC.talkingHead : GC.screencast,
                 lane: Self.identityLane(clip, model: model), kind: audio ? "Audio component" : "Placed clip") {
            Text(model.timeline?.trackLayout?.tracks.first { $0.id == clip.trackId }?.name ?? clip.trackId)
        }
        stats(start: Double(clip.startFrame) / rate, duration: Double(clip.durationFrames) / rate,
              sourceIn: clip.sourceIn.seconds, sourceOut: clip.sourceOut.seconds, speed: clip.speed)
        if !audio { motionContent(clip) }
        section("Playback") {
            if clip.kind == "video" && clip.originKind == "placed" {
                row("circle.lefthalf.filled", "Opacity") {
                    OpacityControl(clip: clip.overlayValue(timebase: Int(rate)), trackClip: clip)
                        .id("\(clip.id)@\(clip.opacity)@\(String(describing: clip.keyframes?.opacity))")
                }.gcRowDivider()
            }
            if !clip.id.hasPrefix("audio:segment:") {
                row("gauge.with.dots.needle.33percent", "Speed") {
                    HStack(spacing: 4) {
                        ForEach([0.5, 1.0, 1.5, 2.0], id: \.self) { preset in
                            let on = abs(clip.speed - preset) < 0.001
                            Button(String(format: "%g×", preset)) { model.setTrackClipSpeed(clip, speed: preset) }
                                .buttonStyle(.plain).font(.system(size: 11, weight: .medium, design: .monospaced))
                                .foregroundColor(on ? GC.accent : GC.muted).padding(.horizontal, 5).frame(height: 20)
                                .background(RoundedRectangle(cornerRadius: 4).fill(on ? GC.accent.opacity(0.14) : Color.clear))
                                .accessibilityLabel(String(format: "Speed %g×", preset))
                        }
                    }
                }
            }
            row(clip.linkId == nil ? "link.badge.plus" : "link", clip.linkId == nil ? "Unlinked" : "Linked") {
                Button(clip.linkId == nil ? "Link audio and video" : "Unlink audio and video") { model.toggleTrackClipLink(clip) }
                    .buttonStyle(GCButtonStyle(variant: .sm))
            }.gcRowDivider()
        }.disabled(!model.canEditTimeline)
        if audio {
            section("Audio") {
                row(clip.suppressed ? "speaker.slash" : "speaker.wave.2", "Source audio",
                    subtitle: Text(clip.suppressed ? "Suppressed" : "Enabled")) {
                    GCSwitch(isOn: Binding(get: { !clip.suppressed }, set: {
                        model.editTracks(["action": "audio_enabled", "clip_id": clip.id, "enabled": $0])
                    }), label: "Source audio")
                }.disabled(!model.canEditTimeline)
                if let frames = clip.audioFadeInFrames {
                    info("Fade in") { Text("\(frames) frames") }.gcRowDivider()
                }
                if let frames = clip.audioFadeOutFrames {
                    info("Fade out") { Text("\(frames) frames") }.gcRowDivider()
                }
            }
        }
        sourceFile(clip.assetId)
    }

    @ViewBuilder private func overlayContent(_ clip: OverlayClip, trackClip: TrackClip? = nil) -> some View {
        let insetOn = model.timeline?.includeTalkingHead ?? true
        let headOn = clip.talkingHead && insetOn
        let headNote: Text? = !insetOn ? nil : model.talkingHeadOffByFill(clip)
            ? Text("\(Image(systemName: "sparkle")) Turned off by Plan Coverage — it covered something or your face was already showing")
            : Text("Portrait in the bottom-right corner")
        identity(name: model.overlayName(clip), symbol: clip.isGraphics ? "sparkles.rectangle.stack" : "display", tint: GC.screencast,
                 lane: Self.identityLane(trackClip, model: model, overlay: clip),
                 kind: clip.isGraphics ? "Motion graphics" : model.has("talking_head") ? "Screencast" : "Placed clip") {
            if let owner = clip.ownerSectionId {
                Label("Plan Coverage · \(model.brollSections.first { $0.id == owner }?.title ?? "section")", systemImage: "square.stack")
            } else {
                Label("Placed by hand", systemImage: "hand.raised")
            }
        }
        if let trackClip {
            trackStats(trackClip)
            motionContent(trackClip)
        } else {
            stats(start: clip.timelineStart.seconds, duration: clip.duration.seconds, sourceIn: clip.sourceIn.seconds,
                  sourceOut: clip.sourceOut.seconds, speed: clip.speed)
        }
        section("On screen") {
            row(clip.visible ? "eye" : "eye.slash", "Visible", subtitle: clip.visible ? nil : Text("Kept on the timeline · not in preview or export")) {
                GCSwitch(isOn: Binding(get: { clip.visible }, set: { model.setOverlayProps(clip, ["visible": $0]) }), label: "Visible")
            }
            if !clip.isGraphics && model.has("talking_head") {
                row(headOn ? "person" : "person.fill.xmark", "Talking head", dimmed: !insetOn, subtitle: headNote) {
                    Kbd("T")
                    GCSwitch(isOn: Binding(get: { headOn }, set: { model.setOverlayProps(clip, ["talking_head": $0]) }), label: "Talking head")
                        .disabled(!insetOn)
                }.gcRowDivider()
            }
            if !insetOn && !clip.isGraphics {
                HStack(alignment: .firstTextBaseline, spacing: 7) {
                    Image(systemName: "info.circle").foregroundColor(GC.muted)
                    Text("Off for the whole project. Turn on **Include small talking head** in \(Text("Plan Coverage").foregroundColor(GC.accent).fontWeight(.medium)).")
                        .fixedSize(horizontal: false, vertical: true)
                        .onTapGesture { model.openCoverageSheet() }
                }.font(.system(size: 11.5)).foregroundColor(GC.text2).padding(.horizontal, 12).padding(.top, 8).padding(.bottom, 9)
                    .frame(maxWidth: .infinity, alignment: .leading).background(GC.track.opacity(0.35)).gcRowDivider()
            }
        }.disabled(!model.canEditTimeline)
        section("Playback") {
            row("gauge.with.dots.needle.33percent", "Speed") {
                HStack(spacing: 4) {
                    ForEach([1.0, 1.5, 2.0], id: \.self) { preset in
                        let on = abs(clip.speed - preset) < 0.001
                        Button(String(format: "%g×", preset)) { model.setOverlaySpeed(clip, speed: preset) }
                            .buttonStyle(.plain).font(.system(size: 11, weight: .medium, design: .monospaced))
                            .foregroundColor(on ? GC.accent : GC.muted).padding(.horizontal, 5).frame(height: 20)
                            .background(RoundedRectangle(cornerRadius: 4).fill(on ? GC.accent.opacity(0.14) : Color.clear))
                    }
                }
                SpeedControl(clip: clip).id("\(clip.id)@\(clip.speed)")
            }
            row("circle.lefthalf.filled", "Opacity") {
                OpacityControl(clip: clip, trackClip: trackClip)
                    .id("\(clip.id)@\(clip.opacity)@\(String(describing: trackClip?.keyframes?.opacity))")
            }.gcRowDivider()
        }.disabled(!model.canEditTimeline)
        if !clip.effects.isEmpty {
            section("Zooms and highlights") {
                ForEach(Array(clip.effects.sorted { $0.inS < $1.inS }.enumerated()), id: \.element.id) { index, effect in
                    effectRow(clip, effect).gcRowDivider(index > 0)
                }
            }.disabled(!model.canEditTimeline || model.timeline?.tall != nil)
        }
        sourceFile(clip.assetId)
    }

    @MainActor
    static func identityLane(_ clip: TrackClip?, model: AppModel, overlay: OverlayClip? = nil) -> String {
        clip.map { model.trackCode($0.trackId) } ?? overlay.map { model.trackCode(for: $0) } ?? "V1"
    }

    private func effectRow(_ clip: OverlayClip, _ effect: OverlayEffect) -> some View {
        let zoom = clip.effectPlan?.zooms.first { $0.effectId == effect.id }
        let highlight = clip.effectPlan?.highlights.first { $0.effectId == effect.id }
        let name = effect.kind == "zoom" ? "Zoom" + (zoom.map { String(format: " %.2g×", $0.amount) } ?? "") : "Highlight"
        let time = zoom.map { range($0.startS, $0.endS) } ?? highlight.map { range($0.startS, $0.endS) }
        let note = zoom?.status == "skipped" ? "\(time ?? "") · Hidden by an earlier zoom" : time ?? "Outside the clip"
        return row(effect.kind == "zoom" ? "plus.magnifyingglass" : "highlighter", name, dimmed: !effect.enabled, subtitle: Text(note)) {
            GCSwitch(isOn: Binding(get: { effect.enabled }, set: { model.editOverlayEffect(clip, effectId: effect.id, ["enabled": $0]) }), label: name)
            iconButton("trash", "Remove \(name.lowercased())") { model.editOverlayEffect(clip, effectId: effect.id, ["remove": true]) }
        }
    }

    @ViewBuilder private func segmentContent(_ seg: Segment, trackClip: TrackClip? = nil) -> some View {
        let title = model.brollSections.first { section in seg.spanId.map { section.spanIds.contains($0) } ?? false }?.title
        identity(name: model.timeline?.assets[seg.assetId]?.filename ?? seg.assetId, symbol: "person", tint: GC.talkingHead,
                 lane: Self.identityLane(trackClip, model: model),
                 kind: seg.isExternal ? "Dropped-in clip" : "Talking head") {
            if let title { Text(title) }
        }
        if let trackClip {
            trackStats(trackClip)
            motionContent(trackClip)
        } else {
            stats(start: seg.timelineStart.seconds, duration: seg.duration.seconds, sourceIn: seg.sourceIn.seconds,
                  sourceOut: seg.sourceOut.seconds, speed: 1)
        }
        if !seg.isExternal {
            section("Transcript match") {
                info("Confidence") {
                    Text(String(format: "%.0f%%", seg.confidence * 100)).font(.system(size: 12.5, design: .monospaced))
                    Capsule().fill(GC.track).frame(maxWidth: 120, maxHeight: 4)
                        .overlay(alignment: .leading) { GeometryReader { Capsule().fill(GC.talkingHead).frame(width: $0.size.width * seg.confidence) } }
                }
            }
        }
        sourceFile(seg.assetId)
        Label("Linked audio keeps its position when you change picture framing.", systemImage: "link")
            .font(.system(size: 11.5)).foregroundColor(GC.muted).padding(.horizontal, 2)
    }

    private func trackStats(_ clip: TrackClip) -> some View {
        let rate = Double(max(model.timeline?.timebase ?? 30, 1))
        return stats(start: Double(clip.startFrame)/rate, duration: Double(clip.durationFrames)/rate,
                     sourceIn: clip.sourceIn.seconds, sourceOut: clip.sourceOut.seconds, speed: clip.speed)
    }

    private func motionContent(_ clip: TrackClip) -> some View {
        let size = CGSize(width: model.timeline?.sequenceFormat.width ?? 1920, height: model.timeline?.sequenceFormat.height ?? 1080)
        return section("Motion") {
            ClipMotionControls(model: model, clip: clip, size: size, keys: clip.originKind != "segment")
                .id([clip.id, "\(size)", model.engine.map { String(describing: ObjectIdentifier($0)) } ?? "",
                     "\(restingCentre(clip, tall: model.timeline?.tall, size: size))"])
        }.disabled(!model.canEditTimeline || model.timeline?.trackLayout?.tracks.first { $0.id == clip.trackId }?.locked == true)
    }

    @ViewBuilder private var multiContent: some View {
        if model.timeline?.trackLayout != nil {
            section("Selection") {
                ForEach(model.selectedTrackClips) { clip in
                    HStack {
                        Text(model.trackCode(clip.trackId)).foregroundColor(GC.muted)
                        Text(model.timeline?.assets[clip.assetId]?.filename ?? clip.assetId).lineLimit(1)
                        Spacer()
                        Text("\(clip.durationFrames) frames").foregroundColor(GC.muted)
                    }.font(.system(size: 12)).padding(12)
                }
            }
            Text("Select one clip to change its settings.").font(.system(size: 11.5)).foregroundColor(GC.muted)
        } else {
            let clips = (model.timeline?.overlays ?? []).filter { model.brollOverlaySelection.contains($0.id) }
            let segs = (model.timeline?.segments ?? []).filter { model.selection.contains($0.segId) }
            let total = clips.map { $0.duration.seconds }.reduce(0, +) + segs.map { $0.duration.seconds }.reduce(0, +)
            identity(name: "\(selectedCount) clips selected", symbol: "square.on.square", tint: GC.track, symbolColor: GC.text2, lane: clips.isEmpty ? "V1" : "V2",
                     kind: clips.isEmpty ? "Talking head" : "Screencasts") { Text("\(mmss(total)) on the timeline") }
            section("Selection") {
                ForEach(Array(clips.enumerated()), id: \.element.id) { index, clip in
                    HStack(spacing: 9) {
                        RoundedRectangle(cornerRadius: 3).fill(GC.screencast).frame(width: 22, height: 14)
                        Text(model.overlayName(clip)).font(.system(size: 12.5)).lineLimit(1)
                        Spacer(minLength: 4)
                        ClipBadges(clip: clip).fixedSize()
                        Text(range(clip.timelineStart.seconds, clip.endSeconds)).font(.system(size: 11.5, design: .monospaced)).foregroundColor(GC.muted).fixedSize()
                    }.padding(.horizontal, 12).frame(minHeight: 34).gcRowDivider(index > 0)
                }
                ForEach(Array(segs.enumerated()), id: \.element.id) { index, seg in
                    HStack(spacing: 9) {
                        RoundedRectangle(cornerRadius: 3).fill(GC.talkingHead).frame(width: 22, height: 14)
                        Text(model.timeline?.assets[seg.assetId]?.filename ?? seg.assetId).font(.system(size: 12.5)).lineLimit(1)
                        Spacer(minLength: 4)
                        Text(range(seg.timelineStart.seconds, seg.timelineStart.seconds + seg.duration.seconds)).font(.system(size: 11.5, design: .monospaced)).foregroundColor(GC.muted).fixedSize()
                    }.padding(.horizontal, 12).frame(minHeight: 34).gcRowDivider(index > 0 || !clips.isEmpty)
                }
            }
            Label("Select one clip to change its settings.", systemImage: "info.circle")
                .font(.system(size: 11.5)).foregroundColor(GC.muted).padding(.horizontal, 2)
        }
    }

    private var empty: some View {
        VStack(spacing: 6) {
            Spacer()
            Image(systemName: "cursorarrow").font(.system(size: 18)).foregroundColor(GC.dim).frame(width: 44, height: 44)
                .overlay(RoundedRectangle(cornerRadius: 10).strokeBorder(GC.borderStrong, style: StrokeStyle(lineWidth: 1.5, dash: [4, 3])))
                .padding(.bottom, 6)
            Text("No clip selected").font(.system(size: 13.5, weight: .semibold)).foregroundColor(GC.text2)
            Text("Click a clip on the timeline to see its settings.").font(.system(size: 12)).foregroundColor(GC.muted)
            HStack(spacing: 6) { Kbd("⌥↑"); Kbd("⌥↓"); Text("select previous / next clip") }
                .font(.system(size: 11.5)).foregroundColor(GC.muted).padding(.top, 14)
            Spacer(); Spacer()
        }.multilineTextAlignment(.center).padding(.horizontal, 40).frame(maxWidth: .infinity)
    }

    private func identity<Origin: View>(name: String, symbol: String, tint: Color, symbolColor: Color = .white, lane: String, kind: String,
                                        @ViewBuilder origin: () -> Origin) -> some View {
        HStack(spacing: 11) {
            Image(systemName: symbol).font(.system(size: 16)).foregroundColor(symbolColor)
                .frame(width: 36, height: 36).background(RoundedRectangle(cornerRadius: 7).fill(tint).overlay(RoundedRectangle(cornerRadius: 7).fill(Color.black.opacity(0.15))))
            VStack(alignment: .leading, spacing: 3) {
                Text(name).font(.system(size: 15, weight: .semibold)).lineLimit(1).truncationMode(.middle).help(name)
                HStack(spacing: 6) {
                    Text(lane).font(.system(size: 10.5, weight: .semibold, design: .monospaced)).foregroundColor(GC.text2)
                        .padding(.horizontal, 5).padding(.vertical, 1).background(RoundedRectangle(cornerRadius: 4).fill(GC.track))
                    Text(kind)
                    Circle().fill(GC.dim).frame(width: 2.5, height: 2.5)
                    origin()
                }.font(.system(size: 12)).foregroundColor(GC.muted).lineLimit(1)
            }
        }
    }

    private func stats(start: Double, duration: Double, sourceIn: Double, sourceOut: Double, speed: Double) -> some View {
        HStack(spacing: 0) {
            stat("Timeline", range(start, start + duration)).frame(width: 139, alignment: .leading)
            stat("Duration", mmss(duration)).frame(width: 70, alignment: .leading).overlay(alignment: .leading) { Rectangle().fill(GC.border2).frame(width: 0.5) }
            stat("Source", range(sourceIn, sourceOut),
                 note: abs(speed - 1) > 0.001 ? "\(mmss(sourceOut - sourceIn)) at \(String(format: "%.3g", speed))×" : nil)
                .frame(maxWidth: .infinity, alignment: .leading).overlay(alignment: .leading) { Rectangle().fill(GC.border2).frame(width: 0.5) }
        }.fixedSize(horizontal: false, vertical: true).gcGroup()
    }

    private func range(_ start: Double, _ end: Double) -> String { "\(mmss(start)) – \(mmss(end))" }

    private func stat(_ label: String, _ value: String, note: String? = nil) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(label).font(.system(size: 11)).foregroundColor(GC.muted)
            Text(value).font(.system(size: 11.5, weight: .medium, design: .monospaced)).lineLimit(1).minimumScaleFactor(0.8)
            if let note { Text(note).font(.system(size: 11)).foregroundColor(GC.muted).lineLimit(1) }
        }.padding(.horizontal, 9).padding(.top, 9).padding(.bottom, 10).frame(maxHeight: .infinity, alignment: .top)
    }

    private func section<Content: View>(_ title: String, @ViewBuilder _ content: () -> Content) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(title).font(.system(size: 11.5, weight: .semibold)).foregroundColor(GC.muted).padding(.horizontal, 2)
            VStack(spacing: 0) { content() }.gcGroup()
        }
    }

    private func row<End: View>(_ symbol: String, _ label: String, dimmed: Bool = false, subtitle: Text? = nil,
                                @ViewBuilder end: () -> End) -> some View {
        HStack(spacing: 10) {
            Image(systemName: symbol).font(.system(size: 13)).foregroundColor(dimmed ? GC.dim : GC.muted).frame(width: 16)
            VStack(alignment: .leading, spacing: 1) {
                Text(label).font(.system(size: 13)).foregroundColor(dimmed ? GC.dim : GC.text)
                if let subtitle { subtitle.font(.system(size: 11.5)).foregroundColor(GC.muted).fixedSize(horizontal: false, vertical: true) }
            }
            Spacer(minLength: 8)
            HStack(spacing: 8) { end() }
        }.padding(.horizontal, 12).padding(.vertical, 6).frame(minHeight: 40)
    }

    @ViewBuilder private func sourceFile(_ assetId: String) -> some View {
        if let asset = model.timeline?.assets[assetId] {
            let url = URL(fileURLWithPath: asset.path)
            section("Source file") {
                if asset.width > 0 {
                    info("Size") { Text(verbatim: "\(asset.width) × \(asset.height)").font(.system(size: 12.5, design: .monospaced)) }
                    info("Frame rate") {
                        Text(String(format: "%.4g fps", Double(asset.fps.num) / Double(max(asset.fps.den, 1)))).font(.system(size: 12.5, design: .monospaced))
                    }.gcRowDivider()
                }
                VStack(alignment: .leading, spacing: 7) {
                    (Text(url.deletingLastPathComponent().path + "/").foregroundColor(GC.text2)
                        + Text(url.lastPathComponent).fontWeight(.semibold).foregroundColor(GC.text))
                        .font(.system(size: 11.5, design: .monospaced)).lineSpacing(2).textSelection(.enabled)
                        .fixedSize(horizontal: false, vertical: true)
                    HStack(spacing: 8) {
                        Button { model.revealSelectedClip() } label: { Label("Show in Finder", systemImage: "folder") }
                            .buttonStyle(GCButtonStyle(variant: .sm))
                        Kbd("⇧⌘R")
                    }
                }.padding(.horizontal, 12).padding(.top, 9).padding(.bottom, 10).frame(maxWidth: .infinity, alignment: .leading).gcRowDivider(asset.width > 0)
            }
        }
    }

    private func info<Value: View>(_ label: String, @ViewBuilder _ value: () -> Value) -> some View {
        HStack(spacing: 0) {
            Text(label).foregroundColor(GC.muted).frame(width: 90, alignment: .leading)
            HStack(spacing: 8) { value() }
            Spacer(minLength: 0)
        }.font(.system(size: 12.5)).padding(.horizontal, 12).padding(.vertical, 9)
    }

    private func iconButton(_ symbol: String, _ help: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: symbol).font(.system(size: 11, weight: .semibold)).foregroundColor(GC.muted)
                .frame(width: 26, height: 24).contentShape(Rectangle())
        }.buttonStyle(.plain).help(help).accessibilityLabel(help)
    }
}

private struct ClipMotionControls: View {
    @ObservedObject var model: AppModel
    let clip: TrackClip
    let keys: Bool
    @StateObject private var draft: ClipMotionDraft

    private struct Accepted: Equatable {
        let motion: ClipMotion?
        let revision: Int
    }

    init(model: AppModel, clip: TrackClip, size: CGSize, keys: Bool) {
        self.model = model
        self.clip = clip
        self.keys = keys
        _draft = StateObject(wrappedValue: ClipMotionDraft(model: model, clip: clip, size: size, keys: keys))
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 10) {
                field("Position X", index: 0, unit: "px", id: "clip.motion.x")
                    .disabled(draft.keyed("position") && !draft.inside)
                field("Position Y", index: 1, unit: "px", id: "clip.motion.y")
                    .disabled(draft.keyed("position") && !draft.inside)
                if keys {
                    KeyDiamond(setting: "position", on: draft.keysHere.contains("position"), inside: draft.inside) {
                        model.toggleKey(clip, "position")
                    }
                }
            }
            HStack(spacing: 10) {
                field("Scale", index: 2, unit: "%", id: "clip.motion.scale")
                    .disabled(draft.keyed("scale") && !draft.inside)
                if keys {
                    KeyDiamond(setting: "scale", on: draft.keysHere.contains("scale"), inside: draft.inside) {
                        model.toggleKey(clip, "scale")
                    }
                }
                Spacer(minLength: 0)
                Button("Reset", action: draft.reset).buttonStyle(GCButtonStyle(variant: .sm))
                    .accessibilityIdentifier("clip.motion.reset")
            }
            Text(draft.invalid ? "Use offsets in whole pixels within ±1,000,000 px and a fitted scale from 1% to 1,000%." : ClipInspector.scaleHint(clip, tall: model.timeline?.tall))
                .font(.system(size: 11)).foregroundColor(draft.invalid ? GC.accent : GC.muted)
        }.padding(12)
            .onReceive(model.transport.$playheadS) { draft.follow($0) }
            .onChange(of: Accepted(motion: clip.motion, revision: model.editRevision)) { draft.accept($0.motion, revision: $0.revision) }
            .onChange(of: model.timelineGestureGeneration) { _ in draft.cancel() }
            .onDisappear { draft.cancel() }
    }

    private func field(_ label: String, index: Int, unit: String, id: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(label).font(.system(size: 11)).foregroundColor(GC.muted)
            HStack(spacing: 4) {
                MotionNumberField(text: draft.texts[index], label: label, identifier: id,
                                  begin: draft.begin, change: { draft.change($0, at: index) }, commit: draft.commit, cancel: draft.discardDraft,
                                  isCurrent: { draft.isCurrent }, cancellation: draft.cancellation)
                    .accessibilityLabel(label).accessibilityIdentifier(id)
                    .frame(minWidth: 48)
                Text(unit).foregroundColor(GC.muted)
            }.font(.system(size: 12, design: .monospaced)).padding(.horizontal, 7).frame(height: 26)
                .background(GC.fieldInset).clipShape(RoundedRectangle(cornerRadius: 5))
        }
    }
}

private struct KeyDiamond: View {
    let setting: String
    let on: Bool
    let inside: Bool
    let action: () -> Void

    private var help: String { on ? "Remove the \(setting) key at the playhead" : "Add the \(setting) key at the playhead" }

    var body: some View {
        Button(action: action) {
            Image(systemName: on ? "diamond.fill" : "diamond").font(.system(size: 11, weight: .semibold))
                .foregroundColor(on ? GC.accent : GC.muted)
                .frame(width: 26, height: 24).contentShape(Rectangle())
        }.buttonStyle(.plain).disabled(!inside).help(help).accessibilityLabel(help)
            .accessibilityIdentifier("clip.key.\(setting)")
    }
}

struct ClipBadges: View {
    let clip: OverlayClip
    var muted = false

    var body: some View {
        HStack(spacing: 3) {
            EffectDots(clip: clip, muted: muted)
            if !clip.talkingHead {
                badge(Image(systemName: "person.fill.xmark").font(.system(size: 8.5, weight: .semibold)), fill: Color(white: 0.11), text: .white)
                    .help("Talking head off")
            }
            if clip.opacity < 1 {
                badge(Text("\(Int((clip.opacity * 100).rounded()))%"), fill: Color.black.opacity(0.42), text: .white)
            }
            if abs(clip.speed - 1) > 0.001 {
                badge(Text(String(format: "%.3g×", clip.speed)), fill: Color.white.opacity(0.88), text: Color(red: 0.04, green: 0.23, blue: 0.27))
            }
        }
    }

    private func badge<Content: View>(_ content: Content, fill: Color, text: Color) -> some View {
        content.font(.system(size: 10, weight: .bold, design: .monospaced)).foregroundColor(muted ? GC.muted : text)
            .padding(.horizontal, 4).frame(minWidth: 15, minHeight: 15).background(RoundedRectangle(cornerRadius: 3).fill(muted ? GC.track : fill))
    }
}

struct EffectDots: View {
    let clip: OverlayClip
    var muted = false

    var body: some View {
        HStack(spacing: 3) {
            dot("zoom", GC.zoomDot)
            dot("highlight", GC.chipOrange)
        }
    }

    @ViewBuilder private func dot(_ kind: String, _ color: Color) -> some View {
        let effects = clip.effects.filter { $0.kind == kind }
        if !effects.isEmpty {
            let on = effects.contains(where: \.enabled)
            let tint = muted ? GC.muted : color
            Circle().fill(on ? tint : .clear).overlay(Circle().strokeBorder(on ? Color.white.opacity(0.9) : tint, lineWidth: 1.5))
                .frame(width: 10, height: 10).help(kind == "zoom" ? (on ? "Zoom" : "Zoom off") : (on ? "Highlight" : "Highlight off"))
        }
    }
}

private struct Kbd: View {
    let key: String
    init(_ key: String) { self.key = key }

    var body: some View {
        Text(key).font(.system(size: 10.5, weight: .medium)).foregroundColor(GC.muted).padding(.horizontal, 4)
            .frame(minWidth: 18, minHeight: 16).overlay(RoundedRectangle(cornerRadius: 4).strokeBorder(GC.border, lineWidth: 0.5))
    }
}

private struct SpeedControl: View {
    @EnvironmentObject var model: AppModel
    let clip: OverlayClip
    @State private var text: String

    init(clip: OverlayClip) {
        self.clip = clip
        _text = State(initialValue: String(format: "%.3g", clip.speed))
    }

    var body: some View {
        HStack(spacing: 0) {
            step("minus", "Slower by 0.25×", -1)
            HStack(spacing: 1) {
                TextField("Speed", text: $text).textFieldStyle(.plain).multilineTextAlignment(.trailing)
                    .font(.system(size: 12.5, weight: .medium, design: .monospaced)).frame(width: 38)
                    .onSubmit { if let speed = Double(text.replacingOccurrences(of: ",", with: ".")) { model.setOverlaySpeed(clip, speed: speed) } }
                    .accessibilityLabel("Speed")
                Text("×").font(.system(size: 12)).foregroundColor(GC.muted)
            }.padding(.leading, 4).padding(.trailing, 7).frame(maxHeight: .infinity).background(GC.fieldInset)
                .overlay(alignment: .leading) { Rectangle().fill(GC.btnBorder).frame(width: 0.5) }
                .overlay(alignment: .trailing) { Rectangle().fill(GC.btnBorder).frame(width: 0.5) }
            step("plus", "Faster by 0.25×", 1)
        }.frame(height: 24).background(GC.btnBg).clipShape(RoundedRectangle(cornerRadius: 6))
            .overlay(RoundedRectangle(cornerRadius: 6).strokeBorder(GC.btnBorder, lineWidth: 0.5))
    }

    private func step(_ symbol: String, _ help: String, _ direction: Int) -> some View {
        Button { model.stepOverlaySpeed(clip, by: direction) } label: {
            Image(systemName: symbol).font(.system(size: 9.5, weight: .bold)).foregroundColor(GC.text2)
                .frame(width: 24, height: 24).contentShape(Rectangle())
        }.buttonStyle(.plain).help(help).accessibilityLabel(help)
    }
}

private struct OpacityControl: View {
    @EnvironmentObject var model: AppModel
    let clip: OverlayClip
    let trackClip: TrackClip?
    @State private var value: Double
    @State private var text: String
    @State private var frame: Int?
    @State private var editFrame: Int?
    @State private var editing = false
    @FocusState private var textFocused: Bool

    init(clip: OverlayClip, trackClip: TrackClip? = nil) {
        self.clip = clip
        self.trackClip = trackClip
        _value = State(initialValue: clip.opacity)
        _text = State(initialValue: "\(Int((clip.opacity * 100).rounded()))")
    }

    private var rate: Double { Double(max(model.timeline?.timebase ?? 30, 1)) }
    private var keyed: Bool { trackClip?.keyframes?.opacity != nil }

    var body: some View {
        HStack(spacing: 10) {
            Slider(value: $value, in: 0...1, onEditingChanged: { active in
                if active { begin() } else { commit(value) }
            })
                .frame(width: 102).tint(GC.accent).accessibilityLabel("Opacity")
                .onChange(of: value) { text = "\(Int(($0 * 100).rounded()))" }
                .disabled(keyed && frame == nil)
            HStack(spacing: 1) {
                TextField("Opacity", text: $text).textFieldStyle(.plain).multilineTextAlignment(.trailing)
                    .font(.system(size: 12.5, weight: .medium, design: .monospaced))
                    .focused($textFocused)
                    .onSubmit {
                        if let percent = Double(text), percent.isFinite { commit(min(100, max(0, percent)) / 100) }
                        textFocused = false
                    }
                    .accessibilityLabel("Opacity percent")
                Text("%").font(.system(size: 12)).foregroundColor(GC.muted)
            }.padding(.horizontal, 7).frame(width: 54, height: 24).gcInset(radius: 6)
                .disabled(keyed && frame == nil)
            if let trackClip {
                KeyDiamond(setting: "opacity", on: frame.map { frame in
                    trackClip.keyframes?.opacity?.contains { keySits($0, clip: trackClip, frame: frame, rate: rate) } ?? false
                } ?? false, inside: frame != nil) { model.toggleKey(trackClip, "opacity") }
            }
        }
        .onReceive(model.transport.$playheadS) { playhead in
            let next = trackClip.flatMap { keyFrame($0, playheadS: playhead, rate: rate) }
            if frame != next { frame = next; refresh() }
            else if keyed && !editing { refresh() }
        }
        .onChange(of: textFocused) { focused in
            if focused { begin() } else { editing = false; refresh() }
        }
    }

    private func begin() {
        editFrame = frame
        editing = true
    }

    private func refresh() {
        guard keyed, !editing, let trackClip else { return }
        let current = settingValues(trackClip, "opacity", frame: frame ?? trackClip.startFrame, rate: rate)[0]
        if value != current { value = current }
        let shown = "\(Int((current*100).rounded()))"
        if text != shown { text = shown }
    }

    private func commit(_ opacity: Double) {
        let rounded = (opacity * 100).rounded() / 100
        if keyed, let trackClip {
            guard let editFrame else { return }
            let points = placingKey(trackClip.keyframes?.opacity, clip: trackClip, frame: editFrame, rate: rate, values: [rounded])
            if points != trackClip.keyframes?.opacity { model.editTracks(keyEdit(trackClip, "opacity", points)) }
        } else if rounded != clip.opacity {
            model.setOverlayProps(clip, ["opacity": rounded])
        }
        editing = false
    }
}
