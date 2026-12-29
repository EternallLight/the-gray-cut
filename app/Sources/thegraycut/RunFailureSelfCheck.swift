// Hosted-engine run failures. The wording half runs in the drive process; the
// state half runs in a short-lived child, because AppModel is @MainActor and the
// drive blocks the main thread while its async body runs.
//
// Unattended by construction, same rules as EngineSelectionSelfCheck. The child
// adopts its bundle rather than going through newProject/openProject, which
// would write the MRU.

import Foundation

/// A key-shaped string that is not a key, minted per run. Deliberately shares no
/// text with anything the app can legitimately say, so the leak scan below can
/// neither raise a false alarm nor be quietly weakened until it stops catching a
/// real leak.
private func mintFakeKey(_ tag: String) -> String {
    "sk_" + tag + UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()
}

/// Every 4+ character run of `key` a leak could show up as.
private func fragments(of key: String) -> [String] {
    (4...min(key.count, 24)).map { String(key.prefix($0)) } + [String(key.suffix(6))]
}

/// The name each code goes by in the engine's contract — for readable labels.
private let codeNames: [Int: String] = [
    -32006: "no key stored", -32007: "key rejected", -32008: "service unreachable",
    -32009: "rate limited / out of credit", -32010: "service error", -32011: "take refused",
]

// MARK: - wording (this process)

func driveRunFailureChecks(_ check: (String, Bool) -> Void) {
    let engine = TranscriptionEngine.elevenlabs
    let codes = AppModel.hostedFailureCodes
    check("run failure: the app knows every hosted failure code the engine contract defines "
          + "(\(codes.map(String.init).joined(separator: " ")))",
          codes.sorted() == [-32011, -32010, -32009, -32008, -32007, -32006].sorted())

    // The engine's own sentence is deliberately excluded here: what has to be
    // distinct is the APP's wording, so that two failures never read the same
    // even if the engine were to say nothing at all.
    let bare = codes.map { AppModel.hostedFailureMessage(code: $0, detail: "", engine: engine) }
    check("run failure: every code produces a message (\(bare.compactMap { $0 }.count)/\(codes.count))",
          bare.allSatisfy { ($0?.isEmpty == false) })
    check("run failure: the \(codes.count) codes produce \(Set(bare.compactMap { $0 }).count) DISTINCT "
          + "messages with the engine's own sentence removed — the app's wording alone tells them apart",
          Set(bare.compactMap { $0 }).count == codes.count)
    for (code, msg) in zip(codes, bare) {
        guard let msg else { continue }
        check("run failure: \(code) (\(codeNames[code] ?? "?")) names the engine and offers a way out "
              + "— “\(msg.prefix(72))…”",
              msg.contains(engine.displayName)
              && msg.contains("switch to \(TranscriptionEngine.local.displayName)"))
    }
    check("run failure: -32006 is still exactly the wording the missing-key path already used",
          AppModel.hostedFailureMessage(code: -32006, detail: "anything", engine: engine)
          == AppModel.missingKeyMessage(engine))

    // Cancellation is the user's own doing; it must not be able to acquire
    // failure wording by accident.
    check("run failure: -32004 (cancelled) and unknown codes are NOT hosted failures",
          AppModel.hostedFailureMessage(code: -32004, detail: "cancelled", engine: engine) == nil
          && AppModel.hostedFailureMessage(code: -32603, detail: "boom", engine: engine) == nil
          && AppModel.hostedFailureMessage(code: 0, detail: "", engine: engine) == nil)

    // Pin the composition: the engine's sentence is appended verbatim and is the
    // ONLY externally sourced text in the message. A future edit that splices
    // anything else in — a fetched key, an initialize param dump — breaks this.
    let marker = "XYZZY-\(UUID().uuidString.prefix(8))"
    let spliced = codes.allSatisfy { code in
        guard let withDetail = AppModel.hostedFailureMessage(code: code, detail: String(marker), engine: engine),
              let without = AppModel.hostedFailureMessage(code: code, detail: "", engine: engine)
        else { return false }
        return code == -32006 ? withDetail == without
                              : withDetail == without + "\n\nThe engine reported: \(marker)"
    }
    check("run failure: the engine's sentence is appended verbatim and is the only externally "
          + "sourced text in a failure message (-32006 appends nothing)", spliced)

    // An error that is not a hosted failure still gets a human sentence, never a
    // raw Swift description of an internal type.
    check("run failure: a non-hosted error falls back to the engine's plain sentence",
          AppModel.runFailureMessage(RpcError(code: -32603, message: "RenderError: ffmpeg exited 1"),
                                     engine: engine) == "ffmpeg exited 1"
          && AppModel.runFailureMessage(AppError("ffmpeg/ffprobe not found"), engine: engine)
             == "ffmpeg/ffprobe not found")
    check("run failure: an RPC hosted code routed through runFailureMessage gets the app's wording",
          AppModel.runFailureMessage(RpcError(code: -32007, message: ""), engine: engine)
          == AppModel.hostedFailureMessage(code: -32007, detail: "", engine: engine))

    // ---- no failure message can carry the API key ---------------------------
    // The app's wording takes no key as input at all — the scan proves it stayed
    // that way, with the ambient environment variable set to a key-shaped value
    // so a message sourced from it would show up.
    let ambient = mintFakeKey("77")
    let planted = mintFakeKey("88")
    setenv("ELEVENLABS_API_KEY", ambient, 1)
    var appStrings: [String] = []
    for code in codes {
        appStrings.append(AppModel.hostedFailureMessage(code: code, detail: "", engine: .elevenlabs) ?? "")
        appStrings.append(AppModel.hostedFailureMessage(code: code, detail: "http 429", engine: .elevenlabs) ?? "")
        appStrings.append(AppModel.runFailureMessage(RpcError(code: code, message: "engine said so"),
                                                     engine: .elevenlabs))
    }
    appStrings += [AppModel.missingKeyMessage(.elevenlabs), AppModel.missingKeyMessage(.local)]
    unsetenv("ELEVENLABS_API_KEY")
    let leakFragments = fragments(of: ambient) + fragments(of: planted)
    let joined = appStrings.joined(separator: "\u{1}")
    let leaks = leakFragments.filter { joined.contains($0) }
    check("run failure: none of the \(appStrings.count) failure strings the app can produce contains "
          + "the ambient API key or any 4+ character fragment of it"
          + (leaks.isEmpty ? "" : " — LEAKED \(leaks.count)"),
          leaks.isEmpty)
    check("run failure: that same scan does catch a planted, partially masked key",
          leakFragments.contains { "key=\(planted.prefix(6))…".contains($0) })

    driveRunFailureStateChecks(check)
}

