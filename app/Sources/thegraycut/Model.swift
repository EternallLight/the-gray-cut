// App state + orchestration. Owns the engine coordinator, the project bundle,
// and the review state. Selection sync lives here: one playhead drives
// activeSpanId, and both the timeline strip and script panel read it; clicking
// either seeks the player, which moves the playhead back — a single loop, no
// duplicate source of truth. Read-only: nothing here mutates the cut (Phase 5).

import AVFoundation
import AppKit
import Combine
import UniformTypeIdentifiers

// `edited` means the user hand-edited script.auto.md, so the engine uses it verbatim.
struct AutoScript: Decodable, Equatable {
    let path: String?
    let engine: String?
    let model: String?
    let edited: Bool
}

struct ScriptResult: Decodable {
    let spans: [ScriptSpan]
    let source: String
    let auto: AutoScript?
}

enum ExportKind: String, CaseIterable {
    case xml, resolve, otio, transcriptSrt, transcriptTxt, srt, wordsTxt, chapters, screencasts, footageMap, mp4

    var label: String {
        switch self {
        case .xml: return "Premiere Pro timeline (XML)"
        case .resolve: return "DaVinci Resolve timeline (XML)"
        case .otio: return "OpenTimelineIO timeline (OTIO)"
        case .transcriptSrt: return "Subtitles (SRT)"
        case .transcriptTxt: return "Timed subtitles (TXT)"
        case .srt: return "Word-by-word subtitles (SRT)"
        case .wordsTxt: return "Timed words (TXT)"
        case .chapters: return "Chapter times (TXT)"
        case .screencasts: return "Screencast transcripts (TXT)"
        case .footageMap: return "Footage map (TXT)"
        case .mp4: return "Rendered video (MP4)"
        }
    }

    func filename(project: String) -> String {
        let name = project.isEmpty ? "timeline" : project
        switch self {
        case .xml, .otio, .mp4: return "\(name).\(rawValue)"
        case .resolve: return "\(name) Resolve.xml"
        case .transcriptSrt: return "\(name) subtitles.srt"
        case .transcriptTxt: return "\(name) subtitles.txt"
        case .srt: return "\(name) words.srt"
        case .wordsTxt: return "\(name) words.txt"
        case .chapters: return "chapters.txt"
        case .screencasts: return "screencasts.txt"
        case .footageMap: return "footage map.txt"
        }
    }

    var isXML: Bool { self == .xml || self == .resolve }

    var videoFolderName: String? {
        switch self {
        case .chapters: return "chapters.txt"
        case .screencasts: return "input/screencasts.txt"
        default: return nil
        }
    }

    func destination(in directory: URL, project: String) -> URL {
        let base = directory.appendingPathComponent(filename(project: project))
        let stem = base.deletingPathExtension().lastPathComponent
        let endings = [".\(base.pathExtension)"] + (isXML ? [" finishing.json", " redactions.json"] : [])
        var candidate = stem
        var suffix = 1
        while endings.contains(where: {
            FileManager.default.fileExists(atPath: directory.appendingPathComponent(candidate + $0).path)
        }) {
            candidate = "\(stem) (\(suffix))"
            suffix += 1
        }
        return directory.appendingPathComponent(candidate + endings[0])
    }
}

@MainActor
final class Transport: ObservableObject {
    @Published var playheadS: Double = 0
}

@MainActor
final class WordHighlight: ObservableObject {
    @Published var wordIdx: Int?
}

enum ErrorStep: Equatable {
    case addKey, replaceKey, chooseModel, copyDetails(String)

    var pane: SettingsPane? {
        switch self {
        case .addKey, .replaceKey: return .apiKey
        case .chooseModel: return .aiEditing
        case .copyDetails: return nil
        }
    }

    var tone: KeyStatusTone {
        switch self {
        case .addKey, .chooseModel: return .attention
        case .replaceKey, .copyDetails: return .problem
        }
    }
}

@MainActor
final class AppModel: ObservableObject {
    enum Phase: CaseIterable { case setup, running, review }
    enum SidePanel { case ai, clip, chat }

    @Published var phase: Phase = .setup
    @Published var showBuildCutProgress = false

    // setup
    @Published var newProjectMedia = NewProjectMedia()
    @Published private(set) var newProjectImports = 0
    private var newProjectImport: Task<Void, Never>?
    var inspectingNewProject: Bool { newProjectImports > 0 }
    var takeInfoLoader: (URL) async -> TakeInfo? = { await TakeInfo.load($0) }
    @Published var newProjectInfo: [URL: TakeInfo] = [:]
    @Published var scriptFreeSetup = false
    @Published var retellMode = false
    @Published var setupDragURLs: Set<URL> = []
    @Published var scriptURL: URL?
    @Published var inputURLs: [URL] = []
    @Published var screencastURLs: [URL] = []
    @Published var motionGraphicsURLs: [URL] = []
    var brollPreviewBase: Timeline?
    @Published var introURL: URL?
    @Published var sidePanel: SidePanel? = .clip
    @Published var capabilities: [String: String] = [:]
    @Published var brollRetryMediaIDs: Set<String> = []
    @Published var mediaSwitchPending: [String: Bool] = [:]
    @Published var brollBusy = false {
        didSet {
            if oldValue, !brollBusy { captureChatJobOutcome(.broll, brollOutcome) }
        }
    }
    @Published var cameraRunning = false
    var cameraStopped = false
    @Published var brollDragMediaID: String?
    @Published var brollPlacementSeconds: Double?
    @Published var brollStartedAt: Date?
    @Published var preparingBrollMediaID: String?
    @Published var brollRunningSectionIDs: Set<String> = []
    var brollSettingsSave: Task<Void, Never>?
    var brollSettingsUnsaved = false
    var brollFillCancelled = false
    @Published var brollNotes = ""
    @Published var brollSelection: Set<String> = []
    @Published var mediaEntries: [MediaEntry] = []
    @Published var brollSections: [ScriptSection] = []
    @Published var sectionScriptName: String?
    @Published var brollProgress: [String: BrollProgress] = [:]
    @Published var brollResult: BrollRunResult?
    @Published var brollOverlayLaneActive = false
    @Published var brollMutationCount = 0
    var brollPreparationInFlight = false
    var pendingBrollRun: PendingBrollRun?
    @Published var brollRedoDraft: BrollRedoRequest?
    var brollScheduler: Task<Void, Never>?
    @Published var insetSources: [InsetSourceInfo] = []
    @Published var insetAnalyzing: Set<String> = []
    @Published var insetPreparing = false
    @Published var includeTalkingHead = true
    @Published var hideHeadOnZooms = false
    var insetPreparationToken = 0
    var insetAutoAttempted: Set<String> = []

    @Published var vocabularyText: String = ""
    @Published var videoFolder: URL?
    @Published var videoFolderNote = ""
    @Published var vocabularyDraft = ""
    @Published var dictionaryEditing = false
    var dictionaryImportID = UUID()
    @Published var dictionaryImports = 0
    var importingDictionary: Bool { dictionaryImports > 0 }
    @Published var projectName: String = ""
    @Published var aiEditMode = false
    @Published var aiBusy = false
    static let defaultAIPrompt = "Make a coherent, concise video. Remove bad takes, repetition and unnecessary digressions. Preserve useful screen demonstrations and qualifications."
    @Published var aiPrompt = AppModel.defaultAIPrompt
    @Published var aiAllowReorder = false
    @Published var aiAllowRepeat = false
    @Published var aiContextURLs: [URL] = []
    var aiContextSizes: [URL: Int] = [:]
    @Published var aiAttachments: [ContextFile] = []
    @Published var aiContextImporting = false
    @Published var aiContextOwner = UUID()
    @Published var aiSummary = ""
    @Published var feedbackNotes: [FeedbackNote] = []
    @Published var keepConstraints: [KeepConstraint] = []
    @Published var feedbackDraft: FeedbackDraft? {
        didSet { if feedbackDraft != nil { errorMessage = nil } }
    }
    @Published var recoveryOptions: [RecoveryOption] = []
    @Published var showRecovery = false
    @Published var aiRuns: [AIRunInfo] = []
    @Published var runReview: AIRunDetails?
    @Published var aiStartedAt: Date?
    @Published var requestedSettingsPane: SettingsPane?

    var vocabularyHints: String { Self.vocabularyTerms(vocabularyText).joined(separator: ", ") }
    var vocabularyCount: Int { Self.vocabularyTerms(vocabularyText + "," + vocabularyDraft).count }

    // run progress
    @Published var progressLog: [String] = []
    private(set) var progressTimes: [Date] = []
    private(set) var aiInspections: [String] = []
    @Published var stage: String = ""
    @Published var progress: Double = -1        // 0..1, or -1 = indeterminate
    @Published private(set) var errorStep: ErrorStep?
    @Published var errorMessage: String? {
        didSet {
            errorStep = nil
            guard let errorMessage else { if toast?.kind == .error { toast = nil }; return }
            let colon = errorMessage.range(of: ": ")
            toast = Toast(kind: .error, title: colon.map { String(errorMessage[..<$0.lowerBound]) } ?? errorMessage,
                          detail: colon.map { String(errorMessage[$0.upperBound...]) })
        }
    }
    @Published var toast: Toast?
    @Published var briefInfo: BriefInfo?
    @Published var writingBrief = false
    @Published var recordInfo: RecordListInfo?
    @Published var graphicsRun: GraphicsRun? {
        didSet {
            if (oldValue?.building == true) != graphicsBuilding { liveGraphics.evaluate() }
            guard oldValue?.isActive == true, graphicsRun?.isActive != true else { return }
            if case .failed(let message, _, _) = graphicsRun?.state {
                captureChatJobOutcome(.graphics, ChatJobOutcome(ok: false, text: message))
            } else {
                captureChatJobOutcome(.graphics, graphicsOutcome)
            }
            graphicsOutcome = nil
        }
    }
    @Published var graphicsOperation: GraphicsOperation?
    @Published var graphicsOperationNote: GraphicsNote?
    @Published var graphicsSetupError: String?
    @Published var graphicsNotPlaced: String?
    @Published private(set) var graphicsDraftPaths: Set<String> = []
    func noteGraphicsDrafts(_ paths: Set<String>) { if graphicsDraftPaths != paths { graphicsDraftPaths = paths } }
    var graphicsStateNotices = 0
    var graphicsStateSkipped = false
    var graphicsStateTicket = 0
    var graphicsExportChecks = 0
    var graphicsDone: ((GraphicsHelperEvent?) -> Void)?
    var graphicsOutcome: ChatJobOutcome?
    var graphicsStateTimeout: TimeInterval = 30
    var graphicsRunToken: UUID?
    var graphicsHelper: GraphicsHelper?
    var graphicsStaged: GraphicsStaged?
    var graphicsWords: Data?
    var graphicsFinal: GraphicsHelperEvent?
    var graphicsAwake: NSObjectProtocol?
    var quitAfterGraphicsImport = false
    var liveGraphicsJobIDs: Set<String> = []
    var graphicsHelperCommand = EngineClient.helperCommand()
    var confirmStopJobs: @MainActor ([String], String) -> Bool = { jobs, action in
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = AppModel.stopJobsQuestion(jobs, action)
        alert.informativeText = "Unfinished work is lost. What is already in the project stays."
        alert.addButton(withTitle: "Keep Running")
        alert.addButton(withTitle: "Stop")
        return alert.runModal() == .alertSecondButtonReturn
    }
    @Published var showCoverageSheet = false
    @Published var showShortsSheet = false
    @Published var showNewSequence = false
    let shortsFinder = ShortsFinder()
    let shortsBuilder = ShortsBuilder()
    var shortsBuildTask: Task<Void, Never>?
    @Published var coverageChoice: CoverageChoice = .startOver
    @Published var replanGraphics = false
    @Published var zoomSelectedClips = true
    @Published var coverageNewFiles: NewFilesReply?
    @Published var coverageStale: StaleReply?
    @Published var coverageStaleError: String?
    @Published var estimatedSectionRanges: [String: [SpokenRange]] = [:]
    @Published var coverageRunChoice: CoverageChoice?
    var brollRunRedo = false
    var brollOutcome: ChatJobOutcome?
    var footageOutcome: ChatJobOutcome?
    @Published var coveragePlanning = false
    @Published var coverageStatus: String? { didSet { coverageStatusShorter = [] } }
    @Published var coverageStatusShorter: [String] = []
    var coveragePlanWait: Task<Void, Never>?
    @Published var footageRun: FootageRun? {
        didSet {
            if oldValue != nil, footageRun == nil { captureChatJobOutcome(.footage, footageOutcome) }
        }
    }
    @Published var footageQuestion: FootageEstimate?
    var footageMapWait: Task<Void, Never>?

    // review
    @Published var timeline: Timeline? { didSet { timelineVersion += 1 } }
    private(set) var timelineVersion = 0
    @Published var spans: [ScriptSpan] = []
    @Published var autoScript: AutoScript?
    @Published var summary: AlignSummary?
    // Publishing this on AppModel would re-render the whole timeline every tick.
    let transport = Transport()
    // Views that follow transport are too heavy for the line's 30 Hz.
    let line = Transport()
    lazy var liveGraphics: LiveGraphics = {
        let live = LiveGraphics()
        live.model = self
        NotificationCenter.default.addObserver(forName: NSApplication.didBecomeActiveNotification, object: nil, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated { self?.refreshGraphicsState(); self?.recheckMissingMedia(); self?.recheckTimelineFiles() }
        }
        return live
    }()
    let timelineZoom = TimelineZoom()
    var playheadS: Double {
        get { line.playheadS }
        set {
            if line.playheadS != newValue { line.playheadS = newValue }
            transport.playheadS = newValue
        }
    }
    @Published var activeSpanId: Int?
    @Published var words: [OutputWord] = []
    @Published var transcriptCues: [TranscriptCue] = [] {
        didSet { updateActive(at: playheadS) }
    }
    @Published var originalCues: [TranscriptCue] = []
    @Published var sourcePreview: SourcePreview?
    let highlight = WordHighlight()
    var activeWordIdx: Int? { highlight.wordIdx }
    @Published private(set) var activeTranscriptCueId: String?
    @Published private(set) var activeSegId: String?   // clip under the playhead (highlight)
    @Published var isPlaying = false

    // export modal (UI task 6) — one dedicated surface for progress/success/failure/
    // cancel. `showExportModal` drives the sheet (stays up through the terminal state
    // until dismissed); `isExporting` is the true in-flight gate that blocks a second
    // export. `exportResult == nil` while running.
    enum ExportResult: Equatable {
        case selection
        case finished(written: [URL], notExported: [ExportKind: String])
        case failed(String)
        case canceled(written: [URL])
        case graphicsCheck(fromChat: Bool)
        case graphicsWarning(GraphicsExportCheck, jobs: [ExportKind], fromChat: Bool)
    }
    @Published var showTuning = false       // Engine tuning sheet (gear button or app menu Settings…)
    @Published var showHelp = false
    @Published var helpTopic: HelpView.Topic = .overview
    @Published var isExporting = false {
        didSet {
            if oldValue, !isExporting, let job = chat.jobCompletion, job.runner == .export {
                captureChatJobOutcome(.export, .export(exportResult, file: job.filename))
            }
        }
    }
    @Published var showExportModal = false
    @Published var exportTitle = ""
    @Published var exportPhaseText = ""
    @Published var exportProgress: Double = -1     // 0..1, or -1 = indeterminate
    @Published var exportResult: ExportResult?
    @Published var exportWarnings: [String] = []
    @Published var exportNote: String?
    var screenTextTask: Task<[ScreenTextHit], Error>?
    var focusExportTask: Task<[FocusExportMedia], Error>?
    var captionExportTask: Task<CaptionClip?, Error>?
    var movieExportTask: Task<Void, Error>?
    var exportCancelRequested = false

    // editing (Phase 5)
    @Published var editLog: [OpRecord] = []
    @Published var lastRebuildMs: Double?
    @Published var canUndo = false
    @Published var canRedo = false

    // waveform lane + multi-select (UI task)
    @Published var previewRebuilding = false
    @Published var timelineSelection = TimelineSelection.clips(ClipSelection())
    @Published var timelineGestureGeneration = 0
    @Published var timelineTool = TimelineTool.selection
    @Published var soloTrackIDs: Set<String> = []
    @Published var renamingTrackID: String?
    @Published var trackRevealID: String? = nil
    @Published var trackDropTarget: String? = nil
    @Published var landingClips: [TrackClip] = []
    @Published var waveforms: [String: Waveform] = [:]   // asset_id -> audio envelope
    @Published private(set) var revealGen = 0            // bumped when navigation wants the timeline scrolled

    // review queue + lexicon + presets (Phase 7)
    @Published var reviewItems: [ReviewItem] = []
    @Published var reviewCounts: [String: Int] = [:]
    @Published var cutNumbers = ""
    @Published var selectedEdge: String = "out"     // which boundary the arrow keys nudge
    @Published var openWarnings: [String] = []      // corrupt-file quarantines from project.open
    var reviewOutstanding: Int { reviewCounts["total"] ?? 0 }
    // Existence only, not stamp freshness: the timeline signature lives server-side
    // (qa.timeline_sig), so the engine is the authority — a stale render gets a
    // clear "re-render first" error from qa.run rather than a duplicated client check.
    var hasRenderedMP4: Bool {
        guard let p = meta?.lastExports?["mp4"] else { return false }
        return FileManager.default.fileExists(atPath: p)
    }
    private(set) var editRevision = 0
    private var transcriptRevision = 0
    @Published var sequences: [SequenceInfo] = []
    @Published var captionLooks: [CaptionLookChoice] = []
    @Published var defaultCaptionLook = ""
    @Published var sequenceTabs: [String] = [MainSequence.id]
    @Published var activeSequenceID = MainSequence.id
    @Published var sequenceWarnings: [String] = []
    @Published var renamingSequenceID: String?
    @Published var switchingSequence = false
    var sequenceEpoch = 0
    var lastSequenceSwitch: (engine: Double, app: Double, shown: Double)?
    var sequenceSnapshots: [String: SequenceSnapshot] = [:]
    @Published var openingSequenceID: String?
    var confirmSequenceChange: @MainActor (String, String, String) -> Bool = { title, text, button in
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = title
        alert.informativeText = text
        alert.addButton(withTitle: "Cancel")
        alert.addButton(withTitle: button)
        return alert.runModal() == .alertSecondButtonReturn
    }

    private(set) var player: AVPlayer?
    var playerFactory: (AVPlayerItem) -> AVPlayer = { AVPlayer(playerItem: $0) }
    weak var clipMotionPreview: ClipMotionPreview?
    // span → segment is kept ONLY for script-panel correlation of speech clips;
    // all clip identity (selection, view ids, scrolling, navigation) keys on seg_id
    private(set) var segmentBySpan: [Int: Segment] = [:]

    private static func spanIndex(_ tl: Timeline) -> [Int: Segment] {
        var index = Dictionary(tl.segments.compactMap { s in s.spanId.map { ($0, s) } },
                               uniquingKeysWith: { a, _ in a })
        let bySegId = Dictionary(tl.segments.map { ($0.segId, $0) },
                                 uniquingKeysWith: { a, _ in a })
        for (span, segId) in tl.absorbedSpans ?? [:] {
            if let sid = Int(span), index[sid] == nil, let seg = bySegId[segId] {
                index[sid] = seg
            }
        }
        return index
    }

    private var timeObserver: Any?
    private var rateObserver: NSKeyValueObservation?
    // Exact seeks are slow, so one runs and the newest target waits.
    private var pendingSeek: (s: Double, loose: Bool)?
    private var soughtS = 0.0
    private var seekInFlight = false
    private var seekTicket = 0
    var engine: EngineClient? { didSet { if engine !== oldValue { adoptChatEngine(); adoptPushedTimelines(); adoptGraphicsEngine() } } }
    let chat = ChatState()
    var clipboardRequestGeneration = 0
    var clipboardWriteTask: Task<ClipClipboardReceipt?, Never>?
    private(set) var runTask: Task<Void, Never>?
    var engineFactory: () -> EngineClient = { EngineClient() }
    var readTranscriptionKey: @Sendable () throws -> String? = { try APIKeyStore.elevenLabs.fetchKey() }
    var confirmFolderOverwrite: @MainActor (URL) -> Bool = { target in
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = "Replace \(target.lastPathComponent) in the video folder?"
        alert.informativeText = "\(target.lastPathComponent) in \(target.deletingLastPathComponent().lastPathComponent) was changed outside The Gray Cut, or The Gray Cut did not write it. Replacing it loses that version. The Gray Cut keeps its own copy inside the project."
        alert.addButton(withTitle: "Keep")
        alert.addButton(withTitle: "Replace")
        return alert.runModal() == .alertSecondButtonReturn
    }
    var confirmGraphicsArchive: @MainActor (String, String) -> Bool = { other, this in
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = "The video repo holds the graphics of \(other). Generate will archive them and start \(this)."
        alert.addButton(withTitle: "Archive and Generate")
        alert.addButton(withTitle: "Cancel")
        return alert.runModal() == .alertFirstButtonReturn
    }
    var showInFinder: @MainActor (URL) -> Void = { NSWorkspace.shared.activateFileViewerSelecting([$0]) }
    private var bundle: ProjectBundle?
    private var meta: ProjectMeta?
    @Published var template: ProjectTemplate?

    var greenScreenBackground: String? { meta?.greenScreenBackground }

    var currentGreenScreen: GreenScreenConfiguration? {
        guard let background = greenScreenBackground else { return nil }
        var settings = AppSettings.shared.greenScreen
        settings.backgrounds = []
        return GreenScreenConfiguration(background: background, settings: settings)
    }

    func configureGreenScreen(_ timeline: Timeline) -> Timeline {
        var configured = timeline
        configured.greenScreen = currentGreenScreen
        return configured
    }

    func setGreenScreenBackground(_ background: String?) throws {
        guard let bundle, var meta, background != meta.greenScreenBackground else { return }
        meta.greenScreenBackground = background
        try bundle.write(meta)
        self.meta = meta
        refreshGreenScreen()
    }

    func refreshGreenScreen() {
        objectWillChange.send()
        timelineVersion += 1
        guard let engine, let timeline else { return }
        applyGen += 1
        let generation = applyGen
        Task {
            try? await Task.sleep(for: .milliseconds(80))
            await rebuildPreview(timeline, using: engine, generation: generation)
        }
    }

    func has(_ files: String) -> Bool { template?.files.contains(files) ?? (files != "video") }

