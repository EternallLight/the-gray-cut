// Headless coordinator drive — Phase 4b verification. Exercises the SAME
// EngineClient the GUI uses against the real `graycut serve`: open → align →
// timeline.get → script.get → build the AVMutableComposition → export, asserting
// real, valid results. Analog of the 4a spike's --probe. Defaults to the cmux
// fixture + warm .graycut-run cache so it runs in ~1s from the repo root:
//
//     ./.build/debug/thegraycut --drive
//
// Override with --script PATH --project DIR --inputs A.mp4 B.mp4 …

import AVFoundation
import Foundation

func writePreviewAudio(_ timelinePath: String, _ outputPath: String) -> Int32 {
    do {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let timeline = try decoder.decode(Timeline.self, from: Data(contentsOf: URL(fileURLWithPath: timelinePath)))
        let built = try buildComposition(timeline)
        let reader = try AVAssetReader(asset: built.comp)
        let audio = AVAssetReaderAudioMixOutput(audioTracks: built.comp.tracks(withMediaType: .audio),
            audioSettings: [AVFormatIDKey: kAudioFormatLinearPCM, AVSampleRateKey: 48000,
                            AVNumberOfChannelsKey: 2, AVLinearPCMBitDepthKey: 16,
                            AVLinearPCMIsFloatKey: false, AVLinearPCMIsBigEndianKey: false,
                            AVLinearPCMIsNonInterleaved: false])
        audio.audioMix = built.audio
        guard reader.canAdd(audio) else { throw AppError("Cannot read preview audio") }
        reader.add(audio)
        guard FileManager.default.createFile(atPath: outputPath, contents: nil) else {
            throw AppError("Cannot create preview audio output")
        }
        let output = try FileHandle(forWritingTo: URL(fileURLWithPath: outputPath))
        defer { try? output.close() }
        guard reader.startReading() else { throw reader.error ?? AppError("Preview audio reader failed") }
        while let sample = audio.copyNextSampleBuffer() {
            guard let block = CMSampleBufferGetDataBuffer(sample) else { throw AppError("Preview audio has no sample data") }
            let length = CMBlockBufferGetDataLength(block)
            if length == 0 { continue }
            var data = Data(count: length)
            let status = data.withUnsafeMutableBytes {
                CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: length, destination: $0.baseAddress!)
            }
            guard status == noErr else { throw AppError("Could not copy preview audio samples: \(status)") }
            try output.write(contentsOf: data)
        }
        guard reader.status == .completed else { throw reader.error ?? AppError("Preview audio reader did not finish") }
        print("Preview audio written: 48 kHz stereo, signed 16-bit PCM")
        return 0
    } catch {
        print("Preview audio check failed: \(error)")
        return 1
    }
}

