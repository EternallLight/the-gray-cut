import AppKit
import Combine
import SwiftUI

private final class StallMeter: @unchecked Sendable {
    private let lock = NSLock()
    private let timer = DispatchSource.makeTimerSource(queue: DispatchQueue(label: "stall-meter"))
    private var outstanding = false
    private var worst: UInt64 = 0

    init() {
        timer.schedule(deadline: .now(), repeating: .milliseconds(5))
        timer.setEventHandler { [weak self] in self?.ping() }
        timer.resume()
    }

    private func ping() {
        lock.lock()
        defer { lock.unlock() }
        guard !outstanding else { return }
        outstanding = true
        let sent = DispatchTime.now().uptimeNanoseconds
        DispatchQueue.main.async { [weak self] in self?.answer(sent) }
    }

    private func answer(_ sent: UInt64) {
        lock.lock()
        defer { lock.unlock() }
        worst = max(worst, DispatchTime.now().uptimeNanoseconds - sent)
        outstanding = false
    }

    func reset() {
        lock.lock()
        worst = 0
        lock.unlock()
    }

    var maximumMs: Double {
        lock.lock()
        defer { lock.unlock() }
        return Double(worst) / 1e6
    }

    func stop() { timer.cancel() }
}

@MainActor
func runSwitchFreezeSelfCheck(project: String, out: String) async -> Bool {
    setbuf(stdout, nil)
    let model = AppModel()
    let engine = EngineClient()
    let meter = StallMeter()
    var window: NSWindow?
    defer { meter.stop(); model.teardown(); engine.terminate(); window?.orderOut(nil) }
    func settle(_ extra: Double) async throws {
        let deadline = Date().addingTimeInterval(120)
        while !engine.isIdle || model.previewRebuilding {
            guard Date() < deadline else { throw AppError("The engine or the preview did not settle within 120 s") }
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        try await Task.sleep(nanoseconds: UInt64(extra * 1e9))
    }
    do {
        try FileManager.default.createDirectory(atPath: out, withIntermediateDirectories: true)
        try engine.start()
        let engineName = ProcessInfo.processInfo.environment["GRAYCUT_FREEZE_ENGINE"] ?? "elevenlabs"
        let _: Data = try await engine.call("initialize", ["engine": engineName])
        let (bundle, metadata) = try ProjectBundle.open(URL(fileURLWithPath: project))
        model.adopt(bundle, metadata)
        model.inputURLs = metadata.inputs.map { URL(fileURLWithPath: $0) }
        model.engine = engine
        if model.activeSequenceID != MainSequence.id { model.activeSequenceID = MainSequence.id }
        engine.setSequence(MainSequence.id)
        var params: [String: Any] = ["project": project, "inputs": metadata.inputs]
        if metadata.script != nil { params["script"] = bundle.scriptPath.path }
        if let vocabulary = metadata.vocabulary { params["vocabulary"] = vocabulary }
        let _: Data = try await engine.call("project.open", params)
        let summary = try await engine.call("align", as: AlignSummary.self)
        await model.refreshSequences()
        try await model.loadOpenSequence(summary: summary, using: engine)
        model.phase = .review
        let tall = model.sequences.filter { $0.id != MainSequence.id && $0.tall }
        guard tall.count >= 2 else { throw AppError("The project needs two tall sequences, found \(tall.count)") }
        let frame = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1500, height: 950)
        let native = NSWindow(contentRect: NSRect(x: frame.minX + 20, y: frame.maxY - 970, width: 1500, height: 950),
                              styleMask: [.titled, .closable, .resizable], backing: .buffered, defer: false)
        native.isReleasedWhenClosed = false
        native.contentView = NSHostingView(rootView: RootView().environmentObject(model))
        native.orderFront(nil)
        window = native
        try await settle(2)
        var formats: [String: (Int, Int)] = [:]
        for info in model.sequences { if let w = info.width, let h = info.height { formats[info.id] = (w, h) } }
        if let main = model.timeline?.sequenceFormat { formats[MainSequence.id] = (main.width, main.height) }
        let cold = project.hasPrefix("/private/tmp/")
        let returnBars = (shown: 0.15, editable: 0.6, stall: 250.0)
        let steps: [(String, (shown: Double, editable: Double, stall: Double), () async -> Bool)] = [
            ("main-to-short-first", (1.0, 1.5, 300), { await model.switchSequence(to: tall[0].id) }),
            ("short-to-main-return", returnBars, { await model.switchSequence(to: MainSequence.id) }),
            ("main-to-short-return", returnBars, { await model.switchSequence(to: tall[0].id) }),
            ("short-to-main-return-2", returnBars, { await model.switchSequence(to: MainSequence.id) }),
            ("open-tab-cold", (1.5, 2.0, 300), {
                guard cold else { model.errorMessage = "open-tab-cold deletes preview audio, so it runs only on a copy under /private/tmp/"; return false }
                try? FileManager.default.removeItem(at: bundle.dir.appendingPathComponent("cache/preview-audio"))
                return await model.openSequenceTab(tall[1].id)
            }),
        ]
        var passed = true
        for (name, bars, step) in steps {
            let sampler = Process()
            sampler.executableURL = URL(fileURLWithPath: "/usr/bin/sample")
            sampler.arguments = [String(ProcessInfo.processInfo.processIdentifier), "8", "1", "-file", "\(out)/\(name)-sample.txt"]
            sampler.standardOutput = FileHandle.nullDevice
            sampler.standardError = FileHandle.nullDevice
            try sampler.run()
            try await Task.sleep(nanoseconds: 500_000_000)
            let startIDs = Set(model.mediaEntries.map(\.id))
            var binEmpty = 0, binChanged = 0, mixed = 0
            let bin = model.$mediaEntries.dropFirst().sink { entries in
                if entries.isEmpty { binEmpty += 1 }
                if Set(entries.map(\.id)) != startIDs { binChanged += 1 }
            }
            let poll = Timer(timeInterval: 0.01, repeats: true) { _ in
                MainActor.assumeIsolated {
                    guard let shown = model.timeline?.sequenceFormat, let want = formats[model.activeSequenceID] else { return }
                    if (shown.width, shown.height) != want { mixed += 1 }
                }
            }
            RunLoop.main.add(poll, forMode: .common)
            meter.reset()
            model.lastSequenceSwitch = nil
            let started = DispatchTime.now().uptimeNanoseconds
            func since() -> Double { Double(DispatchTime.now().uptimeNanoseconds - started) / 1e9 }
            let switched = await step()
            let editable = since()
            guard switched, model.errorMessage == nil else {
                poll.invalidate(); bin.cancel(); sampler.terminate()
                throw AppError("\(name) did not switch: \(model.errorMessage ?? "refused")")
            }
            try await settle(0)
            let settled = since()
            try await Task.sleep(nanoseconds: 1_000_000_000)
            poll.invalidate()
            bin.cancel()
            let stall = meter.maximumMs
            if let shown = model.timeline?.sequenceFormat { formats[model.activeSequenceID] = (shown.width, shown.height) }
            while sampler.isRunning { try await Task.sleep(nanoseconds: 50_000_000) }
            let shown = model.lastSequenceSwitch?.shown ?? -1
            let over = shown >= bars.shown || editable >= bars.editable || stall >= bars.stall || binEmpty > 0 || binChanged > 0 || mixed > 0
            passed = passed && !over
            print("step \(name) shown-s=\(String(format: "%.3f", shown)) editable-s=\(String(format: "%.3f", editable)) settled-s=\(String(format: "%.3f", settled)) max-stall-ms=\(String(format: "%.1f", stall)) bin-empty=\(binEmpty) bin-ids-changed=\(binChanged) mixed=\(mixed)\(over ? " OVER" : "")")
        }
        guard passed else {
            print("FAIL switch freeze: a step missed its bar")
            return false
        }
        print("PASS switch freeze measured")
        return true
    } catch {
        print("FAIL switch freeze: \(error)")
        return false
    }
}