    var plannable: Bool {
        template != nil || scriptURL != nil || !screencastURLs.isEmpty || !motionGraphicsURLs.isEmpty || introURL != nil
            || !(meta?.initialScreencastPaths ?? []).isEmpty || !(meta?.initialMotionGraphicsPaths ?? []).isEmpty || meta?.initialIntroPath != nil
    }
    var canRun: Bool { bundle != nil && (!inputURLs.isEmpty || plannable) && !aiContextImporting && !importingDictionary }
    var hasProject: Bool { bundle != nil }
    var briefBlocker: String? {
        firstSequenceBlocker ?? capabilities["motion_graphics_brief"]
            ?? (graphicsRun?.isActive == true ? "Wait for the graphics render to finish." : nil)
            ?? (canEditTimeline && brollMutationCount == 0 && !writingBrief ? nil : "Wait for the current task to finish.")
    }
    static let buildingShortsText = "Shorts are being built. Wait for the build to finish, or press Stop in the Find shorts window."
    var shortsBuildBlocker: String? { shortsBuilder.running ? Self.buildingShortsText : nil }
    func buildingShortText(_ id: String) -> String { "“\(sequenceName(id))” is still being built. It opens when its build finishes." }
    var planCoverageBlocker: String? { shortsBuildBlocker ?? capabilities["plan_coverage"] }
    var importMotionGraphicsBlocker: String? {
        firstSequenceBlocker ?? capabilities["import_motion_graphics"] ?? (graphicsRun?.isActive == true ? "A graphics render is already running." : nil)
    }

    enum RunGate: Equatable {
        case noTakes, planOnly, needsModel, ready
        var runs: Bool { self == .ready || self == .planOnly }
    }

    nonisolated static func runGate(takes: Int, aiEdit: Bool, retell: Bool = false, modelChosen: Bool, plannable: Bool = false) -> RunGate {
        if takes == 0 { return plannable ? .planOnly : .noTakes }
        if (aiEdit || retell) && !modelChosen { return .needsModel }
        return .ready
    }

    var runsAIEdit: Bool { aiEditMode && scriptURL == nil && !inputURLs.isEmpty }

    var runGate: RunGate {
        let retell = retellRun.needsAI
        return Self.runGate(takes: inputURLs.count, aiEdit: runsAIEdit, retell: retell,
                            modelChosen: (runsAIEdit || retell) && !AppSettings.shared.aiModel.isEmpty, plannable: plannable)
    }

    nonisolated static func retellRun(marked: Bool, hasScript: Bool, takes: Int, retold: Bool) -> (sent: Bool, needsAI: Bool) {
        let sent = marked && hasScript
        return (sent, sent && takes > 0 && !retold)
    }

    var retellRun: (sent: Bool, needsAI: Bool) {
        Self.retellRun(marked: retellMode, hasScript: scriptURL != nil, takes: inputURLs.count,
                       retold: bundle.map { FileManager.default.fileExists(atPath: $0.retoldScriptPath.path) } ?? false)
    }

    var canSetRetell: Bool {
        scriptURL != nil && (phase == .review ? awaitsCut : (meta?.lastRun?.spansCovered ?? 0) == 0)
    }

    func setRetell(_ on: Bool) {
        if let bundle, var meta {
            meta.retell = on
            do { try bundle.write(meta) }
            catch { errorMessage = "Could not save the project: \(error)"; return }
            self.meta = meta
        }
        retellMode = on
    }

    func settingFixed(_ pane: SettingsPane) {
        if errorStep?.pane == pane { errorMessage = nil }
    }

    func openSettings(_ pane: SettingsPane? = nil) {
        if showBuildCutProgress { dismissBuildCutProgress() }
        requestedSettingsPane = pane
        showTuning = true
    }

    // MARK: setup

    var usesMixedProjectSetup: Bool { phase == .setup && !scriptFreeSetup && !hasProject && has("talking_head") }

    func pickNewProjectFiles(destination: String? = nil) {
        guard !inspectingNewProject, !aiContextImporting else { return }
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = true
        panel.canChooseDirectories = true
        if panel.runModal() == .OK { inspectNewProjectFiles(panel.urls, destination: destination) }
    }

    func synchronizeNewProjectMedia() {
        scriptURL = newProjectMedia.script
        inputURLs = newProjectMedia.talkingHead
        screencastURLs = newProjectMedia.screencasts
        motionGraphicsURLs = newProjectMedia.motionGraphics
        introURL = newProjectMedia.intro
    }

    @discardableResult
    func inspectNewProjectFiles(_ urls: [URL], destination: String?) -> Task<Void, Never>? {
        guard usesMixedProjectSetup else { return nil }
        guard !aiContextImporting else {
            errorMessage = "Wait for the current file import to finish, then add these files again."
            return nil
        }
        return queueNewProjectImport { urls } accept: { await self.acceptNewProjectFiles($0, destination: destination) }
    }

    @discardableResult
    func inspectNewProjectDrop(_ providers: [NSItemProvider], destination: String?) -> Task<Void, Never>? {
        guard usesMixedProjectSetup else { return nil }
        guard !aiContextImporting else {
            errorMessage = "Wait for the current file import to finish, then drop these files again."
            return nil
        }
        return queueNewProjectImport {
            await self.loadDrop(providers, failure: "Could not inspect every file in this drop. Nothing was added.")
        } accept: { await self.acceptNewProjectFiles($0, destination: destination) }
    }

    @discardableResult
    private func queueNewProjectImport(load: @escaping () async -> [URL]?, accept: @escaping ([URL]) async -> Void) -> Task<Void, Never> {
        let owner = aiContextOwner, previous = newProjectImport
        if !inspectingNewProject { errorMessage = nil; newProjectMedia.duplicate = nil }
        newProjectImports += 1
        let task = Task {
            defer { if aiContextOwner == owner { newProjectImports -= 1 } }
            // Drag providers may stop working once the next drag starts.
            let urls = aiContextOwner == owner && !Task.isCancelled ? await load() : nil
            await previous?.value
            guard let urls, aiContextOwner == owner, !Task.isCancelled else { return }
            await accept(urls)
        }
        newProjectImport = task
        return task
    }

    private func loadDrop(_ providers: [NSItemProvider], failure: String) async -> [URL]? {
        let owner = aiContextOwner
        var urls: [URL] = []
        for provider in providers {
            let url: URL? = await withCheckedContinuation { continuation in
                provider.loadDataRepresentation(forTypeIdentifier: UTType.fileURL.identifier) { data, _ in
                    continuation.resume(returning: data.flatMap { URL(dataRepresentation: $0, relativeTo: nil) })
                }
            }
            guard aiContextOwner == owner, !Task.isCancelled else { return nil }
            guard let url else { errorMessage = failure; return nil }
            urls.append(url)
        }
        return urls
    }

    private func acceptNewProjectFiles(_ selectedURLs: [URL], destination: String?) async {
        let urls: [URL]
        do {
            urls = try NewProjectMedia.expanded(selectedURLs).filter {
                destination != "motion_graphics" || !["md", "txt"].contains($0.pathExtension.lowercased())
            }
        }
        catch { errorMessage = "Could not read the selected files: \(error.localizedDescription)"; return }
        if destination == "motion_graphics", urls.isEmpty { errorMessage = "No video files in the selection."; return }
        let owner = aiContextOwner
        let references = destination == nil ? urls.map { $0.standardizedFileURL }.filter {
            Self.referenceExtensions.contains($0.pathExtension.lowercased()) && $0.pathExtension.lowercased() != "md"
        } : []
        var inspected: [URL: TakeInfo] = [:]
        for url in urls where NewProjectMedia.supported(url) && !["md", "txt"].contains(url.pathExtension.lowercased()) {
            if let info = await takeInfoLoader(url) { inspected[url.standardizedFileURL] = info }
        }
        guard aiContextOwner == owner, usesMixedProjectSetup, !Task.isCancelled else { return }
        var known = newProjectMedia.allURLs + newProjectMedia.pendingScripts + aiContextURLs
        for url in urls.map({ $0.standardizedFileURL }) where NewProjectMedia.supported(url) || references.contains(url) {
            if known.contains(url) { continue }
            if let conflict = known.first(where: { $0.lastPathComponent == url.lastPathComponent }) {
                newProjectMedia.duplicate = NewProjectMedia.Duplicate(filename: url.lastPathComponent, paths: [conflict, url])
                return
            }
            known.append(url)
        }
        var staged = newProjectMedia
        staged.add(urls.filter { !references.contains($0.standardizedFileURL) }, destination: destination)
        if let duplicate = staged.duplicate { newProjectMedia.duplicate = duplicate; return }
        staged.duplicate = newProjectMedia.duplicate
        newProjectMedia = staged
        newProjectInfo.merge(inspected) { _, new in new }
        synchronizeNewProjectMedia()
        appendAIContext(references)
    }

    func addFiles(_ urls: [URL]) {
        guard !aiBusy else { return }
        for url in urls {
            let ext = url.pathExtension.lowercased()
            if ext == "md" || ext == "txt" {
                scriptURL = url
            } else if ["mp4", "mov", "m4v", "mkv"].contains(ext) {
                if !inputURLs.contains(url) { inputURLs.append(url) }
            }
        }
        // files are recorded in script order (Δ3) — natural filename sort keeps 1,2,…,10 right
        inputURLs.sort { $0.lastPathComponent.localizedStandardCompare($1.lastPathComponent) == .orderedAscending }
    }

    @discardableResult
    func removeFiles(_ urls: Set<URL>) -> Bool {
        guard !aiBusy else { return false }
        guard inputURLs.contains(where: urls.contains)
                || scriptURL.map(urls.contains) == true else { return true }
        if let bundle, var meta {
            meta.inputs.removeAll { urls.contains(URL(fileURLWithPath: $0)) }
            if let scriptURL, urls.contains(scriptURL) { meta.script = nil }
            do {
                try bundle.write(meta)
                self.meta = meta
            } catch {
                errorMessage = "Could not remove files from the project: \(error.localizedDescription)"
                return false
            }
        }
        inputURLs.removeAll(where: urls.contains)
        if let scriptURL, urls.contains(scriptURL) { self.scriptURL = nil }
        return true
    }

    func newProject(at dir: URL) {
        guard !aiBusy, !inspectingNewProject, !aiContextImporting, !importingDictionary else { return }
        inputURLs = NewProjectMedia().orderedTalkingHead(inputURLs)
        guard !inputURLs.isEmpty || plannable else {
            errorMessage = "Add a script, takes, or screencasts before creating a project."
            return
        }
        commitVocabularyDraft()
        let head = has("talking_head")
        do {
            let file = try template?.url.map { try Data(contentsOf: $0) }
            var (b, m) = try ProjectBundle.create(at: dir, scriptSource: head ? scriptURL : nil,
                                                  inputs: head ? inputURLs : [], vocabulary: head ? vocabularyHints : "")
            try file?.write(to: b.templatePath)
            if !head { closeProject() }
            m.initialScreencastPaths = screencastURLs.map { $0.path }
            m.initialMotionGraphicsPaths = motionGraphicsURLs.map { $0.path }
            m.initialIntroPath = introURL?.path
            m.videoFolder = videoFolder?.path
            m.aiEdit = runsAIEdit
            m.retell = retellMode && scriptURL != nil
            try b.write(m)
            adopt(b, m)
            self.scriptURL = m.script == nil ? nil : b.scriptPath   // self-contained: point at the bundle copy
            AppModel.noteRecent(dir)
        } catch { errorMessage = "\(error)" }
    }

    /// File ▸ New Project: back to a pristine setup screen. The bundle itself is
    /// created later by the setup flow, once a new script and takes are dropped.
    func resetToSetup() {
        guard !inspectingNewProject, mediaSwitchPending.isEmpty else { NSSound.beep(); return }
        guard mayStopJobs("close this project") else { return }
        closeProject()
    }

    func closeProject() {
        showBuildCutProgress = false
        clipboardRequestGeneration += 1
        clipboardWriteTask = nil
        dictionaryImportID = UUID()
        dictionaryImports = 0
        cancelExport()
        teardown()
        chat.reset()
        aiBusy = false; isExporting = false
        chooseTimelineTool(.selection)
        engine = nil; player = nil
        bundle = nil; meta = nil; template = nil
        newProjectMedia = NewProjectMedia(); newProjectInfo = [:]; scriptFreeSetup = false; retellMode = false
        screencastURLs = []; motionGraphicsURLs = []; introURL = nil; setupDragURLs = []
        scriptURL = nil; inputURLs = []; vocabularyText = ""; vocabularyDraft = ""; dictionaryEditing = false; projectName = ""
        videoFolder = nil; videoFolderNote = ""
        timeline = nil; spans = []; summary = nil; segmentBySpan = [:]; autoScript = nil
        words = []; transcriptCues = []; originalCues = []; highlight.wordIdx = nil
        playheadS = 0; activeSpanId = nil; activeSegId = nil; isPlaying = false
        progressLog = []; stage = ""; progress = -1; errorMessage = nil; toast = nil
        editLog = []; canUndo = false; canRedo = false
        editRevision = 0; transcriptRevision = 0
        clearSelection(); trackRevealID = nil; trackDropTarget = nil; soloTrackIDs = []; renamingTrackID = nil
        previewRebuilding = false; previewShouldResume = false
        waveforms = [:]
        reviewItems = []; reviewCounts = [:]; cutNumbers = ""; openWarnings = []; briefInfo = nil; recordInfo = nil
        showExportModal = false; exportResult = nil; exportWarnings = []; graphicsNotPlaced = nil; graphicsOperationNote = nil; graphicsSetupError = nil
        aiEditMode = false; aiContextURLs = []; aiContextSizes = [:]; aiAttachments = []; aiSummary = ""
        aiPrompt = Self.defaultAIPrompt; aiAllowReorder = false; aiAllowRepeat = false
        feedbackNotes = []; keepConstraints = []; feedbackDraft = nil
        aiRuns = []; runReview = nil; aiStartedAt = nil; sidePanel = .clip
        recoveryOptions = []; showRecovery = false
        sequences = []; sequenceTabs = [MainSequence.id]; activeSequenceID = MainSequence.id
        sequenceWarnings = []; renamingSequenceID = nil
        phase = .setup
    }

    /// The one place a bundle becomes the open project (no file picker, no MRU).
    func adopt(_ b: ProjectBundle, _ m: ProjectMeta) {
        cancelTimelineGesture()
        clipboardRequestGeneration += 1
        clipboardWriteTask = nil
        dictionaryImportID = UUID()
        dictionaryImports = 0
        bundle = b; meta = m; template = b.template; projectName = b.name
        vocabularyText = m.vocabulary ?? ""
        vocabularyDraft = ""
        aiEditMode = m.aiEdit ?? false
        retellMode = m.retell ?? false
        screencastURLs = (m.initialScreencastPaths ?? []).map { URL(fileURLWithPath: $0) }
        motionGraphicsURLs = (m.initialMotionGraphicsPaths ?? []).map { URL(fileURLWithPath: $0) }
        introURL = m.initialIntroPath.map { URL(fileURLWithPath: $0) }
        videoFolder = m.videoFolder.map { URL(fileURLWithPath: $0) }; videoFolderNote = ""
        sequenceTabs = m.openSequences?.tabs ?? [MainSequence.id]
        activeSequenceID = m.openSequences?.active ?? MainSequence.id
        sequences = []; sequenceWarnings = []
    }

    func openProject(at dir: URL) {
        guard !inspectingNewProject, mediaSwitchPending.isEmpty else { return }
        do {
            let (b, _) = try ProjectBundle.open(dir)
            guard mayStopJobs("close this project") else { return }
            let m = try b.read()
            closeProject()
            adopt(b, m)
            scriptURL = m.script == nil ? nil : b.scriptPath
            inputURLs = m.inputs.map { URL(fileURLWithPath: $0) }
            AppModel.noteRecent(dir)
            // opening a project always processes it: warm cache ≈ 1s on a rerun, a
            // never-run bundle does its first full align. Gating on lastRun left
            // such bundles stranded on the setup screen with no way forward.
            if canRun { run() } else { phase = .setup }
        } catch { errorMessage = "\(error)" }
    }

    /// MRU list behind File ▸ Open Recent (bundle-less app: no NSDocumentController).
    static func noteRecent(_ url: URL) {
        var list = UserDefaults.standard.stringArray(forKey: "recentProjects") ?? []
        list.removeAll { $0 == url.path }
        list.insert(url.path, at: 0)
        let kept = Array(list.prefix(10))
        UserDefaults.standard.set(kept, forKey: "recentProjects")
        var dates = UserDefaults.standard.dictionary(forKey: "recentProjectDates") as? [String: Double] ?? [:]
        dates[url.path] = Date().timeIntervalSince1970
        UserDefaults.standard.set(dates.filter { kept.contains($0.key) }, forKey: "recentProjectDates")
    }

    nonisolated static var recentProjects: [String] {
        (UserDefaults.standard.stringArray(forKey: "recentProjects") ?? [])
            .filter { FileManager.default.fileExists(atPath: $0) }
    }

    static func recentOpenDate(_ path: String) -> Date? {
        (UserDefaults.standard.dictionary(forKey: "recentProjectDates")?[path] as? Double)
            .map(Date.init(timeIntervalSince1970:))
    }

    // MARK: run

    @discardableResult
    func run(aiEdit: Bool = false, prepareTranscription: Bool = false, reprocessCard: ChatReprocessCard? = nil) -> Bool {
        if engine != nil, let blocker = shortsBuildBlocker { errorMessage = blocker; return false }
        guard !aiBusy, !fillOrMapBusy, !coveragePlanning, !isExporting, !aiContextImporting, !importingDictionary,
              mediaSwitchPending.isEmpty else { return false }
        let previousEngine = engine
        guard mayDropGraphicsRun("process the project again") else { return false }
        if let reprocessCard {
            guard self.engine === previousEngine else { return false }
            guard editRevision == reprocessCard.revision else {
                errorMessage = "The timeline changed since this was offered."
                return false
            }
            guard brollMutationCount <= 1 else { errorMessage = Self.lexiconBusy; return false }
        }
        guard let bundle, !inputURLs.isEmpty || plannable else {
            errorMessage = "Add a script, takes, or screencasts, then create or open a project."
            return false
        }
        template = bundle.template
        if retellRun.needsAI, AppSettings.shared.aiModel.isEmpty {
            errorMessage = "Choose an AI model in Settings. It sorts your retold takes under the script’s headings."
            errorStep = .chooseModel
            return false
        }
        commitVocabularyDraft()
        let vocabulary = vocabularyHints
        do { try rememberVocabulary(vocabulary) }
        catch {
            errorMessage = "Could not save the dictionary: \(error)"
            return false
        }
        showBuildCutProgress = phase == .review
        teardown(keepPreview: showBuildCutProgress)
        if !showBuildCutProgress { player = nil }
        isPlaying = false
        let engine = engineFactory()
        engine.setSequence(activeSequenceID)
        self.engine = engine
        if let reprocessCard {
            chat.currentID = reprocessCard.chatID
            chat.jobsRunning.insert(reprocessCard.messageID)
        }
        phase = .running
        errorMessage = nil
        progressLog = []; progressTimes = []; aiInspections = []
        stage = "starting engine…"
        progress = -1
        let inputs = inputURLs
        let script = scriptURL
        runTask = Task { [weak self] in
            guard let self else { return }
            await runAsync(engine: engine, bundle: bundle, script: script, inputs: inputs,
                           vocabulary: vocabulary, aiEdit: aiEdit, prepareTranscription: prepareTranscription,
                           reprocessCard: reprocessCard)
            if Task.isCancelled, let reprocessCard {
                await recordChatJob(reprocessCard.chatID, reprocessCard.messageID, "failed", "Cancelled.", engine,
                                    reprocessProject: bundle.dir)
            }
        }
        return true
    }

    func showError(_ message: String, from engine: EngineClient) {
        if self.engine === engine { errorMessage = message }
    }

    func correctCue(_ cue: TranscriptCue, text: String) async -> Bool {
        let sequence = activeSequenceID
        guard cue.canEdit, let engine, !aiBusy, !fillOrMapBusy else { return false }
        guard await beginBrollMutation(engine, duringPreparation: true) else { return false }
        defer { endBrollMutation(engine) }
        do {
            let result = try await engine.call("transcript.correct",
                                               ["id": cue.id, "text": text, "revision": editRevision, "sequence": sequence],
                                               as: EditResult.self)
            guard self.engine === engine else { return false }
            await applyEditResult(result)
            return true
        } catch { showError("Could not save cue: \(error)", from: engine); return false }
    }

    func previewSource(_ cue: TranscriptCue) {
        if cue.canEdit { previewTake(cue.assetId, at: cue.sourceStart, text: cue.text) }
    }

    func hear(_ item: ReviewItem) {
        if let take = item.assetId, let at = item.sourceS { previewTake(take, at: at, text: item.text, plays: true) }
    }

    private func previewTake(_ assetId: String, at seconds: Double, text: String, plays: Bool = false) {
        guard let url = inputURLs.first(where: { $0.deletingPathExtension().lastPathComponent == assetId })
                ?? timeline?.assets[assetId].map({ URL(fileURLWithPath: $0.path) }) else { return }
        pausePlayback()
        sourcePreview = SourcePreview(url: url, at: seconds, text: text, plays: plays)
    }

    func chatPictureFile(_ assetId: String) -> (path: String, name: String, width: Int, height: Int)? {
        if let asset = mediaEntries.first(where: { $0.asset.id == assetId })?.asset {
            return (asset.path, asset.filename, asset.width, asset.height)
        }
        guard let asset = timeline?.assets[assetId] else { return nil }
        return (asset.path, asset.filename, asset.width, asset.height)
    }

    func previewSource(assetId: String, at seconds: Double) {
        guard let file = chatPictureFile(assetId), FileManager.default.fileExists(atPath: file.path) else { return }
        pausePlayback()
        sourcePreview = SourcePreview(url: URL(fileURLWithPath: file.path), at: seconds, text: "At \(Self.clock(seconds))")
    }

    func referenceTarget(_ kind: String, segment: Segment? = nil, fraction: Double = 0, at: Double? = nil) -> ReferenceTarget? {
        if kind == "range" {
            let clips = selectedClipIDs.sorted()
            return clips.isEmpty ? nil : .range(clips)
        }
        guard let segment else { return .point(at: at ?? playheadS, clipId: nil) }
        let clip = "segment:" + segment.segId
        switch kind {
        case "clip": return .clip(clip)
        case "before": return .cut(clipId: clip, edge: "in")
        case "after": return .cut(clipId: clip, edge: "out")
        default:
            return .point(at: segment.timelineStart.seconds + segment.duration.seconds * max(0, min(1, fraction)),
                          clipId: clip)
        }
    }