@MainActor
func runFileRemovalSelfCheck() -> Bool {
    guard runTuningResetSelfCheck() else { return false }
    guard runProjectCreationSelfCheck() else { return false }
    guard runVideoFolderSelfCheck() else { return false }
    guard runChapterExportSelfCheck() else { return false }
    guard runGraphicsRunSelfCheck() else { return false }
    guard runScreencastExportSelfCheck() else { return false }
    guard runScreencastSwitchSelfCheck() else { return false }
    guard runFootageMapSelfCheck() else { return false }
    guard runRecordListSelfCheck() else { return false }
    guard runBriefFolderSelfCheck() else { return false }
    let directory = FileManager.default.temporaryDirectory
        .appendingPathComponent("graycut-removal-\(UUID().uuidString)")
    do {
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        func check(_ condition: Bool, _ message: String) throws {
            guard condition else { throw AppError(message) }
        }
        let script = directory.appendingPathComponent("source.md")
        let takes = ["1.mp4", "2.mp4"].map { directory.appendingPathComponent($0) }
        try "Original script".write(to: script, atomically: true, encoding: .utf8)
        for take in takes { try Data().write(to: take) }
        for other in [directory.appendingPathComponent("1.mov"), directory.appendingPathComponent("other/1.mp4")] {
            let destination = directory.appendingPathComponent("collision.thegraycut")
            do {
                _ = try ProjectBundle.create(at: destination, scriptSource: script, inputs: [takes[0], other])
                throw AppError("Colliding recording IDs were accepted")
            } catch {
                try check(String(describing: error).contains(takes[0].path)
                          && String(describing: error).contains(other.path), "Collision error did not name both paths")
            }
            try check(!FileManager.default.fileExists(atPath: destination.path), "Collision created a partial project")
        }
        let model = AppModel()
        model.addFiles(takes + [script])
        try check(model.removeFiles([takes[0], script]) && model.inputURLs == [takes[1]]
                  && model.scriptURL == nil, "fresh imports were not removed")
        let (bundle, meta) = try ProjectBundle.create(
            at: directory.appendingPathComponent("test.thegraycut"), scriptSource: script, inputs: takes)
        let savedMeta = try Data(contentsOf: bundle.metaPath)
        do {
            _ = try ProjectBundle.create(at: bundle.dir, scriptSource: nil, inputs: [takes[0], takes[0]])
            throw AppError("Repeated recording was accepted")
        } catch {
            try check(String(describing: error).contains(takes[0].path), "Repeated recording error omitted its path")
        }
        try check(try Data(contentsOf: bundle.metaPath) == savedMeta
                  && String(contentsOf: bundle.scriptPath) == "Original script", "Collision changed an existing project")
        model.adopt(bundle, meta)
        model.inputURLs = takes
        model.scriptURL = bundle.scriptPath
        model.applyRunFailure(AppError("Test failure"), engine: .local)
        try check(model.removeFiles([takes[0], bundle.scriptPath]), "project removal failed")
        let (_, reopened) = try ProjectBundle.open(bundle.dir)
        try check(reopened.inputs == [takes[1].path] && reopened.script == nil,
                  "reopening restored removed files")
        try check(model.inputURLs == [takes[1]] && model.scriptURL == nil && model.canRun,
                  "removal did not update the retry state")
        try check(try String(contentsOf: script) == "Original script"
                  && takes.allSatisfy { FileManager.default.fileExists(atPath: $0.path) },
                  "removal deleted original files")
        let backup = directory.appendingPathComponent("saved.json")
        try FileManager.default.moveItem(at: bundle.metaPath, to: backup)
        try FileManager.default.createDirectory(at: bundle.metaPath, withIntermediateDirectories: false)
        try check(!model.removeFiles([takes[1]]) && model.inputURLs == [takes[1]]
                  && model.errorMessage?.hasPrefix("Could not remove files") == true,
                  "a failed save removed the file or hid the error")
        try FileManager.default.removeItem(at: bundle.metaPath)
        try FileManager.default.moveItem(at: backup, to: bundle.metaPath)
        try check(model.removeFiles([takes[1]]) && model.inputURLs.isEmpty && !model.canRun,
                  "retrying removal did not empty the project")
        let (_, empty) = try ProjectBundle.open(bundle.dir)
        try check(empty.inputs.isEmpty && empty.script == nil,
                  "removing the last take restored stale metadata")
        try check(model.removeFiles([]), "empty selection should do nothing")
        print("PASS  file removal persists, preserves originals, and retains files on save failure")
        func projectFiles() throws -> [String: Data?] {
            Dictionary(uniqueKeysWithValues: try FileManager.default.subpathsOfDirectory(atPath: bundle.dir.path)
                .map { ($0, try? Data(contentsOf: bundle.dir.appendingPathComponent($0))) })
        }
        func finishRun(_ label: String) throws {
            try check(model.run(), "the run \(label) did not start")
            let deadline = Date().addingTimeInterval(10)
            while model.runTask != nil, Date() < deadline { RunLoop.main.run(until: Date().addingTimeInterval(0.01)) }
            try check(model.runTask == nil, "the run \(label) did not finish")
        }
        let rpc = RunOwnershipRPC(heldMethod: "")
        let working = { EngineClient(requestHandler: { method, params in try await rpc.call(method, params) }) }
        model.engineFactory = working
        let added = directory.appendingPathComponent("added.md")
        let addedBytes = Data([0xEF, 0xBB, 0xBF] + Array("Added script".utf8))
        try addedBytes.write(to: added)
        let untouched = try projectFiles()
        model.addFiles([added])
        try check(model.scriptURL == added && projectFiles() == untouched, "picking a script changed the project before a run")
        try finishRun("with the added script")
        let (_, scripted) = try ProjectBundle.open(bundle.dir)
        try check(model.phase == .review && scripted.script == "script.md" && model.scriptURL == bundle.scriptPath
                  && Data(contentsOf: bundle.scriptPath) == addedBytes,
                  "a script added to an open project was not saved byte for byte after its run")
        let replacement = directory.appendingPathComponent("replacement.txt")
        try "Replacement script".write(to: replacement, atomically: true, encoding: .utf8)
        model.addFiles([replacement])
        let refusal = RpcError(code: -32005, message: "The script changed after cue corrections.")
        model.engineFactory = { EngineClient(requestHandler: { method, params in
            if method == "align" { throw refusal }
            return try await rpc.call(method, params)
        }) }
        try finishRun("the engine refuses")
        try check(model.errorMessage == refusal.message && model.scriptURL == replacement
                  && Data(contentsOf: bundle.scriptPath) == addedBytes,
                  "a refused run replaced the saved script or hid the error")
        model.engineFactory = { EngineClient(requestHandler: { method, params in
            if method == "align" { try Data("Edited during the run".utf8).write(to: replacement) }
            return try await rpc.call(method, params)
        }) }
        try finishRun("with the replacement script")
        let (_, replaced) = try ProjectBundle.open(bundle.dir)
        try check(model.phase == .review && replaced.script == "script.md" && model.scriptURL == bundle.scriptPath
                  && String(contentsOf: bundle.scriptPath) == "Replacement script",
                  "a replaced script was not saved as it was when its run started")
        model.engineFactory = working
        let mapping = bundle.dir.appendingPathComponent("section-script.json")
        try Data().write(to: mapping)
        try finishRun("with the project's own script")
        try check(FileManager.default.fileExists(atPath: mapping.path),
                  "a run with the project's own script dropped its section mapping")
        let ownBytes = try Data(contentsOf: bundle.scriptPath)
        try check(model.removeFiles([bundle.scriptPath]) && ProjectBundle.open(bundle.dir).1.script == nil
                  && Data(contentsOf: bundle.scriptPath) == ownBytes, "removing the script did not leave its file unnamed on disk")
        func editingDuringRun(_ text: String) -> () -> EngineClient {
            { EngineClient(requestHandler: { method, params in
                if method == "align" { try Data(text.utf8).write(to: bundle.scriptPath) }
                return try await rpc.call(method, params)
            }) }
        }
        model.addFiles([bundle.scriptPath])
        model.engineFactory = editingDuringRun("Edited after the script was picked again")
        try finishRun("with the removed script picked again")
        let (_, repicked) = try ProjectBundle.open(bundle.dir)
        try check(model.phase == .review && repicked.script == "script.md" && model.scriptURL == bundle.scriptPath
                  && String(contentsOf: bundle.scriptPath) == "Edited after the script was picked again"
                  && FileManager.default.fileExists(atPath: mapping.path),
                  "a removed script picked again lost its name, an edit made during the run, or its section mapping")
        let link = directory.appendingPathComponent("link")
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: bundle.dir)
        model.addFiles([link.appendingPathComponent("script.md")])
        model.engineFactory = editingDuringRun("Edited after the script was picked through a link")
        try finishRun("with the project's script picked through a link")
        try check(model.phase == .review
                  && String(contentsOf: bundle.scriptPath) == "Edited after the script was picked through a link"
                  && FileManager.default.fileExists(atPath: mapping.path),
                  "the project's own script picked through a link lost an edit made during the run or its section mapping")
        print("PASS  a picked script is saved after a run that worked, and a refused run keeps the old one")
        return true
    } catch {
        print("FAIL  file removal: \(error)")
        return false
    }
}

func runExportSelfCheck() -> Bool {
    let directory = FileManager.default.temporaryDirectory
        .appendingPathComponent("graycut-export-\(UUID().uuidString)")
    do {
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let expected = ["Demo.xml", "Demo Resolve.xml", "Demo.otio", "Demo subtitles.srt", "Demo subtitles.txt",
                        "Demo words.srt", "Demo words.txt", "chapters.txt", "screencasts.txt", "footage map.txt", "Demo.mp4"]
        let names = ExportKind.allCases.map { $0.filename(project: "Demo") }
        guard names == expected else { print("FAIL  export filenames: \(names)"); return false }
        for kind in ExportKind.allCases {
            let original = kind.destination(in: directory, project: "Demo")
            for suffix in 0...2 {
                let url = kind.destination(in: directory, project: "Demo")
                let name = suffix == 0 ? original.lastPathComponent
                    : "\(original.deletingPathExtension().lastPathComponent) (\(suffix)).\(original.pathExtension)"
                guard url.lastPathComponent == name,
                      url.deletingLastPathComponent().path == directory.path else { return false }
                try Data("file \(suffix)".utf8).write(to: url)
            }
            guard try String(contentsOf: original) == "file 0" else { return false }
        }
        print("PASS  all export formats keep existing files and use numbered names")
        for (kind, stem) in [(ExportKind.xml, "Demo"), (.resolve, "Demo Resolve")] {
            for companion in ["\(stem) finishing.json", "\(stem) redactions.json"] {
                let folder = directory.appendingPathComponent(companion)
                try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
                try Data().write(to: folder.appendingPathComponent(companion))
                let names = [ExportKind.xml, .resolve].map { $0.destination(in: folder, project: "Demo").lastPathComponent }
                let wanted = [ExportKind.xml, .resolve].map { $0 == kind ? "\(stem) (1).xml" : $0.filename(project: "Demo") }
                guard names == wanted else { print("FAIL  XML exports next to \(companion): \(names)"); return false }
            }
        }
        print("PASS  an XML export keeps an old finishing or redactions file")
        return true
    } catch {
        print("FAIL  export filenames: \(error)")
        return false
    }
}

