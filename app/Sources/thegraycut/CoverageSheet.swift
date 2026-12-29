import SwiftUI

struct CoverageSheet: View {
    @EnvironmentObject var model: AppModel
    @ObservedObject private var settings = AppSettings.shared
    @State private var expanded: String?

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 8) {
                Image(systemName: "rectangle.stack").font(.system(size: 13)).foregroundColor(GC.screencast)
                    .frame(width: 28, height: 28).background(RoundedRectangle(cornerRadius: 7).fill(GC.screencast.opacity(0.2)))
                VStack(alignment: .leading, spacing: 2) {
                    Text("Plan Coverage").font(.system(size: 13.5, weight: .semibold))
                    Text("\(settings.aiProvider) · \(settings.aiModel.isEmpty ? "no model" : settings.aiModel)")
                        .font(.system(size: 10.5, design: .monospaced)).foregroundColor(GC.muted).lineLimit(1)
                }
                Spacer(minLength: 0)
                headerButton("questionmark.circle", "Plan Coverage help") { model.openHelp(.screencasts) }
                headerButton("xmark", "Close Plan Coverage") { model.showCoverageSheet = false }
            }.padding(.leading, 14).padding(.trailing, 8).frame(height: 48)
                .overlay(alignment: .bottom) { Rectangle().fill(GC.border2).frame(height: 0.5) }
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    CoverageOptions()
                    sections
                    if model.cutBuilt {
                        VStack(alignment: .leading, spacing: 6) {
                            HStack {
                                Text("Include small talking head").font(.system(size: 12.5))
                                Spacer(minLength: 8)
                                GCSwitch(isOn: $model.includeTalkingHead, label: "Include small talking head")
                            }.padding(.horizontal, 11).padding(.vertical, 9).gcGroup()
                                .disabled(!model.canEditTimeline)
                                .help("Automatically frame the speaker locally and include the inset in preview and Premiere XML.")
                                .task { await model.refreshInsetSources() }
                            HStack {
                                Text("Hide it on every zoomed clip").font(.system(size: 12.5))
                                Spacer(minLength: 8)
                                GCSwitch(isOn: $model.hideHeadOnZooms, label: "Hide small talking head on every zoomed clip")
                            }.padding(.horizontal, 11).padding(.vertical, 9).gcGroup()
                                .disabled(!model.canEditTimeline || !model.includeTalkingHead)
                                .opacity(model.includeTalkingHead ? 1 : 0.55)
                                .help("Turn the small talking head off on each clip that gets a zoom from now on. When this is off, it is hidden only where a zoom or highlight needs its corner.")
                            if model.includeTalkingHead && !(model.timeline?.overlays.isEmpty ?? true)
                                && !InsetFramingPanel.problems(model).isEmpty { InsetFramingPanel() }
                        }
                    }
                    instructions
                    AIContextView()
                }.padding(.horizontal, 12).padding(.top, 12).padding(.bottom, 16)
            }
            HStack(spacing: 8) {
                Text(model.brollResult == nil ? "\(model.coverageSectionIDs.count) sections · \(model.readyScreencastCount) screencasts ready · paid AI run" : "Undo restores the previous timeline")
                    .font(.system(size: 11.5)).foregroundColor(GC.muted).lineLimit(2)
                Spacer(minLength: 0)
                Button("Cancel") { model.showCoverageSheet = false }.buttonStyle(GCButtonStyle(variant: .sm))
                    .keyboardShortcut(.cancelAction)
                Button(model.coverageChoice.buttonTitle) { model.startCoverage() }
                    .buttonStyle(GCButtonStyle(variant: .primary))
                    .disabled(Coverage.blocker(model.coverageChoice, model.coverageFacts) != nil)
                    .help(Coverage.blocker(model.coverageChoice, model.coverageFacts) ?? "Start a paid AI run")
                    .keyboardShortcut(.return, modifiers: .command)
            }.padding(.horizontal, 12).frame(height: 48)
                .overlay(alignment: .top) { Rectangle().fill(GC.border2).frame(height: 0.5) }
        }.foregroundColor(GC.text).frame(width: 560, height: 760).background(GC.sideBg)
            .sheet(item: $model.brollRedoDraft) { _ in BrollRedoSheet().environmentObject(model) }
            .sheet(isPresented: $model.showHelp) { HelpView(topic: model.helpTopic) }
            .onChange(of: model.brollNotes) { _ in model.saveBrollSettings() }
            .onChange(of: model.brollSelection) { _ in model.saveBrollSettings() }
            .onChange(of: model.hideHeadOnZooms) { _ in model.saveBrollSettings() }
            .onChange(of: model.includeTalkingHead) { include in
                if !include { model.cancelInsetPreparation() }
                model.saveBrollSettings()
            }
    }

    private var fillBlocked: Bool {
        !model.canEditTimeline || model.aiContextImporting || model.readyScreencastCount == 0 || settings.aiModel.isEmpty
    }

    private func headerButton(_ symbol: String, _ help: String, _ action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: symbol).font(.system(size: 12)).foregroundColor(GC.text2).frame(width: 26, height: 26).contentShape(Rectangle())
        }.buttonStyle(.plain).help(help).accessibilityLabel(help)
    }

    private func heading(_ title: String) -> some View {
        Text(title).font(.system(size: 11.5, weight: .semibold)).foregroundColor(GC.muted)
    }

    private var noMatchIDs: Set<String> {
        Set(model.brollResult?.results.filter { $0.isNoMatch }.map(\.sectionId) ?? [])
            .intersection(model.eligibleBrollSections.map(\.id))
    }

    private var sections: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                heading("Sections")
                Spacer()
                if !model.brollBusy && !model.coveragePlanning {
                    let noMatch = noMatchIDs
                    Button(noMatch.isEmpty ? "Select all" : "Select no-match") {
                        model.brollSelection = noMatch.isEmpty ? Set(model.eligibleBrollSections.map(\.id)) : noMatch
                    }
                    .buttonStyle(.plain).font(.system(size: 11.5, weight: .medium)).foregroundColor(GC.accentText)
                    .disabled(model.eligibleBrollSections.isEmpty || model.forcesAllCoverageSections)
                }
            }.padding(.horizontal, 2)
            if let result = model.brollResult { resultSummary(result) }
            if model.brollSections.isEmpty {
                VStack(alignment: .leading, spacing: 8) {
                    Text(model.scriptURL == nil && model.sectionScriptName == nil ? "Add a script to plan sections."
                         : "Add headings to your script to plan sections.").foregroundColor(GC.muted)
                    Button(model.scriptActionTitle) { model.chooseReplacementScript() }
                        .buttonStyle(.plain).foregroundColor(GC.accentText).disabled(!model.canEditTimeline)
                }.font(.system(size: 12)).frame(maxWidth: .infinity, alignment: .leading).padding(12).gcGroup()
            } else {
                VStack(spacing: 0) {
                    ForEach(model.brollSections) { section in sectionRow(section).gcRowDivider(section.id != model.brollSections.first?.id) }
                }.gcGroup()
            }
        }
    }

    private var instructions: some View {
        VStack(alignment: .leading, spacing: 6) {
            heading("Instructions for this video").padding(.horizontal, 2)
            if !model.cutBuilt {
                Text("Steers every choice, also before the talking head.").font(.system(size: 11.5)).foregroundColor(GC.muted)
            }
            if model.brollBusy || model.coveragePlanning {
                Text(model.brollNotes).font(.system(size: 12.5)).foregroundColor(GC.text2).lineLimit(1)
                    .frame(maxWidth: .infinity, alignment: .leading).padding(.horizontal, 9).padding(.vertical, 7).gcGroup()
            } else {
                ZStack(alignment: .topLeading) {
                    TextEditor(text: $model.brollNotes).font(.system(size: 12.5)).scrollContentBackground(.hidden).scrollIndicators(.never)
                        .padding(.horizontal, 4).padding(.vertical, 7)
                    if model.brollNotes.isEmpty {
                        Text("e.g. Prefer the Orca recording for anything about worktrees.")
                            .font(.system(size: 12.5)).foregroundColor(GC.dim).padding(.horizontal, 9).padding(.vertical, 7)
                            .allowsHitTesting(false)
                    }
                }.frame(height: 70).gcInset(radius: 7)
                Text("Saved with this project.").font(.system(size: 11)).foregroundColor(GC.muted).padding(.horizontal, 2)
            }
        }
    }

    private func resultSummary(_ result: BrollRunResult) -> some View {
        let byID = Dictionary(result.results.map { ($0.sectionId, $0) }, uniquingKeysWith: { $1 })
        let filled = result.results.filter { $0.error == nil && !$0.isNoMatch }.count
        let noMatch = result.results.filter { $0.isNoMatch }.count
        let unemphasized = result.results.filter { $0.emphasisWarning != nil }.count
        let dropped = result.results.reduce(0) { $0 + ($1.droppedEffects ?? 0) }
        let failed = result.results.filter { $0.error != nil }.count
        let stopped = result.results.filter { $0.stoppedEarly != nil }.count
        let retry = result.results.filter { $0.error != nil || $0.stoppedEarly != nil }
        let count = max(model.brollSections.count, 1)
        let dot = min(9, (120 - 2 * Double(count - 1)) / Double(count))
        return VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                HStack(spacing: 2) {
                    ForEach(model.brollSections) { section in
                        RoundedRectangle(cornerRadius: 2)
                            .fill(byID[section.id].map { $0.error != nil ? GC.danger : $0.isNoMatch ? GC.warn.opacity(0.75) : GC.screencast } ?? GC.track)
                            .frame(width: max(2, dot), height: 6)
                    }
                }
                Text("\(filled) of \(model.brollSections.count) filled").fontWeight(.semibold).lineLimit(1)
                Spacer(minLength: 0)
                if noMatch > 0 { Text("\(noMatch) without a match").font(.system(size: 11.5)).foregroundColor(GC.muted).lineLimit(1) }
            }.font(.system(size: 12.5))
            if failed > 0 { Text("\(failed) section\(failed == 1 ? "" : "s") failed.").foregroundColor(GC.danger) }
            if stopped > 0 { Text("\(stopped) section\(stopped == 1 ? "" : "s") stopped early and kept a partial result.").foregroundColor(GC.warn) }
            if !retry.isEmpty {
                ForEach(CoverageChoice.allCases, id: \.self) { choice in
                    let ids = retry.filter { ($0.choice ?? .startOver) == choice }.map(\.sectionId)
                    if !ids.isEmpty {
                        let blocker = model.coverageRetryBlocker(choice, sectionIDs: ids)
                        Button("Retry \(ids.count) section\(ids.count == 1 ? "" : "s")") { model.retryCoverage(choice, sectionIDs: ids) }
                            .buttonStyle(.plain).foregroundColor(GC.accentText).disabled(blocker != nil)
                            .help(blocker ?? "Retry these sections")
                    }
                }
            }
            if unemphasized > 0 {
                Text("Effects incomplete in \(unemphasized) section\(unemphasized == 1 ? "" : "s"); validated effects are kept.").foregroundColor(GC.warn)
            }
            if dropped > 0 {
                Text("\(dropped) effect\(dropped == 1 ? "" : "s") dropped to keep zooms and highlights spaced.").foregroundColor(GC.muted)
            }
        }.font(.system(size: 12)).padding(.horizontal, 11).padding(.vertical, 9).gcGroup()
    }

    private func sectionRow(_ section: ScriptSection) -> some View {
        let result = model.brollResult?.results.first { $0.sectionId == section.id }
        let eligible = model.eligibleBrollSections.contains { $0.id == section.id }
        let selected = model.forcesAllCoverageSections || model.brollSelection.contains(section.id)
        let manualCount = model.manualOverlayCount(in: section)
        let generated = model.generatedOverlays(in: section)
        let speeds = model.brollSpeedSummary(in: section)
        let finished = model.brollBusy || model.coveragePlanning ? nil : result
        return VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 8) {
                Button {
                    if selected { model.brollSelection.remove(section.id) } else { model.brollSelection.insert(section.id) }
                } label: {
                    RoundedRectangle(cornerRadius: 4).fill(selected ? GC.accent : GC.fieldInset)
                        .overlay(RoundedRectangle(cornerRadius: 4).strokeBorder(selected ? Color.clear : GC.borderStrong, lineWidth: 0.5))
                        .overlay { if selected { Image(systemName: "checkmark").font(.system(size: 8.5, weight: .heavy)).foregroundColor(GC.onAccent) } }
                        .frame(width: 15, height: 15)
                }.buttonStyle(.plain).disabled(model.brollBusy || model.coveragePlanning || model.forcesAllCoverageSections || !eligible)
                    .accessibilityLabel("Include \(section.title)").accessibilityValue(selected ? "Selected" : "Not selected")
                Text("\(model.brollSectionNumber(section))").font(.system(size: 10.5, weight: .medium, design: .monospaced))
                    .foregroundColor(GC.muted).frame(width: 14, alignment: .trailing)
                VStack(alignment: .leading, spacing: 4) {
                    Text(section.title).font(.system(size: 12.5, weight: .medium)).lineLimit(1).help(section.title)
                    rangeStrip(section)
                    if manualCount > 0 || finished?.stoppedEarly != nil || finished?.emphasisWarning != nil || (finished?.droppedEffects ?? 0) > 0 {
                        HStack(spacing: 6) {
                            if manualCount > 0 { Text("\(manualCount) clip\(manualCount == 1 ? "" : "s") placed by hand").foregroundColor(GC.muted) }
                            if let reason = finished?.stoppedEarly { Text("Stopped early").foregroundColor(GC.warn).help(reason) }
                            if let warning = finished?.emphasisWarning { Text("Effects incomplete").foregroundColor(GC.warn).help(warning) }
                            if let dropped = finished?.droppedEffects, dropped > 0 { Text("\(dropped) effect\(dropped == 1 ? "" : "s") dropped").foregroundColor(GC.muted) }
                        }.font(.system(size: 10.5)).lineLimit(1)
                    }
                }
                Spacer(minLength: 0)
                HStack(spacing: 4) {
                    if model.brollBusy || model.coveragePlanning {
                        if let progress = model.brollProgress[section.id] {
                            if progress.phase == "validated" {
                                if let count = progress.clipCount {
                                    tag(count == 0 ? "No match" : "\(count) clip\(count == 1 ? "" : "s") ready", warn: count == 0)
                                }
                                Image(systemName: "checkmark.circle.fill").foregroundColor(GC.coverage)
                            }
                            else if progress.phase == "failed" { tag("Failed", warn: true).help(progress.text ?? "") }
                            else { Text(progress.text ?? progress.phase ?? "Matching…").foregroundColor(GC.muted).lineLimit(1); ProgressView().controlSize(.mini) }
                        } else if model.brollRunningSectionIDs.contains(section.id) { Text("Waiting").foregroundColor(GC.muted) }
                    } else if let result {
                        if let error = result.error { tag("Failed", warn: true, danger: true).help(error) }
                        else if result.isNoMatch { tag("No match", warn: true) }
                        else if result.choice == .keep { tag("\(result.clipIds?.count ?? 0) added", warn: false) }
                        else if result.choice == .zooms { tag("\(result.effectCount ?? 0) effects", warn: false) }
                        else { tag("\(generated.count) clip\(generated.count == 1 ? "" : "s")\(speeds.isEmpty ? "" : " · \(speeds)")\(hasUnmatched(result) ? " · partial" : "")", warn: false) }
                        if result.error != nil {
                            let blocker = model.coverageRetryBlocker(result.choice ?? .startOver, sectionIDs: [section.id])
                            Button { model.retryCoverage(result.choice ?? .startOver, sectionIDs: [section.id]) } label: {
                                Image(systemName: "arrow.clockwise").foregroundColor(GC.warn)
                            }.buttonStyle(.plain).disabled(blocker != nil).accessibilityLabel("Retry \(section.title)")
                                .help(blocker ?? "Retry this section")
                        }
                        if model.cutBuilt {
                            Button { model.openBrollRedo(section) } label: {
                                Image(systemName: "arrow.clockwise").font(.system(size: 11, weight: .semibold)).foregroundColor(GC.muted)
                                    .frame(width: 22, height: 20).contentShape(Rectangle())
                            }.buttonStyle(.plain).disabled(!eligible || fillBlocked)
                                .accessibilityLabel("Redo \(section.title)")
                                .help("Redo with a note. Generated clips are replaced; manual clips and other sections stay. Undo restores the previous result.")
                        }
                    }
                }.font(.system(size: 11))
            }
            .padding(.leading, 10).padding(.trailing, 8).padding(.vertical, 7)
            .contentShape(Rectangle())
            .onTapGesture { expanded = expanded == section.id ? nil : section.id }
            if expanded == section.id, !model.sectionRanges(section).isEmpty { rangeChips(section) }
        }
        .modifier(HoverFill())
        .opacity(eligible ? 1 : 0.55)
        .accessibilityElement(children: .contain).accessibilityIdentifier("broll-section-\(section.id)")
    }

    private func tag(_ text: String, warn: Bool, danger: Bool = false) -> some View {
        Text(text).font(.system(size: 11, weight: .medium)).lineLimit(1)
            .foregroundColor(danger ? GC.danger : warn ? GC.accentText : GC.screencastText)
            .padding(.horizontal, 6).padding(.vertical, 1)
            .background(RoundedRectangle(cornerRadius: 4).fill(danger ? GC.danger.opacity(0.15) : warn ? GC.warn.opacity(0.15) : GC.screencast.opacity(0.18)))
    }

    private var rate: Double { Double(max(model.timeline?.timebase ?? 30, 1)) }

    @ViewBuilder private func rangeStrip(_ section: ScriptSection) -> some View {
        let ranges = model.sectionRanges(section)
        if let lo = ranges.map(\.startFrame).min(), let hi = ranges.map(\.endFrame).max(), hi > lo {
            let total = ranges.reduce(0) { $0 + $1.endFrame - $1.startFrame }
            HStack(spacing: 7) {
                Canvas { context, size in
                    for range in ranges {
                        let x = size.width * Double(range.startFrame - lo) / Double(hi - lo)
                        let width = size.width * Double(range.endFrame - range.startFrame) / Double(hi - lo)
                        context.fill(Path(CGRect(x: x, y: 0, width: max(1, width - 1.5), height: size.height)), with: .color(GC.text2.opacity(0.55)))
                    }
                }
                .frame(maxWidth: 120).frame(height: 5)
                .background(GC.track).clipShape(RoundedRectangle(cornerRadius: 2))
                Text("\(ranges.count) range\(ranges.count == 1 ? "" : "s") · \(AppModel.clock(Double(total) / rate))")
                    .font(.system(size: 10.5, design: .monospaced)).foregroundColor(GC.muted).lineLimit(1).fixedSize()
            }
        } else {
            Text("No eligible spoken ranges").font(.system(size: 10.5)).foregroundColor(GC.muted)
        }
    }

    private func rangeChips(_ section: ScriptSection) -> some View {
        let grid = LazyVGrid(columns: [GridItem(.adaptive(minimum: 92, maximum: 100), spacing: 4, alignment: .leading)], alignment: .leading, spacing: 4) {
            ForEach(Array(model.sectionRanges(section).enumerated()), id: \.offset) { _, range in
                Text("\(mmss(Double(range.startFrame) / rate))–\(mmss(Double(range.endFrame) / rate))")
                    .font(.system(size: 10.5, design: .monospaced).monospacedDigit()).foregroundColor(GC.text2)
                    .padding(.horizontal, 5).padding(.vertical, 1)
                    .background(RoundedRectangle(cornerRadius: 3).fill(GC.track))
            }
        }
        return Group {
            if model.sectionRanges(section).count > 8 { ScrollView { grid }.frame(height: 96) } else { grid }
        }
        .padding(.leading, 48).padding(.trailing, 10).padding(.bottom, 9)
    }

    private func hasUnmatched(_ result: BrollSectionResult) -> Bool {
        if case .object(let draft) = result.draft, case .array(let ranges) = draft["unmatched"] { return !ranges.isEmpty }
        return false
    }
}