    func referenceTarget(_ kind: String, clip: TrackClip) -> ReferenceTarget {
        switch kind {
        case "playhead": return .point(at: playheadS, clipId: clip.id)
        case "before": return .cut(clipId: clip.id, edge: "in")
        case "after": return .cut(clipId: clip.id, edge: "out")
        default: return .clip(clip.id)
        }
    }

    func beginFeedback(_ kind: String, segment: Segment? = nil, fraction: Double = 0, at: Double? = nil) {
        guard aiEditMode else { return }
        guard let target = referenceTarget(kind, segment: segment, fraction: fraction, at: at) else {
            errorMessage = "Select one or more clips first."
            return
        }
        feedbackDraft = FeedbackDraft(noteId: nil, target: target, revision: editRevision, text: "")
    }

    func beginFeedback(_ kind: String, on clip: TrackClip) {
        guard aiEditMode else { return }
        let frame = playheadS*Double(max(timeline?.timebase ?? 30, 1))
        guard kind != "playhead" || Double(clip.startFrame) - 1e-6 <= frame && frame <= Double(clip.startFrame+clip.durationFrames) + 1e-6 else {
            errorMessage = "The playhead is not on this clip."
            return
        }
        feedbackDraft = FeedbackDraft(noteId: nil, target: referenceTarget(kind, clip: clip), revision: editRevision, text: "")
    }

    func removeKeep(_ id: String) {
        Task { await sendEdit(["kind": "unkeep", "constraint_id": id]) }
    }

    var pendingFeedbackCount: Int { feedbackNotes.filter { $0.outcome == nil && $0.takenByAIEdit }.count }

    func runFeedback() {
        guard pendingFeedbackCount > 0 else { return }
        runAI(appending: "Apply the pending timeline feedback. Preserve unrelated manual edits and existing editorial choices. Give each note an explicit outcome.", feedbackOnly: true)
    }

    func saveFeedback(_ draft: FeedbackDraft, text: String) async -> Bool {
        guard let engine, !switchingSequence else { return false }
        var params: [String: Any] = ["text": text]
        if let id = draft.noteId { params["id"] = id }
        if let target = draft.target {
            params["target"] = target.wire
            params["expected_revision"] = draft.revision
        }
        do {
            let notes = try await engine.call("feedback.save", params, as: FeedbackNotes.self).notes
            guard self.engine === engine else { return false }
            feedbackNotes = notes
            return true
        } catch { showError("Could not save feedback: \(error)", from: engine); return false }
    }

    func dismissFeedback(_ id: String) {
        guard let engine, !switchingSequence else { return }
        Task {
            do {
                let notes = try await engine.call("feedback.dismiss", ["id": id], as: FeedbackNotes.self).notes
                guard self.engine === engine else { return }
                feedbackNotes = notes
            } catch { showError("Could not dismiss feedback: \(error)", from: engine) }
        }
    }

    func retargetFeedback(_ note: FeedbackNote) {
        guard let engine, !switchingSequence else { return }
        let target = ReferenceTarget.point(at: playheadS, clipId: nil), revision = editRevision
        Task {
            do {
                let notes = try await engine.call("feedback.save",
                    ["id": note.id, "text": note.text, "target": target.wire, "expected_revision": revision],
                    as: FeedbackNotes.self).notes
                guard self.engine === engine else { return }
                feedbackNotes = notes
            } catch { showError("Could not retarget feedback: \(error)", from: engine) }
        }
    }

    private func refreshFeedback() async {
        guard let engine else { return }
        let epoch = sequenceEpoch
        do {
            let notes = try await engine.call("feedback.list", as: FeedbackNotes.self).notes
            guard self.engine === engine, sequenceEpoch == epoch else { return }
            feedbackNotes = notes
            let constraints = try await engine.call("ai.constraints", as: KeepConstraints.self).constraints
            guard self.engine === engine, sequenceEpoch == epoch else { return }
            keepConstraints = constraints
        }
        catch { if self.engine === engine, sequenceEpoch == epoch { errorMessage = "Could not load feedback: \(error)" } }
    }

    func inspectRecovery() {
        guard let bundle, !aiBusy else { return }
        Task {
            let client = engineFactory()
            defer { client.terminate() }
            do {
                try client.start()
                let options = try await client.call("history.recovery", ["project": bundle.dir.path, "sequence": activeSequenceID],
                                                    as: RecoveryOptions.self).options
                guard self.bundle?.dir == bundle.dir else { return }
                recoveryOptions = options
                showRecovery = true
            } catch { if self.bundle?.dir == bundle.dir { errorMessage = "Could not inspect saved revisions: \(error)" } }
        }
    }

    func recoverRevision(_ revision: Int) {
        if let blocker = shortsBuildBlocker { errorMessage = blocker; return }
        guard let bundle, !aiBusy, mayDropGraphicsRun("process the project again") else { return }
        Task {
            let client = engineFactory()
            defer { client.terminate() }
            do {
                try client.start()
                _ = try await client.call("history.recover", ["project": bundle.dir.path, "revision": revision, "sequence": activeSequenceID])
                guard self.bundle?.dir == bundle.dir else { return }
                showRecovery = false
                run()
            } catch { if self.bundle?.dir == bundle.dir { errorMessage = "Recovery failed: \(error)" } }
        }
    }

    private func refreshAIRuns() async {
        guard let engine else { return }
        let epoch = sequenceEpoch
        do {
            let runs = try await engine.call("ai.runs", as: AIRuns.self).runs
            guard self.engine === engine, sequenceEpoch == epoch else { return }
            aiRuns = runs
            if aiSummary.isEmpty { aiSummary = aiRuns.first(where: { $0.active })?.summary ?? "" }
        } catch { if self.engine === engine, sequenceEpoch == epoch { errorMessage = "Could not load AI run history: \(error)" } }
    }

    func reviewAIRun(_ id: String) {
        Task { runReview = await aiRunDetails(id) }
    }

    func aiRunDetails(_ id: String) async -> AIRunDetails? {
        guard let engine else { return nil }
        do {
            let details = try await engine.call("ai.details", ["id": id], as: AIRunDetails.self)
            return self.engine === engine ? details : nil
        } catch { showError("Could not load AI decisions: \(error)", from: engine); return nil }
    }

    func aiProviderParams() -> [String: Any] {
        let settings = AppSettings.shared
        var params: [String: Any] = ["provider": settings.aiProvider, "model": settings.aiModel]
        if !settings.aiEffort.isEmpty { params["effort"] = settings.aiEffort }
        if !settings.aiExecutable.isEmpty { params["executable"] = settings.aiExecutable }
        return params
    }

    func runAI(appending instruction: String = "", feedbackOnly: Bool = false) {
        if let blocker = shortsBuildBlocker { errorMessage = blocker; return }
        guard !aiBusy, !isExporting, !fillOrMapBusy, !aiContextImporting, firstSequenceBlocker == nil else { return }
        Task { await runAIAsync(appending: instruction, feedbackOnly: feedbackOnly) }
    }

    func copyAIContext(using engine: EngineClient, project: String? = nil) async throws {
        let origin = self.engine, owner = aiContextOwner
        guard (project == nil ? origin === engine : origin == nil), !Task.isCancelled else { throw CancellationError() }
        while !aiContextURLs.isEmpty {
            let urls = aiContextURLs
            do {
                var params: [String: Any] = ["paths": urls.map(\.path)]
                if let project { params["project"] = project }
                let files = try await engine.call("context.add", params, as: ContextFiles.self).files
                guard self.engine === origin, aiContextOwner == owner, !Task.isCancelled else { throw CancellationError() }
                aiAttachments = files
            }
            catch { throw AppError("Could not attach reference files: \(error)") }
            let copied = Set(urls)
            aiContextURLs.removeAll { copied.contains($0) }
        }
    }

    func removeAIContext(_ id: String) {
        guard canChangeAIContext else { return }
        guard let engine else { updateOfflineAIContext(removing: id); return }
        aiContextImporting = true
        Task {
            defer { if self.engine === engine { aiContextImporting = false } }
            guard await beginBrollMutation(engine) else { return }
            defer { endBrollMutation(engine) }
            do {
                let files = try await engine.call("context.remove", ["id": id], as: ContextFiles.self).files
                guard self.engine === engine else { return }
                aiAttachments = files
            }
            catch { if self.engine === engine { errorMessage = "Could not remove attachment: \(error)" } }
        }
    }

    var canChangeAIContext: Bool { canEditTimeline && !aiContextImporting && !inspectingNewProject && phase != .running }

    nonisolated static let referenceExtensions = ["md", "markdown", "txt", "srt", "json", "png", "jpg", "jpeg"]