@MainActor
func runWordSelfCheck() -> Bool {
    let model = AppModel()
    let words = [
        OutputWord(startMs: 0, endMs: 100, text: "Alpha", spanId: 0,
                   scriptIdx: 0, charLo: 0, charHi: 5, segId: "merged"),
        OutputWord(startMs: 100, endMs: 300, text: "beta", spanId: 1,
                   scriptIdx: 1, charLo: 0, charHi: 4, segId: "merged"),
        OutputWord(startMs: 300, endMs: 1000, text: "gamma.", spanId: 1,
                   scriptIdx: 2, charLo: 5, charHi: 11, segId: "merged")
    ]
    model.adopt(words: words)
    for (ms, expected) in [(0, 0), (100, 1), (250, 1), (300, 2), (900, 2), (50, 0)] {
        model.seek(toSeconds: Double(ms) / 1000)
        guard model.activeWordIdx == expected,
              model.activeSpanId == words[expected].spanId else {
            print("FAIL  word highlight or merged sentence at \(ms) ms")
            return false
        }
    }
    model.seek(toSeconds: 1)
    guard model.activeWordIdx == nil else { return false }
    model.seek(toSeconds: 0.25)
    model.adopt(words: [])
    guard model.activeWordIdx == nil else { return false }
    model.adopt(words: words)
    guard model.activeWordIdx == 1, model.activeSpanId == 1 else { return false }
    print("PASS  word highlighting follows scrubs, merged sentences, edits, and undo")
    return true
}

private struct InitResult: Decodable {
    struct Info: Decodable { let name: String; let version: String }
    let serverInfo: Info
}

// The sequence <duration> is the first <duration> element in the xmeml — enough
// to prove an export grew after an edit without pulling in an XML parser.
private func seqDuration(_ xml: String) -> Int? {
    guard let lo = xml.range(of: "<duration>"), let hi = xml.range(of: "</duration>", range: lo.upperBound..<xml.endIndex)
    else { return nil }
    return Int(xml[lo.upperBound..<hi.lowerBound])
}

private func lastCueEndMs(_ srt: String) -> Int? {
    guard let arrow = srt.components(separatedBy: "\n").last(where: { $0.contains(" --> ") })
    else { return nil }
    let stamp = arrow.components(separatedBy: " --> ")[1].trimmingCharacters(in: .whitespaces)
    let parts = stamp.components(separatedBy: CharacterSet(charactersIn: ":,")).compactMap(Int.init)
    guard parts.count == 4 else { return nil }
    return ((parts[0] * 60 + parts[1]) * 60 + parts[2]) * 1000 + parts[3]
}

// App-scoped settings round trip.
//
// The checks that touch UserDefaults run in a SHORT-LIVED CHILD PROCESS
// (`thegraycut --settings-selfcheck <suite>`, below), never in this one. That is
// deliberate: cfprefsd owns the on-disk plist for a preferences domain and
// flushes it asynchronously when the owning process exits, so a long-running
// process (this drive, ~40s of engine work) cannot delete its own scratch
// domain's file — the daemon just writes it back at exit. With the writer dead
// before cleanup starts, `defaults delete` + unlink sticks.
//
// It also makes the persistence proof stronger: the process that reads the
// choice back is a different process from the one that wrote it, and the writer
// has fully exited — exactly the quit-and-relaunch case.
private func driveAppSettingsChecks(_ check: (String, Bool) -> Void) {
    let suite = "com.eternalllight.thegraycut.drivecheck-\(getpid())"
    let plist = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Preferences/\(suite).plist")

    func run(_ tool: String, _ args: [String]) -> (Int32, String) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: tool)
        p.arguments = args
        let pipe = Pipe()
        p.standardOutput = pipe
        p.standardError = FileHandle.nullDevice
        guard (try? p.run()) != nil else { return (-1, "") }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        p.waitUntilExit()
        return (p.terminationStatus,
                String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines))
    }

    // The child creates these to exercise the new-project folder preference and
    // the "would-be bundle"; the parent owns removing them.
    let newProjectDir = URL(fileURLWithPath: NSTemporaryDirectory())
        .appendingPathComponent("\(suite)-newproject")

    defer {
        // The writer is long gone by now, so the daemon has nothing left to
        // flush: forget the domain, then remove the file it wrote.
        _ = run("/usr/bin/defaults", ["delete", suite])
        try? FileManager.default.removeItem(at: plist)
        try? FileManager.default.removeItem(at: newProjectDir)
        try? FileManager.default.removeItem(at: URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("\(suite)-project"))
        check("app settings: drive left nothing in ~/Library/Preferences or the temp dir",
              !FileManager.default.fileExists(atPath: plist.path)
              && !FileManager.default.fileExists(atPath: newProjectDir.path))
    }

    let selfPath = Bundle.main.executablePath ?? CommandLine.arguments[0]
    let (rc, out) = run(selfPath, ["--settings-selfcheck", suite])
    if !out.isEmpty { print(out) }
    check("app settings: store self-check subprocess passed", rc == 0)

    // A separate process, after the writer has exited, still sees the choice.
    let (_, external) = run("/usr/bin/defaults", ["read", suite, AppSettings.engineKey])
    check("app settings: another process reads the choice back after the writer exited (\"\(external)\")",
          external == "elevenlabs")

    // Quit-and-relaunch: a value saved by a process that never had a project
    // open is still in effect for the next one. Read with `defaults`, never by
    // opening the suite here — see driveAppSettingsChecks for why.
    let (_, externalDir) = run("/usr/bin/defaults",
                               ["read", suite, AppSettings.newProjectDirectoryKey])
    check("app settings: a setting saved with no project open survives the writing process exiting "
          + "(\"\(externalDir)\")",
          externalDir == newProjectDir.path)
}

