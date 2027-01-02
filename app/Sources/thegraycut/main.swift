import AppKit
import SwiftUI

// --drive runs the headless coordinator drive (Drive.swift) against the real
// engine and exits — Phase 4b's verification path (macOS TCC blocks screencapture
// from an automation context, so the GUI can't be screenshotted here; see the
// phase4b report). Otherwise launch the review window.
let arguments = CommandLine.arguments
if arguments.contains(where: { $0.hasPrefix("--") && ($0.hasSuffix("-selfcheck") || $0.hasSuffix("-bench")) }) { HiddenSelfCheck.install() }
signal(SIGPIPE, SIG_IGN)
if arguments.contains("--build-cut-progress-selfcheck") || arguments.contains("--build-cut-progress-window-selfcheck") {
    Task { @MainActor in exit(await runBuildCutProgressSelfCheck(showWindow: arguments.contains("--build-cut-progress-window-selfcheck")) ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--side-panel-state-selfcheck") {
    exit(MainActor.assumeIsolated { runSidePanelStateSelfCheck() ? 0 : 1 })
}
if arguments.contains("--side-panel-selfcheck") {
    Task { @MainActor in exit(await runSidePanelSelfCheck() ? 0 : 1) }
    NSApplication.shared.run()
}
if arguments.contains("--media-thumbnail-selfcheck") {
    Task { @MainActor in exit(await runMediaThumbnailSelfCheck() ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--filmstrip-selfcheck") {
    Task { @MainActor in exit(await runFilmstripSelfCheck() ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--media-thumbnail-window-selfcheck") {
    Task { @MainActor in exit(await runMediaThumbnailWindowSelfCheck() ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--undo-menu-selfcheck") || arguments.contains("--undo-selfcheck") {
    Task { @MainActor in exit(await runUndoMenuSelfCheck(showWindow: arguments.contains("--undo-selfcheck")) ? 0 : 1) }
    if arguments.contains("--undo-selfcheck") { NSApplication.shared.run() }
    else { RunLoop.main.run() }
}
if arguments.contains("--lexicon-headless-selfcheck") {
    Task { @MainActor in exit(await runLexiconSelfCheck() ? 0 : 1) }
    RunLoop.main.run()
}
if let i = arguments.firstIndex(of: "--lexicon-window-selfcheck"), i + 1 < arguments.count {
    Task { @MainActor in exit(await runLexiconWindowSelfCheck(evidence: arguments[i + 1]) ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--clip-identity-selfcheck") {
    exit(MainActor.assumeIsolated { runClipIdentitySelfCheck() ? 0 : 1 })
}
if let flag = arguments.first(where: { ["--clip-scale-hint-selfcheck", "--clip-scale-hint-window-selfcheck"].contains($0) }) {
    exit(MainActor.assumeIsolated { runClipScaleHintSelfCheck(showWindow: flag == "--clip-scale-hint-window-selfcheck") ? 0 : 1 })
}
if let flag = arguments.first(where: { ["--coverage-card-selfcheck", "--coverage-card-window-selfcheck"].contains($0) }) {
    exit(MainActor.assumeIsolated { runCoverageCardSelfCheck(showWindow: flag == "--coverage-card-window-selfcheck") ? 0 : 1 })
}
if arguments.contains("--footage-map-reader-selfcheck") {
    Task { @MainActor in exit(await runFootageMapReaderSelfCheck() ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--shorts-sheet-selfcheck") {
    Task { @MainActor in exit(await runShortsSheetSelfCheck() ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--shorts-build-selfcheck") {
    Task { @MainActor in exit(await runShortsBuildSelfCheck() ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--track-snap-selfcheck") { exit(runTrackSnapSelfCheck() ? 0 : 1) }
if arguments.contains("--clipboard-sequence-selfcheck") {
    Task { @MainActor in exit(await runClipboardSequenceSelfCheck() ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--clipboard-selection-selfcheck") {
    exit(MainActor.assumeIsolated { runClipboardSelectionSelfCheck() ? 0 : 1 })
}
if let i = arguments.firstIndex(of: "--clipboard-selfcheck"), i+1 < arguments.count {
    exit(MainActor.assumeIsolated { runClipboardSelfCheck(evidence: arguments[i+1]) ? 0 : 1 })
}
if arguments.contains("--clip-menu-selfcheck") { exit(MainActor.assumeIsolated { runClipMenuSelfCheck() ? 0 : 1 }) }
if let i = arguments.firstIndex(of: "--tools-selfcheck"), i+1 < arguments.count {
    exit(MainActor.assumeIsolated { runToolsSelfCheck(evidence: arguments[i+1]) ? 0 : 1 })
}
#if DEBUG
if let i = arguments.firstIndex(of: "--zoom-selfcheck"), i+1 < arguments.count {
    exit(MainActor.assumeIsolated { runZoomSelfCheck(evidence: arguments[i+1]) ? 0 : 1 })
}
#endif
if let i = arguments.firstIndex(of: "--selection-selfcheck"), i+1 < arguments.count {
    exit(MainActor.assumeIsolated { runSelectionSelfCheck(evidence: arguments[i+1]) ? 0 : 1 })
}
if let i = arguments.firstIndex(of: "--clip-motion-render-selfcheck"), i+1 < arguments.count {
    Task { @MainActor in exit(await runClipMotionSelfCheck(evidence: arguments[i+1], inspector: false) ? 0 : 1) }
    RunLoop.main.run()
}
if let i = arguments.firstIndex(of: "--clip-motion-selfcheck"), i+1 < arguments.count {
    Task { @MainActor in exit(await runClipMotionSelfCheck(evidence: arguments[i+1]) ? 0 : 1) }
    RunLoop.main.run()
}
if let index = arguments.firstIndex(of: "--blank-selfcheck"), index+1 < arguments.count {
    Task { @MainActor in exit(await runBlankSelfCheck(evidence: arguments[index+1]) ? 0 : 1) }
    RunLoop.main.run()
}
if let index = arguments.firstIndex(of: "--screen-text-selfcheck"), index+1 < arguments.count {
    Task { @MainActor in exit(await runScreenTextSelfCheck(scratch: arguments[index+1]) ? 0 : 1) }
    RunLoop.main.run()
}
if let index = arguments.firstIndex(of: "--xml-export-selfcheck"), index+2 < arguments.count {
    Task { @MainActor in exit(await runXMLExportSelfCheck(project: arguments[index+1], engineName: arguments[index+2]) ? 0 : 1) }
    RunLoop.main.run()
}
if let i = arguments.firstIndex(of: "--clip-fade-selfcheck"), i+1 < arguments.count {
    Task { @MainActor in exit(await runClipFadeSelfCheck(evidence: arguments[i+1]) ? 0 : 1) }
    RunLoop.main.run()
}
if let i = arguments.firstIndex(of: "--hdr-color-selfcheck"), i+1 < arguments.count {
    Task { @MainActor in exit(await runHDRColorSelfCheck(evidence: arguments[i+1]) ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--edit-pipeline-selfcheck") {
    Task { @MainActor in exit(await runEditPipelineSelfCheck() ? 0 : 1) }
    RunLoop.main.run()
}
if let i = arguments.firstIndex(of: "--switch-freeze-window-selfcheck"), i+2 < arguments.count {
    Task { @MainActor in exit(await runSwitchFreezeSelfCheck(project: arguments[i+1], out: arguments[i+2]) ? 0 : 1) }
    NSApplication.shared.run()
}
if let i = arguments.firstIndex(of: "--edit-latency-selfcheck"), i+1 < arguments.count {
    Task { @MainActor in exit(await runEditLatencySelfCheck(project: arguments[i+1]) ? 0 : 1) }
    RunLoop.main.run()
}
if let i = arguments.firstIndex(of: "--track-mix-selfcheck"), i+1 < arguments.count {
    Task { @MainActor in exit(await runTrackMixSelfCheck(evidence: arguments[i+1]) ? 0 : 1) }
    RunLoop.main.run()
}
if let i = arguments.firstIndex(of: "--chat-hands-selfcheck"), i+1 < arguments.count {
    Task { @MainActor in exit(await runChatHandsSelfCheck(evidence: arguments[i+1]) ? 0 : 1) }
    RunLoop.main.run()
}
if let index = arguments.firstIndex(of: "--tracks-selfcheck"), index+2 < arguments.count {
    Task { @MainActor in exit(await runTracksSelfCheck(project: arguments[index+1], evidence: arguments[index+2]) ? 0 : 1) }
    RunLoop.main.run()
}
if let i = arguments.firstIndex(of: "--track-look-selfcheck"), i+1 < arguments.count {
    exit(MainActor.assumeIsolated { runTrackLookSelfCheck(evidence: arguments[i+1]) ? 0 : 1 })
}
#if DEBUG
if let i = arguments.firstIndex(of: "--playhead-selfcheck"), i+1 < arguments.count {
    Task { @MainActor in exit(await runPlayheadSelfCheck(evidence: arguments[i+1]) ? 0 : 1) }
    RunLoop.main.run()
}
if let i = arguments.firstIndex(of: "--timeline-bench"), i+1 < arguments.count {
    MainActor.assumeIsolated { runTimelineBench(evidence: arguments[i+1]) }
    exit(0)
}
#endif
if arguments.contains("--coverage-layout-selfcheck") || arguments.contains("--coverage-layout-window-selfcheck") {
    Task { @MainActor in exit(await runCoverageLayoutSelfCheck(showWindow: arguments.contains("--coverage-layout-window-selfcheck")) ? 0 : 1) }
    RunLoop.main.run()
}
if let i = arguments.firstIndex(where: { $0 == "--coverage-live-selfcheck" || $0 == "--coverage-live-window-selfcheck" }), i + 1 < arguments.count {
    Task { @MainActor in exit(await runCoverageLiveSelfCheck(evidence: arguments[i + 1], showWindow: arguments[i] == "--coverage-live-window-selfcheck") ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--coverage-sheet-selfcheck") {
    Task { @MainActor in exit(await runCoverageSheetSelfCheck() ? 0 : 1) }
    RunLoop.main.run()
}
if let i = arguments.firstIndex(of: "--sequence-real-selfcheck"), i+5 < arguments.count {
    Task { @MainActor in
        exit(await runSequenceRealSelfCheck(scratch: arguments[i+1], script: arguments[i+2], takes: [arguments[i+3], arguments[i+4]],
                                            screencast: arguments[i+5]) ? 0 : 1)
    }
    RunLoop.main.run()
}
if arguments.contains("--sequence-selfcheck") {
    Task { @MainActor in exit(await runSequenceSelfCheck() ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--run-ownership-selfcheck") {
    Task { @MainActor in exit(await runRunOwnershipSelfCheck() ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--broll-selfcheck") {
    exit(MainActor.assumeIsolated { runBrollSelfCheck() ? 0 : 1 })
}
if let i = arguments.firstIndex(of: "--highlight-movie-selfcheck"), i+1 < arguments.count {
    Task { @MainActor in exit(await runHighlightMovieSelfCheck(folder: arguments[i+1]) ? 0 : 1) }
    RunLoop.main.run()
}
if let i = arguments.firstIndex(of: "--look-still-selfcheck"), i+1 < arguments.count {
    Task { @MainActor in exit(await runLookStillSelfCheck(folder: arguments[i+1]) ? 0 : 1) }
    RunLoop.main.run()
}
if let flag = arguments.first(where: { ["--highlight-inset-selfcheck", "--highlight-brightness-selfcheck", "--highlight-beam-selfcheck"].contains($0) }) {
    exit(runHighlightBeamSelfCheck(flag: flag) ? 0 : 1)
}
if let i = arguments.firstIndex(of: "--green-screen-selfcheck") {
    guard i + 1 < arguments.count else {
        print("Usage: --green-screen-selfcheck <scratch dir> [--green-screen-settings <JSON>]")
        exit(2)
    }
    var settings = GreenScreenSettings()
    if let flag = arguments.firstIndex(of: "--green-screen-settings") {
        guard flag + 1 < arguments.count,
              let value = try? JSONDecoder().decode(GreenScreenSettings.self, from: Data(arguments[flag + 1].utf8)) else {
            print("Invalid --green-screen-settings JSON")
            exit(2)
        }
        settings = value
    }
    Task { @MainActor in exit(await runGreenScreenSelfCheck(folder: arguments[i + 1], settings: settings) ? 0 : 1) }
    RunLoop.main.run()
}
if let i = arguments.firstIndex(of: "--tall-layout-selfcheck"), i+1 < arguments.count {
    Task { @MainActor in exit(await runTallLayoutSelfCheck(folder: arguments[i+1]) ? 0 : 1) }
    RunLoop.main.run()
}
if let i = arguments.firstIndex(of: "--caption-selfcheck"), i+2 < arguments.count {
    Task { @MainActor in exit(await runCaptionSelfCheck(folder: arguments[i+1], looksPath: arguments[i+2]) ? 0 : 1) }
    RunLoop.main.run()
}
if let i = arguments.firstIndex(of: "--caption-clip-selfcheck"), i+2 < arguments.count {
    Task { exit(await runCaptionClipSelfCheck(folder: arguments[i+1], looksPath: arguments[i+2])) }
    RunLoop.main.run()
}
if let i = arguments.firstIndex(of: "--caption-clip-render"), i+2 < arguments.count {
    exit(runCaptionClipRender(timeline: arguments[i+1], xml: arguments[i+2]))
}
if let i = arguments.firstIndex(of: "--caption-playback-selfcheck"), i+3 < arguments.count, let seconds = Double(arguments[i+3]) {
    Task { @MainActor in exit(await runCaptionPlaybackSelfCheck(timelinePath: arguments[i+1], folder: arguments[i+2], seconds: seconds) ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--inset-opacity-selfcheck") {
    exit(runInsetOpacitySelfCheck() ? 0 : 1)
}
if arguments.contains("--inset-selfcheck") {
    exit(runInsetSelfCheck() ? 0 : 1)
}
if let i = arguments.firstIndex(of: "--chats-window-selfcheck"), i+1 < arguments.count {
    Task { @MainActor in exit(await runChatsWindowSelfCheck(evidence: arguments[i+1]) ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--chat-context-selfcheck") {
    Task { @MainActor in exit(await runChatContextSelfCheck() ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--chats-state-selfcheck") {
    Task { @MainActor in exit(await runChatsStateSelfCheck() ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--graphics-jobs-selfcheck") {
    Task { @MainActor in exit(await runGraphicsJobsSelfCheck() ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--graphics-chat-selfcheck") {
    exit(MainActor.assumeIsolated { runGraphicsChatSelfCheck() ? 0 : 1 })
}
if arguments.contains("--script-add-selfcheck") {
    exit(MainActor.assumeIsolated { runScriptAddSelfCheck() ? 0 : 1 })
}
if arguments.contains("--graphics-scenes-selfcheck") {
    exit(MainActor.assumeIsolated { runGraphicsScenesSelfCheck() ? 0 : 1 })
}
if arguments.contains("--graphics-list-selfcheck") {
    Task { @MainActor in exit(await runGraphicsListSelfCheck() ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--graphics-generate-selfcheck") {
    exit(MainActor.assumeIsolated { runGraphicsGenerateSelfCheck() ? 0 : 1 })
}
if arguments.contains("--graphics-live-selfcheck") {
    Task { @MainActor in exit(await runGraphicsLiveSelfCheck() ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--chat-edit-selfcheck") {
    Task { @MainActor in exit(await runChatEditSelfCheck() ? 0 : 1) }
    RunLoop.main.run()
}
if let i = arguments.firstIndex(of: "--chat-selfcheck") {
    let pictures = i+1 < arguments.count ? arguments[i+1] : nil
    Task { @MainActor in exit(await runChatSelfCheck(pictures: pictures) ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--ai-ui-selfcheck") {
    exit(MainActor.assumeIsolated { runAIUISelfCheck() ? 0 : 1 })
}
if arguments.contains("--rough-subtitles-selfcheck") {
    Task { @MainActor in exit(await runRoughSubtitlesSelfCheck() ? 0 : 1) }
    RunLoop.main.run()
}
if let i = arguments.firstIndex(of: "--preview-audio"), i + 2 < arguments.count {
    exit(writePreviewAudio(arguments[i + 1], arguments[i + 2]))
}
if let i = arguments.firstIndex(of: "--source-time-selfcheck"), i + 1 < arguments.count {
    Task { exit(await runSourceTimeSelfCheck(arguments[i + 1]) ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--redesign-selfcheck") {
    exit(MainActor.assumeIsolated { runRedesignSelfCheck() ? 0 : 1 })
}
if arguments.contains("--file-removal-selfcheck") {
    exit(MainActor.assumeIsolated { runFileRemovalSelfCheck() ? 0 : 1 })
}
if arguments.contains("--export-selfcheck") {
    exit(runExportSelfCheck() ? 0 : 1)
}
if arguments.contains("--export-folder-selfcheck") {
    Task { @MainActor in exit(await runExportFolderSelfCheck() ? 0 : 1) }
    RunLoop.main.run()
}
if let i = arguments.firstIndex(of: "--setup-checklist-selfcheck"), i + 1 < arguments.count {
    Task { @MainActor in exit(await runSetupChecklistSelfCheck(arguments[i + 1]) ? 0 : 1) }
    RunLoop.main.run()
}
if arguments.contains("--drive") {
    guard runExportSelfCheck() else { exit(1) }
    guard MainActor.assumeIsolated({ runWordSelfCheck() }) else { exit(1) }
    exit(runDrive(arguments))
}
// Hidden verification modes spawned by --drive, each in its own short-lived
// process so persistence can be proved from the outside. Never in the UI.
if let i = arguments.firstIndex(of: "--settings-selfcheck"), i + 1 < arguments.count {
    exit(runSettingsSelfCheck(arguments[i + 1]))
}
if let i = arguments.firstIndex(of: "--keychain-selfcheck"), i + 1 < arguments.count {
    exit(runKeychainSelfCheck(arguments[i + 1]))
}
if let i = arguments.firstIndex(of: "--transcription-selfcheck"), i + 1 < arguments.count {
    exit(runTranscriptionSelfCheck(arguments[i + 1]))
}
// AppModel is @MainActor and the drive blocks the main thread, so the model-state
// half of the run-failure checks has to run here.
if let i = arguments.firstIndex(of: "--runfailure-selfcheck"), i + 1 < arguments.count {
    exit(MainActor.assumeIsolated { runRunFailureSelfCheck(arguments[i + 1]) })
}

if let option = arguments.dropFirst().first(where: { $0.hasPrefix("--") }) {
    fputs("Unknown option or missing value: \(option)\n", stderr)
    exit(2)
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
// bundle-less executable: no Info.plist icon, so set the dock icon at runtime
if let url = Bundle.module.url(forResource: "icon", withExtension: "png"),
   let image = NSImage(contentsOf: url) {
    app.applicationIconImage = image
}
app.mainMenu = makeMainMenu(delegate: delegate)
app.run()

func makeMainMenu(delegate: AppDelegate) -> NSMenu {
    let app = NSApplication.shared
    let main = NSMenu()

    let appMenu = NSMenu()
    let about = appMenu.addItem(withTitle: "About The Gray Cut",
                                action: #selector(AppDelegate.showAbout), keyEquivalent: "")
    about.target = delegate
    appMenu.addItem(.separator())
    let settings = appMenu.addItem(withTitle: "Settings…",
                                   action: #selector(AppDelegate.showSettings), keyEquivalent: ",")
    settings.target = delegate
    appMenu.addItem(.separator())
    appMenu.addItem(withTitle: "Hide The Gray Cut", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
    let hideOthers = appMenu.addItem(withTitle: "Hide Others",
                                     action: #selector(NSApplication.hideOtherApplications(_:)), keyEquivalent: "h")
    hideOthers.keyEquivalentModifierMask = [.command, .option]
    appMenu.addItem(.separator())
    appMenu.addItem(withTitle: "Quit The Gray Cut", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
    main.addItem(NSMenuItem()); main.items[0].submenu = appMenu

    let fileMenu = NSMenu(title: "File")
    let newItem = fileMenu.addItem(withTitle: "New Project…",
                                   action: #selector(AppDelegate.newProjectPanel), keyEquivalent: "n")
    newItem.target = delegate
    let addItem = fileMenu.addItem(withTitle: "Add Files…",
                                   action: #selector(AppDelegate.openFileCommand), keyEquivalent: "o")
    addItem.target = delegate
    let openItem = fileMenu.addItem(withTitle: "Open Project…",
                                    action: #selector(AppDelegate.openProjectPanel), keyEquivalent: "o")
    openItem.target = delegate
    openItem.keyEquivalentModifierMask = [.command, .shift]
    let recentMenu = NSMenu(title: "Open Recent")
    recentMenu.delegate = delegate           // rebuilt from UserDefaults on every open
    let recentItem = NSMenuItem(title: "Open Recent", action: nil, keyEquivalent: "")
    recentItem.submenu = recentMenu
    fileMenu.addItem(recentItem)
    fileMenu.addItem(.separator())
    fileMenu.addItem(withTitle: "New Sequence…", action: #selector(AppDelegate.newSequenceCommand), keyEquivalent: "").target = delegate
    let mediaItem = fileMenu.addItem(withTitle: "Add Media…", action: #selector(AppDelegate.addMediaCommand), keyEquivalent: "i")
    mediaItem.target = delegate
    let graphicsItem = fileMenu.addItem(withTitle: "Import Motion Graphics…",
                                        action: #selector(AppDelegate.importMotionGraphicsCommand), keyEquivalent: "i")
    graphicsItem.keyEquivalentModifierMask = [.command, .shift]
    graphicsItem.target = delegate
    fileMenu.addItem(withTitle: "Align and Render Graphics", action: #selector(AppDelegate.alignGraphicsCommand), keyEquivalent: "").target = delegate
    fileMenu.addItem(withTitle: "Render All Graphics Again", action: #selector(AppDelegate.renderAllGraphicsCommand), keyEquivalent: "").target = delegate
    if UserDefaults.standard.bool(forKey: "graphicsDraftMenu") {
        fileMenu.addItem(withTitle: "Render Graphics Drafts", action: #selector(AppDelegate.renderGraphicsDraftsCommand), keyEquivalent: "").target = delegate
    }
    fileMenu.addItem(.separator())
    fileMenu.addItem(withTitle: "Close Window", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
    let fileItem = NSMenuItem(); fileItem.submenu = fileMenu; main.addItem(fileItem)

    let editMenu = NSMenu(title: "Edit")
    editMenu.addItem(withTitle: "Undo", action: #selector(AppDelegate.undoCommand), keyEquivalent: "z").target = delegate
    let redoItem = editMenu.addItem(withTitle: "Redo", action: #selector(AppDelegate.redoCommand), keyEquivalent: "Z")
    redoItem.target = delegate
    redoItem.keyEquivalentModifierMask = [.command, .shift]
    editMenu.addItem(.separator())
    editMenu.addItem(withTitle: "Cut", action: #selector(AppDelegate.cutClipsCommand), keyEquivalent: "x").target = delegate
    editMenu.addItem(withTitle: "Copy", action: #selector(AppDelegate.copyClipsCommand), keyEquivalent: "c").target = delegate
    editMenu.addItem(withTitle: "Paste", action: #selector(AppDelegate.pasteClipsCommand), keyEquivalent: "v").target = delegate
    let pasteInsert = editMenu.addItem(withTitle: "Paste Insert", action: #selector(AppDelegate.pasteInsertClipsCommand), keyEquivalent: "v")
    pasteInsert.target = delegate
    pasteInsert.keyEquivalentModifierMask = [.command, .shift]
    let selectItem = editMenu.addItem(withTitle: "Select All", action: #selector(AppDelegate.selectAllCommand), keyEquivalent: "a")
    selectItem.target = delegate
    editMenu.addItem(.separator())
    let chatItem = editMenu.addItem(withTitle: "Add to Chat", action: #selector(AppDelegate.addToChat), keyEquivalent: "j")
    chatItem.target = delegate
    chatItem.keyEquivalentModifierMask = [.command, .shift]
    let editItem = NSMenuItem(); editItem.submenu = editMenu; main.addItem(editItem)

    let clipItem = NSMenuItem(); clipItem.submenu = ClipMenu(target: delegate); main.addItem(clipItem)

    let timelineMenu = NSMenu(title: "Timeline")
    for command in TrackCommand.allCases {
        if [.rename, .moveUp, .delete].contains(command) { timelineMenu.addItem(.separator()) }
        let item = timelineMenu.addItem(withTitle: command.menuBarTitle, action: #selector(AppDelegate.trackCommand(_:)), keyEquivalent: command.menuBarKey)
        item.keyEquivalentModifierMask = command.modifiers
        item.tag = command.rawValue
        item.target = delegate
    }
    let timelineItem = NSMenuItem(); timelineItem.submenu = timelineMenu; main.addItem(timelineItem)

    let viewMenu = NSMenu(title: "View")
    for (title, key, tag) in [("Zoom In", "=", 1), ("Zoom Out", "-", -1), ("Zoom to Fit", "0", 0)] {
        let item = viewMenu.addItem(withTitle: title, action: #selector(AppDelegate.zoomTimeline(_:)), keyEquivalent: key)
        item.tag = tag
        item.target = delegate
    }
    viewMenu.addItem(.separator())
    viewMenu.addItem(withTitle: "Chat", action: #selector(AppDelegate.showChat), keyEquivalent: "j").target = delegate
    let viewItem = NSMenuItem(); viewItem.submenu = viewMenu; main.addItem(viewItem)

    let windowMenu = NSMenu(title: "Window")
    windowMenu.addItem(withTitle: "Minimize", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
    windowMenu.addItem(withTitle: "Zoom", action: #selector(NSWindow.performZoom(_:)), keyEquivalent: "")
    let windowItem = NSMenuItem(); windowItem.submenu = windowMenu; main.addItem(windowItem)
    app.windowsMenu = windowMenu

    let helpMenu = NSMenu(title: "Help")
    let helpItem = helpMenu.addItem(withTitle: "The Gray Cut Help",
                                    action: #selector(AppDelegate.showHelp), keyEquivalent: "?")
    helpItem.target = delegate
    let keysItem = helpMenu.addItem(withTitle: "Keyboard Shortcuts",
                                    action: #selector(AppDelegate.showShortcuts), keyEquivalent: "")
    keysItem.target = delegate
    helpMenu.addItem(withTitle: "Setup Checklist", action: #selector(AppDelegate.showSetupChecklist), keyEquivalent: "").target = delegate
    let helpTop = NSMenuItem(); helpTop.submenu = helpMenu; main.addItem(helpTop)
    app.helpMenu = helpMenu

    return main
}

final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate, NSMenuItemValidation, NSWindowDelegate {
    var model: AppModel!            // built in didFinishLaunching (a @MainActor context)
    var window: NSWindow!
    var welcome: NSWindow!
    lazy var checklist = MainActor.assumeIsolated { SetupChecklist() }
    // A panel never keeps the app open after the last window closes.
    private(set) lazy var checklistWindow: NSPanel = {
        let panel = NSPanel(contentViewController: NSHostingController(rootView: SetupChecklistView(
            checklist: checklist, done: { [unowned self] in checklistWindow.close() })))
        panel.styleMask = [.titled, .closable]
        panel.title = "Setup Checklist"
        panel.isReleasedWhenClosed = false
        panel.hidesOnDeactivate = false
        return panel
    }()

    func applicationDidFinishLaunching(_ notification: Notification) {
        let model = AppModel()
        self.model = model
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1120, height: 780),
                          styleMask: [.titled, .closable, .resizable, .miniaturizable, .fullSizeContentView],
                          backing: .buffered, defer: false)
        window.titlebarAppearsTransparent = true
        window.titleVisibility = .hidden
        window.toolbar = NSToolbar()
        window.toolbarStyle = .unified
        window.center()                             // default position for the first-ever launch
        window.setFrameAutosaveName("main")         // restores the last size/position, persists changes
        window.title = "The Gray Cut"
        window.delegate = self
        window.contentView = TitlebarHostingView(rootView: RootView().environmentObject(model))
        welcome = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 700, height: 440),
                           styleMask: [.titled, .closable], backing: .buffered, defer: false)
        welcome.title = "The Gray Cut"
        welcome.isReleasedWhenClosed = false
        welcome.contentView = NSHostingView(rootView: WelcomeView(
            newProject: { [unowned self] in newProjectPanel() },
            open: { [unowned self] in openProjectPanel() },
            openRecent: { [unowned self] in openRecentPath($0) }))
        welcome.center()
        welcome.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        Task { @MainActor in
            guard await checklist.needsAttentionOnStart() else { return }
            centerChecklist()
            checklistWindow.makeKeyAndOrderFront(nil)
        }

        // Clicking outside a focused text field ends editing, so space regains
        // its play/pause role — SwiftUI never drops focus on its own here.
        NSEvent.addLocalMonitorForEvents(matching: .leftMouseDown) { [weak self] event in
            if let window = self?.window, event.window === window,
               let editor = window.firstResponder as? NSTextView, editor.isFieldEditor,
               !editor.bounds.contains(editor.convert(event.locationInWindow, from: nil)) {
                window.makeFirstResponder(nil)
            }
            return event
        }
    }

    @objc func showAbout() {
        NSApp.orderFrontStandardAboutPanel(options: [.applicationName: "The Gray Cut"])
    }

    @objc func showChat() { MainActor.assumeIsolated { model.openChat() } }
    @objc func addToChat() { MainActor.assumeIsolated { model.addToChat(model.chatSelectionTarget) } }

    @objc func showSettings() {
        MainActor.assumeIsolated { model.showTuning = true }        // menu actions fire on main
        showMain()
    }

    @objc func showHelp() {
        MainActor.assumeIsolated { model.openHelp(.overview) }
        showMain()
    }

    @objc func showSetupChecklist() {
        centerChecklist()
        checklistWindow.makeKeyAndOrderFront(nil)
        Task { @MainActor in
            await checklist.check()
            centerChecklist()
        }
    }

    private func centerChecklist() {
        checklistWindow.layoutIfNeeded()
        checklistWindow.center()
    }

    @objc func showShortcuts() {
        MainActor.assumeIsolated { model.openHelp(.shortcuts) }
        showMain()
    }

    @objc func newProjectPanel() {
        // fresh setup screen; the bundle is created by the setup flow's own save
        // panel once a new script + takes are dropped
        MainActor.assumeIsolated { model.resetToSetup() }           // menu actions fire on main
        showMain()
    }

    func showMain() {
        window.makeKeyAndOrderFront(nil)
        welcome.orderOut(nil)
    }

    func validateMenuItem(_ menuItem: NSMenuItem) -> Bool {
        MainActor.assumeIsolated {
            if [#selector(undoCommand), #selector(redoCommand)].contains(menuItem.action) {
                let redo = menuItem.action == #selector(redoCommand)
                if let text = focusedText {
                    return redo ? text.undoManager?.canRedo == true : text.undoManager?.canUndo == true
                }
                return NSApp.keyWindow != nil && NSApp.keyWindow === window && window?.attachedSheet == nil && model.phase == .review
                    && model.engine != nil && !model.aiBusy && !model.fillOrMapBusy && !model.coveragePlanning
                    && (redo ? model.canRedo : model.canUndo)
            }
            if menuItem.action == #selector(openFileCommand) {
                menuItem.title = model.usesMixedProjectSetup ? "Add Files…" : "Open Project…"
                return !model.inspectingNewProject
            }
            if [#selector(openProjectPanel), #selector(openRecent(_:)), #selector(newProjectPanel)].contains(menuItem.action) {
                return !model.inspectingNewProject
            }
            if [#selector(importMotionGraphicsCommand), #selector(alignGraphicsCommand), #selector(renderAllGraphicsCommand),
                #selector(renderGraphicsDraftsCommand)].contains(menuItem.action) { menuItem.isHidden = !model.has("motion_graphics") }
            if menuItem.action == #selector(newSequenceCommand) {
                menuItem.toolTip = model.sequenceBlocker
                return model.sequenceBlocker == nil && window?.attachedSheet == nil
            }
            if menuItem.action == #selector(addMediaCommand) { return model.phase == .review && model.canEditTimeline }
            if menuItem.action == #selector(importMotionGraphicsCommand) {
                return model.phase == .review && model.canEditTimeline && model.importMotionGraphicsBlocker == nil
            }
            if menuItem.action == #selector(alignGraphicsCommand) || menuItem.action == #selector(renderGraphicsDraftsCommand) {
                return model.phase == .review && model.graphicsRenderBlocker(only: nil) == nil
            }
            if menuItem.action == #selector(renderAllGraphicsCommand) {
                return model.phase == .review && model.graphicsRenderBlocker(only: nil, forced: true) == nil
            }
            if menuItem.action == #selector(trackCommand(_:)), let command = TrackCommand(rawValue: menuItem.tag) {
                let track = model.selectedTrack
                let on = command == .mute ? track?.muted : command == .solo ? track.map { model.soloTrackIDs.contains($0.id) } : nil
                menuItem.state = on == true ? .on : .off
                return track.map(command.applies) == true && model.canEditTimeline && !(NSApp.keyWindow?.firstResponder is NSTextView)
            }
            if let command = menuItem.representedObject as? ClipCommand {
                menuItem.title = model.menuTitle(command)
                menuItem.state = command == .talkingHead && model.canPerform(command) && model.selectedOverlay?.talkingHead == true ? .on : .off
                menuItem.isHidden = command.needsScreencasts && !model.has("screencast")
                return NSApp.keyWindow === window && window?.attachedSheet == nil && model.canPerform(command)
            }
            if [#selector(showChat), #selector(addToChat)].contains(menuItem.action) { return model.phase == .review }
            if menuItem.action == #selector(zoomTimeline(_:)) {
                return model.phase == .review && model.timeline?.trackLayout != nil && NSApp.keyWindow === window && !(window.firstResponder is NSTextView)
            }
            return true
        }
    }

    @objc func openFileCommand() {
        MainActor.assumeIsolated {
            if model.usesMixedProjectSetup { showMain(); model.pickNewProjectFiles() }
            else { openProjectPanel() }
        }
    }

    @objc func newSequenceCommand() { MainActor.assumeIsolated { showMain(); model.showNewSequence = true } }

    @objc func addMediaCommand() { MainActor.assumeIsolated { model.chooseProjectMedia() } }

    @objc func importMotionGraphicsCommand() { MainActor.assumeIsolated { model.chooseMotionGraphics() } }

    @objc func alignGraphicsCommand() { MainActor.assumeIsolated { model.startGraphicsRun() } }

    @objc func renderAllGraphicsCommand() { MainActor.assumeIsolated { model.startGraphicsRun(all: true) } }

    @objc func renderGraphicsDraftsCommand() { MainActor.assumeIsolated { model.startGraphicsRun(draft: true) } }

    @objc func trackCommand(_ sender: NSMenuItem) {
        MainActor.assumeIsolated {
            if let command = TrackCommand(rawValue: sender.tag), let track = model.selectedTrack { model.perform(command, on: track) }
        }
    }

    @objc func clipCommand(_ sender: NSMenuItem) {
        MainActor.assumeIsolated {
            if let command = sender.representedObject as? ClipCommand { model.perform(command) }
        }
    }

    @objc func zoomTimeline(_ sender: NSMenuItem) {
        MainActor.assumeIsolated {
            model.timelineZoom.zoom(by: sender.tag == 0 ? 0 : pow(1.25, Double(sender.tag)), playheadS: model.playheadS)
        }
    }

    @objc func selectAllCommand() {
        selectAll(in: NSApp.keyWindow ?? window)
    }

    private var focusedText: NSResponder? {
        let responder = NSApp.keyWindow?.firstResponder
        if responder is NSTextView || responder is NSTextField { return responder }
        return nil
    }

    @objc func undoCommand() { historyCommand(redo: false) }
    @objc func redoCommand() { historyCommand(redo: true) }

    private func historyCommand(redo: Bool) {
        if let text = focusedText {
            if redo { text.undoManager?.redo() } else { text.undoManager?.undo() }
            return
        }
        MainActor.assumeIsolated {
            guard let active = NSApp.keyWindow, active === window, active.attachedSheet == nil, model.phase == .review else { return }
            if redo { model.redo() } else { model.undo() }
        }
    }

    @objc func copyClipsCommand() { clipboardCommand(.copy, textAction: #selector(NSText.copy(_:))) }
    @objc func cutClipsCommand() { clipboardCommand(.cut, textAction: #selector(NSText.cut(_:))) }
    @objc func pasteClipsCommand() { clipboardCommand(.paste, textAction: #selector(NSText.paste(_:))) }
    @objc func pasteInsertClipsCommand() { clipboardCommand(.pasteInsert, textAction: nil) }

    private func clipboardCommand(_ command: ClipClipboardCommand, textAction: Selector?) {
        let active = NSApp.keyWindow
        if let textAction, let text = active?.firstResponder as? NSText {
            _ = text.tryToPerform(textAction, with: nil)
            return
        }
        MainActor.assumeIsolated {
            guard active === window else { return }
            _ = model.performClipboard(command, in: active)
        }
    }

    func selectAll(in activeWindow: NSWindow?) {
        if let text = activeWindow?.firstResponder as? NSTextView { text.selectAll(nil); return }
        if let text = activeWindow?.firstResponder as? NSText { text.selectAll(nil); return }
        MainActor.assumeIsolated {
            if activeWindow === window, model.usesMixedProjectSetup { model.newProjectMedia.selection = Set(model.newProjectMedia.allURLs) }
            else { NSApp.sendAction(#selector(NSText.selectAll(_:)), to: nil, from: nil) }
        }
    }

    @objc func openProjectPanel() {
        guard MainActor.assumeIsolated({ !model.inspectingNewProject }) else { return }
        let p = NSOpenPanel()
        p.canChooseDirectories = true
        p.canChooseFiles = false
        p.prompt = "Open"
        if p.runModal() == .OK, let u = p.url {
            MainActor.assumeIsolated { model.openProject(at: u) }   // menu actions fire on main
            showMain()
        }
    }

    // Open Recent — rebuilt from the MRU list each time the submenu opens, so no
    // cross-object wiring: Model records paths, this just reads them.
    func menuNeedsUpdate(_ menu: NSMenu) {
        menu.removeAllItems()
        let paths = AppModel.recentProjects
        for p in paths {
            let item = NSMenuItem(title: (p as NSString).lastPathComponent,
                                  action: #selector(openRecent(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = p
            menu.addItem(item)
        }
        if paths.isEmpty {
            menu.addItem(NSMenuItem(title: "No Recent Projects", action: nil, keyEquivalent: ""))
        } else {
            menu.addItem(.separator())
            let clear = NSMenuItem(title: "Clear Menu", action: #selector(clearRecent), keyEquivalent: "")
            clear.target = self
            menu.addItem(clear)
        }
    }

    @objc func openRecent(_ sender: NSMenuItem) {
        guard let p = sender.representedObject as? String else { return }
        openRecentPath(p)
    }

    func openRecentPath(_ p: String) {
        MainActor.assumeIsolated { model.openProject(at: URL(fileURLWithPath: p)) }
        showMain()
    }

    @objc func clearRecent() {
        UserDefaults.standard.removeObject(forKey: "recentProjects")
        UserDefaults.standard.removeObject(forKey: "recentProjectDates")
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        MainActor.assumeIsolated {
            if model.graphicsRun?.state == .placing {
                let jobs = model.runningJobs
                guard jobs.isEmpty || model.confirmStopJobs(jobs, "quit") else { return .terminateCancel }
                guard model.graphicsRun?.state == .placing else { return .terminateNow }
                model.quitAfterGraphicsImport = true
                return .terminateLater
            }
            return model.mayStopJobs("quit") ? .terminateNow : .terminateCancel
        }
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        guard sender === window else { return true }
        return MainActor.assumeIsolated {
            let busy = !model.runningJobs.isEmpty
            guard model.mayStopJobs("quit") else { return false }
            if busy { model.closeProject() }
            return true
        }
    }
    func applicationWillTerminate(_ notification: Notification) { model?.teardown() }
}