    nonisolated static func referenceRejection(_ url: URL) -> String? {
        guard referenceExtensions.contains(url.pathExtension.lowercased()) else {
            return ["mp4", "mov", "m4v", "mkv", "webm"].contains(url.pathExtension.lowercased())
                ? "Video · add as a screencast" : "Unsupported type"
        }
        guard url.isFileURL, let values = try? url.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey, .fileSizeKey]),
              values.isRegularFile == true, values.isSymbolicLink != true, let size = values.fileSize else {
            return "Choose a regular file, not a link"
        }
        let limit = ["png", "jpg", "jpeg"].contains(url.pathExtension.lowercased()) ? 8 : 2
        return size > limit * 1024 * 1024 ? "Over \(limit) MB" : nil
    }

    func addAIContext(_ urls: [URL]) {
        guard canChangeAIContext else {
            errorMessage = "Wait for the current edit or file import to finish, then add these reference files again."
            return
        }
        appendAIContext(urls)
    }

    private func appendAIContext(_ urls: [URL]) {
        var rejected: [String] = []
        var pending = aiContextURLs, known = Set(pending)
        for url in urls.map({ $0.standardizedFileURL }) {
            if let reason = Self.referenceRejection(url) { rejected.append("\(url.lastPathComponent): \(reason)") }
            else if known.insert(url).inserted {
                pending.append(url)
                aiContextSizes[url] = (try? url.resourceValues(forKeys: [.fileSizeKey]))?.fileSize
            }
        }
        aiContextURLs = pending
        if !rejected.isEmpty { errorMessage = rejected.joined(separator: "\n") }
        guard !aiContextURLs.isEmpty else { return }
        guard let engine else { updateOfflineAIContext(); return }
        aiContextImporting = true
        Task {
            defer { if self.engine === engine { aiContextImporting = false } }
            guard await beginBrollMutation(engine) else { return }
            defer { endBrollMutation(engine) }
            do { try await copyAIContext(using: engine) }
            catch { if self.engine === engine { errorMessage = "\(error)" } }
        }
    }

    private func updateOfflineAIContext(removing id: String? = nil) {
        guard let bundle else { return }
        let owner = aiContextOwner
        aiContextImporting = true
        Task {
            guard aiContextOwner == owner, self.engine == nil else { return }
            let engine = engineFactory()
            defer {
                engine.terminate()
                if aiContextOwner == owner { aiContextImporting = false }
            }
            do {
                try engine.start()
                if let id {
                    let files = try await engine.call("context.remove", ["project": bundle.dir.path, "id": id], as: ContextFiles.self).files
                    guard aiContextOwner == owner, self.engine == nil else { return }
                    aiAttachments = files
                } else { try await copyAIContext(using: engine, project: bundle.dir.path) }
            } catch { if aiContextOwner == owner { errorMessage = "Could not update reference files: \(error)" } }
        }
    }

    func dropAIContext(_ providers: [NSItemProvider]) -> Bool {
        let load = { await self.loadDrop(providers, failure: "Could not read every reference in this drop. Nothing was added.") }
        if inspectingNewProject {
            queueNewProjectImport(load: load, accept: appendAIContext)
            return true
        }
        guard canChangeAIContext else {
            errorMessage = "Wait for the current edit or file import to finish, then drop these reference files again."
            return true
        }
        let owner = aiContextOwner
        aiContextImporting = true
        Task {
            guard aiContextOwner == owner else { return }
            var handedOff = false
            defer { if !handedOff, aiContextOwner == owner { aiContextImporting = false } }
            guard let urls = await load() else { return }
            aiContextImporting = false
            handedOff = true
            addAIContext(urls)
        }
        return true
    }

    func removePendingAIContext(_ url: URL) {
        guard canChangeAIContext else { return }
        aiContextURLs.removeAll { $0 == url }
    }

    private func runAIAsync(appending instruction: String = "", feedbackOnly: Bool = false) async {
        guard let engine, !aiBusy, !aiContextImporting, aiEditMode else { return }
        aiBusy = true; aiSummary = ""; errorMessage = nil; progressLog = []; progressTimes = []; aiInspections = []
        aiStartedAt = Date(); sidePanel = .ai
        defer { if self.engine === engine { aiBusy = false } }
        guard await waitForBrollPreparation(engine, includingMutations: true) else { return }
        do {
            try await copyAIContext(using: engine)
            let settings = AppSettings.shared
            guard !settings.aiModel.isEmpty else { throw AppError("Choose an AI model in Settings first.") }
            var params = aiProviderParams()
            params["prompt"] = [aiPrompt, instruction].filter { !$0.isEmpty }.joined(separator: "\n\n")
            params["timeout"] = settings.aiMinutes * 60
            params["allow_reorder"] = aiAllowReorder
            params["allow_repeat"] = aiAllowRepeat
            params["feedback_only"] = feedbackOnly
            let result = try await engine.call("ai.run", params, as: EditResult.self)
            guard self.engine === engine else { return }
            await applyEditResult(result)
            guard self.engine === engine else { return }
            aiSummary = result.ai?.summary ?? "AI edit completed."
        } catch let error as RpcError where error.code == -32004 {
            guard self.engine === engine else { return }
            aiSummary = "Cancelled. The previous timeline is unchanged."
        } catch { if self.engine === engine { reportJobFailure("AI edit failed: \(error)") } }
    }

    func chooseVideoFolder() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.prompt = "Link folder"
        panel.directoryURL = videoFolder?.deletingLastPathComponent()
        if panel.runModal() == .OK, let url = panel.url { linkVideoFolder(url) }
    }

    func linkVideoFolder(_ url: URL?) {
        let target = url?.standardizedFileURL
        if hasProject {
            if graphicsRun?.isActive == true {
                errorMessage = "Finish or close the graphics run before linking another folder."
                return
            }
            if graphicsOperation?.kind == "setup" {
                errorMessage = "Wait for the motion graphics setup to finish before linking another folder."
                return
            }
            do {
                try rememberVideoFolder(target)
                videoFolder = target
                liveGraphics.reset()
                refreshGraphicsState()
                if let target {
                    toast = Toast(kind: .success, title: "Linked to \(target.lastPathComponent)",
                                  detail: "Refresh loads its script and dictionary.")
                }
            } catch { errorMessage = "Could not save the video folder link: \(error)" }
            return
        }
        if let videoFolder, let script = newProjectMedia.script, script.path == VideoFolder(url: videoFolder).scriptURL.path {
            newProjectMedia.remove([script])
        }
        videoFolder = target
        videoFolderNote = ""
        guard let target else { synchronizeNewProjectMedia(); return }
        let folder = VideoFolder(url: target)
        do {
            var notes: [String] = []
            if try folder.script() != nil {
                newProjectMedia.script = folder.scriptURL
                newProjectMedia.pendingScripts = []
                notes.append("script.md loaded")
            } else { notes.append("No script.md in this folder") }
            if let dictionary = try folder.dictionary() {
                commitVocabularyDraft()
                let added = addVocabulary(dictionary).added
                notes.append("\(added) dictionary term\(added == 1 ? "" : "s") added")
            } else { notes.append("No transcription-dictionary.txt in this folder") }
            if projectName.isEmpty { projectName = folder.slug }
            videoFolderNote = notes.joined(separator: " · ")
        } catch { errorMessage = "Could not read the video folder: \(error)" }
        synchronizeNewProjectMedia()
    }

    private var projectScriptText: String? {
        guard let bundle else { return nil }
        let mapping = bundle.dir.appendingPathComponent("section-script.json")
        if let data = try? Data(contentsOf: mapping),
           let text = (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["text"] as? String {
            return text
        }
        return meta?.script == nil ? nil : try? String(contentsOf: bundle.scriptPath, encoding: .utf8)
    }

    var videoFolderScriptRoute: VideoFolderScriptRoute {
        guard awaitsCut else { return .sectionMapping }
        return meta?.script == nil ? .newProjectScript : .projectScript
    }

    func refreshFromVideoFolder() {
        guard phase == .review, canEditTimeline, let url = videoFolder else { return }
        let folder = VideoFolder(url: url)
        guard folder.exists else {
            errorMessage = "Video folder not found: \(url.path). Choose the folder again in the media bin."
            return
        }
        let plan: VideoFolderRefresh
        do {
            plan = VideoFolderRefresh(folderScript: try folder.script(), projectScript: projectScriptText,
                                      folderDictionary: try folder.dictionary(),
                                      projectTerms: Self.vocabularyTerms(vocabularyText))
        } catch { errorMessage = "Could not read the video folder: \(error)"; return }
        guard !plan.isEmpty else {
            toast = Toast(kind: .success, title: "Nothing new in the video folder",
                          detail: plan.missing.isEmpty ? nil : "Not in the folder: \(plan.missing.joined(separator: ", "))")
            return
        }
        let alert = NSAlert()
        alert.messageText = "Refresh from the video folder?"
        alert.informativeText = videoFolderRefreshSummary(plan)
        alert.addButton(withTitle: "Refresh")
        alert.addButton(withTitle: "Cancel")
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        Task { await applyVideoFolderRefresh(plan) }
    }

    func applyVideoFolderRefresh(_ plan: VideoFolderRefresh) async {
        var reload = false
        if let script = plan.script {
            if videoFolderScriptRoute == .newProjectScript {
                do { try adoptProjectScript(script) }
                catch { errorMessage = "Could not save the script: \(error)"; return }
                reload = true
            } else {
                let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
                defer { try? FileManager.default.removeItem(at: dir) }
                let confirmed = dir.appendingPathComponent("script.md")
                do {
                    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
                    try script.write(to: confirmed, atomically: true, encoding: .utf8)
                } catch { errorMessage = "Could not save the script: \(error)"; return }
                guard await replaceProjectScript(confirmed) else { return }
            }
        }
        if !plan.newTerms.isEmpty {
            addVocabulary(plan.newTerms.joined(separator: ", "))
            reload = true
        }
        if reload { run() }
    }

    func adoptProjectScript(_ text: String) throws {
        guard var meta, let bundle else { return }
        try text.write(to: bundle.scriptPath, atomically: true, encoding: .utf8)
        try? FileManager.default.removeItem(at: bundle.dir.appendingPathComponent("section-script.json"))
        meta.script = "script.md"
        try bundle.write(meta)
        self.meta = meta
        scriptURL = bundle.scriptPath
    }

    func videoFolderRefreshSummary(_ plan: VideoFolderRefresh) -> String {
        var paragraphs: [String] = []
        if plan.script != nil {
            switch videoFolderScriptRoute {
            case .projectScript:
                paragraphs.append("script.md changed. It becomes the project script. Sections refresh from it, and the next Plan Coverage and Build cut use it. Screencast clips stay at their current times until you plan again.")
            case .newProjectScript:
                paragraphs.append("script.md is new. It becomes the project script and the project reloads.")
            case .sectionMapping where meta?.script == nil:
                paragraphs.append("script.md is used for planning and motion graphics. Its sections are matched to the narration already in the cut. The cut and the clips stay exactly as they are, and no transcription runs.")
            case .sectionMapping:
                paragraphs.append("script.md changed. Sections are matched to the narration already in this project. The cut and the clips stay at their current times and no transcription runs. Plan Coverage is switched off afterwards, because it plans the original script.")
            }
        }
        if !plan.newTerms.isEmpty {
            let n = plan.newTerms.count
            paragraphs.append("\(n) new dictionary term\(n == 1 ? "" : "s"): \(plan.newTerms.joined(separator: ", ")). Terms already in the project stay. The project reloads so transcription uses the new terms.")
            if !inputURLs.isEmpty || mediaEntries.contains(where: { $0.role == "screencast" }) {
                paragraphs.append("Recordings can be transcribed again, and hosted transcription may cost money. If a saved cue correction no longer matches, the run stops; remove the new terms on the setup screen to go back.")
            }
        }
        paragraphs += plan.missing.map { "\($0) is not in the folder. The project keeps what it has." }
        return paragraphs.joined(separator: "\n\n")
    }

    func rememberVideoFolder(_ url: URL?) throws {
        guard var meta, let bundle, meta.videoFolder != url?.path else { return }
        meta.videoFolder = url?.path
        try bundle.write(meta)
        self.meta = meta
    }

    func rememberVocabulary(_ text: String) throws {
        guard var meta, let bundle, meta.vocabulary ?? "" != text else { return }
        meta.vocabulary = text.isEmpty ? nil : text
        try bundle.write(meta)
        self.meta = meta
    }

    private func rememberInputs(_ inputs: [URL]) throws {
        guard var meta, let bundle, meta.inputs != inputs.map(\.path) else { return }
        meta.inputs = inputs.map(\.path)
        try bundle.write(meta)
        self.meta = meta
    }

    private func runAsync(engine: EngineClient, bundle: ProjectBundle, script: URL?, inputs: [URL],
                          vocabulary: String, aiEdit: Bool, prepareTranscription: Bool, reprocessCard: ChatReprocessCard?) async {
        guard self.engine === engine, !Task.isCancelled else { return }
        defer {
            if self.engine === engine {
                if let reprocessCard { chat.jobsRunning.remove(reprocessCard.messageID) }
                runTask = nil
            }
        }
        func finishCard(_ card: ChatReprocessCard, ok: Bool, text: String) async {
            await recordChatJob(card.chatID, card.messageID, ok ? "done" : "failed", text, engine,
                                reprocessProject: bundle.dir)
        }
        engine.onProgress = { [weak self, weak engine] msg in
            Task { @MainActor in
                guard let self, let engine, self.engine === engine else { return }
                self.note(msg)
            }
        }
        engine.onBrollNotification = { [weak self, weak engine] method, data in
            Task { @MainActor in
                guard let self, let engine, self.engine === engine else { return }
                self.receiveBrollNotification(method, data: data)
            }
        }
        // Read at run start, not launch, so a Settings change applies next run.
        let selected = AppSettings.shared.transcriptionEngine
        let retell = retellRun
        do {
            try engine.start()
            var ini = try await engine.call("initialize",
                                            initializeParams(engine: selected, apiKey: nil),
                                            as: InitInfo.self)
            guard self.engine === engine else { return }
            engine.transcriptionKey = ini.engine.requiresApiKey ? TranscriptionKey(engine: selected) : nil
            guard ini.tools.missing.isEmpty else {
                throw AppError("The app needs \(ini.tools.missing.joined(separator: " and ")). Help ▸ Setup Checklist shows what to do.")
            }
            var openParams: [String: Any] = ["project": bundle.dir.path,
                                             "inputs": inputs.map { $0.path }]
            if let reprocessCard { openParams["expected_revision"] = reprocessCard.revision }
            var initialMedia = (meta?.initialScreencastPaths ?? []).map { ["path": $0, "role": "screencast"] }
            initialMedia += (meta?.initialMotionGraphicsPaths ?? []).map { ["path": $0, "role": "motion_graphics"] }
            if let path = meta?.initialIntroPath { initialMedia.append(["path": path, "role": "intro"]) }
            if !initialMedia.isEmpty { openParams["media"] = initialMedia }
            if let script { openParams["script"] = script.path }   // omitted = engine derives one
            if retell.sent { openParams["retell"] = aiProviderParams() }
            if !vocabulary.isEmpty { openParams["vocabulary"] = vocabulary }
            var fellBack: (sequence: String, error: Error)?
            func fallBackToMain(_ error: Error) -> Bool {
                guard self.engine === engine, fellBack == nil, activeSequenceID != MainSequence.id,
                      ![-32004, -32006].contains((error as? RpcError)?.code ?? 0) else { return false }
                fellBack = (activeSequenceID, error)
                activeSequenceID = MainSequence.id
                engine.setSequence(MainSequence.id)
                return true
            }
            var opened: OpenResult
            do { opened = try await engine.call("project.open", openParams, as: OpenResult.self) }
            catch where fallBackToMain(error) { opened = try await engine.call("project.open", openParams, as: OpenResult.self) }
            guard self.engine === engine else { return }
            openWarnings = opened.warnings                         // surfaced corrupt-file quarantines
            let files = try await engine.call("context.list", as: ContextFiles.self).files
            guard self.engine === engine else { return }
            aiAttachments = files
            try await copyAIContext(using: engine)
            guard self.engine === engine else { return }
            if opened.sourceGeneration == nil || prepareTranscription {
                var keychainError: Error?
                func handOver() async throws {
                    do { while let keyed = try await handOverKey(to: engine) { (ini, keychainError) = (keyed, nil) } }
                    catch let error as APIKeyStoreError { keychainError = error }
                }
                try await handOver()
                guard self.engine === engine else { return }
                if ini.engine.needsModelDownload || ini.engine.needsApiKey {
                    let firstCut = !inputs.isEmpty && meta?.lastRun == nil
                    let work = prepareTranscription || firstCut ? nil
                        : try? await engine.call("lexicon.get", ["engine": selected.identifier], as: LexiconResult.self).transcription
                    guard self.engine === engine else { return }
                    if ini.engine.needsModelDownload, aiEdit || work?.total != 0 {
                        stage = "downloading Whisper model (~1.6 GB, one-time)…"
                        _ = try await engine.call("model.download")
                        guard self.engine === engine else { return }
                    }
                    if ini.engine.needsApiKey, work?.talkingHead != 0 {
                        try await handOver()
                        guard self.engine === engine else { return }
                        if ini.engine.needsApiKey { throw keychainError ?? RpcError(code: -32006, message: ini.engine.message) }
                    }
                }
                if keychainError != nil { engine.transcriptionKey?.owed = UUID() }
            }
            if aiEdit || retell.needsAI {
                _ = try await engine.call("ai.check", aiProviderParams())
                guard self.engine === engine else { return }
            }
            let ownScript = script?.resolvingSymlinksInPath().path == bundle.scriptPath.resolvingSymlinksInPath().path
            // Read before the run, because the file may change during it.
            let pickedScript = try script.flatMap { ownScript ? nil : try Data(contentsOf: $0) }
            let summary: AlignSummary
            do { summary = try await engine.call(aiEdit ? "ai.prepare" : "align", as: AlignSummary.self) }
            catch where fallBackToMain(error) {
                opened = try await engine.call("project.open", openParams, as: OpenResult.self)
                guard self.engine === engine else { return }
                openWarnings = opened.warnings
                summary = try await engine.call(aiEdit ? "ai.prepare" : "align", as: AlignSummary.self)
            }
            guard self.engine === engine else { return }
            try rememberInputs(inputs)
            if let pickedScript { try adoptProjectScript(String(decoding: pickedScript, as: UTF8.self)) }
            else if ownScript, var named = meta, named.script == nil {
                named.script = "script.md"
                try bundle.write(named)
                meta = named
            }
            aiEditMode = opened.sourceGeneration != nil || aiEdit
            try await loadOpenSequence(summary: summary, using: engine)
            guard self.engine === engine else { return }
            await refreshChat()
            guard self.engine === engine else { return }
            stampLastRun(summary)
            if let reprocessCard {
                await finishCard(reprocessCard, ok: true, text: "The project was processed again.")
                guard self.engine === engine else { return }
            }
            phase = .review
            showBuildCutProgress = false
            brollRetryMediaIDs.formUnion(keyFailedMediaIDs)
            if aiEdit { await runAIAsync() }
            guard self.engine === engine else { return }
            scheduleBrollWork()
            await refreshSequences()
            guard self.engine === engine, let fellBack else { return }
            errorMessage = "Opened \(sequenceName(MainSequence.id)) instead of “\(sequenceName(fellBack.sequence))”: \(fellBack.error)"
            saveOpenSequences()
        } catch let e as RpcError where e.code == -32004 {   // cancelled
            guard self.engine === engine else { return }
            if let reprocessCard {
                await finishCard(reprocessCard, ok: false, text: "Cancelled.")
                guard self.engine === engine else { return }
            }
            runTask = nil
            engine.terminate(); self.engine = nil
            stage = "cancelled"; phase = .setup
        } catch {
            guard self.engine === engine else { return }
            if let reprocessCard {
                await finishCard(reprocessCard, ok: false, text: Self.runFailureMessage(error, engine: selected))
                guard self.engine === engine else { return }
            }
            runTask = nil
            engine.terminate()
            self.engine = nil
            applyRunFailure(error, engine: selected)
        }
    }

    func loadOpenSequence(summary: AlignSummary, using engine: EngineClient) async throws {
        let epoch = sequenceEpoch
        forgetSequences()
        let fetched = try await fetchSequence(summary: summary, using: engine, waitForAudio: true)
        guard self.engine === engine, sequenceEpoch == epoch else { return }
        waveforms = [:]
        clearSelection()
        showSequence(fetched.snapshot)
        adoptFetched(fetched)
        if timeline?.tall != nil { Task { await prepareUnpreparedInsets() } }
    }

    func fetchSequence(summary: AlignSummary, using engine: EngineClient, waitForAudio: Bool) async throws -> FetchedSequence {
        @Sendable func attempt<T>(_ problem: String, _ op: () async throws -> T) async -> Result<T, AppError> {
            do { return .success(try await op()) } catch { return .failure(AppError("\(problem): \(error)")) }
        }
        async let timelineReply = ask(engine, "timeline.get", as: Timeline.self)
        async let scriptReply = ask(engine, "script.get", as: ScriptResult.self)
        async let wordsReply = try? ask(engine, "words.get", as: WordsResult.self)
        async let cuesReply = ask(engine, "transcript.get", as: TranscriptCues.self)
        async let originalReply = ask(engine, "transcript.get", ["original": true], as: TranscriptCues.self)
        async let notesReply = attempt("Could not load feedback") { try await self.ask(engine, "feedback.list", as: FeedbackNotes.self).notes }
        async let keepsReply = attempt("Could not load feedback") { try await self.ask(engine, "ai.constraints", as: KeepConstraints.self).constraints }
        async let runsReply = attempt("Could not load AI run history") { try await self.ask(engine, "ai.runs", as: AIRuns.self).runs }
        async let logReply = try? ask(engine, "edits.list", as: EditLog.self)
        async let mediaReply = attempt("Could not load b-roll") { try await self.ask(engine, "media.list", AppSettings.shared.mediaListParams, as: BrollMediaReply.self) }
        async let sectionsReply = attempt("Could not load b-roll") { try await self.ask(engine, "broll.sections", as: BrollSectionsReply.self) }
        async let settingsReply = try? ask(engine, "broll.settings.get", as: BrollSettings.self)
        async let reviewReply = try? ask(engine, "review.get", as: ReviewData.self)
        var tl = try await timelineReply
        guard self.engine === engine else { throw CancellationError() }
        if waitForAudio { tl = try await engine.prepareAudio(tl) }
        let built = try await buildPreviewOffMain(configureGreenScreen(tl), live: liveGraphics.gate, allowMissingAudio: !waitForAudio)
        let item = AVPlayerItem(asset: built.comp)
        item.videoComposition = built.video
        item.audioMix = built.audio
        let player = playerFactory(item)
        player.actionAtItemEnd = .pause
        let sc = try await scriptReply
        let cues = try await cuesReply.cues
        let original = try await originalReply.cues
        let notes = await notesReply, keeps = await keepsReply, runs = await runsReply, media = await mediaReply
        let log = await logReply, settings = await settingsReply, review = await reviewReply, words = await wordsReply
        let sections = try? await sectionsReply.get()
        let feedback = try? (notes: notes.get(), keeps: keeps.get())
        let activeRuns = (try? runs.get()) ?? []
        let snapshot = SequenceSnapshot(
            engine: engine, player: player, timeline: tl, spans: sc.spans, summary: summary,
            autoScript: sc.source == "auto" ? sc.auto : nil, words: words?.words ?? [],
            transcriptCues: cues, originalCues: original,
            feedbackNotes: feedback?.notes ?? [], keepConstraints: feedback?.keeps ?? [],
            aiRuns: activeRuns, aiSummary: activeRuns.first { $0.active }?.summary ?? "",
            editLog: log?.log ?? [], canUndo: log?.canUndo ?? false, canRedo: log?.canRedo ?? false, editRevision: log?.revision ?? 0,
            reviewItems: review?.items ?? [], reviewCounts: review?.counts ?? [:], cutNumbers: review?.cutNumbers ?? "",
            brollSections: sections?.sections ?? [], estimatedSectionRanges: sections?.estimatedRanges ?? [:],
            sectionScriptName: sections?.sectionScriptName, capabilities: sections?.capabilities?.compactMapValues { $0 } ?? [:],
            brollNotes: settings?.notes ?? "", includeTalkingHead: settings?.includeTalkingHead ?? true,
            hideHeadOnZooms: settings?.hideHeadOnZooms ?? false,
            brollSelection: Set(settings?.selectedSectionIds ?? []).intersection(Set((sections?.sections ?? []).map(\.id))),
            brollResult: BrollRunResult.active(log: log?.log ?? [], revision: log?.revision ?? 0),
            sequenceWarnings: summary.warnings ?? [],
            preview: previewState(tl, item: item, built: built, owner: engine))
        func failure<T>(_ result: Result<T, AppError>) -> String? {
            if case .failure(let error) = result { return "\(error)" } else { return nil }
        }
        return FetchedSequence(snapshot: snapshot, media: try? media.get(),
                               problem: failure(await sectionsReply) ?? failure(media) ?? failure(runs) ?? failure(keeps) ?? failure(notes))
    }

    private func ask<T: Decodable>(_ engine: EngineClient, _ method: String, _ params: [String: Any]? = nil, as type: T.Type) async throws -> T {
        guard self.engine === engine else { throw CancellationError() }
        return try await engine.call(method, params, as: type)
    }

    func adoptFetched(_ fetched: FetchedSequence) {
        if let media = fetched.media { adoptMedia(media.media, order: media.mediaOrder) }
        syncBrollMembership()
        if let problem = fetched.problem { errorMessage = problem }
    }

    func captureSequence() -> SequenceSnapshot {
        applyGen += 1
        pausePlayback()
        removeObserver()
        if !soloTrackIDs.isEmpty, let item = trackPreviewItem, let tl = trackPreviewTimeline, let layout = tl.trackLayout {
            item.audioMix = buildTrackAudioMix(layout, timebase: tl.timebase, trackIDs: previewAudioTrackIDs, soloed: [])
        }
        return SequenceSnapshot(
            engine: engine, player: player, timeline: timeline, spans: spans, summary: summary, autoScript: autoScript,
            words: words, transcriptCues: transcriptCues, originalCues: originalCues, feedbackNotes: feedbackNotes,
            keepConstraints: keepConstraints, aiRuns: aiRuns, runReview: runReview, aiSummary: aiSummary, editLog: editLog,
            canUndo: canUndo, canRedo: canRedo, editRevision: editRevision, transcriptRevision: transcriptRevision,
            reviewItems: reviewItems, reviewCounts: reviewCounts, cutNumbers: cutNumbers, brollSections: brollSections,
            estimatedSectionRanges: estimatedSectionRanges, sectionScriptName: sectionScriptName, capabilities: capabilities,
            brollNotes: brollNotes, includeTalkingHead: includeTalkingHead, hideHeadOnZooms: hideHeadOnZooms,
            brollSelection: brollSelection, brollResult: brollResult,
            insetSources: insetSources, sequenceWarnings: sequenceWarnings, playheadS: playheadS,
            preview: SequencePreview(timeline: trackPreviewTimeline, item: trackPreviewItem, owner: trackPreviewOwner,
                                     video: trackPreviewVideo, sources: trackPreviewSources, audioTrackIDs: previewAudioTrackIDs,
                                     captionStyle: trackPreviewCaptionStyle, greenScreen: trackPreviewGreenScreen))
    }

    func showSequence(_ s: SequenceSnapshot) {
        applyGen += 1
        removeObserver()
        if player !== s.player {
            player?.pause()
            isPlaying = false
        }
        player = s.player
        applyPreview(s.preview)
        timeline = s.timeline
        spans = s.spans
        summary = s.summary
        segmentBySpan = s.timeline.map(Self.spanIndex) ?? [:]
        autoScript = s.autoScript
        words = s.words
        transcriptCues = s.transcriptCues
        originalCues = s.originalCues
        feedbackNotes = s.feedbackNotes
        keepConstraints = s.keepConstraints
        aiRuns = s.aiRuns
        runReview = s.runReview
        aiSummary = s.aiSummary
        editLog = s.editLog
        canUndo = s.canUndo
        canRedo = s.canRedo
        editRevision = s.editRevision
        transcriptRevision = s.transcriptRevision
        reviewItems = s.reviewItems
        reviewCounts = s.reviewCounts
        cutNumbers = s.cutNumbers
        assignIfChanged(\.brollSections, s.brollSections)
        assignIfChanged(\.estimatedSectionRanges, s.estimatedSectionRanges)
        assignIfChanged(\.sectionScriptName, s.sectionScriptName)
        assignIfChanged(\.capabilities, s.capabilities)
        brollNotes = s.brollNotes
        includeTalkingHead = s.includeTalkingHead
        hideHeadOnZooms = s.hideHeadOnZooms
        brollSelection = s.brollSelection
        brollResult = s.brollResult
        insetSources = s.insetSources
        sequenceWarnings = s.sequenceWarnings
        playEndS = nil
        pendingSeek = nil
        seekInFlight = false
        previewRebuilding = false
        previewShouldResume = false
        playheadS = s.playheadS
        highlight.wordIdx = nil
        updateActive(at: s.playheadS)
        if let player = s.player {
            addObserver(player)
            requestSeek(s.playheadS)
        }
        liveGraphics.tick(playheadS: s.playheadS)
        if let timeline = s.timeline { fetchWaveforms(timeline) }
        refreshGraphicsState()
    }

    func resetSequenceTransients() {
        pausePlayback()
        feedbackDraft = nil
        landingClips = []
        clearSelection(); soloTrackIDs = []; renamingTrackID = nil; trackRevealID = nil; trackDropTarget = nil
        resetBrollJobs()
        liveGraphics.reset()
    }

    func forgetSequences(except kept: Set<String> = []) {
        for (id, snapshot) in sequenceSnapshots where !kept.contains(id) {
            snapshot.player?.pause()
            sequenceSnapshots[id] = nil
        }
    }

    func prepareShownAudio() {
        guard let engine, let timeline else { return }
        let shown = trackPreviewTimeline ?? timeline
        guard trackPreviewGreenScreen != currentGreenScreen || !hasPreparedAudio(shown) || !Self.sameContent(shown, timeline) else { return }
        let generation = applyGen
        Task { await rebuildPreview(timeline, using: engine, generation: generation) }
    }

    func refreshStaleCaptions() {
        guard trackPreviewCaptionStyle != AppSettings.shortsCaptionStyle() else { return }
        Task { await refreshShortsCaptions() }
    }

    func saveOpenSequences() {
        guard var meta, let bundle else { return }
        meta.openSequences = OpenSequences(tabs: sequenceTabs, active: activeSequenceID)
        do {
            try bundle.write(meta)
            self.meta = meta
        } catch { errorMessage = "Could not save the open tabs: \(error)" }
    }

    var savedOpenSequences: OpenSequences {
        meta?.openSequences ?? OpenSequences(tabs: [MainSequence.id], active: MainSequence.id)
    }

    func cancel() { engine?.cancel() }

    func dismissBuildCutProgress() {
        guard phase != .running else { return }
        if phase == .setup { discardReviewState() }
        showBuildCutProgress = false
    }

    /// Throw away the derived script and re-derive it, then re-align. Removing
    /// script.auto.md is what makes the engine re-derive; a hand-edited one is
    /// otherwise used verbatim, so this discards that edit.
    func regenerateScript() {
        if let blocker = shortsBuildBlocker { errorMessage = blocker; return }
        guard let path = autoScript?.path, mayDropGraphicsRun("process the project again") else { return }
        do {
            try FileManager.default.removeItem(atPath: path)
        } catch CocoaError.fileNoSuchFile {
        } catch {
            errorMessage = "Could not remove the derived script: \(error)"
            return
        }
        autoScript = nil
        run()
    }

    func applyRunFailure(_ error: Error, engine: TranscriptionEngine) {
        if !showBuildCutProgress { discardReviewState() }
        errorMessage = Self.runFailureMessage(error, engine: engine)
        switch (error as? RpcError)?.code {
        case -32006: errorStep = .addKey
        case -32007: errorStep = .replaceKey
        case _ where error is APIKeyStoreError: errorStep = .replaceKey
        default: errorStep = (error as? AppError)?.details.map(ErrorStep.copyDetails)
        }
        stage = "failed"
        progress = -1
        phase = .setup
    }

    /// Clears what a successful run put on screen; deliberately not the bundle,
    /// the script or the takes, which is what makes retry in place possible.
    private func discardReviewState() {
        chooseTimelineTool(.selection)
        forgetSequences()
        resetBrollState()
        removeObserver()
        playEndS = nil
        player?.pause()
        player = nil
        timeline = nil; spans = []; summary = nil; segmentBySpan = [:]; autoScript = nil
        words = []; transcriptCues = []; originalCues = []; highlight.wordIdx = nil
        playheadS = 0; activeSpanId = nil; activeSegId = nil; isPlaying = false
        pendingSeek = nil; seekInFlight = false
        clearSelection(); trackRevealID = nil; trackDropTarget = nil; soloTrackIDs = []; renamingTrackID = nil
        previewRebuilding = false; previewShouldResume = false
        waveforms = [:]
        reviewItems = []; reviewCounts = [:]; cutNumbers = ""; openWarnings = []
        editLog = []; canUndo = false; canRedo = false
        editRevision = 0; transcriptRevision = 0
    }

    private func note(_ msg: String) {
        progressLog.append(msg)
        progressTimes.append(Date())
        if msg.hasPrefix("Inspecting: ") { aiInspections.append(msg) }
        if progressLog.count > 500 { progressLog.removeFirst(progressLog.count - 500) }
        if progressTimes.count > 500 { progressTimes.removeFirst(progressTimes.count - 500) }
        let t = msg.trimmingCharacters(in: .whitespaces)
        if isExporting {                                    // export/render step logs → the modal
            exportPhaseText = Self.phaseText(t)
            if let f = Self.fraction(t) { exportProgress = f }
            return
        }
        if aiBusy { stage = t; return }
        if phase == .review { return }                      // stray review-phase log, no active export
        if t.hasPrefix("[") { stage = t }                   // stage lines: "[3/9] ASR…"
        if let f = Self.fraction(t) { progress = f }
    }

    /// What a run says when the selected engine has no API key; carries nothing
    /// from the Keychain and nothing from the engine's own message.
    nonisolated static func missingKeyMessage(_ engine: TranscriptionEngine) -> String {
        "\(engine.displayName) needs an API key and none is stored. Open Settings ▸ Application ▸ "
        + "API key to add one, or switch to \(TranscriptionEngine.local.displayName)."
    }

    /// server.py's hosted-failure codes. -32004 (cancelled) is deliberately
    /// absent: a cancellation is the user's own doing, not a failure.
    nonisolated static let hostedFailureCodes = [-32006, -32007, -32008, -32009, -32010, -32011]

    /// App-authored advice plus the engine's own detail: only the engine knows
    /// which take or status failed. -32006 is the exception — the app's sentence
    /// already says everything.
    ///
    /// Pure — reads no Keychain, defaults or engine state, so no message here
    /// can carry the key.
    nonisolated static func hostedFailureMessage(code: Int, detail: String,
                                                 engine: TranscriptionEngine) -> String? {
        let name = engine.displayName
        let local = TranscriptionEngine.local.displayName
        let settings = "Settings ▸ Application ▸ API key"
        let head: String
        switch code {
        case -32006:
            return missingKeyMessage(engine)       // no detail: the engine's version says less
        case -32007:
            head = "\(name) rejected the stored API key. Check the key is correct, still active and "
                 + "allowed to use speech-to-text, then replace it in \(settings) — or switch to \(local)."
        case -32008:
            head = "Couldn't reach \(name). Check your internet connection, and any VPN or proxy, "
                 + "then run again — or switch to \(local), which transcribes on this Mac."
        case -32009:
            head = "\(name) is rate limiting this account, or the account is out of credit. Wait a "
                 + "few minutes and run again, or check the account's quota — or switch to \(local)."
        case -32010:
            head = "\(name) failed to transcribe this run. That is a fault on their side, not with "
                 + "your takes — wait a few minutes and run again, or switch to \(local)."
        case -32011:
            head = "\(name) refused one of the takes. Try a shorter take, or re-export it as a plain "
                 + ".mp4 — or switch to \(local), which has no size or format limit."
        default:
            return nil
        }
        let d = detail.trimmingCharacters(in: .whitespacesAndNewlines)
        return d.isEmpty ? head : head + "\n\nThe engine reported: \(d)"
    }

    /// The message a failed run puts on screen. A known hosted-engine code gets
    /// its own wording; anything else (a crashed engine, a missing ffmpeg, a
    /// decode error) falls back to the engine's own plain sentence, which is
    /// still better than the raw Swift error description.
    nonisolated static func runFailureMessage(_ error: Error, engine: TranscriptionEngine) -> String {
        if let rpc = error as? RpcError,
           let m = hostedFailureMessage(code: rpc.code, detail: rpc.message, engine: engine) {
            return m
        }
        return "\(error)"
    }

    /// Parse a leading "[k/N]" stage marker into a 0..1 fraction.
    static func fraction(_ s: String) -> Double? {
        guard s.hasPrefix("["), let close = s.firstIndex(of: "]") else { return nil }
        let parts = s[s.index(after: s.startIndex)..<close].split(separator: "/")
        guard parts.count == 2, let k = Int(parts[0]), let n = Int(parts[1]), n > 0 else { return nil }
        return Double(k) / Double(n)
    }

    /// Drop a leading "[k/N]" marker and trim the pipeline's indent so the modal's
    /// phase line reads as prose ("cut 3 clip(s) from take 2…").
    static func phaseText(_ s: String) -> String {
        var t = Substring(s)
        if t.hasPrefix("["), let close = t.firstIndex(of: "]") {
            t = t[t.index(after: close)...]
        }
        return t.trimmingCharacters(in: .whitespaces)
    }

    // MARK: review

    func buildReview(timeline tl: Timeline, spans: [ScriptSpan], summary: AlignSummary,
                             using engine: EngineClient) async throws {
        applyGen += 1
        let gen = applyGen
        let built = try await buildPreviewOffMain(configureGreenScreen(tl), soloed: soloTrackIDs, live: liveGraphics.gate)
        guard self.engine === engine, gen == applyGen else { return }
        removeObserver()
        let item = AVPlayerItem(asset: built.comp)
        item.videoComposition = built.video
        item.audioMix = built.audio
        rememberTrackPreview(tl, item: item, built: built)
        let player = playerFactory(item)
        player.actionAtItemEnd = .pause
        self.player = player
        previewRebuilding = false
        previewShouldResume = false
        self.timeline = tl
        self.spans = spans
        self.summary = summary
        self.segmentBySpan = Self.spanIndex(tl)
        self.playheadS = 0
        playEndS = nil
        self.pendingSeek = nil; self.seekInFlight = false   // orphaned scrub state would mute tick()
        self.activeSpanId = tl.segments.first?.spanId
        self.activeSegId = tl.segments.first?.segId
        self.waveforms = [:]                 // fresh run: drop any prior take envelopes
        self.clearSelection()
        addObserver(player)
        requestSeek(0)
        liveGraphics.tick(playheadS: 0)
        fetchWaveforms(tl)                    // lazy, non-blocking: the strip renders without them
        refreshGraphicsState()
    }

    /// Fetch each take's audio envelope after the timeline loads (async, so the
    /// waveform lane fills in without blocking the strip). Skips already-fetched
    /// takes, so an alternate that introduces a new take only fetches that one.
    func fetchWaveforms(_ tl: Timeline) {
        guard let engine else { return }
        let ids = Set(tl.trackLayout?.enabledAudioClips.map { $0.assetId } ?? tl.segments.map { $0.assetId }).subtracting(waveforms.keys).filter { tl.assets[$0]?.problem == nil }
        guard !ids.isEmpty else { return }
        Task {
            for id in ids {
                guard self.engine === engine, !Task.isCancelled else { return }
                if let wf = try? await engine.call("waveform.get", ["asset_id": id], as: Waveform.self) {
                    guard self.engine === engine else { return }
                    waveforms[id] = wf
                }
            }
        }
    }

    private func addObserver(_ player: AVPlayer) {
        timeObserver = player.addPeriodicTimeObserver(
            forInterval: CMTime(value: 1, timescale: 30), queue: .main) { [weak self] t in
            let s = CMTimeGetSeconds(t)
            let playing = player.rate != 0
            Task { @MainActor in
                guard let self, self.player === player, self.timeObserver != nil else { return }
                self.tick(seconds: s, playing: playing)
                self.liveGraphics.tick(playheadS: s)
            }
        }
        // The time observer stays silent when playback runs into either end.
        rateObserver = player.observe(\.rate) { [weak self] player, _ in
            Task { @MainActor in
                guard let self, self.player === player, self.rateObserver != nil, player.rate == 0 else { return }
                self.tick(seconds: player.currentTime().seconds, playing: false)
            }
        }
    }

    private func tick(seconds s: Double, playing: Bool) {
        if isPlaying != playing { isPlaying = playing }
        // mid-scrub the player lags the cursor; echoing its stale time into
        // playheadS would yank the playhead away from the pointer
        guard !seekInFlight && pendingSeek == nil else { return }
        if let end = playEndS, playing, s >= end {
            pausePlayback()
            seek(toSeconds: end)
            return
        }
        if playing, abs(s-transport.playheadS) < 0.099 { line.playheadS = s; return }
        playheadS = s
        updateActive(at: s)
    }

    /// @Published fires on every assignment, identical value or not — in the 10Hz
    /// tick and per-mouse-event scrub paths, only publish on a real crossing.
    private func updateActive(at s: Double) {
        let cue = transcriptCues.first { Double($0.startMs) / 1000 <= s && s < Double($0.endMs) / 1000 }?.id
        if activeTranscriptCueId != cue { activeTranscriptCueId = cue }
        let word = wordAt(seconds: s)
        let segId = activeSegment?.segId
        // Between words, hold the sentence or a dragged clip flips it every tick.
        let span = word.flatMap { words[$0].spanId }
            ?? (segId == activeSegId && activeSpanId != nil ? activeSpanId : spanAt(seconds: s))
        if activeSpanId != span { activeSpanId = span }
        if activeSegId != segId { activeSegId = segId }
        if highlight.wordIdx != word { highlight.wordIdx = word }
    }

    func adopt(words new: [OutputWord]) {
        words = new
        highlight.wordIdx = nil
        updateActive(at: playheadS)
    }

    private func wordAt(seconds s: Double) -> Int? {
        let ms = Int((s * 1000).rounded(.down))
        var lo = 0, hi = words.count - 1, found: Int? = nil
        while lo <= hi {
            let mid = (lo + hi) / 2
            if words[mid].startMs > ms { hi = mid - 1 } else { found = mid; lo = mid + 1 }
        }
        guard let i = found, ms < words[i].endMs else { return nil }
        return i
    }

    private func removeObserver() {
        if let o = timeObserver { player?.removeTimeObserver(o); timeObserver = nil }
        rateObserver = nil
    }

    private func spanAt(seconds s: Double) -> Int? {
        guard let tl = timeline else { return nil }
        for seg in tl.segments {
            let start = seg.timelineStart.seconds
            if s >= start && s < start + seg.duration.seconds { return seg.spanId }
        }
        return tl.segments.last?.spanId
    }

    func togglePlay() {
        guard !previewRebuilding, !switchingSequence, let player else { return }
        guard player.rate == 0, !previewShouldResume else { return pausePlayback() }
        playEndS = nil
        startPlaying()
    }

    private func startPlaying() {
        guard let player, let end = player.currentItem?.duration.seconds, end > 0 else { return }
        if player.rate == 0, playEndS == nil, playheadS >= end-0.01 { seek(toSeconds: 0) }
        // A player still at its end pauses again before the seek lands.
        if seekInFlight { previewShouldResume = true; return }
        player.rate = 1
        isPlaying = true
    }

    /// Navigation seek (script list, review items): jump to the clip AND ask the
    /// timeline to scroll it into view. Direct clicks on a clip use seek(toSeconds:)
    /// instead, which never moves the scroll.
    func seek(toSpanId id: Int) {
        guard let seg = segmentBySpan[id] else { return }
        playEndS = nil
        playheadS = seg.timelineStart.seconds
        updateActive(at: playheadS)
        requestSeek(seg.timelineStart.seconds)
        revealGen += 1
    }

    func seek(toSeconds s: Double, reveal: Bool = false, scrubbing: Bool = false) {
        playEndS = nil
        if scrubbing, s == playheadS { return }
        playheadS = s
        updateActive(at: s)
        requestSeek(s, loose: scrubbing && seekInFlight)
        if reveal { revealGen += 1 }
    }

    func repaintPausedFrame() {
        guard !isPlaying else { return }
        if let item = player?.currentItem, let old = item.videoComposition, let video = old.mutableCopy() as? AVVideoComposition {
            item.videoComposition = video
            clipMotionPreview?.repainted(old, as: item.videoComposition)
        }
        requestSeek(playheadS)
    }

    private func adoptGraphicsEngine() {
        liveGraphics.reset()
        graphicsOperation = nil
        graphicsStateTicket = 0
        liveGraphicsJobIDs = []
        guard let engine else { return }
        engine.onGraphicsNotification = { [weak self, weak engine] method, data in
            Task { @MainActor in
                guard let self, let engine, self.engine === engine,
                      let params = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { return }
                switch method {
                case "graphics.state":
                    let ticket = params["ticket"] as? Int ?? 0
                    guard self.graphicsListIsCurrent(params), ticket >= self.graphicsStateTicket else { return }
                    self.graphicsStateNotices += 1
                    self.graphicsStateTicket = ticket
                    self.graphicsStateSkipped = params["skipped"] != nil
                    self.liveGraphics.adopt(state: Self.graphicsState(params))
                case "graphics.preview": self.liveGraphics.previewNotice(params)
                case "graphics.progress", "graphics.operation": self.graphicsOperationNotification(method, params)
                case "graphics.drained": self.graphicsFixesDrained(params)
                default:
                    if method == "graphics.job", let job = GraphicsJob(params["job"]) {
                        if GraphicsJob.finalStates.contains(job.state) { self.liveGraphicsJobIDs.remove(job.jobId) }
                        else { self.liveGraphicsJobIDs.insert(job.jobId) }
                    }
                    self.receiveGraphicsChat(method, params)
                }
            }
        }
    }

    @discardableResult
    func refreshGraphicsState() -> Task<Int?, Never>? {
        guard let engine, videoFolder != nil || timeline?.trackLayout?.clips.contains(where: { $0.policy == "motion_graphics" }) == true else { return nil }
        let notices = graphicsStateNotices, folder = videoFolder
        return Task {
            guard let data = try? await engine.call("graphics.state"), self.engine === engine,
                  let reply = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { return nil }
            if graphicsStateNotices == notices, videoFolder == folder, graphicsListIsCurrent(reply) {
                liveGraphics.adopt(state: Self.graphicsState(reply))
            }
            return reply["ticket"] as? Int
        }
    }

    private func graphicsListIsCurrent(_ params: [String: Any]) -> Bool {
        params["linked"] as? String == videoFolder?.path
    }

    private static func graphicsState(_ params: [String: Any]) -> GraphicsState? {
        guard let state = params["state"], !(state is NSNull), let data = try? JSONSerialization.data(withJSONObject: state) else { return nil }
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try? decoder.decode(GraphicsState.self, from: data)
    }

    private func requestSeek(_ s: Double, loose: Bool = false) {
        pendingSeek = (s, loose)
        pumpSeek()
    }

    private func pumpSeek() {
        guard !seekInFlight, let (s, loose) = pendingSeek, let player else { return }
        pendingSeek = nil
        seekInFlight = true
        let tolerance = loose ? CMTime(seconds: min(abs(s-soughtS), 2), preferredTimescale: 600) : .zero
        soughtS = s
        seekTicket += 1
        let ticket = seekTicket
        player.seek(to: pictureTime(s),
                    toleranceBefore: tolerance, toleranceAfter: tolerance) { [weak self] _ in
            Task { @MainActor in
                guard let self, self.player === player, self.seekTicket == ticket else { return }
                self.seekInFlight = false
                if loose, self.pendingSeek == nil { self.pendingSeek = (s, false) }
                self.pumpSeek()
                if !self.seekInFlight, !self.previewRebuilding, self.previewShouldResume {
                    self.previewShouldResume = false
                    player.play()
                }
            }
        }
    }

    // MARK: editing (Phase 5) — each gesture is one named op; the engine re-applies
    // the whole log and returns the post-edit timeline, which we rebuild live.

    /// The clip currently under the playhead (a span may have >1 after a split).
    var activeSegment: Segment? {
        guard let tl = timeline else { return nil }
        for s in tl.segments {
            let start = s.timelineStart.seconds
            if playheadS >= start && playheadS < start + s.duration.seconds { return s }
        }
        return tl.segments.last
    }

    func adjust(_ segId: String, edge: String, deltaMs: Int) {
        if let clip = selectedTrackClip, clip.originKind == "segment", clip.originId == segId, edge != "slip" {
            trimTrackClip(clip, edge: edge, deltaSeconds: Double(deltaMs)/1000)
            return
        }
        applyOp(["kind": "adjust", "seg_id": segId, "edge": edge, "delta_ms": deltaMs])
    }
    private func segmentEdit(_ op: [String: Any]) -> [String: Any] {
        ["kind": "group", "footprint": true, "ops": [op]]
    }

    func restorePause(_ segId: String, edge: String) {
        applyOp(segmentEdit(["kind": "restore_pause", "seg_id": segId, "edge": edge, "ms": 240]))
    }
    func splitAtPlayhead() {
        guard selectedTrackGap == nil, selectedClipCount <= 1 else { return }
        if let timeline, timeline.trackLayout != nil {
            if let clip = selectedTrackClip ?? playingTrackClip {
                razor(clip, at: Int((playheadS*Double(timeline.timebase)).rounded()), allTracks: false)
            }
            return
        }
        if let clip = selectedOverlay { splitOverlay(clip, at: playheadS); return }
        guard !brollOverlayLaneActive else { return }
        guard let seg = activeSegment else { return }
        let srcAt = seg.sourceIn.seconds + (playheadS - seg.timelineStart.seconds)
        applyOp(["kind": "split", "seg_id": seg.segId, "at_s": srcAt])
    }
    /// Slip a clip's source window by a delta (body-drag): one adjust op, edge "slip".
    func slip(_ segId: String, deltaMs: Int) {
        applyOp(["kind": "adjust", "seg_id": segId, "edge": "slip", "delta_ms": deltaMs])
    }
    func mergeActiveWithNext() {
        guard selectedTrackGap == nil, selectedClipCount <= 1 else { return }
        if let clip = selectedTrackClip, clip.kind == "audio" || clip.originKind == "placed" {
            errorMessage = "Select adjacent source video clips to merge."
            return
        }
        if let clip = selectedOverlay { mergeOverlay(clip); return }
        guard !brollOverlayLaneActive else { return }
        guard let seg = selectedSegment ?? activeSegment else { return }
        applyOp(segmentEdit(["kind": "merge", "seg_id": seg.segId]))
    }
    func chooseAlternate(spanId: Int, _ alt: Alternate) {
        applyOp(segmentEdit(["kind": "alternate", "span_id": spanId, "asset_id": alt.assetId,
                 "spoken_lo": alt.spokenLo, "spoken_hi": alt.spokenHi]))
    }
    func setMark(spanId: Int, _ mark: String) {
        applyOp(["kind": "mark", "span_id": spanId, "mark": mark])
    }
    /// Speech marks target the span (survives reprocess); External Clips have no
    /// span, so their marks target the seg_id.
    func setMark(_ seg: Segment, _ mark: String) {
        if !seg.isExternal, let sid = seg.spanId { setMark(spanId: sid, mark) }
        else { applyOp(["kind": "mark", "seg_id": seg.segId, "mark": mark]) }
    }

    /// Drop of external media on the timeline: one insert per file in the order
    /// the pasteboard delivered them (the user's Finder selection order — a
    /// filename sort here silently reordered deliberate drops), each anchored to
    /// the previous insert's returned seg_id so replay preserves the order. A
    /// rejected file stops the chain (anchoring the rest to the old boundary
    /// would scramble the order). Batches chain behind the previous batch's
    /// task: two rapid drops must not interleave their per-file awaits.
    private var dropChain: Task<Void, Never>?
    private var dropGen = 0
    func insertExternalClips(_ urls: [URL], after anchor: String) {
        guard let engine, !urls.isEmpty else { return }
        dropGen += 1
        let gen = dropGen
        dropChain = Task { [prev = dropChain] in
            await prev?.value
            var after = anchor
            for url in urls {
                let op: [String: Any] = ["kind": "insert", "path": url.path, "after_seg_id": after]
                guard let r = await sendEdit(op, on: engine), let sid = r.segId else { break }
                after = sid
            }
            if gen == dropGen { dropChain = nil }   // last batch done: drop the retained Task
        }
    }

    func undo() {
        guard canUndo, !aiBusy, !fillOrMapBusy, !coveragePlanning, !switchingSequence else { return }
        moveHistory("edits.undo")
    }

    func redo() {
        guard canRedo, !aiBusy, !fillOrMapBusy, !coveragePlanning, !switchingSequence else { return }
        moveHistory("edits.redo")
    }

    private func moveHistory(_ method: String) {
        let sequence = activeSequenceID
        guard let engine else { return }
        queueEdit(on: engine, expectedRevision: editRevision, basis: .history) { revision in
            guard await self.beginBrollMutation(engine, duringPreparation: true) else { return nil }
            defer { self.endBrollMutation(engine) }
            var params: [String: Any] = ["sequence": sequence]
            if let revision { params["expected_revision"] = revision }
            do {
                let result = try await engine.call(method, params, as: EditResult.self)
                guard self.engine === engine else { return nil }
                await self.applyEditResult(result)
                guard self.engine === engine else { return nil }
                self.adoptPlanFiles(result.planFiles, result.planFilesWarning)
                return result
            } catch {
                if (error as? RpcError)?.code != Self.wrongSequence { self.showError("history change failed: \(error)", from: engine) }
                return nil
            }
        }
    }

    enum QueuedEditBasis { case latest, history, saved }

    private var editQueue: (tail: Task<Set<Int>?, Never>, engine: EngineClient, epoch: Int, generation: Int)?
    private var editQueueGeneration = 0

    @discardableResult
    func queueEdit(on engine: EngineClient, expectedRevision: Int?, basis: QueuedEditBasis,
                   _ send: @escaping @MainActor (Int?) async -> EditResult?) -> Task<Set<Int>?, Never> {
        let epoch = sequenceEpoch, seed: Set<Int> = [editRevision]
        let previous = editQueue.flatMap { $0.engine === engine && $0.epoch == epoch ? $0.tail : nil }
        editQueueGeneration += 1
        let generation = editQueueGeneration
        let link = Task { () -> Set<Int>? in
            defer { if editQueue?.generation == generation { editQueue = nil } }
            var known = seed
            if let previous {
                guard let replied = await previous.value else { return nil }
                known = replied
            }
            guard self.engine === engine, sequenceEpoch == epoch else { return nil }
            let expected = expectedRevision.map { revision -> Int in
                switch basis {
                case .history: known.max() ?? revision
                case .latest: known.contains(revision) ? known.max() ?? revision : revision
                case .saved: revision
                }
            }
            guard let result = await send(expected) else { return nil }
            return basis == .latest ? known.union([result.revision]) : [result.revision]
        }
        editQueue = (link, engine, epoch, generation)
        return link
    }

    private func applyOp(_ op: [String: Any]) {
        guard engine != nil else { return }
        Task { await sendEdit(op) }
    }

    private func sendEdits(_ ops: [[String: Any]], expectedRevision: Int? = nil) {
        guard let engine else { return }
        Task {
            var revision = expectedRevision
            for op in ops {
                guard let result = await sendEdit(op, on: engine, expectedRevision: revision) else { break }
                if revision != nil { revision = result.revision }
            }
        }
    }

    @discardableResult
    func sendEdit(_ op: [String: Any], on owner: EngineClient? = nil, expectedRevision: Int? = nil) async -> EditResult? {
        let sequence = activeSequenceID
        guard !Task.isCancelled, let engine, owner == nil || owner === engine, !aiBusy, !fillOrMapBusy, !coveragePlanning, !switchingSequence else { return nil }
        guard await beginBrollMutation(engine, duringPreparation: true) else { return nil }
        defer { endBrollMutation(engine) }
        var payload = op; payload.removeValue(forKey: "id")     // engine assigns the id
        do {
            var params: [String: Any] = ["op": payload, "sequence": sequence]
            if let expectedRevision { params["expected_revision"] = expectedRevision }
            let r = try await engine.call("edits.apply", params, as: EditResult.self)
            guard self.engine === engine else { return nil }
            await applyEditResult(r)
            guard self.engine === engine else { return nil }
            return r
        } catch {
            if self.engine === engine, (error as? RpcError)?.code != Self.wrongSequence { errorMessage = "Edit not applied: \(error)" }
            return nil
        }
    }

    /// Incremental live rebuild, in two stages so the UI never waits on
    /// AVFoundation: the post-edit timeline publishes the moment the engine
    /// answers (strip, edit log and selection update in the next frame), then the
    /// composition rebuilds off the main thread and swaps the player item when
    /// ready. The generation guard drops a stale rebuild when a newer edit
    /// finished first — the server's latest response carries the full op log, so
    /// the newest timeline is always complete truth.
    private var previewShouldResume = false
    private(set) var playEndS: Double?
    private var applyGen = 0
    private var trackPreviewTimeline: Timeline?
    private weak var trackPreviewItem: AVPlayerItem?
    private weak var trackPreviewOwner: EngineClient?
    private var trackPreviewVideo: AVVideoComposition?
    private var previewAudioTrackIDs: [String: CMPersistentTrackID] = [:]
    private var trackPreviewSources: [AVURLAsset] = []
    private var trackPreviewCaptionStyle: ShortsCaptionStyle?
    private var trackPreviewGreenScreen: GreenScreenConfiguration?
    private var previewAudioPreparation: (engine: EngineClient, generation: Int, task: Task<Timeline, Error>)?

    private func rememberTrackPreview(_ tl: Timeline, item: AVPlayerItem, built: BuiltPreview) {
        applyPreview(previewState(tl, item: item, built: built, owner: engine))
    }

    private func applyPreview(_ preview: SequencePreview) {
        trackPreviewTimeline = preview.timeline
        trackPreviewItem = preview.item
        trackPreviewOwner = preview.owner
        trackPreviewVideo = preview.video
        trackPreviewSources = preview.sources
        previewAudioTrackIDs = preview.audioTrackIDs
        trackPreviewCaptionStyle = preview.captionStyle
        trackPreviewGreenScreen = preview.greenScreen
    }

    private func previewState(_ tl: Timeline, item: AVPlayerItem, built: BuiltPreview, owner: EngineClient?) -> SequencePreview {
        let tracks = tl.trackLayout?.tracks.filter { track in
            track.kind == "audio" && tl.trackLayout?.clips.contains(where: { $0.trackId == track.id }) == true
        } ?? []
        let ids = Dictionary(uniqueKeysWithValues: zip(tracks, item.audioMix?.inputParameters ?? []).map { ($0.id, $1.trackID) })
        let video = item.videoComposition
        if let layout = tl.trackLayout {
            item.audioMix = buildTrackAudioMix(layout, timebase: tl.timebase, trackIDs: ids, soloed: soloTrackIDs)
        }
        return SequencePreview(timeline: tl, item: item, owner: owner, video: video, sources: built.sources, audioTrackIDs: ids,
                               captionStyle: built.captionStyle, greenScreen: built.greenScreen)
    }

    private func replaceTrackMix(_ tl: Timeline) -> Bool {
        guard !previewRebuilding, trackPreviewGreenScreen == currentGreenScreen, let item = player?.currentItem, item === trackPreviewItem,
              let previous = trackPreviewTimeline, let old = previous.trackLayout, let layout = tl.trackLayout,
              old.clips == layout.clips, old.version == layout.version, old.tracks.count == layout.tracks.count,
              zip(old.tracks, layout.tracks).allSatisfy({ before, after in
                  before.id == after.id && before.kind == after.kind && before.visible == after.visible &&
                  (before.kind != "audio" || before.preparedGainDb == after.preparedGainDb)
              }), previous.timebase == tl.timebase, previous.totalSeconds == tl.totalSeconds,
              previous.sequenceFormat.width == tl.sequenceFormat.width, previous.sequenceFormat.height == tl.sequenceFormat.height,
              previous.sequenceFormat.fps == tl.sequenceFormat.fps, previous.insets == tl.insets, previous.insetCrops == tl.insetCrops,
              previous.tall == tl.tall, previous.captions == tl.captions, layout.clips.allSatisfy({ previous.assets[$0.assetId]?.path == tl.assets[$0.assetId]?.path && previous.assets[$0.assetId]?.problem == tl.assets[$0.assetId]?.problem }) else { return false }
        item.audioMix = buildTrackAudioMix(layout, timebase: tl.timebase, trackIDs: previewAudioTrackIDs, soloed: soloTrackIDs)
        trackPreviewTimeline = tl
        trackPreviewTimeline?.audioPaths = tl.audioPaths ?? previous.audioPaths
        return true
    }

    private func replaceTrackMotion(_ tl: Timeline) -> Bool {
        guard !previewRebuilding, trackPreviewGreenScreen == currentGreenScreen, let engine, trackPreviewOwner === engine,
              let item = player?.currentItem, item === trackPreviewItem, let video = trackPreviewVideo,
              let previous = trackPreviewTimeline, let old = previous.trackLayout, let layout = tl.trackLayout,
              old.version == layout.version, old.tracks == layout.tracks, old.clips.count == layout.clips.count,
              previous.assets == tl.assets, previous.timebase == tl.timebase, previous.sequenceFormat == tl.sequenceFormat,
              previous.segments == tl.segments, previous.overlays == tl.overlays, previous.totalSeconds == tl.totalSeconds,
              previous.insets == tl.insets, previous.insetCrops == tl.insetCrops, previous.tall == tl.tall,
              previous.captions == tl.captions, tl.audioPaths == nil || tl.audioPaths == previous.audioPaths else { return false }
        var changed: (before: TrackClip, after: TrackClip)?
        for (before, after) in zip(old.clips, layout.clips) {
            var matching = before
            matching.motion = after.motion
            guard matching == after else { return false }
            if before.motion != after.motion {
                guard changed == nil, before.kind == "video" else { return false }
                changed = (before, after)
            }
        }
        guard let changed, !trackPreviewSources.isEmpty,
              trackPreviewSources.allSatisfy({ FileManager.default.isReadableFile(atPath: $0.url.path)
                  && PreviewAssetCache.shared.asset($0.url.path) === $0 }),
              let updated = replacingClipMotion(in: video, clip: changed.before, layout: old,
                                                timebase: tl.timebase, motion: changed.after.motion) else { return false }
        item.videoComposition = updated
        trackPreviewVideo = item.videoComposition
        var remembered = tl
        remembered.audioPaths = tl.audioPaths ?? previous.audioPaths
        trackPreviewTimeline = remembered
        lastRebuildMs = nil
        if player?.rate == 0 { requestSeek(min(playheadS, tl.totalSeconds)) }
        return true
    }

    private func adoptPushedTimelines() {
        guard let engine else { return }
        engine.onTimelineChanged = { [weak self, weak engine] data in
            Task { @MainActor in
                guard let self, let engine, self.engine === engine else { return }
                do { await self.applyEditResult(try EngineClient.decoder().decode(EditResult.self, from: data)) }
                catch {
                    NSLog("%@", "timeline.changed could not be read: \(error)")
                    self.errorMessage = "The timeline changed but could not be shown. Open the project again."
                }
            }
        }
    }

    func applyEditResult(_ r: EditResult) async {
        guard (r.sequence ?? MainSequence.id) == activeSequenceID else { return }
        let epoch = sequenceEpoch
        if let replyWords = r.words, let cues = r.cues, r.revision >= transcriptRevision {
            words = replyWords; transcriptCues = cues; transcriptRevision = r.revision
        }
        guard r.revision >= editRevision else { return }
        let previewOnly = replaceTrackMix(r.timeline) || replaceTrackMotion(r.timeline)
        if !previewOnly {
            previewShouldResume = previewShouldResume || (player?.rate ?? 0) != 0
            player?.pause()
            previewRebuilding = true
        }
        editRevision = r.revision
        applyGen += 1
        let gen = applyGen
        // standard NLE ripple behavior: the playhead holds its absolute time
        // across an edit (clamped to the new total), so it never jumps on
        // screen — content shifts underneath it instead
        let newS = min(playheadS, r.timeline.totalSeconds)
        let resized = timeline.map { $0.sequenceFormat != r.timeline.sequenceFormat } ?? false
        timeline = r.timeline
        if resized { Task { await refreshSequences() } }
        if let gap = selectedTrackGap, trackGap(on: gap.trackId, at: gap.startFrame) != gap { clearSelection() }
        let replyClips = r.timeline.trackLayout?.clips ?? []
        landingClips.removeAll { clip in
            !replyClips.contains { $0.id == clip.id } && replyClips.contains { $0.assetId == clip.assetId && $0.trackId == clip.trackId && $0.startFrame == clip.startFrame }
        }
        segmentBySpan = Self.spanIndex(r.timeline)
        editLog = r.log
        adoptBroll(r)
        canUndo = r.canUndo; canRedo = r.canRedo
        playheadS = newS
        updateActive(at: newS)
        if previewOnly { liveGraphics.tick(playheadS: newS) }
        if toast?.kind != .error || toast?.sticky != true { errorMessage = nil }
        let owner = engine
        fetchWaveforms(r.timeline)          // an alternate may pull in a new take
        Task { await fetchReview() }        // orphans / markers may have changed
        if let owner, !previewOnly { await rebuildPreview(r.timeline, using: owner, generation: gen) }
        guard engine === owner, sequenceEpoch == epoch else { return }
        if let owner, !brollSettingsUnsaved, timeline?.includeTalkingHead != includeTalkingHead { await reloadInsetTimeline(using: owner) }
        guard engine === owner, sequenceEpoch == epoch else { return }
        Task { await prepareUnpreparedInsets() }
        await refreshFeedback()
        guard engine === owner, sequenceEpoch == epoch else { return }
        await refreshAIRuns()
        guard engine === owner, sequenceEpoch == epoch else { return }
        let script = try? await owner?.call("script.get", as: ScriptResult.self)
        guard engine === owner, sequenceEpoch == epoch else { return }
        if let script { spans = script.spans }
    }

    func applyInsetTimeline(_ tl: Timeline) async {
        if replaceTrackMix(tl) {
            timeline = tl
            segmentBySpan = Self.spanIndex(tl)
            return
        }
        guard let engine else { return }
        applyGen += 1
        timeline = tl
        segmentBySpan = Self.spanIndex(tl)
        await rebuildPreview(tl, using: engine, generation: applyGen)
    }

    func applyBrollPreview(_ preview: Timeline) async {
        guard brollBusy, !brollFillCancelled, let base = brollPreviewBase else { return }
        var preview = preview
        preview.audioPaths = base.audioPaths
        await applyCachedTimeline(preview)
    }

    func refreshShortsCaptions() async {
        guard phase != .running, !switchingSequence, !previewRebuilding, let shown = trackPreviewTimeline, shown.tall != nil, shown.captions != nil,
              let item = player?.currentItem, item === trackPreviewItem else { return }
        await applyCachedTimeline(shown)
    }

    func applyCachedTimeline(_ preview: Timeline) async {
        guard let engine else { return }
        applyGen += 1
        let generation = applyGen
        do {
            let built = try await buildPreviewOffMain(configureGreenScreen(preview), soloed: soloTrackIDs, live: liveGraphics.gate)
            guard self.engine === engine, generation == applyGen else { return }
            let playing = isPlaying
            let item = AVPlayerItem(asset: built.comp)
            item.videoComposition = built.video
            item.audioMix = built.audio
            rememberTrackPreview(preview, item: item, built: built)
            player?.replaceCurrentItem(with: item)
            timeline = preview
            requestSeek(min(playheadS, preview.totalSeconds))
            liveGraphics.tick(playheadS: playheadS)
            if playing { player?.play() }
        } catch {
            if self.engine === engine, generation == applyGen {
                errorMessage = "Could not preview finished sections: \(error.localizedDescription)"
            }
        }
    }

    func hasPreparedAudio(_ timeline: Timeline) -> Bool {
        guard let layout = timeline.trackLayout else {
            return timeline.segments.allSatisfy { timeline.audioPaths?[$0.assetId]?[$0.kind] != nil }
        }
        let tracks = Dictionary(uniqueKeysWithValues: layout.tracks.map { ($0.id, $0) })
        return layout.enabledAudioClips.allSatisfy { clip in
            timeline.assets[clip.assetId]?.problem != nil || timeline.audioPaths?[clip.assetId]?[tracks[clip.trackId]?.audioKey(clip) ?? clip.audioPolicy] != nil
        }
    }

    private func rebuildPreview(_ timeline: Timeline, using engine: EngineClient, generation: Int, retrying: Bool = false) async {
        guard self.engine === engine, generation == applyGen else { return }
        previewShouldResume = previewShouldResume || (player?.rate ?? 0) != 0
        player?.pause()
        previewRebuilding = true
        do {
            let t0 = DispatchTime.now()
            let prepared: Timeline
            if hasPreparedAudio(timeline) {
                prepared = timeline
            } else {
                if let previous = previewAudioPreparation, previous.engine === engine { _ = await previous.task.result }
                guard self.engine === engine, generation == applyGen else { return }
                let task = Task {
                    guard self.engine === engine, generation == applyGen, !Task.isCancelled else { throw CancellationError() }
                    return try await engine.prepareAudio(timeline)
                }
                previewAudioPreparation = (engine, generation, task)
                defer {
                    if previewAudioPreparation?.engine === engine, previewAudioPreparation?.generation == generation {
                        previewAudioPreparation = nil
                    }
                }
                prepared = try await task.value
            }
            guard self.engine === engine, generation == applyGen else { return }
            let built = try await buildPreviewOffMain(configureGreenScreen(prepared), soloed: soloTrackIDs, live: liveGraphics.gate)
            guard self.engine === engine, generation == applyGen else { return }
            lastRebuildMs = Double(DispatchTime.now().uptimeNanoseconds - t0.uptimeNanoseconds) / 1e6
            let item = AVPlayerItem(asset: built.comp)
            item.videoComposition = built.video
            item.audioMix = built.audio
            rememberTrackPreview(prepared, item: item, built: built)
            player?.replaceCurrentItem(with: item)
            requestSeek(min(playheadS, timeline.totalSeconds))
            liveGraphics.tick(playheadS: playheadS)
            previewRebuilding = false
            if previewShouldResume { player?.play(); previewShouldResume = false }
        } catch {
            guard self.engine === engine, generation == applyGen else { return }
            previewRebuilding = false
            if (error as? RpcError)?.code == -32004, !retrying {
                await rebuildPreview(timeline, using: engine, generation: generation, retrying: true)
                return
            }
            previewShouldResume = false
            if (error as? RpcError)?.code != -32004 { errorMessage = "preview rebuild failed: \(error)" }
        }
    }

    func selectOnly(_ seg: Segment) {
        brollOverlayLaneActive = false
        let ids = Set(timeline?.trackLayout?.clips.filter { $0.kind == "video" && $0.originKind == "segment" && $0.originId == seg.segId }.map(\.id) ?? ["segment:"+seg.segId])
        setClipSelection(ids)
        revealClipPanel()
    }

    func toggleSelect(_ seg: Segment) {
        if let clip = timeline?.trackLayout?.clips.first(where: { $0.kind == "video" && $0.originKind == "segment" && $0.originId == seg.segId }) {
            selectTrackClip(clip, extending: true)
        } else {
            let id = "segment:"+seg.segId
            setClipSelection(selectedClipIDs.symmetricDifference([id]), primary: id)
        }
    }

    func clearSelection() {
        cancelTimelineGesture()
        timelineSelection = .clips(ClipSelection())
        brollOverlayLaneActive = false
    }

    func selectClipAtPlayhead() {
        if timeline?.trackLayout != nil {
            if let clip = playingTrackClip { selectTrackClip(clip) } else { clearSelection() }
        } else if brollOverlayLaneActive || !brollOverlaySelection.isEmpty {
            if let clip = playingOverlay { selectOverlay(clip) } else { clearSelection(); brollOverlayLaneActive = true }
        } else if let seg = activeSegment {
            selectOnly(seg)
            activeSpanId = seg.spanId
        }
    }

    func deleteSelected() {
        guard canEditTimeline else { return }
        if let gap = selectedTrackGap {
            guard trackGap(on: gap.trackId, at: gap.startFrame) == gap else { return }
            editTracks(["action": "close_gap", "track_id": gap.trackId, "start_frame": gap.startFrame, "end_frame": gap.endFrame]) { _ in
                self.clearSelection()
                self.toast = Toast(kind: .success, title: "Gap removed", offersUndo: true)
            }
        } else if timeline?.trackLayout != nil, !selectedClipIDs.isEmpty {
            editTracks(["action": "delete_clips", "clip_ids": selectedClipIDs.sorted()], expectedRevision: editRevision)
        } else if !brollOverlaySelection.isEmpty {
            sendEdits(brollOverlaySelection.sorted().map { ["kind": "overlay_delete", "clip_id": $0] })
        } else if !selection.isEmpty {
            sendEdits(selection.sorted().map { ["kind": "delete", "seg_id": $0] })
        }
    }

    /// Accept a pacing suggestion: drop every clip of the span (undoable edit op).
    func dropSpan(_ spanId: Int) {
        Task { _ = await sendEdit(["kind": "drop_span", "span_id": spanId]) }
    }

    func putBack(_ item: ReviewItem) {
        Task { _ = await sendEdit(["kind": "put_back", "key": item.key]) }
    }

    /// Speech clips: one `mark` op per selected sentence (deduped by span).
    /// External Clips: one seg_id-targeted mark each (they have no span).
    func markAllSelected(_ mark: String) {
        guard let tl = timeline else { return }
        let selected = tl.segments.filter { selection.contains($0.segId) }
        let spanIds = Set(selected.compactMap { $0.isExternal ? nil : $0.spanId })
        let extIds = selected.filter { $0.isExternal }.map { $0.segId }
        sendEdits(spanIds.map { ["kind": "mark", "span_id": $0, "mark": mark] }
                  + extIds.map { ["kind": "mark", "seg_id": $0, "mark": mark] })
    }

    /// Fold adjacent same-take selected clips left-to-right with `merge` ops. Each
    /// merge rebuilds the timeline, so we rescan for the next foldable pair; a pair
    /// the engine rejects is skipped (note surfaced) and the rest still apply.
    func mergeSelectedRun() {
        guard let engine else { return }
        Task {
            var skip: Set<String> = []
            for _ in 0..<200 {                                 // bounded: each fold removes a clip
                guard self.engine === engine, let segs = timeline?.segments else { break }
                var leftId: String?
                for i in 0..<max(0, segs.count - 1) {
                    let a = segs[i], b = segs[i + 1]
                    if selection.contains(a.segId), selection.contains(b.segId),
                       a.assetId == b.assetId, !skip.contains(a.segId) { leftId = a.segId; break }
                }
                guard let leftId else { break }
                if await sendEdit(segmentEdit(["kind": "merge", "seg_id": leftId]), on: engine) == nil {
                    skip.insert(leftId)                        // rejected pair: skip it, keep folding the rest
                }
            }
        }
    }

    // MARK: review queue (Phase 7) — the "never silently wrong" promise, navigable.

    func fetchReview() async {
        guard let engine else { return }
        let epoch = sequenceEpoch
        if let r = try? await engine.call("review.get", as: ReviewData.self) {
            guard self.engine === engine, sequenceEpoch == epoch else { return }
            reviewItems = r.items
            reviewCounts = r.counts
            cutNumbers = r.cutNumbers ?? ""
        }
    }

    func markReviewed(_ item: ReviewItem, _ reviewed: Bool) {
        let sequence = activeSequenceID
        guard let engine else { return }
        Task {
            _ = try? await engine.call("review.mark", ["key": item.key, "reviewed": reviewed, "sequence": sequence])
            await fetchReview()
        }
    }

    func seek(to item: ReviewItem) {
        if let s = item.atS { seek(toSeconds: s) }
        else if let sid = item.spanId, segmentBySpan[sid] != nil { seek(toSpanId: sid) }
        else { hear(item) }
    }

    static let lexiconBusy = "Wait for the current work to finish before saving the lexicon."

    var canSaveLexicon: Bool {
        engine != nil && !aiBusy && !fillOrMapBusy && !coveragePlanning && !isExporting
            && !aiContextImporting && !importingDictionary && mediaSwitchPending.isEmpty && chat.turn == nil
    }

    func loadLexicon(vocabulary: [String]? = nil, debounce: Bool = true) async throws -> LexiconResult {
        guard let engine else { throw AppError("Open a project before editing its lexicon") }
        var params: [String: Any] = ["engine": AppSettings.shared.transcriptionEngine.identifier]
        if let vocabulary {
            if debounce { try await Task.sleep(nanoseconds: 300_000_000) }
            params["vocabulary"] = vocabulary.joined(separator: ", ")
        }
        let result = try await engine.call("lexicon.get", params, as: LexiconResult.self)
        guard self.engine === engine else { throw AppError("The project changed. Open its lexicon again.") }
        return result
    }

    func adoptLexiconChange(vocabulary: String) {
        vocabularyText = vocabulary
        if let bundle, let fresh = try? bundle.read() { meta = fresh }
    }

    func saveLexicon(_ draft: LexiconDraft, reprocess: Bool, expectedTranscription: LexiconTranscription?,
                     reprocessCard: ChatReprocessCard? = nil) async -> Bool {
        guard canSaveLexicon, let engine else { errorMessage = Self.lexiconBusy; return false }
        guard draft.validation == nil else { errorMessage = draft.validation; return false }
        guard await beginBrollMutation(engine) else { return false }
        defer { endBrollMutation(engine) }
        do {
            var prepareTranscription = false
            if reprocess {
                let preview = try await loadLexicon(vocabulary: draft.vocabulary, debounce: false)
                guard let cost = preview.transcription else { throw AppError(preview.transcriptionError ?? "Could not check transcription cost") }
                guard cost == expectedTranscription else {
                    throw AppError("Transcription work changed. Use Save only, then reopen Lexicon to check the new cost before running.")
                }
                prepareTranscription = cost.total > 0
            }
            var params: [String: Any] = ["lexicon": draft.lexicon, "vocabulary": draft.vocabulary.joined(separator: ", ")]
            if let baseHash = draft.baseHash { params["base_hash"] = baseHash }
            _ = try await engine.call("lexicon.save", params)
            guard self.engine === engine else { return false }
            vocabularyText = draft.vocabulary.joined(separator: ", ")
            if let bundle { meta = try bundle.read() }
            errorMessage = nil
            if reprocess {
                let started = run(prepareTranscription: prepareTranscription, reprocessCard: reprocessCard)
                if reprocessCard != nil { return started }
            }
            return true
        } catch { showError("Could not save the lexicon: \(error)", from: engine); return false }
    }

    // MARK: transport (Phase 7 keyboard shortcuts) — J/K/L + frame nudge.

    func playForward() {                        // L: play, or speed up if already playing
        guard let player else { return }
        guard !previewRebuilding else { return }
        playEndS = nil
        guard player.rate > 0 else { return startPlaying() }
        player.rate = min(player.rate * 2, 8)
        isPlaying = true
    }
    func pausePlayback() {                       // K
        playEndS = nil
        previewShouldResume = false
        player?.pause(); isPlaying = false
    }
    func playReverse() {                         // J: rewind, or reverse faster
        guard let player else { return }
        guard !previewRebuilding else { return }
        playEndS = nil
        previewShouldResume = false
        player.rate = player.rate >= 0 ? -1 : max(player.rate * 2, -8)
        isPlaying = true
    }

    func playStretch(from start: Double, to end: Double?) {
        guard player != nil else { return }
        seek(toSeconds: start)
        playEndS = end
        if previewRebuilding { previewShouldResume = true } else { startPlaying() }
    }

    /// Arrow keys: nudge the selected boundary of the active clip by one frame.
    func nudgeSelectedEdge(frames: Int) {
        guard selectedTrackGap == nil, selectedClipCount <= 1 else { return }
        if let clip = selectedTrackClip {
            trimTrackClip(clip, edge: selectedEdge, deltaSeconds: Double(frames)/Double(max(timeline?.timebase ?? 30, 1)))
            return
        }
        if let clip = selectedOverlay {
            trimOverlay(clip, edge: selectedEdge, deltaSeconds: Double(frames) / Double(max(timeline?.timebase ?? 30, 1)))
            return
        }
        guard !brollOverlayLaneActive, let seg = activeSegment, let tl = timeline else { return }
        let ms = Int((Double(frames) / Double(max(tl.timebase, 1))) * 1000.0)
        adjust(seg.segId, edge: selectedEdge, deltaMs: ms)
    }

    private func rememberExport(_ key: String, _ url: URL, usesPreview: Bool) {
        guard var meta, let bundle, firstSequenceBlocker == nil else { return }
        var presets = meta.lastExports ?? [:]
        presets[key] = url.path
        meta.lastExports = presets
        if key == "mp4" { meta.lastMP4UsesPreview = usesPreview }
        try? bundle.write(meta)
        self.meta = meta
    }

    func exportToVideoFolder(_ data: Data, as name: String, skipping skipped: URL? = nil) throws -> FolderExportOutcome {
        guard let folder = videoFolder, firstSequenceBlocker == nil else { return .noFolder }
        guard VideoFolder(url: folder).exists else { return .folderMissing(folder) }
        guard !isSameFolder(folder, skipped ?? defaultExportDir) else { return .noFolder }
        let target = folder.appendingPathComponent(name)
        let existing: Data? = try FileManager.default.fileExists(atPath: target.path) ? Data(contentsOf: target) : nil
        switch FolderExport.decision(existing: existing, new: data, lastDigest: meta?.folderExports?[name]) {
        case .ask where !confirmFolderOverwrite(target):
            return .kept(target)
        case .unchanged:
            try rememberFolderExport(name, data)
            return .unchanged(target)
        case .write, .ask:
            try FileManager.default.createDirectory(at: target.deletingLastPathComponent(), withIntermediateDirectories: true)
            try data.write(to: target, options: .atomic)
            try rememberFolderExport(name, data)
            return .written(target)
        }
    }

    private func isSameFolder(_ folder: URL, _ other: URL?) -> Bool {
        func id(_ url: URL?) -> NSObjectProtocol? {
            try? url?.resolvingSymlinksInPath().resourceValues(forKeys: [.fileResourceIdentifierKey]).fileResourceIdentifier
        }
        guard let folderID = id(folder), let otherID = id(other) else { return false }
        return folderID.isEqual(otherID)
    }

    func copyRecordList(_ record: PlanRecord) -> RecordListInfo {
        let file = URL(fileURLWithPath: record.path)
        var url = file, place = RecordListInfo.Place.projectOnly
        do {
            switch try exportToVideoFolder(Data(contentsOf: file), as: file.lastPathComponent, skipping: bundle?.dir) {
            case .written(let target), .unchanged(let target): (url, place) = (target, .videoFolder)
            case .kept: place = .keptOlder
            case .folderMissing, .noFolder: break
            }
        } catch {
            errorMessage = "Could not copy \(file.lastPathComponent) to the video folder: \(error.localizedDescription)"
        }
        return RecordListInfo(url: url, items: record.items, seconds: record.seconds, place: place)
    }

    var videoFolderOnOldFlow: Bool {
        var directory: ObjCBool = false
        guard let plan = videoFolder?.appendingPathComponent("visual-plan.md").path else { return false }
        return FileManager.default.fileExists(atPath: plan, isDirectory: &directory) && !directory.boolValue
    }

    func copyBrief(_ reply: BriefReply, toFolder: Bool = true) -> BriefInfo {
        defer { if toFolder { refreshGraphicsState() } }
        let brief = URL(fileURLWithPath: reply.path)
        var url = brief, place = BriefInfo.Place.projectOnly
        if toFolder, videoFolderOnOldFlow {
            place = .oldFlow
        } else if toFolder, let data = reply.jsonPath, let folder = videoFolder,
                  VideoFolder(url: folder).exists, !isSameFolder(folder, bundle?.dir ?? defaultExportDir) {
            do {
                let fm = FileManager.default
                let files = try [URL(fileURLWithPath: data), brief].map { source in
                    let target = folder.appendingPathComponent(source.lastPathComponent)
                    let existing = try fm.fileExists(atPath: target.path) ? Data(contentsOf: target) : nil
                    return (target: target, existing: existing, data: try Data(contentsOf: source))
                }
                var kept = false
                for file in files {
                    if FolderExport.decision(existing: file.existing, new: file.data,
                                             lastDigest: meta?.folderExports?[file.target.lastPathComponent]) == .ask,
                       !confirmFolderOverwrite(file.target) {
                        kept = true
                        break
                    }
                }
                if kept {
                    place = .keptOlder
                } else {
                    let backup = folder.appendingPathComponent(".graycut-brief-\(UUID().uuidString)")
                    try fm.createDirectory(at: backup, withIntermediateDirectories: false)
                    var removeBackup = true
                    defer { if removeBackup { try? fm.removeItem(at: backup) } }
                    for file in files {
                        if let existing = file.existing {
                            try existing.write(to: backup.appendingPathComponent(file.target.lastPathComponent), options: .atomic)
                        }
                    }
                    var written: [Int] = []
                    do {
                        for index in files.indices where files[index].existing != files[index].data {
                            try files[index].data.write(to: files[index].target, options: .atomic)
                            written.append(index)
                        }
                        if var updated = meta, let bundle {
                            var record = updated.folderExports ?? [:]
                            for file in files { record[file.target.lastPathComponent] = FolderExport.digest(file.data) }
                            updated.folderExports = record
                            try bundle.write(updated)
                            meta = updated
                        }
                    } catch {
                        let failure = error
                        var unrestored: [String] = []
                        for index in written.reversed() {
                            let file = files[index]
                            do {
                                if file.existing != nil {
                                    _ = try fm.replaceItemAt(file.target, withItemAt: backup.appendingPathComponent(file.target.lastPathComponent))
                                } else {
                                    try fm.removeItem(at: file.target)
                                }
                            } catch { unrestored.append(file.target.lastPathComponent) }
                        }
                        if !unrestored.isEmpty {
                            removeBackup = false
                            throw AppError("\(failure.localizedDescription) Could not restore \(unrestored.joined(separator: ", ")). Original files are in \(backup.path).")
                        }
                        throw failure
                    }
                    let refs = folder.appendingPathComponent("motion-graphics-refs")
                    let sourceRefs = brief.deletingLastPathComponent().appendingPathComponent("motion-graphics-refs")
                    if (try? fm.attributesOfItem(atPath: refs.path)) != nil { try fm.removeItem(at: refs) }
                    if fm.fileExists(atPath: sourceRefs.path) { try fm.copyItem(at: sourceRefs, to: refs) }
                    (url, place) = (files[1].target, .videoFolder)
                }
            } catch {
                errorMessage = "Could not copy the motion-graphics brief to the video folder: \(error.localizedDescription)"
            }
        }
        return BriefInfo(url: url, sceneCount: reply.scenes, notFound: reply.notFound?.count ?? 0, planned: reply.plan == "used",
                         recorded: reply.timing == "recorded", place: place, warning: reply.warning)
    }

    private func rememberFolderExport(_ name: String, _ data: Data) throws {
        guard var meta, let bundle else { return }
        var record = meta.folderExports ?? [:]
        record[name] = FolderExport.digest(data)
        meta.folderExports = record
        try bundle.write(meta)
        self.meta = meta
    }

    private func copyToVideoFolder(from url: URL, as name: String) -> URL? {
        let file = (name as NSString).lastPathComponent
        do {
            switch try exportToVideoFolder(Data(contentsOf: url), as: name) {
            case .written(let target), .unchanged(let target):
                return target
            case .kept(let target):
                exportWarnings.append("\(target.lastPathComponent) in the video folder was kept as it is. The new version is only in the project’s exports folder.")
            case .folderMissing(let folder):
                exportWarnings.append("The video folder \(folder.lastPathComponent) was not found, so \(file) was saved only in the project’s exports folder.")
            case .noFolder:
                break
            }
        } catch {
            exportWarnings.append("\(file) could not be saved in the video folder: \(error.localizedDescription)")
        }
        return nil
    }

    func showExportOptions() {
        guard !aiBusy, !isExporting, !showExportModal, defaultExportDir != nil else { return }
        recheckTimelineFiles()
        exportResult = .selection
        showExportModal = true
    }

    func exportSelected(_ selection: Set<ExportKind>) {
        let kinds = ExportKind.allCases.filter { selection.contains($0) }
        guard needsGraphicsCheck(kinds) else {
            if let refusal = exportKinds(kinds) { exportResult = .failed(refusal) }
            return
        }
        Task { await exportWithGraphicsCheck(kinds, fromChat: false) }
    }

    func exportXMLFromChat() -> String? {
        guard let destination = chatXMLDestination else { return "This project has no export folder." }
        if let refusal = exportRefusal(.xml) { return refusal }
        switch exportResult {
        case .graphicsCheck, .graphicsWarning: return "Wait for the current export to finish."
        default: break
        }
        guard needsGraphicsCheck([.xml]) else { return runExports([(.xml, destination)]) }
        Task { await exportWithGraphicsCheck([.xml], fromChat: true) }
        return nil
    }

    @discardableResult
    func runExports(_ jobs: [(ExportKind, URL)], notes: [String] = []) -> String? {
        if graphicsRun?.state == .placing { return "Wait for the graphics to be placed." }
        guard let engine, !isExporting, !fillOrMapBusy, !coveragePlanning, !switchingSequence, !jobs.isEmpty else {
            return "Wait for the current task to finish."
        }
        if let refusal = exportRefusal(jobs.map(\.0)) { return refusal }
        isExporting = true
        exportCancelRequested = false
        errorMessage = nil
        exportResult = nil
        exportWarnings = notes
        exportNote = nil
        exportProgress = -1
        exportPhaseText = "Starting…"
        exportTitle = "Exporting \(jobs[0].1.lastPathComponent)…"
        showExportModal = true
        let settingsSave = brollSettingsSave
        let prepareInsets = has("talking_head") && (includeTalkingHead || timeline?.tall != nil) && jobs.contains { $0.0.isXML || $0.0 == .mp4 }
        Task {
            var wrote: [URL] = []
            var notExported: [ExportKind: String] = [:]
            await settingsSave?.value
            guard self.engine === engine else { return }
            guard await waitForBrollPreparation(engine, includingInsets: prepareInsets) else {
                if self.engine === engine {
                    if let failure = engine.terminationError { exportResult = .failed("\(failure)") }
                    isExporting = false
                }
                return
            }
            do {
                if prepareInsets {
                    exportPhaseText = "Preparing talking head…"
                    await prepareUnpreparedInsets(duringExport: true)
                    guard self.engine === engine else { return }
                }
                let refused = jobs.reduce(into: [ExportKind: String]()) { $0[$1.0] = exportRefusal($1.0) }
                if jobs.contains(where: { ($0.0.isXML || $0.0 == .mp4) && refused[$0.0] == nil }) {
                    try await checkScreenText(using: engine)
                    guard self.engine === engine else { return }
                }
                for (index, (kind, url)) in jobs.enumerated() {
                    guard self.engine === engine else { return }
                    if exportCancelRequested { throw CancellationError() }
                    if let reason = refused[kind] ?? exportRefusal(kind) {
                        notExported[kind] = reason
                        continue
                    }
                    exportTitle = "Exporting \(url.lastPathComponent)…"
                    exportPhaseText = "File \(index + 1) of \(jobs.count)"
                    exportProgress = -1
                    do {
                        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
                        let data: Data
                        let usesPreview = kind == .mp4 && timeline.map { configureGreenScreen($0).usesNativeMP4 } == true
                        switch kind {
                        case .xml, .resolve:
                            let greenScreenOn = greenScreenBackground != nil
                            var finishing = finishingParams(jobs)
                            if kind == .resolve { finishing["resolve"] = true }
                            data = try await exportTrackXML(using: engine, to: url, finishing: finishing)
                            if greenScreenOn, self.engine === engine {
                                let warning = "Green screen is on in the app, but the XML carries the raw footage. Key and grade it in \(kind == .resolve ? "DaVinci Resolve" : "Premiere")."
                                if !exportWarnings.contains(warning) { exportWarnings.append(warning) }
                            }
                        case .otio: data = try await engine.call("export", ["out_otio": url.path])
                        case .mp4:  data = try await exportNativeMP4(using: engine, to: url)
                        case .srt:  data = try await engine.call("export", ["out_srt": url.path])
                        case .transcriptSrt:
                            data = try await engine.call("export", ["out_transcript_srt": url.path,
                                                                    "subtitles": AppSettings.shared.subtitleParams])
                        case .transcriptTxt:
                            data = try await engine.call("export", ["out_transcript_txt": url.path,
                                                                    "subtitles": AppSettings.shared.subtitleParams])
                        case .wordsTxt:
                            data = try await engine.call("export", ["out_words_txt": url.path])
                        case .chapters:
                            data = try await engine.call("export", ["out_chapters": url.path])
                        case .screencasts:
                            data = try await engine.call("export", ["out_screencasts": url.path])
                        case .footageMap:
                            data = try await engine.call("export", ["out_footage_map": url.path])
                        }
                        guard self.engine === engine else { return }
                        captureExportWarnings(data)
                        rememberExport(kind.rawValue, url, usesPreview: usesPreview)
                        wrote.append(url)
                        if let name = kind.videoFolderName, let copy = copyToVideoFolder(from: url, as: name) { wrote.append(copy) }
                    } catch let error where !exportCancelRequested && (error as? RpcError)?.code != -32004 {
                        notExported[kind] = "\(error)"
                    }
                }
                guard self.engine === engine else { return }
                exportResult = .finished(written: wrote, notExported: notExported)
            } catch {
                guard self.engine === engine else { return }
                exportResult = .canceled(written: wrote)
                if wrote.isEmpty { autoDismissCanceled() }
            }
            isExporting = false
        }
        return nil
    }

    /// Output QA: chunked-whisper census of the last rendered MP4. Results land in
    /// the Review tab; the modal is only the progress/cancel surface.
    func runOutputQA() {
        guard let engine, !isExporting, !fillOrMapBusy, let path = meta?.lastExports?["mp4"],
              FileManager.default.fileExists(atPath: path) else { return }
        isExporting = true
        exportCancelRequested = false
        errorMessage = nil
        exportResult = nil
        exportWarnings = []
        exportNote = nil
        exportProgress = -1
        exportPhaseText = "Starting…"
        exportTitle = "Output QA — listening to the render…"
        showExportModal = true
        if let refusal = firstSequenceBlocker
            ?? (meta?.lastMP4UsesPreview == true ? "Output QA does not yet support MP4 exports made from the preview timeline." : nil) {
            exportResult = .failed(refusal)
            isExporting = false
            return
        }
        Task {
            guard await waitForBrollPreparation(engine) else {
                if self.engine === engine {
                    isExporting = false
                    if let failure = engine.terminationError { exportResult = .failed("\(failure)") }
                }
                return
            }
            do {
                _ = try await engine.call("qa.run", ["mp4": path])
                guard self.engine === engine else { return }
                dismissExportModal()
                await fetchReview()
            } catch let e as RpcError where e.code == -32004 {
                guard self.engine === engine else { return }
                exportResult = .canceled(written: [])
                autoDismissCanceled()
            } catch {
                guard self.engine === engine else { return }
                exportResult = .failed("\(error)")
            }
            if self.engine === engine { isExporting = false }
        }
    }

    /// Cancel button in the modal: flip the engine's cancel flag. The render aborts
    /// promptly (its ffmpeg is killed), deletes its own partial output, and stays
    /// usable for the next export — the awaited call throws -32004, handled above.
    func cancelExport() {
        guard isExporting else { return }
        exportCancelRequested = true
        screenTextTask?.cancel()
        focusExportTask?.cancel()
        captionExportTask?.cancel()
        movieExportTask?.cancel()
        exportPhaseText = "Canceling…"
        engine?.cancel()
    }

    /// Done / Close, or the brief auto-dismiss after a cancel.
    func dismissExportModal() {
        showExportModal = false
        exportResult = nil
    }

    private func captureExportWarnings(_ data: Data) {
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let warnings = object["warnings"] as? [String] else { return }
        for warning in warnings where !exportWarnings.contains(warning) {
            exportWarnings.append(warning)
        }
    }

    private func autoDismissCanceled() {
        Task {
            try? await Task.sleep(nanoseconds: 1_300_000_000)
            if exportResult == .canceled(written: []) { dismissExportModal() }
        }
    }

    var defaultExportDir: URL? { bundle?.exportsDir }

    var chaptersFolderNote: String {
        if videoFolder != nil, firstSequenceBlocker != nil {
            return "In this sequence chapter times are saved only in the exports folder. The video folder keeps the first sequence’s chapters.txt."
        }
        guard let folder = videoFolder else {
            return "Link a video folder in the media bin to also save chapters.txt there."
        }
        guard VideoFolder(url: folder).exists else {
            return "The video folder \(folder.lastPathComponent) was not found, so chapter times are saved only in the exports folder."
        }
        return "Chapter times are also saved as chapters.txt in the video folder \(folder.lastPathComponent). If that file was changed by hand, the app asks before it replaces it."
    }

    var screencastsFolderNote: String {
        if let wait = screencastWaitStatus {
            return "\(wait). Transcripts can be exported when every screencast is transcribed."
        }
        guard let folder = videoFolder else {
            return "Link a video folder in the media bin to also save screencasts.txt in its input folder."
        }
        if firstSequenceBlocker != nil {
            return "In this sequence the transcripts are saved only in the exports folder. The video folder keeps the first sequence’s input/screencasts.txt."
        }
        guard VideoFolder(url: folder).exists else {
            return "The video folder \(folder.lastPathComponent) was not found, so the transcripts are saved only in the exports folder."
        }
        return "Screencast transcripts are also saved as input/screencasts.txt in the video folder \(folder.lastPathComponent), where the script workflow reads them. If that file was changed by hand, the app asks before it replaces it."
    }

    func exportDisplayName(_ url: URL) -> String {
        url.deletingLastPathComponent().standardizedFileURL == defaultExportDir?.standardizedFileURL
            ? url.lastPathComponent
            : "\(url.deletingLastPathComponent().lastPathComponent)/\(url.lastPathComponent)"
    }
    var highlightAssetsDir: URL? { bundle?.dir.appendingPathComponent("export-assets/highlights") }
    var projectDirectory: URL? { bundle?.dir }
    var chatPicturesDir: URL? { projectDirectory?.appendingPathComponent("chats/pictures") }

    // MARK: engine tuning — settings.json in the bundle; the engine re-reads it on
    // every align, so "reprocess" is just run() (warm ASR cache, only
    // reconcile/select/trim recompute)

    func loadTuning() -> [String: Double] {
        guard let bundle else { return [:] }
        return EngineTuning.load(from: bundle.settingsPath)
    }

    /// Returns what actually happened. With no project open the write is refused
    /// (nothing is written, nothing is claimed) — the Settings sheet never offers
    /// it in that state, and this is the backstop that makes that true.
    @discardableResult
    func saveTuning(_ overrides: [String: Double], reprocess: Bool) -> SettingsSaveOutcome {
        if reprocess, let blocker = shortsBuildBlocker { return .failed(blocker) }
        guard !aiBusy else { return .failed("Wait for the AI edit to finish before changing project tuning.") }
        let outcome = EngineTuning.commit(overrides, to: bundle?.settingsPath, reprocess: reprocess)
        switch outcome {
        case .failed(let why):    errorMessage = "couldn't save settings: \(why)"
        case .savedAndReprocessing: run()
        case .saved, .refusedNoProject: break
        }
        return outcome
    }

    // MARK: teardown

    private func stampLastRun(_ s: AlignSummary) {
        guard var meta, let bundle else { return }
        meta.lastRun = LastRun(date: ISO8601DateFormatter().string(from: Date()),
                               segments: s.segments, sentences: s.sentences,
                               spansCovered: s.spansCovered, flaggedSegments: s.flaggedSegments,
                               seconds: s.seconds)
        try? bundle.write(meta)
        self.meta = meta
    }

    func teardown(keepPreview: Bool = false) {
        if brollSettingsUnsaved { engine?.callBeforeStopping("broll.settings.save", brollSettingsParams, seconds: 2) }
        shortsBuildTask?.cancel()
        shortsBuilder.cancelStopRequest()
        shortsBuilder.clearResults()
        shortsFinder.reset()
        showShortsSheet = false
        showNewSequence = false
        movieExportTask?.cancel()
        cancelGraphicsRun()
        if !keepPreview {
            trackPreviewSources = []
            trackPreviewOwner = nil
            trackPreviewVideo = nil
        }
        previewAudioPreparation?.task.cancel()
        previewAudioPreparation = nil
        applyGen += 1
        aiContextOwner = UUID()
        aiContextImporting = false
        newProjectImports = 0
        newProjectImport = nil
        runTask?.cancel()
        runTask = nil
        forgetSequences()
        resetBrollState()
        removeObserver()
        pausePlayback()
        engine?.terminate()
        engine = nil
    }
}

