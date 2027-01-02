import Foundation
import AppKit
import UniformTypeIdentifiers

enum BrollQueueAction: Equatable {
    case wait, fill, prepare(String)

    static func next(fillPending: Bool, preparationInFlight: Bool, engineIdle: Bool,
                     editorBusy: Bool, pendingMediaIDs: [String]) -> BrollQueueAction {
        guard !preparationInFlight, engineIdle, !editorBusy else { return .wait }
        if fillPending { return .fill }
        if let first = pendingMediaIDs.first { return .prepare(first) }
        return .wait
    }
}

extension AppModel {
    static func scriptActionTitle(hasProjectScript: Bool, addedScript: String?) -> String {
        hasProjectScript || addedScript != nil ? "Replace script…" : "Add script…"
    }

    static func scriptChoiceAlert(hasProjectScript: Bool, addedScript: String?, route: VideoFolderScriptRoute)
        -> (title: String, text: String, button: String) {
        if !hasProjectScript && route == .newProjectScript {
            return ("Add a project script?", "This project has no talking-head cut yet, so the script becomes the project script and the project reloads. Takes you already added are cut with it right away; otherwise the next Plan Coverage and Build cut use it.", "Add script")
        }
        if hasProjectScript && route == .projectScript {
            return ("Replace the project script?", "This project has no talking-head cut yet, so the new script becomes the project script. Sections refresh from it, and the next Plan Coverage and Build cut use it. Screencast clips stay at their current times until you plan again.", "Replace script")
        }
        if hasProjectScript {
            return ("Replace script section mapping?", "The talking-head cut and screencast clips stay at their current times. Sections are matched to the narration already in this project. No transcription runs, and prose that cannot be matched stays uncovered.", "Replace script")
        }
        return (addedScript == nil ? "Add a script to this project?" : "Replace the added script?",
                "The cut, its clips and Undo stay exactly as they are, and no transcription runs. The script’s sections are matched to the narration already in the cut and are used by Plan Coverage, the motion-graphics brief, Generate and the chat. Numbers match however they are written, so “a hundred dollars” finds “$100”.",
                addedScript == nil ? "Add script" : "Replace script")
    }

    var scriptActionTitle: String {
        Self.scriptActionTitle(hasProjectScript: scriptURL != nil, addedScript: sectionScriptName)
    }