@MainActor
func runTuningResetSelfCheck() -> Bool {
    let fm = FileManager.default
    let directory = fm.temporaryDirectory.appendingPathComponent("graycut-tuning-reset-\(UUID().uuidString)")
    do {
        try fm.createDirectory(at: directory, withIntermediateDirectories: true)
        defer {
            try? fm.setAttributes([.posixPermissions: 0o755], ofItemAtPath: directory.path)
            try? fm.removeItem(at: directory)
        }
        func check(_ condition: Bool, _ message: String) throws {
            guard condition else { throw AppError(message) }
            print("PASS  \(message)")
        }
        let settings = directory.appendingPathComponent("settings.json")
        let overrides = ["pause_after_sentence_ms": 999.0]
        for reprocess in [false, true] {
            let expected: SettingsSaveOutcome = reprocess ? .savedAndReprocessing : .saved
            try EngineTuning.save(overrides, to: settings)
            try check(EngineTuning.commit([:], to: settings, reprocess: reprocess) == expected
                      && !fm.fileExists(atPath: settings.path), "Tuning reset removes saved overrides")
            try check(EngineTuning.commit([:], to: settings, reprocess: reprocess) == expected,
                      "Tuning reset succeeds when settings are already missing")
        }
        try EngineTuning.save(overrides, to: settings)
        let saved = try Data(contentsOf: settings)
        try fm.setAttributes([.posixPermissions: 0o555], ofItemAtPath: directory.path)
        var deletionFailed = false
        do { try EngineTuning.save([:], to: settings) }
        catch { deletionFailed = true }
        try check(deletionFailed, "Tuning reset throws when the directory is unwritable")
        for reprocess in [false, true] {
            let outcome = EngineTuning.commit([:], to: settings, reprocess: reprocess)
            guard case .failed = outcome else { throw AppError("Tuning reset reported \(outcome) after a failed delete") }
            try check(!outcome.wrote && (try Data(contentsOf: settings)) == saved,
                      "Failed tuning reset preserves the saved file")
        }
        let model = AppModel()
        model.adopt(ProjectBundle(dir: directory),
                    ProjectMeta(name: "Reset", inputs: [], script: nil, lastRun: nil))
        model.inputURLs = [directory.appendingPathComponent("synthetic.mp4")]
        var engineStarts = 0
        model.engineFactory = {
            engineStarts += 1
            return EngineClient(requestHandler: { _, _ in throw AppError("Unexpected reprocessing") })
        }
        let outcome = model.saveTuning([:], reprocess: true)
        guard case .failed = outcome else { throw AppError("The model accepted a failed tuning reset") }
        try check(engineStarts == 0 && model.runTask == nil && model.phase == .setup
                  && model.errorMessage?.hasPrefix("couldn't save settings:") == true,
                  "Failed tuning reset reports the error without starting reprocessing")
        return true
    } catch {
        print("FAIL  Tuning reset: \(error)")
        return false
    }
}