struct ProtectedRange: Identifiable, Equatable {
    let constraintId: String
    let segId: String
    let reason: String
    let start: Double
    let end: Double
    var id: String { "\(constraintId)@\(segId)" }
}

struct AIStep: Equatable {
    enum State: Equatable { case done, now, todo }
    let title: String
    let active: String
    let state: State
    let count: Int?
}

extension AppModel {
    nonisolated static func recentLabel(_ date: Date, now: Date, calendar: Calendar = .current) -> String {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.timeZone = calendar.timeZone
        if calendar.isDate(date, inSameDayAs: now) {
            f.dateFormat = "HH:mm"
            return "Today, \(f.string(from: date))"
        }
        if let yesterday = calendar.date(byAdding: .day, value: -1, to: now),
           calendar.isDate(date, inSameDayAs: yesterday) { return "Yesterday" }
        let sameYear = calendar.component(.year, from: date) == calendar.component(.year, from: now)
        f.dateFormat = sameYear ? "MMM d" : "MMM d, yyyy"
        return f.string(from: date)
    }

    nonisolated static func clock(_ seconds: Double) -> String {
        let total = Int(max(0, seconds).rounded())
        let h = total / 3600, m = (total % 3600) / 60, s = total % 60
        return h > 0 ? String(format: "%d:%02d:%02d", h, m, s) : String(format: "%d:%02d", m, s)
    }