// MARK: - state (short-lived child)

private func driveRunFailureStateChecks(_ check: (String, Bool) -> Void) {
    let scratch = URL(fileURLWithPath: NSTemporaryDirectory())
        .appendingPathComponent("graycut-runfailure-\(getpid())-\(UUID().uuidString.prefix(8))")

    defer {
        try? FileManager.default.removeItem(at: scratch)
        check("run failure: the state self-check left nothing behind in the temp dir",
              !FileManager.default.fileExists(atPath: scratch.path))
    }

    let p = Process()
    p.executableURL = URL(fileURLWithPath: Bundle.main.executablePath ?? CommandLine.arguments[0])
    p.arguments = ["--runfailure-selfcheck", scratch.path]
    let pipe = Pipe()
    p.standardOutput = pipe
    p.standardError = FileHandle.nullDevice
    guard (try? p.run()) != nil else {
        check("run failure: state self-check subprocess launched", false)
        return
    }
    let data = pipe.fileHandleForReading.readDataToEndOfFile()
    p.waitUntilExit()
    let out = String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
    if !out.isEmpty { print(out) }
    check("run failure: AppModel failure-state self-check subprocess passed (rc \(p.terminationStatus))",
          p.terminationStatus == 0 && !out.contains("FAIL"))
}

/// Hidden headless verification mode (not reachable from the UI), spawned by
/// `--drive`. Puts a REAL AppModel into the state a successful run leaves — a
/// timeline, a script, a review queue, an edit log, an open project — then fails
/// a run on it and asserts what survives and what does not.
@MainActor
func runRunFailureSelfCheck(_ scratchPath: String) -> Int32 {
    var ok = true
    func check(_ label: String, _ cond: Bool) {
        print("\(cond ? "PASS" : "FAIL")  \(label)")
        if !cond { ok = false }
    }

    let dec = EngineClient.decoder()
    func decode<T: Decodable>(_ json: String, as type: T.Type) -> T? {
        try? dec.decode(T.self, from: Data(json.utf8))
    }
    let timelineJSON = """
    {"timebase":30,"segments":[{"seg_id":"s1","span_id":1,"kind":"speech","asset_id":"a1",
    "source_in":{"num":0,"den":30},"source_out":{"num":30,"den":30},
    "timeline_start":{"num":0,"den":30},"duration":{"num":30,"den":30},"confidence":1.0,
    "markers":[],"reasons":[],"boundary_source":"vad","alternates":[]}],"assets":{},
    "sequence_format":{"width":1920,"height":1080,"fps":30}}
    """
    guard let timeline = decode(timelineJSON, as: Timeline.self),
          let span = decode("""
          {"span_id":1,"section_idx":0,"text":"a sentence","end_punct":".","para_end":false,"is_numeral":false}
          """, as: ScriptSpan.self),
          let summary = decode("""
          {"takes":1,"sentences":1,"segments":1,"spans_covered":1,"spans_uncovered":0,
           "flagged_segments":0,"seconds":1.0}
          """, as: AlignSummary.self),
          let item = decode("""
          {"key":"k1","kind":"orphan","span_id":1,"at_s":0.0,"text":"t","detail":"d","reviewed":false}
          """, as: ReviewItem.self),
          let op = decode("""
          {"id":1,"kind":"adjust","status":"applied","note":""}
          """, as: OpRecord.self),
          let waveform = decode("{\"rate\":20,\"peaks\":[0.5],\"regions\":[]}", as: Waveform.self)
    else {
        check("run failure: built the fixture state a successful run leaves behind", false)
        return 1
    }

    // A real project bundle, adopted directly: newProject/openProject would write
    // the user's real recent-projects list in UserDefaults, and this process must
    // leave no trace outside its own scratch directory.
    let scratch = URL(fileURLWithPath: scratchPath)
    let scriptSrc = scratch.appendingPathComponent("source.md")
    let bundleDir = scratch.appendingPathComponent("take.thegraycut")
    let takes = [scratch.appendingPathComponent("1.mp4"), scratch.appendingPathComponent("2.mp4")]
    guard (try? FileManager.default.createDirectory(at: scratch, withIntermediateDirectories: true)) != nil,
          (try? "# script\n\nA sentence.\n".write(to: scriptSrc, atomically: true, encoding: .utf8)) != nil,
          takes.allSatisfy({ (try? Data().write(to: $0)) != nil }),
          let (bundle, meta) = try? ProjectBundle.create(at: bundleDir, scriptSource: scriptSrc, inputs: takes)
    else {
        check("run failure: built a throwaway project bundle", false)
        return 1
    }

    /// A model in exactly the state a SUCCESSFUL run leaves it in.
    func modelAfterASuccessfulRun() -> AppModel {
        let m = AppModel()
        m.adopt(bundle, meta)
        m.scriptURL = bundle.scriptPath
        m.inputURLs = takes
        m.timeline = timeline
        m.spans = [span]
        m.summary = summary
        m.reviewItems = [item]
        m.reviewCounts = ["total": 1]
        m.cutNumbers = "Longest hold 47 s"
        m.editLog = [op]
        m.canUndo = true
        m.canRedo = true
        m.waveforms = ["a1": waveform]
        m.setClipSelection(["segment:s1"])
        m.openWarnings = ["a take was quarantined"]
        m.activeSpanId = 1
        m.playheadS = 4.2
        m.isPlaying = true
        m.progress = 0.7
        m.progressLog = ["[3/9] ASR…"]
        m.phase = .review
        return m
    }

    let ready = modelAfterASuccessfulRun()
    check("run failure: the fixture really is a finished run (phase review, a timeline, a review "
          + "queue, an open project)",
          ready.phase == .review && ready.timeline != nil && ready.hasProject && ready.canRun)

    // ---- a failure is reported as a failure, and takes the cut with it ------
    var messages: [String] = []
    for code in AppModel.hostedFailureCodes {
        let m = modelAfterASuccessfulRun()
        m.applyRunFailure(RpcError(code: code, message: "engine detail for \(code)"),
                          engine: .elevenlabs)
        messages.append(m.errorMessage ?? "")

        check("run failure: \(code) (\(codeNames[code] ?? "?")) stops the run — phase \(m.phase), "
              + "stage “\(m.stage)”, a message on screen",
              m.phase == .setup && m.stage == "failed" && m.progress == -1
              && (m.errorMessage?.isEmpty == false))
        check("run failure: \(code) leaves NO cut behind — timeline, script, summary, player, "
              + "review queue, edit log, waveforms, selection and warnings are all gone",
              m.timeline == nil && m.spans.isEmpty && m.summary == nil && m.player == nil
              && m.reviewItems.isEmpty && m.reviewCounts.isEmpty && m.cutNumbers.isEmpty && m.editLog.isEmpty
              && m.canUndo == false && m.canRedo == false && m.waveforms.isEmpty
              && m.selection.isEmpty && m.openWarnings.isEmpty && m.activeSpanId == nil
              && m.activeSegment == nil && m.isPlaying == false && m.playheadS == 0)
        check("run failure: \(code) leaves the project intact so the user can RETRY IN PLACE — "
              + "same bundle, same script, same \(m.inputURLs.count) takes, RUN enabled, no blocked hint",
              m.hasProject && m.canRun && m.runGate == .ready
              && m.scriptURL == bundle.scriptPath && m.inputURLs == takes)
    }
    check("run failure: on a live model the \(AppModel.hostedFailureCodes.count) codes still put "
          + "\(Set(messages).count) DISTINCT messages on screen",
          Set(messages).count == AppModel.hostedFailureCodes.count)

    for (error, step) in [(RpcError(code: -32006, message: "no key"), .addKey), (RpcError(code: -32007, message: "rejected key"), .replaceKey),
                          (RpcError(code: -32008, message: "offline"), nil), (APIKeyStoreError.malformedItem, .replaceKey)] as [(Error, ErrorStep?)] {
        let m = modelAfterASuccessfulRun()
        m.applyRunFailure(error, engine: .elevenlabs)
        let shown = m.errorStep
        m.settingFixed(.aiEditing)
        let survivesOtherPane = m.errorMessage != nil && m.toast != nil && m.errorStep == step
        m.settingFixed(.apiKey)
        check("run failure: “\(error)” asks for \(String(describing: step)); only a fixed API key "
              + "\(step == nil ? "leaves it" : "clears it") (got \(String(describing: shown)))",
              shown == step && survivesOtherPane
              && (m.errorMessage == nil) == (step != nil) && (m.toast == nil) == (step != nil))
    }
    let unrelated = modelAfterASuccessfulRun()
    unrelated.applyRunFailure(RpcError(code: -32006, message: "engine detail"), engine: .elevenlabs)
    unrelated.errorMessage = "Could not save cue: disk full"
    unrelated.settingFixed(.apiKey)
    check("run failure: a newer unrelated message stays when the API key is fixed",
          unrelated.errorMessage == "Could not save cue: disk full" && unrelated.toast != nil && unrelated.errorStep == nil)

    // The retry itself: run() is what the RUN button calls, and it must clear the
    // previous failure rather than leaving a stale red line under a new run.
    // (Asserted on the state run() sets before it goes async — no engine is
    // spawned to completion here, and the model is thrown away straight after.)
    let retry = modelAfterASuccessfulRun()
    retry.applyRunFailure(RpcError(code: -32008, message: "no route to host"), engine: .elevenlabs)
    retry.run()
    check("run failure: pressing RUN again from the failed state starts a new run and clears the "
          + "old failure (phase \(retry.phase), errorMessage \(retry.errorMessage == nil ? "cleared" : "STALE"))",
          retry.phase == .running && retry.errorMessage == nil && retry.progressLog.isEmpty)
    retry.teardown()

    // ---- no silent fallback -------------------------------------------------
    // A failure ends the run; it never starts a second one behind the user's
    // back. Switching engine stays the user's own action — which is why every
    // failure message says "switch to …" rather than doing it.
    // (This process deliberately never opens UserDefaults, so the stored choice
    // itself is not read here — see the header.)
    let noFallback = modelAfterASuccessfulRun()
    noFallback.applyRunFailure(RpcError(code: -32008, message: "no route to host"), engine: .elevenlabs)
    check("run failure: a failure ends the run rather than quietly starting another one on a "
          + "different engine (phase \(noFallback.phase), stage “\(noFallback.stage)”)",
          noFallback.phase == .setup && noFallback.stage == "failed"
          && (noFallback.errorMessage?.contains("switch to") == true))

    return ok ? 0 : 1
}