/// Hidden headless verification mode (not reachable from the UI): exercises the
/// app-scoped store against a throwaway defaults suite and exits. Run by
/// `--drive`; see driveAppSettingsChecks for why it must be its own process.
/// Leaves the suite holding "elevenlabs" so the caller can prove it hit disk.
func runSettingsSelfCheck(_ suite: String) -> Int32 {
    var ok = true
    func check(_ label: String, _ cond: Bool) {
        print("\(cond ? "PASS" : "FAIL")  \(label)")
        if !cond { ok = false }
    }
    guard let defaults = UserDefaults(suiteName: suite) else {
        check("app settings: scratch defaults suite", false)
        return 1
    }

    check("app settings: fresh install with nothing stored is the local engine",
          AppSettings.storedEngine(in: defaults) == .local
          && AppSettings(defaults: defaults).transcriptionEngine == .local)

    let store = AppSettings(defaults: defaults)
    store.transcriptionEngine = .elevenlabs
    check("app settings: choice persists as the contract identifier in UserDefaults",
          defaults.object(forKey: AppSettings.engineKey) as? String == "elevenlabs"
          && AppSettings.storedEngine(in: defaults) == .elevenlabs)

    defaults.set("warp-drive-whisper", forKey: AppSettings.engineKey)
    check("app settings: unrecognised identifier falls back to local",
          AppSettings.storedEngine(in: defaults) == .local
          && AppSettings(defaults: defaults).transcriptionEngine == .local)

    defaults.set(["not": "a string"], forKey: AppSettings.engineKey)
    check("app settings: corrupt non-string value falls back to local",
          AppSettings.storedEngine(in: defaults) == .local)

    defaults.removeObject(forKey: AppSettings.engineKey)
    check("app settings: cleared choice is the local engine again",
          AppSettings.storedEngine(in: defaults) == .local)

    let fontKey = AppSettings.shortsCaptionFontKey, colourKey = AppSettings.shortsSpokenColorKey
    defaults.removeObject(forKey: fontKey)
    defaults.removeObject(forKey: colourKey)
    let freshShorts = AppSettings(defaults: defaults)
    check("shorts style: nothing stored reads as DM Sans and #FFBE4B",
          AppSettings.shortsCaptionStyle(in: defaults) == ShortsCaptionStyle(font: "DM Sans", spokenColor: "#FFBE4B")
          && freshShorts.shortsCaptionFont == "DM Sans" && freshShorts.shortsSpokenColor == "#FFBE4B")
    freshShorts.shortsCaptionFont = "Helvetica Neue"
    freshShorts.shortsSpokenColor = "#00FF00"
    check("shorts style: a choice persists under its two keys",
          defaults.object(forKey: fontKey) as? String == "Helvetica Neue" && defaults.object(forKey: colourKey) as? String == "#00FF00"
          && AppSettings.shortsCaptionStyle(in: defaults) == ShortsCaptionStyle(font: "Helvetica Neue", spokenColor: "#00FF00"))
    let badColours: [Any] = ["#12", "FFBE4B", 42], badFonts: [Any] = ["", ["not": "a string"]]
    let tolerant = badColours.allSatisfy { value in
        defaults.set(value, forKey: colourKey)
        return AppSettings.shortsCaptionStyle(in: defaults).spokenColor == "#FFBE4B"
    } && badFonts.allSatisfy { value in
        defaults.set(value, forKey: fontKey)
        return AppSettings.shortsCaptionStyle(in: defaults).font == "DM Sans"
    }
    defaults.set("#ffbe4b", forKey: colourKey)
    check("shorts style: broken values read as the defaults and a lower-case colour is upper-cased",
          tolerant && AppSettings.shortsCaptionStyle(in: defaults).spokenColor == "#FFBE4B")
    defaults.removeObject(forKey: fontKey)
    defaults.removeObject(forKey: colourKey)
    let p3 = captionHex(CGColor(colorSpace: CGColorSpace(name: CGColorSpace.displayP3)!, components: [1, 0.745, 0.294, 1])!) ?? ""
    check("shorts style: colour wells round-trip (Display P3 amber reads as \(p3))",
          captionHex(captionColor("#FFBE4B")) == "#FFBE4B"
          && captionHex(CGColor(srgbRed: 0, green: 1, blue: 0, alpha: 1)) == "#00FF00"
          && p3.count == 7 && p3.first == "#" && p3.dropFirst().allSatisfy { "0123456789ABCDEF".contains($0) })

    // The two scopes with no AppModel, bundle or project anywhere — the state of
    // a freshly launched app on the home/import screen.

    let applicationPanes: [SettingsPane] = [.aiEditing, .apiKey, .transcription, .shorts, .greenScreen]
    check("settings panes: grouped exactly as drawn — Application (AI editing, API key, Transcription, Shorts, Green screen), "
          + "This project (New projects, then the open project)",
          SettingsPane.Group.allCases == [.application, .thisProject]
          && SettingsPane.Group.application.panes == applicationPanes
          && SettingsPane.Group.thisProject.panes == [.newProjects, .project]
          && SettingsPane.Group.application.title == "Application"
          && SettingsPane.Group.thisProject.title == "This project"
          && SettingsPane.shorts.title == "Shorts")
    check("settings panes: every application pane and New projects is available with no project, "
          + "the project pane is not",
          SettingsPane.allCases.filter { $0 != .project }.allSatisfy {
              $0.isAvailable(hasProject: false) && $0.isAvailable(hasProject: true) && $0.savesAutomatically }
          && SettingsPane.project.isAvailable(hasProject: false) == false
          && SettingsPane.project.isAvailable(hasProject: true)
          && SettingsPane.project.savesAutomatically == false)
    check("settings panes: the unavailable project pane states a reason instead of offering knobs",
          applicationPanes.allSatisfy { $0.unavailableReason(hasProject: false) == nil }
          && (SettingsPane.project.unavailableReason(hasProject: false)?.isEmpty == false)
          && SettingsPane.project.unavailableReason(hasProject: true) == nil)
    check("settings panes: Settings opens on a usable pane in both states",
          SettingsPane.initial(hasProject: false) == .aiEditing
          && SettingsPane.initial(hasProject: false).isAvailable(hasProject: false)
          && SettingsPane.initial(hasProject: true) == .project)

    // Every phase offers an on-screen way in, and ⌘, works in all of them.
    let phasesCovered = AppModel.Phase.allCases.allSatisfy {
        SettingsEntryPoint.hasOnScreenControl(in: $0)
        && SettingsEntryPoint.entryPoints(in: $0).contains(.appMenu)
    }
    check("settings entry points: every phase has an on-screen control and the ⌘, menu item "
          + "(\(AppModel.Phase.allCases.map { "\(SettingsEntryPoint.entryPoints(in: $0).count)" }.joined(separator: "/")))",
          phasesCovered && SettingsEntryPoint.allCases.count == 5
          && SettingsEntryPoint.entryPoints(in: .setup).contains(.aiModelRow))

    // ---- app-scoped SAVE with no project open -------------------------------
    let noProjectStore = AppSettings(defaults: defaults)
    check("app scope saves with no project open (engine)",
          noProjectStore.commit(transcriptionEngine: .elevenlabs) == .saved
          && AppSettings.storedEngine(in: defaults) == .elevenlabs)

    let newProjectDir = URL(fileURLWithPath: NSTemporaryDirectory())
        .appendingPathComponent("\(suite)-newproject")
    try? FileManager.default.createDirectory(at: newProjectDir, withIntermediateDirectories: true)
    check("app scope saves with no project open (new-project folder round-trips)",
          noProjectStore.commit(newProjectDirectory: newProjectDir) == .saved
          && AppSettings.storedNewProjectDirectory(in: defaults)?.path == newProjectDir.path
          && defaults.object(forKey: AppSettings.newProjectDirectoryKey) as? String == newProjectDir.path)
    check("app scope: clearing the new-project folder removes the key rather than storing an empty path",
          noProjectStore.commit(newProjectDirectory: nil) == .saved
          && defaults.object(forKey: AppSettings.newProjectDirectoryKey) == nil
          && AppSettings.storedNewProjectDirectory(in: defaults) == nil)
    check("app scope: a remembered folder the user has since deleted reads as no preference",
          { defaults.set("/nowhere/at/all/\(suite)", forKey: AppSettings.newProjectDirectoryKey)
            return AppSettings.storedNewProjectDirectory(in: defaults) == nil }())
    _ = noProjectStore.commit(newProjectDirectory: newProjectDir)   // left for the parent to read back

    // ---- project-scoped SAVE with no project open is REFUSED, not discarded --
    let wouldBeProject = URL(fileURLWithPath: NSTemporaryDirectory())
        .appendingPathComponent("\(suite)-project")
    try? FileManager.default.createDirectory(at: wouldBeProject, withIntermediateDirectories: true)
    let refusal = EngineTuning.commit(["pause_after_sentence_ms": 999], to: nil, reprocess: false)
    let refusalReprocess = EngineTuning.commit(["pause_after_sentence_ms": 999], to: nil, reprocess: true)
    let strayFiles = (try? FileManager.default.contentsOfDirectory(atPath: wouldBeProject.path)) ?? ["?"]
    check("project scope with no project: the save is refused, reports it, and writes nothing "
          + "(\(strayFiles.count) files left in the would-be bundle)",
          refusal == .refusedNoProject && refusalReprocess == .refusedNoProject
          && refusal.wrote == false && strayFiles.isEmpty)

    // ---- and with a project it still saves exactly as before ----------------
    let projectSettings = wouldBeProject.appendingPathComponent("settings.json")
    let savedOutcome = EngineTuning.commit(["pause_after_sentence_ms": 321],
                                           to: projectSettings, reprocess: false)
    let reprocessOutcome = EngineTuning.commit(["pause_after_sentence_ms": 321],
                                               to: projectSettings, reprocess: true)
    check("project scope with a project: saves to the bundle, and Save & Reprocess asks for a re-run",
          savedOutcome == .saved && reprocessOutcome == .savedAndReprocessing
          && EngineTuning.load(from: projectSettings)["pause_after_sentence_ms"] == 321)
    let cleared = EngineTuning.commit([:], to: projectSettings, reprocess: false)
    check("project scope: an empty diff still deletes settings.json (back on engine defaults)",
          cleared == .saved && !FileManager.default.fileExists(atPath: projectSettings.path))
    try? FileManager.default.removeItem(at: wouldBeProject)

    // The project scope is untouched by any of the above: engine tuning still
    // round-trips to <project>/settings.json, and an empty diff still deletes it.
    let tuningURL = URL(fileURLWithPath: NSTemporaryDirectory())
        .appendingPathComponent("graycut-tuning-\(getpid()).json")
    AppSettings.store(.elevenlabs, in: defaults)
    try? EngineTuning.save(["pause_after_sentence_ms": 321], to: tuningURL)
    let reloaded = EngineTuning.load(from: tuningURL)
    try? EngineTuning.save([:], to: tuningURL)
    check("project settings.json unaffected (saves, reloads, empty diff deletes; app choice survives)",
          reloaded["pause_after_sentence_ms"] == 321
          && !FileManager.default.fileExists(atPath: tuningURL.path)
          && AppSettings.storedEngine(in: defaults) == .elevenlabs)
    try? FileManager.default.removeItem(at: tuningURL)

    defaults.synchronize()      // hand the daemon the final state before exiting
    return ok ? 0 : 1
}