    nonisolated static func frameClock(_ seconds: Double, rate: Double) -> String {
        let ms = Int(((max(0, seconds) * rate).rounded() / rate * 1000).rounded())
        return clock(Double(ms / 1000)) + String(format: ".%03d", ms % 1000)
    }

    nonisolated static func takeMetadata(width: Int, height: Int, fps: Double, channels: Int) -> String {
        let rate = abs(fps - fps.rounded()) < 0.005 ? String(Int(fps.rounded())) : String(format: "%.2f", fps)
        let audio: String
        switch channels {
        case 0: audio = "no audio"
        case 1: audio = "mono"
        case 2: audio = "stereo"
        default: audio = "\(channels) ch"
        }
        return "\(width) × \(height) · \(rate) fps · \(audio)"
    }

    nonisolated static func byteSize(_ bytes: Int) -> String {
        ByteCountFormatter.string(fromByteCount: Int64(bytes), countStyle: .file)
    }

    nonisolated static func protectedRanges(_ constraints: [KeepConstraint],
                                            _ segments: [Segment]) -> [ProtectedRange] {
        var out: [ProtectedRange] = []
        for c in constraints {
            for seg in segments where seg.assetId == c.assetId {
                let lo = max(c.start, seg.sourceIn.seconds), hi = min(c.end, seg.sourceOut.seconds)
                guard hi > lo else { continue }
                let t0 = seg.timelineStart.seconds - seg.sourceIn.seconds
                out.append(ProtectedRange(constraintId: c.id, segId: seg.segId, reason: c.reason,
                                          start: t0 + lo, end: t0 + hi))
            }
        }
        return out.sorted { ($0.start, $0.id) < ($1.start, $1.id) }
    }