private struct HoverFill: ViewModifier {
    @State private var hover = false
    func body(content: Content) -> some View {
        content.background(hover ? GC.hoverRow : .clear).onHover { hover = $0 }
    }
}

struct CoverageOptions: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            VStack(alignment: .leading, spacing: 4) {
                let lines = Coverage.stateLines(cutBuilt: model.cutBuilt, stale: model.coverageStale)
                ForEach(Array(lines.enumerated()), id: \.offset) { index, line in
                    Text(line).font(.system(size: 12, weight: index == 0 ? .semibold : .regular))
                        .foregroundColor(index == 0 ? GC.text : GC.muted)
                        .help(Coverage.leftHelp(model.coverageStale?.report, timebase: model.timeline?.timebase ?? 30))
                }
            }.fixedSize(horizontal: false, vertical: true)
            choices
            Text("The script changed after the plan, so every section is planned again.")
                .font(.system(size: 12)).foregroundColor(GC.warn)
                .opacity(model.forcesAllCoverageSections ? 1 : 0)
                .accessibilityHidden(!model.forcesAllCoverageSections)
        }
    }

    private var choices: some View {
        VStack(spacing: 0) {
            ForEach(CoverageChoice.allCases, id: \.self) { choice in
                choiceRow(choice).gcRowDivider(choice != .startOver)
            }
        }.gcGroup()
    }

    private func choiceRow(_ choice: CoverageChoice) -> some View {
        let blocker = Coverage.blocker(choice, model.coverageFacts)
        return VStack(alignment: .leading, spacing: 5) {
            Button { model.coverageChoice = choice } label: {
                HStack(alignment: .top, spacing: 8) {
                    Image(systemName: model.coverageChoice == choice ? "largecircle.fill.circle" : "circle")
                        .foregroundColor(model.coverageChoice == choice ? GC.accent : GC.muted).font(.system(size: 14))
                    VStack(alignment: .leading, spacing: 3) {
                        Text(choice.title).font(.system(size: 12.5, weight: .medium)).foregroundColor(GC.text)
                        Text(choiceLine(choice)).font(.system(size: 12)).foregroundColor(GC.muted)
                        if choice == .keep {
                            let files = model.coverageFacts.newFiles?.files ?? []
                            let text = files.isEmpty ? "" : "New: " + files.map(\.filename).joined(separator: ", ")
                            Text(text).font(.system(size: 11.5)).foregroundColor(GC.muted)
                                .lineLimit(2).frame(height: 28, alignment: .topLeading)
                                .help(text).accessibilityHidden(text.isEmpty)
                        }
                    }.frame(maxWidth: .infinity, alignment: .leading)
                }.contentShape(Rectangle())
            }.buttonStyle(.plain).disabled(blocker != nil).opacity(blocker == nil ? 1 : 0.55)
                .accessibilityLabel(choice.title).accessibilityValue(model.coverageChoice == choice ? "Selected" : "Not selected")
            Text(blocker ?? " ").font(.system(size: 11.5)).foregroundColor(GC.warn)
                .lineLimit(2).frame(height: 28, alignment: .topLeading).padding(.leading, 22)
                .help(blocker ?? "").accessibilityHidden(blocker == nil)
            if choice == .startOver, model.cutBuilt {
                Toggle("Plan the graphics again too", isOn: $model.replanGraphics).toggleStyle(.checkbox)
                    .font(.system(size: 11.5)).disabled(blocker != nil || Coverage.replanBlocker(model.coverageFacts) != nil)
                    .help(Coverage.replanBlocker(model.coverageFacts) ?? "Plan the graphics before picking screencasts")
                    .padding(.leading, 22)
                let reason = Coverage.replanBlocker(model.coverageFacts)
                Text(reason ?? " ").font(.system(size: 11.5)).foregroundColor(GC.warn)
                    .lineLimit(2).frame(height: 28, alignment: .topLeading).padding(.leading, 22)
                    .help(reason ?? "").accessibilityHidden(reason == nil)
            }
            if choice == .zooms, !model.selectedScreencastClipIDs.isEmpty {
                Picker("Apply zooms to", selection: $model.zoomSelectedClips) {
                    Text("Selected clips (\(model.selectedScreencastClipIDs.count))").tag(true)
                    Text("Ticked sections").tag(false)
                }.pickerStyle(.segmented).labelsHidden().controlSize(.small).padding(.leading, 22)
                    .disabled(model.brollBusy || model.coveragePlanning)
            }
        }.padding(.horizontal, 11).padding(.vertical, 9)
    }

    private func choiceLine(_ choice: CoverageChoice) -> String {
        switch choice {
        case .startOver: return model.cutBuilt ? "Pick the ticked sections' screencasts again from all footage."
            : "Plan the ticked sections against the script again."
        case .keep: return "Fills weak spots and the record list from footage new to the ticked sections."
        case .zooms: return "Adds effects to clips that have none. Clips placed by hand keep theirs."
        }
    }

}