// Script-free leg: the app path for takes with no script at all. The bundle side
// runs anywhere; the engine side needs the scriptless fixture media plus its warm
// run dir and skips cleanly without them, exactly like the golden compare.
func driveScriptFreeChecks(_ check: (String, Bool) -> Void) async {
    let fm = FileManager.default
    let cwd = URL(fileURLWithPath: fm.currentDirectoryPath)

    let bundleDir = URL(fileURLWithPath: NSTemporaryDirectory())
        .appendingPathComponent("graycut-scriptfree-\(getpid()).thegraycut")
    defer { try? fm.removeItem(at: bundleDir) }
    let media = ["/nowhere/1.mp4", "/nowhere/2.mp4"].map { URL(fileURLWithPath: $0) }
    let hints = "Herdr, Gray Cut"
    if let (bundle, meta) = try? ProjectBundle.create(at: bundleDir, scriptSource: nil,
                                                      inputs: media, vocabulary: hints),
       let reread = try? ProjectBundle.open(bundleDir).1 {
        check("script-free bundle: created with no script — project.json records script nil and "
              + "no script.md is written (reopens as \(reread.script.map { "\"\($0)\"" } ?? "nil"))",
              meta.script == nil && reread.script == nil && reread.inputs.count == 2
              && !fm.fileExists(atPath: bundle.scriptPath.path))
        check("script-free bundle: vocabulary hints survive a reopen "
              + "(\(reread.vocabulary ?? "none"))",
              reread.vocabulary == hints)
    } else {
        check("script-free bundle: created with no script", false)
    }

    let manifestURL = cwd.appendingPathComponent("fixtures/scriptless/manifest.json")
    guard let data = try? Data(contentsOf: manifestURL),
          let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
          let mediaDir = obj["media_dir"] as? String,
          let takes = obj["take_count"] as? Int else {
        print("(script-free engine leg skipped — no fixtures/scriptless/manifest.json)")
        return
    }
    check("script-free fixture manifest has no script by design", obj["script_path"] is NSNull)

    let project = cwd.appendingPathComponent(".graycut-run-scriptless").path
    let inputs = (1...takes).map { "\(mediaDir)/\($0).mp4" }
    guard inputs.allSatisfy({ fm.fileExists(atPath: $0) }),
          fm.fileExists(atPath: project + "/cache/asr") else {
        print("(script-free engine leg skipped — scriptless media / warm cache not present)")
        return
    }

    let engine = EngineClient()
    do {
        try engine.start()
        _ = try await engine.call("initialize")
        // Hints reach the engine and are parsed there; opened WITHOUT them again
        // before aligning, so the warm ASR cache this leg relies on still hits.
        let hinted = try await engine.call("project.open",
                                           ["project": project, "inputs": inputs,
                                            "vocabulary": "Herdr, Gray Cut\nHerdr"],
                                           as: OpenResult.self)
        check("project.open parses vocabulary hints (\(hinted.vocabulary ?? -1) of 3 kept)",
              hinted.vocabulary == 2)
        // No "script" key at all — the engine derives one from the takes.
        _ = try await engine.call("project.open", ["project": project, "inputs": inputs])
        let summary = try await engine.call("align", as: AlignSummary.self)
        check("script-free align produced a cut (\(summary.segments) segs, "
              + "\(summary.spansCovered)/\(summary.sentences) covered)",
              summary.segments > 0 && summary.spansCovered > 0)

        let sc = try await engine.call("script.get", as: ScriptResult.self)
        check("script.get reports the derived script (source \"\(sc.source)\", "
              + "\(sc.spans.count) sentences)",
              sc.source == "auto" && sc.spans.count == summary.sentences && !sc.spans.isEmpty)
        let auto = sc.auto
        check("script-free provenance: engine \(auto?.engine ?? "nil"), model "
              + "\(auto?.model ?? "nil"), edited \(auto?.edited.description ?? "nil"), "
              + "script.auto.md and cache/autoscript.json on disk",
              auto != nil && auto?.edited == false && auto?.engine?.isEmpty == false
              && auto?.path.map { fm.fileExists(atPath: $0) } == true
              && auto?.path?.hasSuffix("script.auto.md") == true
              && fm.fileExists(atPath: project + "/cache/autoscript.json"))
        let tl = try await engine.call("timeline.get", as: Timeline.self)
        check("script-free timeline spans are all derived-script spans (\(tl.segments.count) segments)",
              !tl.segments.isEmpty
              && Set(tl.segments.compactMap { $0.spanId }).isSubset(of: Set(sc.spans.map { $0.spanId })))

        await engine.shutdown()
    } catch {
        check("script-free leg threw: \(error)", false)
        engine.terminate()
    }
}

func runDrive(_ args: [String]) -> Int32 {
    let sem = DispatchSemaphore(value: 0)
    var rc: Int32 = 1
    Task { rc = await drive(args); sem.signal() }
    sem.wait()
    return rc
}