    nonisolated static func aiSteps(_ log: [String]) -> [AIStep] {
        let steps: [(title: String, active: String, tools: Set<String>, counted: String?)] = [
            ("Source overview", "Reading the source overview", ["source_overview"], nil),
            ("Read reference files", "Reading reference files",
             ["context_files", "context_read", "context_search"], "context_read"),
            ("Inspect source pages", "Inspecting source pages", ["source_page"], "source_page"),
            ("Inspect boundaries", "Inspecting boundaries", ["frames", "boundary"], "boundary"),
            ("Decide cuts", "Deciding cuts", ["draft", "validate"], nil),
            ("Apply edit", "Applying the edit", [], nil),
        ]
        var latest = -1
        var seen = Set<Int>()
        var counts: [String: Int] = [:]
        for line in log {
            guard line.hasPrefix("Inspecting: ") else { continue }
            let tool = String(line.dropFirst("Inspecting: ".count)).trimmingCharacters(in: .whitespaces)
            guard let i = steps.firstIndex(where: { $0.tools.contains(tool) }) else { continue }
            latest = i
            seen.insert(i)
            counts[tool, default: 0] += 1
        }
        return steps.enumerated().map { i, step in
            AIStep(title: step.title, active: step.active,
                   state: i == latest ? .now : seen.contains(i) ? .done : .todo,
                   count: step.counted.flatMap { counts[$0] })
        }
    }