    func chooseReplacementScript() {
        guard engine != nil, phase == .review, canEditTimeline else { return }
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.plainText, UTType(filenameExtension: "md") ?? .plainText]
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = false
        guard panel.runModal() == .OK, let script = panel.url else { return }
        let route = videoFolderScriptRoute
        let choice = Self.scriptChoiceAlert(hasProjectScript: scriptURL != nil, addedScript: sectionScriptName, route: route)
        let alert = NSAlert()
        alert.messageText = choice.title
        alert.informativeText = choice.text
        alert.addButton(withTitle: choice.button)
        alert.addButton(withTitle: "Cancel")
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        guard route == .newProjectScript else {
            Task { await replaceProjectScript(script) }
            return
        }
        do { try adoptProjectScript(String(contentsOf: script, encoding: .utf8)) }
        catch { errorMessage = "Could not save the script: \(error)"; return }
        run()
    }

    @discardableResult
    func replaceProjectScript(_ script: URL) async -> Bool {
        guard let engine, phase == .review, canEditTimeline else { return false }
        brollSettingsSave?.cancel()
        guard await beginBrollMutation(engine) else { return false }
        defer { endBrollMutation(engine) }
        do {
            let result = try await engine.call("script.replace", ["path": script.path], as: EditResult.self)
            guard self.engine === engine else { return false }
            await applyEditResult(result)
            guard self.engine === engine else { return false }
            saveBrollSettings()
            return true
        } catch {
            guard self.engine === engine else { return false }
            errorMessage = "Could not replace script: \(error)"
            return false
        }
    }

    func inspectProjectMediaDrop(_ providers: [NSItemProvider]) async {
        guard let origin = engine, canEditTimeline else { return }
        var urls: [URL] = []
        for provider in providers {
            let url: URL? = await withCheckedContinuation { continuation in
                provider.loadItem(forTypeIdentifier: UTType.fileURL.identifier, options: nil) { item, _ in
                    if let data = item as? Data { continuation.resume(returning: URL(dataRepresentation: data, relativeTo: nil)) }
                    else { continuation.resume(returning: item as? URL) }
                }
            }
            guard engine === origin, canEditTimeline else { return }
            if let url { urls.append(url) }
        }
        guard engine === origin, canEditTimeline else { return }
        addProjectMedia(urls, role: nil)
    }

    func addProjectMedia(_ urls: [URL], role: String?) {
        let sequence = activeSequenceID
        guard let engine, !fillOrMapBusy, !aiBusy, !urls.isEmpty else { return }
        let files: [URL]
        do { files = try NewProjectMedia.expanded(urls, includingAudio: true).filter { !["md", "txt"].contains($0.pathExtension.lowercased()) } }
        catch { errorMessage = "Could not read the selected files: \(error.localizedDescription)"; return }
        guard !files.isEmpty else { errorMessage = "No supported media files in the selection."; return }
        Task {
            guard await beginBrollMutation(engine) else { return }
            defer { endBrollMutation(engine) }
            do {
                var params: [String: Any] = ["paths": files.map { $0.path }, "sequence": sequence]
                if let role, role != "video" || has("screencast") { params["role"] = role }
                let result = try await engine.call("media.add", params, as: EditResult.self)
                guard self.engine === engine else { return }
                await applyEditResult(result)
                if activeSequenceID != MainSequence.id { await refreshSequences() }
                scheduleBrollWork()
            } catch {
                showError("Could not add media: \(error)", from: engine)
                guard self.engine === engine else { return }
                await refreshBroll()
                scheduleBrollWork()
            }
        }
    }

    func importMotionGraphics(_ folder: URL) {
        guard let engine, !fillOrMapBusy, !aiBusy else { return }
        Task {
            guard await beginBrollMutation(engine) else { return }
            defer { endBrollMutation(engine) }
            do {
                let result = try await engine.call("motion_graphics.import", ["folder": folder.path], as: EditResult.self)
                guard self.engine === engine else { return }
                await applyEditResult(result)
            } catch { showError("Could not import motion graphics: \(error)", from: engine) }
        }
    }

    func hideProjectMedia(_ id: String) {
        guard let engine, !fillOrMapBusy, !aiBusy else { return }
        Task {
            guard await beginBrollMutation(engine) else { return }
            defer { endBrollMutation(engine) }
            do {
                let result = try await engine.call("media.hide", ["media_id": id], as: EditResult.self)
                guard self.engine === engine else { return }
                await applyEditResult(result)
                if activeSequenceID != MainSequence.id { await refreshSequences() }
            } catch { showError("Could not hide media: \(error)", from: engine) }
        }
    }

    func setScreencastEnabled(_ id: String, _ enabled: Bool) {
        guard let engine, canEditTimeline, mediaSwitchPending[id] == nil,
              mediaEntries.contains(where: { $0.id == id && $0.role == "screencast" }) else { return }
        mediaSwitchPending[id] = enabled
        Task {
            defer { if self.engine === engine { mediaSwitchPending[id] = nil } }
            guard await beginBrollMutation(engine, afterSwitches: false) else { return }
            defer { endBrollMutation(engine) }
            do {
                let reply = try await engine.call("media.enable", ["media_id": id, "enabled": enabled], as: BrollMediaReply.self)
                guard self.engine === engine else { return }
                adoptMedia(reply.media, order: reply.mediaOrder)
                scheduleBrollWork()
            } catch {
                if self.engine === engine { errorMessage = "Could not switch the screencast \(enabled ? "on" : "off"): \(error)" }
            }
        }
    }

    func writeMotionGraphicsBrief() {
        guard let engine, briefBlocker == nil else { return }
        writingBrief = true
        Task {
            defer { if self.engine === engine { writingBrief = false } }
            guard await beginBrollMutation(engine) else { return }
            defer { endBrollMutation(engine) }
            do {
                let result = try await engine.call("motion_graphics.brief", [:], as: BriefReply.self)
                guard self.engine === engine else { return }
                let info = copyBrief(result)
                briefInfo = info
                recordInfo = result.record.map(copyRecordList)
                showInFinder(info.url)
                if result.plan == "stale" {
                    toast = Toast(kind: .success, title: "Brief written without the coverage plan",
                                  detail: "The plan is out of date. Plan coverage again to include it.")
                } else if let warning = result.warning {
                    toast = Toast(kind: .success, title: "Motion-graphics brief written", detail: warning)
                }
            } catch {
                showError("Could not write the motion-graphics brief: \(error)", from: engine)
            }
        }
    }

    func planCoverage(sectionIDs: [String]? = nil) {
        struct Plan: Decodable {
            let verdicts: [String: Int]; let warning: String?
            let graphics: PlanGraphics?; let record: PlanRecord?; let cutShort: Int?; let brief: BriefReply?
        }
        guard let engine, canPlanCoverage else { return }
        errorMessage = nil
        coveragePlanning = true
        coverageStatus = "Planning coverage…"
        coveragePlanWait = Task {
            defer {
                if self.engine === engine {
                    coveragePlanning = false
                    coverageRunChoice = nil
                    brollRunningSectionIDs = []
                    brollStartedAt = nil
                }
            }
            guard await beginBrollMutation(engine) else {
                if self.engine === engine { coverageStatus = nil }
                return
            }
            defer { endBrollMutation(engine) }
            do {
                try await sendBrollSettings(on: engine)
                guard self.engine === engine, !Task.isCancelled else { return }
                try await copyAIContext(using: engine)
                guard self.engine === engine, !Task.isCancelled else { return }
                var params = aiProviderParams()
                if let sectionIDs { params["section_ids"] = sectionIDs }
                coveragePlanWait = nil
                let data = try await engine.call("plan.coverage", params)
                guard self.engine === engine else { return }
                let plan = try EngineClient.decoder().decode(Plan.self, from: data)
                let result = try EngineClient.decoder().decode(EditResult.self, from: data)
                await applyEditResult(result)
                guard self.engine === engine else { return }
                adoptPlanFiles(plan.brief, nil)
                if plan.brief?.record == nil, let record = plan.record { recordInfo = copyRecordList(record) }
                toast = Toast(kind: .success, title: Coverage.finishedLine(choice: .startOver,
                    reply: CoverageReply(results: brollResult?.results.filter { sectionIDs?.contains($0.sectionId) ?? true }),
                    sections: sectionIDs?.count ?? brollSections.count))
                adoptPlanFiles(result.planFiles, result.planFilesWarning)
                if let warning = plan.warning {
                    coverageStatus = nil
                    reportJobFailure(warning)
                } else {
                    let lines = Self.coverageSummary(verdicts: plan.verdicts, graphics: plan.graphics, record: plan.record,
                                                     cutShort: plan.cutShort ?? 0)
                    coverageStatus = lines[0]
                    coverageStatusShorter = Array(lines.dropFirst())
                }
            } catch {
                guard self.engine === engine else { return }
                coverageStatus = nil
                if (error as? RpcError)?.code != -32004 { reportJobFailure("Could not plan coverage: \(error)") }
            }
        }
    }

    func cancelCoveragePlan() {
        guard coveragePlanning else { return }
        if let coveragePlanWait { coveragePlanWait.cancel() } else { engine?.cancel() }
    }

    nonisolated static func coverageSummary(verdicts: [String: Int], graphics: PlanGraphics?, record: PlanRecord?,
                                            cutShort: Int) -> [String] {
        let count = { verdicts[$0] ?? 0 }
        let percent = { (value: Double) in "\(Int((value * 100).rounded()))%" }
        let shares = graphics.map { (share: percent($0.narrationS > 0 ? $0.seconds / $0.narrationS : 0), cap: percent($0.cap)) }
        let weak = count("weak") > 0 ? ", \(count("weak")) weak" : ""
        let toRecord = record.map { [$0.items > 0 ? "\($0.items) to record" : "nothing to record"] } ?? []
        let line = { (parts: [String]) in parts.joined(separator: " · ") }
        let long = line(["Plan saved: \(count("motion_graphics")) graphics\(shares.map { " (\($0.share), cap \($0.cap))" } ?? ""), "
            + "\(count("screencast")) screencast, \(count("talking_head")) talking head\(weak)"] + toRecord
            + (cutShort > 0 ? ["\(cutShort) section\(cutShort == 1 ? "" : "s") cut short"] : []))
        guard let shares else { return [long] }
        return [long,
                line(["Plan saved: \(shares.share) graphics, cap \(shares.cap)"] + toRecord + (cutShort > 0 ? ["\(cutShort) cut short"] : [])),
                line(["\(shares.share) graphics"] + toRecord),
                line([shares.share] + (record.map { ["\($0.items) rec"] } ?? []))]
    }

    func overlayPlacementProposal(mediaID: String, atSeconds: Double) -> BrollPlacementProposal? {
        guard let timeline, atSeconds.isFinite, atSeconds >= 0,
              let entry = mediaEntries.first(where: { $0.id == mediaID }), entry.available, ["screencast", "motion_graphics"].contains(entry.role) else { return nil }
        let rate = Double(max(timeline.timebase, 1))
        let mainEnd = timeline.segments.map { $0.timelineStart.seconds + $0.duration.seconds }.max() ?? 0
        guard atSeconds < mainEnd else { return nil }
        let start = Int((atSeconds * rate).rounded())
        let end = Int((mainEnd * rate).rounded())
        guard start < end else { return nil }
        let ranges = brollSections.flatMap { section in section.spokenRanges.map { (section: section, range: $0) } }
        let containing = ranges.filter { $0.range.startFrame <= start && start < $0.range.endFrame }.min { $0.range.endFrame < $1.range.endFrame }
        let sectionEnd = containing?.section.spokenRanges.map { $0.endFrame }.max()
        let boundary = sectionEnd ?? ranges.filter { $0.range.startFrame > start }.map { $0.range.startFrame }.min() ?? end
        let frames = min(Int((entry.asset.durationS * rate).rounded(.down)), min(end, boundary) - start)
        guard frames > 0 else { return nil }
        return BrollPlacementProposal(assetID: entry.asset.id, startFrame: start, durationFrames: frames,
                                      timebase: max(timeline.timebase, 1), sectionTitle: containing?.section.title)
    }

    func placeOverlay(mediaID: String, atSeconds: Double) {
        guard canEditTimeline else { return }
        guard let proposal = overlayPlacementProposal(mediaID: mediaID, atSeconds: atSeconds) else {
            errorMessage = "Place the overlay inside the main timeline."
            return
        }
        editOverlay(["kind": "overlay_place", "clip": ["clip_id": UUID().uuidString,
                     "asset_id": proposal.assetID, "source_in_s": 0.0,
                     "source_out_s": proposal.durationSeconds, "start_frame": proposal.startFrame,
                     "duration_frames": proposal.durationFrames, "speed": 1.0]])
    }

    func transcriptionFailed(_ entry: MediaEntry) -> Bool {
        entry.role == "screencast" && entry.available && entry.asset.hasAudio && ["failed", "error"].contains(entry.readiness)
            && !isScreencastOff(entry) && !brollRetryMediaIDs.contains(entry.id) && preparingBrollMediaID != entry.id
    }

    var noReadyScreencastText: String {
        let failed = mediaEntries.contains {
            $0.role == "screencast" && $0.available && !isScreencastOff($0) && ["failed", "error"].contains($0.readiness)
        }
        let step = screencastWaitStatus != nil ? " Wait for transcription to finish."
            : failed ? " A screencast failed. Its row in the media bin says why." : ""
        return "No switched-on screencast is ready.\(step) A screencast without sound needs a footage map."
    }

    func canRetryProjectMedia(_ id: String) -> Bool {
        guard engine != nil, phase == .review, canEditTimeline, let entry = mediaEntries.first(where: { $0.id == id }) else { return false }
        return transcriptionFailed(entry)
    }

    func retryProjectMedia(_ id: String) {
        guard canRetryProjectMedia(id) else { return }
        if keyFailedMediaIDs.contains(id) { engine?.transcriptionKey?.owed = UUID() }
        brollRetryMediaIDs.insert(id)
        scheduleBrollWork()
    }

    var keyFailedMediaIDs: Set<String> { Set(mediaEntries.filter(\.failedOnKey).map(\.id)) }

    func transcriptionKeyChanged(saved: Bool) {
        guard let engine, var key = engine.transcriptionKey else { return }
        key.owed = UUID()
        key.saved = saved ? key.owed : nil
        engine.transcriptionKey = key
        guard saved else {
            brollRetryMediaIDs.subtract(keyFailedMediaIDs)
            return
        }
        brollRetryMediaIDs.formUnion(keyFailedMediaIDs)
        scheduleBrollWork()
    }

    private func retryIfKeyWasSaved(_ id: String, since before: UUID?, on engine: EngineClient) {
        guard self.engine === engine, let saved = engine.transcriptionKey?.saved, saved != before,
              keyFailedMediaIDs.contains(id) else { return }
        brollRetryMediaIDs.insert(id)
        scheduleBrollWork()
    }

    @discardableResult
    func handOverKey(to engine: EngineClient) async throws -> InitInfo? {
        guard let key = engine.transcriptionKey, let owed = key.owed else { return nil }
        defer {
            if !Task.isCancelled, engine.transcriptionKey?.owed == owed { engine.transcriptionKey?.owed = nil }
        }
        let apiKey = try await Task.detached(operation: readTranscriptionKey).value ?? ""
        guard self.engine === engine, !Task.isCancelled else { throw CancellationError() }
        return try await engine.call("initialize", initializeParams(engine: key.engine, apiKey: apiKey), as: InitInfo.self)
    }

    func editOverlay(_ op: [String: Any]) {
        guard canEditTimeline, (op["kind"] as? String)?.hasPrefix("overlay_") == true else { return }
        var operation = op
        if timeline?.trackLayout != nil { operation["track_edit"] = true }
        Task { await sendEdit(operation) }
    }

    func openBrollRedo(_ section: ScriptSection) {
        guard cutBuilt, canEditTimeline, !aiContextImporting, eligibleBrollSections.contains(section) else { return }
        errorMessage = nil
        brollRedoDraft = BrollRedoRequest(section: section, revision: editRevision, feedback: "")
    }

    func submitBrollRedo(withFeedback: Bool) {
        guard var redo = brollRedoDraft else { return }
        if !withFeedback { redo.feedback = "" }
        runBroll(sectionIDs: [redo.section.id], redo: redo)
    }

    @discardableResult
    func runBroll(sectionIDs: [String]? = nil, redo: BrollRedoRequest? = nil,
                  method: String = "broll.run", params extra: [String: Any] = [:]) -> String? {
        if let blocker = shortsBuildBlocker { errorMessage = blocker; return blocker }
        guard engine != nil, phase == .review, (method != "broll.run" || cutBuilt), canEditTimeline, !aiContextImporting else {
            return "Wait for the current task to finish."
        }
        let eligible = Set((extra["replan_graphics"] as? Bool == true ? brollSections : eligibleBrollSections).map { $0.id })
        let selected = (sectionIDs ?? brollSections.filter { brollSelection.contains($0.id) }.map { $0.id }).filter { eligible.contains($0) }
        guard readyScreencastCount > 0 else {
            let reason = noReadyScreencastText
            errorMessage = reason
            return reason
        }
        guard !selected.isEmpty || !(extra["clip_ids"] as? [String] ?? []).isEmpty else { errorMessage = "Tick at least one section."; return errorMessage }
        guard !AppSettings.shared.aiModel.isEmpty else { errorMessage = "Choose an AI model in Settings first."; return errorMessage }
        if let redo, (selected != [redo.section.id] || redo.revision != editRevision || !brollSections.contains(redo.section)) {
            errorMessage = "This section changed. Cancel and open Redo again."
            return errorMessage
        }
        if let redo, redo.feedback.unicodeScalars.count > 20_000 {
            errorMessage = "Keep the correction under 20,000 characters."
            return errorMessage
        }
        errorMessage = nil
        var params = aiProviderParams()
        params["timeout"] = AppSettings.shared.aiMinutes * 60
        pendingBrollRun = PendingBrollRun(sectionIDs: selected, redo: redo,
            providerParams: params, notes: redo == nil ? nil : brollNotes, method: method, params: extra)
        brollOutcome = nil
        brollRunRedo = redo != nil
        brollBusy = true
        brollFillCancelled = false
        brollStartedAt = Date()
        brollRunningSectionIDs = Set(selected)
        brollSettingsSave?.cancel()
        brollProgress = [:]
        showCoverageSheet = false
        coverageRunChoice = method == "broll.keep" ? .keep : method == "broll.emphasize" ? .zooms : .startOver
        scheduleBrollWork()
        return nil
    }

    var brollJobName: String {
        if brollRunRedo { return "Redo section" }
        if coverageRunChoice == .zooms { return "Zooms and highlights" }
        return "Plan Coverage"
    }

    func refreshBroll() async {
        guard let engine else { return }
        let epoch = sequenceEpoch
        do {
            let media = try await engine.call("media.list", AppSettings.shared.mediaListParams, as: BrollMediaReply.self)
            guard self.engine === engine, sequenceEpoch == epoch else { return }
            let sections = try await engine.call("broll.sections", as: BrollSectionsReply.self)
            guard self.engine === engine, sequenceEpoch == epoch else { return }
            adoptBin(media, sections)
        } catch { if self.engine === engine, sequenceEpoch == epoch { errorMessage = "Could not load b-roll: \(error)" } }
    }

    func recheckMissingMedia() {
        guard let engine, sequenceBlocker == nil, shortsBuildBlocker == nil, !brollPreparationInFlight, !aiContextImporting,
              mediaEntries.contains(where: { !$0.available }) else { return }
        let epoch = sequenceEpoch
        Task {
            guard let reply = try? await engine.call("media.list", AppSettings.shared.mediaListParams, as: BrollMediaReply.self),
                  self.engine === engine, sequenceEpoch == epoch else { return }
            adoptMedia(reply.media, order: reply.mediaOrder)
            syncBrollMembership()
            scheduleBrollWork()
        }
    }

    func recheckTimelineFiles() {
        guard let engine, sequenceBlocker == nil, shortsBuildBlocker == nil else { return }
        let epoch = sequenceEpoch, revision = editRevision
        Task {
            guard let fresh = try? await engine.call("timeline.get", as: Timeline.self),
                  self.engine === engine, sequenceEpoch == epoch, editRevision == revision, let timeline,
                  fresh.assets.mapValues(\.problem) != timeline.assets.mapValues(\.problem) else { return }
            await applyInsetTimeline(fresh)
            fetchWaveforms(fresh)
        }
    }

    func adoptBroll(_ result: EditResult) {
        adoptMedia(result.media, order: result.mediaOrder)
        brollSections = result.sections
        estimatedSectionRanges = result.estimatedRanges
        capabilities = result.capabilities
        sectionScriptName = result.sectionScriptName
        brollResult = BrollRunResult.active(log: result.log, revision: result.revision)
        if selectedTrackGap == nil { pruneClipSelection(in: result.timeline) }
        syncBrollMembership()
        scheduleBrollWork()
        if !brollPreparationInFlight, mediaEntries.contains(where: { $0.readiness == "transcribing" }) { Task { await refreshBroll() } }
        if showCoverageSheet { openCoverageSheet() }
    }

    func adoptBin(_ media: BrollMediaReply, _ sections: BrollSectionsReply) {
        adoptMedia(media.media, order: media.mediaOrder)
        assignIfChanged(\.brollSections, sections.sections)
        assignIfChanged(\.estimatedSectionRanges, sections.estimatedRanges)
        assignIfChanged(\.sectionScriptName, sections.sectionScriptName)
        assignIfChanged(\.capabilities, sections.capabilities?.compactMapValues { $0 } ?? [:])
        syncBrollMembership()
    }

    func adoptMedia(_ media: [MediaEntry], order: Int?) {
        if let engine, let order {
            guard order > engine.adoptedMediaOrder else { return }
            engine.adoptedMediaOrder = order
        }
        assignIfChanged(\.mediaEntries, media)
    }

    func assignIfChanged<T: Equatable>(_ path: ReferenceWritableKeyPath<AppModel, T>, _ value: T) {
        if self[keyPath: path] != value { self[keyPath: path] = value }
    }

    func syncBrollMembership() {
        assignIfChanged(\.screencastURLs, mediaEntries.filter { $0.role == "screencast" }.map { URL(fileURLWithPath: $0.asset.path) })
        assignIfChanged(\.motionGraphicsURLs, mediaEntries.filter { $0.role == "motion_graphics" }.map { URL(fileURLWithPath: $0.asset.path) })
        assignIfChanged(\.introURL, mediaEntries.first { $0.role == "intro" }.map { URL(fileURLWithPath: $0.asset.path) })
        assignIfChanged(\.brollSelection, brollSelection.intersection(Set(brollSections.map { $0.id })))
        assignIfChanged(\.brollRetryMediaIDs, brollRetryMediaIDs.intersection(Set(mediaEntries.map { $0.id })))
    }

    func receiveBrollNotification(_ method: String, data: Data) {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        if method == "media.progress", let event = try? decoder.decode(BrollMediaProgress.self, from: data),
           let index = mediaEntries.firstIndex(where: { $0.id == event.mediaId }) {
            mediaEntries[index].readiness = event.readiness
            mediaEntries[index].progress = event.progress
            mediaEntries[index].error = event.error
            mediaEntries[index].errorKind = event.errorKind
        } else if method == "broll.progress", let event = try? decoder.decode(BrollProgress.self, from: data),
                  let section = brollSections.first(where: { $0.id == event.sectionId }) {
            brollProgress[event.sectionId] = event
            if coveragePlanning { coverageStatus = "Planning \(section.title)…" }
            if brollBusy, !brollFillCancelled, brollPreviewBase != nil,
               let preview = try? decoder.decode(BrollPreview.self, from: data) {
                Task { await applyBrollPreview(preview.timeline) }
            }
        } else if method == "footage.progress", let event = try? decoder.decode(FootageProgress.self, from: data) {
            receiveFootageProgress(event)
        } else if method == "shorts.fill.step", let step = try? decoder.decode(ShortFillStep.self, from: data), step.step == "framing" {
            shortsBuilder.framing(sequence: step.sequence)
        }
    }

    func scheduleBrollWork() {
        guard brollScheduler == nil, let engine, phase == .review else { return }
        brollScheduler = Task { [weak self, weak engine] in
            guard let self, let engine else { return }
            defer { if self.engine === engine, !Task.isCancelled { self.brollScheduler = nil } }
            var attempted: Set<String> = []
            while !Task.isCancelled, self.engine === engine, phase == .review {
                guard brollEngineAvailable(engine) else { return }
                let pending = mediaEntries.filter {
                    $0.role == "screencast" && $0.available && $0.asset.hasAudio && !isScreencastOff($0)
                        && ($0.readiness == "pending" && !attempted.contains($0.id) || brollRetryMediaIDs.contains($0.id))
                }.map { $0.id }
                if pending.isEmpty, pendingBrollRun == nil { return }
                let action = BrollQueueAction.next(fillPending: pendingBrollRun != nil,
                    preparationInFlight: brollPreparationInFlight, engineIdle: engine.isIdle,
                    editorBusy: aiBusy || isExporting || aiContextImporting || footageMapping || brollMutationCount > 0
                        || chat.turn != nil || engine.transcriptionKey?.owed != nil && shortsBuilder.running,
                    pendingMediaIDs: pending)
                switch action {
                case .wait:
                    try? await Task.sleep(nanoseconds: 200_000_000)
                case .fill:
                    guard let request = pendingBrollRun else { continue }
                    pendingBrollRun = nil
                    var filled = false
                    var camera: CameraRequest?
                    do {
                        if let redo = request.redo,
                           redo.revision != editRevision || !brollSections.contains(redo.section) || request.notes != brollNotes {
                            throw AppError("This section or its instructions changed. Cancel and open Redo again.")
                        }
                        try await sendBrollSettings(on: engine)
                        guard self.engine === engine else { return }
                        if brollFillCancelled {
                            brollBusy = false; brollProgress = [:]; brollRunningSectionIDs = []; coverageRunChoice = nil; brollStartedAt = nil
                            continue
                        }
                        try await copyAIContext(using: engine)
                        guard self.engine === engine else { return }
                        if brollFillCancelled { throw CancellationError() }
                        if let notes = request.notes, notes != brollNotes {
                            throw AppError("Video instructions changed. Cancel and open Redo again.")
                        }
                        var params = request.redo == nil ? aiProviderParams() : request.providerParams
                        params["section_ids"] = request.sectionIDs
                        if let redo = request.redo { params["redo"] = try redo.parameters() }
                        if request.redo == nil { params["timeout"] = AppSettings.shared.aiMinutes * 60 }
                        params.merge(request.params) { _, value in value }
                        if params["clip_ids"] != nil { params.removeValue(forKey: "section_ids") }
                        if request.method == "broll.run", let timeline { brollPreviewBase = try await engine.prepareAudio(timeline) }
                        guard self.engine === engine else { return }
                        if brollFillCancelled { throw CancellationError() }
                        let result = try await engine.call(request.method, params, as: EditResult.self)
                        guard self.engine === engine else { return }
                        brollPreviewBase = nil
                        await applyEditResult(result)
                        guard self.engine === engine else { return }
                        adoptPlanFiles(result.broll?.planFiles, result.broll?.planFilesWarning)
                        let choice = coverageRunChoice ?? .startOver
                        let title = Coverage.finishedLine(choice: choice, reply: result.broll, sections: request.sectionIDs.count)
                        toast = Toast(kind: .success, title: title)
                        brollOutcome = .coverage(result.broll, title: title)
                        if let warning = result.broll?.emphasisWarning {
                            reportJobFailure("The clips were added, but zooms and highlights failed: " + warning)
                        }
                        filled = true
                        camera = CameraRequest.after(result, method: request.method, tall: timeline?.tall != nil)
                        if request.redo != nil { brollRedoDraft = nil }
                    } catch {
                        if self.engine === engine, let original = brollPreviewBase {
                            brollPreviewBase = nil
                            await applyCachedTimeline(original)
                        }
                        if self.engine === engine {
                            let cancelled = brollFillCancelled || (error as? RpcError)?.code == -32004
                            let text = cancelled ? "Cancelled." : "\(brollJobName) failed: \(error)"
                            brollOutcome = ChatJobOutcome(ok: false, text: text)
                            if !cancelled { reportJobFailure(text) }
                        }
                    }
                    guard self.engine === engine else { return }
                    if let camera, !brollFillCancelled {
                        cameraStopped = false
                        cameraRunning = true
                        let framed = await frameShort(camera, on: engine)
                        guard self.engine === engine else { return }
                        cameraRunning = false
                        brollOutcome = ChatJobOutcome(ok: brollOutcome?.ok ?? true,
                                                      text: [brollOutcome?.text, framed.text].compactMap { $0 }.joined(separator: " "))
                    }
                    brollBusy = false
                    coverageRunChoice = nil
                    brollStartedAt = nil
                    brollProgress = [:]
                    brollRunningSectionIDs = []
                    if filled { await prepareUnpreparedInsets() }
                case .prepare(let id):
                    brollPreparationInFlight = true
                    if engine.transcriptionKey?.owed != nil {
                        do { try await handOverKey(to: engine) }
                        catch { if self.engine === engine, !Task.isCancelled { errorMessage = "Could not prepare media: \(error)" } }
                        guard self.engine === engine, !Task.isCancelled else { return }
                        brollPreparationInFlight = false
                        continue
                    }
                    let saved = engine.transcriptionKey?.saved
                    brollRetryMediaIDs.remove(id)
                    attempted.insert(id)
                    preparingBrollMediaID = id
                    do { _ = try await engine.call("media.prepare", ["media_ids": [id]]) }
                    catch { if self.engine === engine, !Task.isCancelled { errorMessage = "Could not prepare media: \(error)" } }
                    guard self.engine === engine else { return }
                    guard !Task.isCancelled else {
                        Task { [weak self] in
                            while self?.switchingSequence == true { try? await Task.sleep(nanoseconds: 100_000_000) }
                            guard let self, self.engine === engine else { return }
                            await self.refreshBroll()
                            self.retryIfKeyWasSaved(id, since: saved, on: engine)
                        }
                        return
                    }
                    brollPreparationInFlight = false
                    preparingBrollMediaID = nil
                    await refreshBroll()
                    retryIfKeyWasSaved(id, since: saved, on: engine)
                }
            }
        }
    }

    private static let engineJobNames = [
        "shorts.find": "Find shorts", "motion_graphics.import": "the graphics import", "export": "the export",
        "render": "the render", "render.preflight": "the render", "qa.run": "the quality check",
        "model.download": "the model download", "ai.check": "the AI model check", "ai.models": "the AI model check",
        "ai.providers": "the AI model check",
    ]

    func beginBrollMutation(_ engine: EngineClient, afterSwitches: Bool = true, duringPreparation: Bool = false) async -> Bool {
        guard self.engine === engine, !Task.isCancelled else { return false }
        brollMutationCount += 1
        let notice = Task {
            try? await Task.sleep(nanoseconds: 500_000_000)
            guard duringPreparation, !Task.isCancelled, self.engine === engine else { return }
            let job = engine.operationBesidesMediaPreparation.flatMap { Self.engineJobNames[$0] } ?? "the current task"
            toast = Toast(kind: .success, title: "Waiting for \(job)", detail: "Your edit goes in when it is done.")
        }
        defer { notice.cancel() }
        guard await waitForBrollPreparation(engine, afterSwitches: afterSwitches, duringPreparation: duringPreparation),
              self.engine === engine, !Task.isCancelled else {
            endBrollMutation(engine)
            return false
        }
        return true
    }

    func endBrollMutation(_ engine: EngineClient) {
        if self.engine === engine { brollMutationCount -= 1 }
    }

    func waitForBrollPreparation(_ engine: EngineClient, includingMutations: Bool = false,
                                 includingInsets: Bool = false, afterSwitches: Bool = true, duringPreparation: Bool = false) async -> Bool {
        while self.engine === engine, !Task.isCancelled {
            guard brollEngineAvailable(engine) else { return false }
            if duringPreparation, engine.runsOperation, engine.operationBesidesMediaPreparation == nil { return true }
            guard brollPreparationInFlight || engine.runsOperation || includingMutations && (brollMutationCount > 0 || !engine.isIdle)
                || includingInsets && insetPreparing || afterSwitches && !mediaSwitchPending.isEmpty
            else { return true }
            try? await Task.sleep(nanoseconds: 100_000_000)
        }
        return false
    }

    func brollEngineAvailable(_ engine: EngineClient) -> Bool {
        guard self.engine === engine else { return false }
        guard engine.terminationError != nil else { return true }
        let text = "The editing engine stopped: Open the project again to go on."
        reportJobFailure(text)
        if brollBusy { brollOutcome = ChatJobOutcome(ok: false, text: text) }
        brollPreparationInFlight = false
        preparingBrollMediaID = nil
        pendingBrollRun = nil
        brollBusy = false
        cameraRunning = false
        coverageRunChoice = nil
        brollStartedAt = nil
        brollRunningSectionIDs = []
        brollScheduler?.cancel()
        brollScheduler = nil
        return false
    }

    func resetBrollState() {
        resetBrollJobs()
        insetSources = []
        includeTalkingHead = true
        hideHeadOnZooms = false
        estimatedSectionRanges = [:]
        brollNotes = ""
        brollSelection = []
        mediaEntries = []
        brollRetryMediaIDs = []
        brollSections = []
        sectionScriptName = nil
        brollResult = nil
        screencastURLs = []
        motionGraphicsURLs = []
        introURL = nil
    }

    func resetBrollJobs() {
        cancelInsetPreparation()
        insetAutoAttempted = []
        brollScheduler?.cancel()
        brollScheduler = nil
        mediaSwitchPending = [:]
        footageMapWait?.cancel()
        footageMapWait = nil
        footageRun = nil
        footageQuestion = nil
        pendingBrollRun = nil
        brollPreparationInFlight = false
        preparingBrollMediaID = nil
        brollMutationCount = 0
        writingBrief = false
        brollBusy = false
        cameraRunning = false
        coveragePlanWait?.cancel()
        coveragePlanWait = nil
        coveragePlanning = false
        showCoverageSheet = false
        coverageChoice = .startOver
        replanGraphics = false
        zoomSelectedClips = true
        coverageNewFiles = nil
        coverageStale = nil
        coverageStaleError = nil
        coverageRunChoice = nil
        coverageStatus = nil
        brollStartedAt = nil
        brollRunningSectionIDs = []
        brollFillCancelled = false
        brollDragMediaID = nil
        brollPlacementSeconds = nil
        brollSettingsSave?.cancel()
        brollSettingsUnsaved = false
        brollRedoDraft = nil
        clearSelection()
        brollOverlayLaneActive = false
        brollProgress = [:]
        brollPreviewBase = nil
        sidePanel = nil
    }
}

struct BrollPlacementProposal: Equatable {
    let assetID: String
    let startFrame: Int
    let durationFrames: Int
    let timebase: Int
    let sectionTitle: String?
    var startSeconds: Double { Double(startFrame) / Double(timebase) }
    var durationSeconds: Double { Double(durationFrames) / Double(timebase) }
    var endSeconds: Double { startSeconds + durationSeconds }
}