private func drive(_ args: [String]) async -> Int32 {
    func flag(_ name: String) -> String? {
        guard let i = args.firstIndex(of: name), i + 1 < args.count else { return nil }
        return args[i + 1]
    }
    func multi(_ name: String) -> [String] {
        guard let i = args.firstIndex(of: name) else { return [] }
        var out: [String] = []
        var j = i + 1
        while j < args.count && !args[j].hasPrefix("--") { out.append(args[j]); j += 1 }
        return out
    }

    let cwd = FileManager.default.currentDirectoryPath
    var script = flag("--script")
    var inputs = multi("--inputs")
    let project = flag("--project") ?? (cwd + "/.graycut-run")

    let requestedEngine = flag("--engine")
    guard let selectedEngine = TranscriptionEngine(rawValue: requestedEngine ?? "local") else {
        FileHandle.standardError.write(Data("drive: unknown engine \(requestedEngine ?? "")\n".utf8))
        return 2
    }
    var apiKey: String?
    if args.contains("--api-key-stdin") {
        let data = FileHandle.standardInput.readDataToEndOfFile()
        guard let key = String(data: data, encoding: .utf8)?
            .trimmingCharacters(in: .whitespacesAndNewlines), !key.isEmpty else {
            FileHandle.standardError.write(Data("drive: --api-key-stdin received no key\n".utf8))
            return 2
        }
        apiKey = key
    }

    if script == nil || inputs.isEmpty {   // fall back to the cmux fixture manifest
        let manifest = URL(fileURLWithPath: cwd).appendingPathComponent("fixtures/cmux/manifest.json")
        if let data = try? Data(contentsOf: manifest),
           let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let mediaDir = obj["media_dir"] as? String,
           let takes = obj["take_count"] as? Int,
           let sp = obj["script_path"] as? String {
            script = script ?? sp
            if inputs.isEmpty { inputs = (1...takes).map { "\(mediaDir)/\($0).mp4" } }
        }
    }
    guard let script, !inputs.isEmpty else {
        FileHandle.standardError.write(Data("drive: need --script and --inputs (or a cmux manifest)\n".utf8))
        return 2
    }

    print("── coordinator drive (real engine) ──")
    print("engine  : \(EngineClient.defaultCommand().joined(separator: " "))  (cwd \(EngineClient.defaultCwd()))")
    print("project : \(project)")
    print("script  : \(script)")
    print("takes   : \(inputs.count)")

    let engine = EngineClient()
    engine.onProgress = { print("  · \($0)") }
    let outputLock = NSLock()
    var engineOutput = Data()
    if apiKey != nil {
        engine.onOutput = { data in
            outputLock.withLock { engineOutput.append(data) }
        }
    }
    var ok = true
    func check(_ label: String, _ cond: Bool) {
        print("\(cond ? "PASS" : "FAIL")  \(label)")
        if !cond { ok = false }
    }

    driveAppSettingsChecks(check)
    driveKeychainChecks(check)
    driveTranscriptionChecks(check)
    // Its own short-lived engine process, so the checks below still handshake
    // exactly as they always have.
    await driveEngineSelectionChecks(check)
    driveRunFailureChecks(check)
    await driveScriptFreeChecks(check)

    do {
        try engine.start()
        let params = requestedEngine == nil && apiKey == nil
            ? nil
            : initializeParams(engine: selectedEngine, apiKey: apiKey)
        let info = try await engine.call("initialize", params, as: InitResult.self)
        check("initialize handshake (\(info.serverInfo.name) \(info.serverInfo.version))",
              info.serverInfo.name == "graycut")

        _ = try await engine.call("project.open", ["project": project, "script": script, "inputs": inputs])
        let summary = try await engine.call("align", as: AlignSummary.self)
        check("align produced a cut (\(summary.segments) segs, \(summary.spansCovered)/\(summary.sentences) covered)",
              summary.segments > 0 && summary.spansCovered > 0)

        let tl = try await engine.call("timeline.get", as: Timeline.self)
        check("timeline.get matches summary (\(tl.segments.count) segments)", tl.segments.count == summary.segments)
        let losslessTime = tl.segments.allSatisfy {
            $0.duration.den == tl.timebase && $0.timelineStart.den == tl.timebase && $0.duration.num >= 1
        }
        check("wire time is lossless rational at timebase \(tl.timebase)", losslessTime)
        check("all timeline assets exist on disk",
              !tl.assets.isEmpty && tl.assets.values.allSatisfy { FileManager.default.fileExists(atPath: $0.path) })

        // waveform lane (UI task): a 20/s normalized envelope + VAD regions per take
        let wf = try await engine.call("waveform.get", ["asset_id": tl.segments[0].assetId], as: Waveform.self)
        check("waveform.get returned a 20/s envelope (\(wf.peaks.count) peaks, \(wf.regions.count) VAD regions)",
              wf.rate == 20 && !wf.peaks.isEmpty && wf.peaks.allSatisfy { $0 >= 0 && $0 <= 1 })

        let sc = try await engine.call("script.get", as: ScriptResult.self)
        let covered = Set(tl.segments.compactMap { $0.spanId })
        check("script.get full span set (\(sc.spans.count) sentences, covered ⊆ script)",
              sc.spans.count == summary.sentences && covered.isSubset(of: Set(sc.spans.map { $0.spanId })))

        let (comp, _, _) = try buildComposition(try await engine.prepareAudio(tl))
        let compS = CMTimeGetSeconds(comp.duration), expS = tl.totalSeconds
        check(String(format: "AVMutableComposition %.3fs == wire %.3fs (Δ %.4fs), 1V+1A",
                     compS, expS, compS - expS),
              comp.tracks(withMediaType: .video).count == 1 &&
              comp.tracks(withMediaType: .audio).count == 1 &&
              abs(compS - expS) < 1.0 / Double(tl.timebase))

        let tmp = URL(fileURLWithPath: NSTemporaryDirectory()).appendingPathComponent("graycut-drive-\(getpid())")
        try FileManager.default.createDirectory(at: tmp, withIntermediateDirectories: true)
        let xml = tmp.appendingPathComponent("timeline.xml").path
        let otio = tmp.appendingPathComponent("timeline.otio").path
        let srt = tmp.appendingPathComponent("timeline.words.srt").path
        _ = try await engine.call("export", ["out_xml": xml, "out_otio": otio, "out_srt": srt])
        let xmlText = (try? String(contentsOfFile: xml)) ?? ""
        check("export wrote valid xmeml (<xmeml> + <clipitem>)",
              xmlText.contains("<xmeml") && xmlText.contains("<clipitem"))
        check("export wrote otio file", FileManager.default.fileExists(atPath: otio))
        let srtText = (try? String(contentsOfFile: srt)) ?? ""
        check("export wrote word SRT (cue 1 + HH:MM:SS,mmm arrow)",
              srtText.hasPrefix("1\n") && srtText.contains(" --> "))
        let srtEndBefore = lastCueEndMs(srtText)
        let seqBefore = seqDuration(xmlText)

        let words = try await engine.call("words.get", as: WordsResult.self).words
        let srtCues = srtText.components(separatedBy: "\n\n").filter { !$0.isEmpty }
        check("words.get matches the exported SRT (\(words.count) words, \(srtCues.count) cues)",
              !words.isEmpty && words.count == srtCues.count)
        check("word text is the script's, quoted at the offsets the panel highlights",
              words.allSatisfy { w in
                  srtCues.contains { $0.hasSuffix("\n" + w.text) }
                      && w.charLo >= 0 && w.charLo < w.charHi })
        check("word cues are non-overlapping throughout the timeline",
              zip(words, words.dropFirst()).allSatisfy { $0.0.endMs <= $0.1.startMs })
        print("exports : \(tmp.path)")

        // ---- Phase 5: apply a real edit over RPC, prove it lands everywhere ----
        let seg0 = tl.segments[0]
        let dur0 = seg0.duration.num
        let apply = try await engine.call("edits.apply",
            ["op": ["kind": "adjust", "seg_id": seg0.segId, "edge": "out", "delta_ms": 500]],
            as: EditResult.self)
        check("edits.apply accepted (status \(apply.log.last?.status ?? "?"))",
              apply.log.count == 1 && ["applied", "clamped"].contains(apply.log.last?.status ?? ""))

        // live incremental rebuild — measure the composition build latency (no reprocess)
        let t0 = DispatchTime.now()
        let (editedComp, _, _) = try buildComposition(try await engine.prepareAudio(apply.timeline))
        let rebuildMs = Double(DispatchTime.now().uptimeNanoseconds - t0.uptimeNanoseconds) / 1e6
        check("edit changed the timeline (clip 0 \(dur0)→\(apply.timeline.segments[0].duration.num) frames)",
              apply.timeline.segments[0].duration.num > dur0)
        check(String(format: "live rebuild built a 1V+1A composition in %.0f ms", rebuildMs),
              editedComp.tracks(withMediaType: .video).count == 1 &&
              editedComp.tracks(withMediaType: .audio).count == 1)
        print(String(format: "rebuild : %.0f ms (incremental, no reprocess)", rebuildMs))

        let tlGet = try await engine.call("timeline.get", as: Timeline.self)
        check("timeline.get reflects the edit (one truth)",
              tlGet.segments[0].duration.num == apply.timeline.segments[0].duration.num)

        // an impossible op is rejected and never enters the log
        var rejected = false
        do { _ = try await engine.call("edits.apply",
            ["op": ["kind": "mark", "span_id": seg0.spanId ?? -1, "mark": "obliterate"]], as: EditResult.self)
        } catch { rejected = true }
        check("impossible op rejected (validation)", rejected)

        // export reflects the post-edit timeline
        let xml2 = tmp.appendingPathComponent("edited.xml").path
        _ = try await engine.call("export", ["out_xml": xml2])
        let seqAfter = seqDuration((try? String(contentsOfFile: xml2)) ?? "")
        check("export reflects the edit (sequence \(seqBefore ?? -1)→\(seqAfter ?? -1) frames)",
              seqBefore != nil && seqAfter != nil && seqAfter! > seqBefore!)

        let srt2 = tmp.appendingPathComponent("edited.words.srt").path
        _ = try await engine.call("export", ["out_srt": srt2])
        let srtEndAfter = lastCueEndMs((try? String(contentsOfFile: srt2)) ?? "")
        check("word SRT reflects the edit exactly (last cue ends \(srtEndBefore ?? -1)→\(srtEndAfter ?? -1) ms, +500 expected)",
              srtEndBefore != nil && srtEndAfter != nil && srtEndAfter! - srtEndBefore! == 500)

        // undo restores the original geometry (the op list IS the undo stack)
        let undo = try await engine.call("edits.undo", as: EditResult.self)
        check("edits.undo restored clip 0 to \(dur0) frames",
              undo.timeline.segments[0].duration.num == dur0 && undo.log.isEmpty)
        check("the word stream rides along with every edit response, and undo restores it",
              apply.words != nil && apply.words != words && undo.words == words)

        let srt3 = tmp.appendingPathComponent("undone.words.srt").path
        _ = try await engine.call("export", ["out_srt": srt3])
        let srtUndone = (try? String(contentsOfFile: srt3)) ?? ""
        check("word SRT after undo is byte-identical to the pre-edit export",
              !srtText.isEmpty && srtUndone == srtText)

        // ---- Phase 7: review queue + lexicon editor over RPC ----
        let rev = try await engine.call("review.get", as: ReviewData.self)
        check("review.get aggregated human-eyes items (\(rev.items.count), total \(rev.counts["total"] ?? -1))",
              !rev.items.isEmpty && rev.items.allSatisfy { !$0.key.isEmpty && !$0.kind.isEmpty })

        if let first = rev.items.first {
            let total0 = rev.counts["total"] ?? 0
            _ = try await engine.call("review.mark", ["key": first.key, "reviewed": true])
            let rev2 = try await engine.call("review.get", as: ReviewData.self)
            let markedNow = rev2.items.first { $0.key == first.key }?.reviewed ?? false
            check("review.mark persisted (total \(total0)→\(rev2.counts["total"] ?? -1), item reviewed)",
                  markedNow && (rev2.counts["total"] ?? 0) == total0 - 1)
        }

        let lexBackup = try? String(contentsOfFile: project + "/lexicon.json")
        let lex0 = try await engine.call("lexicon.get", as: LexiconResult.self)
        var lex1 = lex0.lexicon; lex1["graycutdrive"] = ["gray cut drive"]
        let saved = try await engine.call("lexicon.save", ["lexicon": lex1, "base_hash": lex0.hash ?? ""], as: LexiconSaveResult.self)
        let lex2 = try await engine.call("lexicon.get", as: LexiconResult.self)
        check("lexicon.get/save round-trip (\(lex0.lexicon.count)→\(saved.terms) terms, reprocess=\(saved.reprocessRequired))",
              saved.reprocessRequired && lex2.lexicon["graycutdrive"] == ["gray cut drive"])
        if let lexBackup { try? lexBackup.write(toFile: project + "/lexicon.json", atomically: true, encoding: .utf8) }

        let ins = try await engine.call("edits.apply",
            ["op": ["kind": "insert", "path": inputs[inputs.count - 1], "after_seg_id": "start"]],
            as: EditResult.self)
        check("insert applied and returned the minted seg_id (\(ins.segId ?? "nil"))",
              ins.log.last?.status == "applied" && ins.segId != nil)
        let tlExt = try await engine.call("timeline.get", as: Timeline.self)
        let ext = tlExt.segments.first
        check("external segment decodes and keys by seg_id (kind \(ext?.kind ?? "?"), span nil)",
              ext?.segId == ins.segId && ext?.kind == "external" && ext?.spanId == nil)
        check("external clip uses the intro color, speech keeps confidence green",
              ext.map { segFill($0) == GC.intro } ?? false
              && tlExt.segments.dropFirst().allSatisfy { segFill($0) != GC.intro })
        let (extComp, extVideo, _) = try buildComposition(try await engine.prepareAudio(tlExt))
        let fmt = tlExt.sequenceFormat
        let rangesMatch: Bool
        if let layout = tlExt.trackLayout {
            let expected = layout.clips.filter { clip in
                clip.kind == "video" && clip.visible && !clip.suppressed
                    && layout.tracks.contains { $0.id == clip.trackId && $0.visible }
            }.map { CMTimeRange(start: CMTime(value: Int64($0.startFrame), timescale: Int32(tlExt.timebase)),
                               duration: CMTime(value: Int64($0.durationFrames), timescale: Int32(tlExt.timebase))) }
            let instruction = extVideo.instructions.first as? InsetVideoInstruction
            let windows = instruction?.configuration.layers?.flatMap(\.windows) ?? []
            rangesMatch = extVideo.instructions.count == 1 && windows.count == expected.count
                && expected.allSatisfy { range in windows.contains { $0.range == range } }
                && instruction?.timeRange == CMTimeRange(start: .zero, duration: CMTime(seconds: tlExt.totalSeconds, preferredTimescale: Int32(tlExt.timebase)))
        } else {
            rangesMatch = extVideo.instructions.count == tlExt.segments.count
        }
        check("composition conforms each clip (\(extVideo.instructions.count) instructions, "
              + "render \(fmt.width)x\(fmt.height))",
              rangesMatch && extVideo.renderSize == CGSize(width: fmt.width, height: fmt.height)
              && extComp.tracks(withMediaType: .video).count == 1
              && extComp.tracks(withMediaType: .audio).count == 1)
        if !ins.log.isEmpty {
            _ = try await engine.call("edits.undo", as: EditResult.self)
        }

        // leave the bundle clean
        for junk in ["/edits.json", "/edits.required", "/edits.lock", "/reviewed.json"] {
            try? FileManager.default.removeItem(atPath: project + junk)
        }

        await engine.shutdown()
    } catch {
        print("FAIL  drive threw: \(error)")
        ok = false
        engine.terminate()
    }

    if let apiKey {
        let leaked = outputLock.withLock {
            engineOutput.range(of: Data(apiKey.utf8)) != nil
        }
        check("credential audit: engine stdout and stderr contain no API key", !leaked)
    }

    print(ok ? "\nDRIVE PASS — coordinator drove the real engine end to end."
             : "\nDRIVE FAIL — see above.")
    return ok ? 0 : 1
}