    nonisolated static func matchesFind(_ text: String, _ query: String) -> Bool {
        let q = query.trimmingCharacters(in: .whitespacesAndNewlines)
        return q.isEmpty || text.range(of: q, options: .caseInsensitive) != nil
    }
}

extension MediaEntry {
    var statusLabel: String {
        if !available { return "Missing source" }
        switch readiness {
        case "no_audio": return "No audio"
        case "ready": return "Ready"
        case "error", "failed": return role == "screencast" && asset.hasAudio ? "Not transcribed" : error ?? "Preparation failed"
        case "pending": return "Waiting to transcribe"
        case "transcribing", "preparing": return "Transcribing…"
        default: return readiness.capitalized
        }
    }
}

extension AppModel {
    var canEditTimeline: Bool { phase != .running && !aiBusy && !fillOrMapBusy && !coveragePlanning && !isExporting && !switchingSequence }
    func toggleSidePanel(_ panel: SidePanel) { sidePanel = sidePanel == panel ? nil : panel }
    func isScreencastOff(_ entry: MediaEntry) -> Bool {
        entry.role == "screencast" && !(mediaSwitchPending[entry.id] ?? entry.enabled ?? true)
    }
    var readyScreencasts: [MediaEntry] {
        mediaEntries.filter {
            $0.role == "screencast" && $0.available && !isScreencastOff($0)
                && ($0.readiness == "ready" || $0.readiness == "no_audio" && $0.footageMap?.state == "mapped")
        }
    }
    var readyScreencastCount: Int { readyScreencasts.count }
    var screencastWaitStatus: String? {
        let preparable = mediaEntries.filter {
            $0.role == "screencast" && $0.available && $0.asset.hasAudio && !transcriptionFailed($0) && !isScreencastOff($0)
        }
        let ready = preparable.filter { $0.readiness == "ready" }.count
        return ready < preparable.count ? "Waiting for screencasts: \(ready) of \(preparable.count) ready" : nil
    }
    var eligibleBrollSections: [ScriptSection] {
        brollSections.filter { cutBuilt ? !$0.slots.isEmpty && !$0.spokenRanges.isEmpty : !sectionRanges($0).isEmpty }
    }
    func brollSectionNumber(_ section: ScriptSection) -> Int {
        (brollSections.firstIndex { $0.id == section.id } ?? 0) + 1
    }
    var canPlanCoverage: Bool {
        planCoverageBlocker == nil && canEditTimeline && !aiContextImporting
    }
    var canRunBroll: Bool {
        cutBuilt && engine != nil && canEditTimeline && !aiContextImporting && readyScreencastCount > 0
        && eligibleBrollSections.contains { brollSelection.contains($0.id) } && !AppSettings.shared.aiModel.isEmpty
    }
    func manualOverlayCount(in section: ScriptSection) -> Int {
        let rate = Double(max(timeline?.timebase ?? 30, 1))
        return timeline?.overlays.filter { clip in
            !clip.isGraphics && clip.ownerSectionId == nil && clip.runId == nil && section.spokenRanges.contains { range in
                clip.timelineStart.seconds < Double(range.endFrame) / rate && clip.endSeconds > Double(range.startFrame) / rate
            }
        }.count ?? 0
    }

    func generatedOverlays(in section: ScriptSection) -> [OverlayClip] {
        timeline?.overlays.filter { $0.ownerSectionId == section.id } ?? []
    }

    func brollSpeedSummary(in section: ScriptSection) -> String {
        let speeds = generatedOverlays(in: section).map { $0.speed }.sorted()
        var labels: [String] = []
        for speed in speeds {
            let label = String(format: "%.3g×", speed)
            if !labels.contains(label) { labels.append(label) }
        }
        return labels.joined(separator: ", ")
    }

    func overlayName(_ clip: OverlayClip) -> String {
        timeline?.assets[clip.assetId]?.filename ?? mediaEntries.first { $0.asset.id == clip.assetId }?.asset.filename ?? clip.assetId
    }
    var selectedOverlay: OverlayClip? {
        let ids = brollOverlaySelection
        return timeline?.overlays.first { ids.contains($0.id) }
    }
    var selectedSegment: Segment? {
        let ids = selection
        return timeline?.segments.first { ids.contains($0.segId) }
    }
    var playingOverlay: OverlayClip? {
        if timeline?.trackLayout != nil {
            guard let clip = playingTrackClip, clip.originKind == "overlay" else { return nil }
            return timeline?.overlays.first { $0.id == clip.originId }
        }
        let active = timeline?.overlays.filter { playheadS >= $0.timelineStart.seconds && playheadS < $0.endSeconds } ?? []
        return active.first(where: \.isGraphics) ?? active.first
    }

    func selectOverlay(_ clip: OverlayClip, extending: Bool = false) {
        if let component = timeline?.trackLayout?.clips.first(where: { $0.kind == "video" && $0.originKind == "overlay" && $0.originId == clip.id }) {
            selectTrackClip(component, extending: extending)
        } else {
            let id = "overlay:"+clip.id
            setClipSelection(extending ? selectedClipIDs.symmetricDifference([id]) : [id], primary: id)
            revealClipPanel()
        }
        brollOverlayLaneActive = true
    }
    func openClipPanel(_ clip: OverlayClip) { selectOverlay(clip); sidePanel = .clip }
    func openClipPanel(_ seg: Segment) { selectOnly(seg); sidePanel = .clip }
    func openClipPanel(_ clip: TrackClip) { selectTrackClip(clip); sidePanel = .clip }

    func setTrackClipSpeed(_ clip: TrackClip, speed: Double) {
        guard speed.isFinite, speed > 0 else { return }
        editTracks(Self.trackClipSpeedPayload(clip, speed: speed))
    }

    func setClipMotion(_ clip: TrackClip, motion: ClipMotion?) {
        guard clip.kind == "video", clip.motion != motion else { return }
        let value: Any = motion.map { ["offset_x": $0.offsetX, "offset_y": $0.offsetY, "scale": $0.scale] } as Any? ?? NSNull()
        editTracks(["action": "clip_motion", "clip_id": clip.id, "motion": value])
    }

    nonisolated static func trackClipSpeedPayload(_ clip: TrackClip, speed: Double) -> [String: Any] {
        ["action": "speed", "clip_id": clip.id, "speed": speed]
    }

    func overlayPayload(_ clip: OverlayClip, start: Int? = nil, frames: Int? = nil,
                        sourceIn: Double? = nil, sourceOut: Double? = nil) -> [String: Any] {
        let rate = Double(max(timeline?.timebase ?? 30, 1))
        let count = max(1, frames ?? Int((clip.duration.seconds * rate).rounded()))
        let lo = sourceIn ?? clip.sourceIn.seconds, hi = sourceOut ?? clip.sourceOut.seconds
        var payload: [String: Any] = ["clip_id": clip.id, "asset_id": clip.assetId, "source_in_s": lo,
            "source_out_s": hi, "start_frame": start ?? Int((clip.timelineStart.seconds * rate).rounded()),
            "duration_frames": count, "speed": (hi - lo) * rate / Double(count)]
        if let owner = clip.ownerSectionId, let run = clip.runId { payload["owner_section_id"] = owner; payload["run_id"] = run }
        return payload
    }

    func moveOverlay(_ clip: OverlayClip, to seconds: Double) {
        guard canEditTimeline, seconds.isFinite else { return }
        let frame = max(0, Int((seconds * Double(max(timeline?.timebase ?? 30, 1))).rounded()))
        editOverlay(["kind": "overlay_move", "clip_id": clip.id, "start_frame": frame])
    }

    func setOverlaySpeed(_ clip: OverlayClip, speed: Double) {
        guard canEditTimeline, speed.isFinite, speed > 0 else { return }
        if let component = timeline?.trackLayout?.clips.first(where: { $0.id == clip.id && $0.originKind == "placed" }) {
            setTrackClipSpeed(component, speed: speed)
            return
        }
        editOverlay(["kind": "overlay_speed", "clip_id": clip.id, "speed": speed])
    }

    func setOverlayProps(_ clip: OverlayClip, _ props: [String: Any]) {
        if timeline?.trackLayout?.clips.contains(where: { $0.id == clip.id && $0.originKind == "placed" }) == true {
            editTracks(props.merging(["action": "clip_props", "clip_id": clip.id]) { $1 })
            return
        }
        editOverlay(props.merging(["kind": "overlay_props", "clip_id": clip.id]) { $1 })
    }

    func editOverlayEffect(_ clip: OverlayClip, effectId: String, _ change: [String: Any]) {
        if timeline?.trackLayout?.clips.contains(where: { $0.id == clip.id && $0.originKind == "placed" }) == true {
            editTracks(change.merging(["action": "clip_effect", "clip_id": clip.id, "effect_id": effectId]) { $1 })
            return
        }
        editOverlay(change.merging(["kind": "overlay_effect", "clip_id": clip.id, "effect_id": effectId]) { $1 })
    }

    func stepOverlaySpeed(_ clip: OverlayClip, by step: Int) {
        let rate = Double(max(timeline?.timebase ?? 30, 1))
        if let speed = Self.steppedSpeed(clip.speed, sourceFrames: (clip.sourceOut.seconds - clip.sourceIn.seconds) * rate,
                                         frames: (clip.duration.seconds * rate).rounded(), by: step) {
            setOverlaySpeed(clip, speed: speed)
        }
    }

    nonisolated static func steppedSpeed(_ speed: Double, sourceFrames: Double, frames: Double, by step: Int) -> Double? {
        var quarters = step > 0 ? (speed * 4 + 1e-6).rounded(.down) : (speed * 4 - 1e-6).rounded(.up)
        repeat { quarters += Double(step.signum()) }
        while (1...400).contains(quarters) && max(1, (sourceFrames * 4 / quarters).rounded()) == frames
        return (1...400).contains(quarters) ? quarters / 4 : nil
    }

    func editSelectedOverlay(key: String) -> Bool {
        guard sidePanel == .clip, brollOverlaySelection.count == 1, let clip = selectedOverlay else { return false }
        guard brollMutationCount == 0 else { return true }
        switch key {
        case "t":
            guard !clip.isGraphics, timeline?.includeTalkingHead ?? true else { return false }
            setOverlayProps(clip, ["talking_head": !clip.talkingHead])
        case "[", "]": stepOverlaySpeed(clip, by: key == "]" ? 1 : -1)
        default: return false
        }
        return true
    }

    func talkingHeadOffByFill(_ clip: OverlayClip) -> Bool {
        guard !clip.talkingHead, clip.runId != nil else { return false }
        let origin = String(clip.id.prefix { $0 != "~" })
        return brollResult?.results.contains { result in
            result.clips.contains { value in
                guard case .object(let fields) = value, case .string(let id) = fields["clip_id"] else { return false }
                return id == origin && fields["talking_head"] == .bool(false)
            }
        } ?? false
    }

    func selectAdjacentClip(_ step: Int) {
        guard let tl = timeline else { return }
        if let layout = tl.trackLayout {
            if let clip = selectedTrackClip {
                let lane = layout.clips.filter { $0.trackId == clip.trackId }.sorted { ($0.startFrame, $0.id) < ($1.startFrame, $1.id) }
                if let index = lane.firstIndex(where: { $0.id == clip.id }), lane.indices.contains(index+step) { selectTrackClip(lane[index+step]) }
            } else if let clip = playingTrackClip { selectTrackClip(clip) }
            return
        }
        if let clip = selectedOverlay {
            let lane = tl.overlays.filter { $0.kind == clip.kind }.sorted { $0.timelineStart.seconds < $1.timelineStart.seconds }
            if let index = lane.firstIndex(where: { $0.id == clip.id }), lane.indices.contains(index + step) { selectOverlay(lane[index + step]) }
        } else if let seg = selectedSegment, let index = tl.segments.firstIndex(where: { $0.segId == seg.segId }) {
            if tl.segments.indices.contains(index + step) { selectOnly(tl.segments[index + step]) }
        } else if brollOverlayLaneActive, let clip = playingOverlay {
            selectOverlay(clip)
        } else if let seg = activeSegment {
            selectOnly(seg)
        }
    }

    func jumpToCut(_ step: Int) {
        guard let tl = timeline else { return }
        let fps = Double(tl.timebase)
        let cuts = tl.trackLayout.map { $0.clips.filter { !$0.suppressed }.flatMap { [Double($0.startFrame), Double($0.startFrame+$0.durationFrames)].map { $0/fps } } }
            ?? tl.segments.flatMap { [$0.timelineStart.seconds, $0.timelineStart.seconds+$0.duration.seconds] }
        let ahead = cuts.filter { Double(step)*($0-playheadS) > 0.5/fps }
        guard let target = step > 0 ? ahead.min() : ahead.max() else { return }
        seek(toSeconds: target)
        revealGen += 1
    }

    func copyPlayheadTime(to pasteboard: NSPasteboard = .general) {
        let time = Self.frameClock(playheadS, rate: Double(max(timeline?.timebase ?? 30, 1)))
        pasteboard.clearContents()
        pasteboard.setString(time, forType: .string)
        toast = Toast(kind: .success, title: "Copied "+time)
    }

    func revealSelectedClip() {
        let assetId = selectedTrackClip?.assetId ?? selectedOverlay?.assetId ?? selectedSegment?.assetId
        guard let path = assetId.flatMap({ timeline?.assets[$0]?.path }) else { return }
        NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)])
    }

    func trimOverlay(_ clip: OverlayClip, edge: String, deltaSeconds: Double) {
        guard canEditTimeline, let tl = timeline, deltaSeconds.isFinite else { return }
        let rate = Double(max(tl.timebase, 1)), step = clip.speed / rate
        let count = Int((clip.duration.seconds * rate).rounded()), delta = Int((deltaSeconds * rate).rounded())
        let length = mediaEntries.first { $0.asset.id == clip.assetId }?.asset.durationS
            ?? tl.assets[clip.assetId]?.durationS ?? clip.sourceOut.seconds
        let shift = edge == "in" ? max(-Int((clip.sourceIn.seconds / step + 1e-9).rounded(.down)), min(count - 1, delta))
            : min(Int(((length - clip.sourceOut.seconds) / step + 1e-9).rounded(.down)), max(1 - count, delta))
        let lo = edge == "in" ? max(0, clip.sourceIn.seconds + Double(shift) * step) : clip.sourceIn.seconds
        let hi = edge == "out" ? min(length, clip.sourceOut.seconds + Double(shift) * step) : clip.sourceOut.seconds
        let frames = edge == "in" ? count - shift : count + shift
        let start = Int((clip.timelineStart.seconds * rate).rounded()) + (edge == "in" ? shift : 0)
        guard shift != 0, start >= 0 else { return }
        editOverlay(["kind": "overlay_trim", "clip_id": clip.id,
                     "clip": overlayPayload(clip, start: start, frames: frames, sourceIn: lo, sourceOut: hi)])
    }

    func splitOverlay(_ clip: OverlayClip, at seconds: Double) {
        guard canEditTimeline, seconds > clip.timelineStart.seconds, seconds < clip.endSeconds else { return }
        editOverlay(["kind": "overlay_split", "clip_id": clip.id,
                     "at_frame": Int((seconds * Double(max(timeline?.timebase ?? 30, 1))).rounded())])
    }

    func canMergeOverlay(_ clip: OverlayClip) -> Bool {
        guard let next = timeline?.overlays.filter({ $0.kind == clip.kind }).sorted(by: { $0.timelineStart.seconds < $1.timelineStart.seconds }).first(where: { $0.timelineStart.seconds >= clip.endSeconds - 0.0001 }), next.id != clip.id else { return false }
        return abs(next.timelineStart.seconds - clip.endSeconds) < 0.0001 && next.assetId == clip.assetId
            && abs(next.sourceIn.seconds - clip.sourceOut.seconds) < 0.0001 && abs(next.speed - clip.speed) < 0.0001
            && next.ownerSectionId == clip.ownerSectionId && next.runId == clip.runId
            && next.talkingHead == clip.talkingHead && next.visible == clip.visible && next.opacity == clip.opacity
    }

    func mergeOverlay(_ clip: OverlayClip) {
        guard canEditTimeline, canMergeOverlay(clip) else { return }
        editOverlay(["kind": "overlay_merge", "clip_id": clip.id])
    }

    func chooseProjectMedia(role: String? = nil) {
        guard canEditTimeline else { return }
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.mpeg4Movie, .quickTimeMovie, .audio]
        panel.allowsMultipleSelection = true
        panel.canChooseDirectories = true
        if panel.runModal() == .OK { addProjectMedia(panel.urls, role: role) }
    }

    var cutBuilt: Bool { phase == .review && meta?.inputs.isEmpty == false }

    var awaitsCut: Bool { phase == .review && meta?.inputs.isEmpty == true }

    func chooseTakes() {
        guard awaitsCut, canEditTimeline else { return }
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.mpeg4Movie, .quickTimeMovie]
        panel.allowsMultipleSelection = true
        if panel.runModal() == .OK { addTakes(panel.urls) }
    }

    func addTakes(_ urls: [URL]) {
        guard awaitsCut, canEditTimeline else { return }
        inputURLs = NewProjectMedia().orderedTalkingHead(inputURLs + urls.filter { !inputURLs.contains($0) })
    }

    func chooseMotionGraphics() {
        guard canEditTimeline, importMotionGraphicsBlocker == nil else { return }
        let panel = NSOpenPanel()
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.allowsMultipleSelection = false
        if panel.runModal() == .OK, let folder = panel.urls.first { importMotionGraphics(folder) }
    }

    var brollSettingsParams: [String: Any] {
        ["notes": brollNotes, "include_talking_head": includeTalkingHead, "hide_head_on_zooms": hideHeadOnZooms,
         "selected_section_ids": brollSections.filter { brollSelection.contains($0.id) }.map { $0.id }]
    }

    func sendBrollSettings(on engine: EngineClient) async throws {
        let sent = brollSettingsParams
        _ = try await engine.call("broll.settings.save", sent)
        if self.engine === engine, sent as NSDictionary == brollSettingsParams as NSDictionary { brollSettingsUnsaved = false }
    }

    func saveBrollSettings() {
        brollSettingsSave?.cancel()
        guard let engine, phase == .review, !switchingSequence else { return }
        brollSettingsUnsaved = true
        guard !brollBusy, !coveragePlanning else { return }
        brollSettingsSave = Task {
            try? await Task.sleep(nanoseconds: 300_000_000)
            guard !Task.isCancelled, self.engine === engine, !brollBusy, !coveragePlanning else { return }
            guard await waitForBrollPreparation(engine, duringPreparation: true), !Task.isCancelled, !brollBusy, !coveragePlanning else { return }
            do {
                try await sendBrollSettings(on: engine)
                guard self.engine === engine, !Task.isCancelled else { return }
                if timeline?.includeTalkingHead != includeTalkingHead {
                    await reloadInsetTimeline(using: engine)
                    Task { await prepareUnpreparedInsets() }
                }
            }
            catch { if self.engine === engine { errorMessage = "Could not save the Plan Coverage settings: \(error)" } }
        }
    }

    func cancelBroll() {
        guard brollBusy else { return }
        if cameraRunning { cancelCamera(); return }
        brollFillCancelled = true
        if pendingBrollRun != nil {
            pendingBrollRun = nil
            brollBusy = false
            brollProgress = [:]
            brollStartedAt = nil
            brollRunningSectionIDs = []
            coverageRunChoice = nil
            saveBrollSettings()
        } else { engine?.cancel() }
    }
}
