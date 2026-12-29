// Engine coordinator (PLAN Phase 4 / D8): spawns `graycut serve` and speaks its
// JSON-RPC 2.0 / NDJSON stdio protocol, wrapped in async/await. Progress
// notifications stream to onProgress; a subprocess exit resumes every in-flight
// call with an error so the UI can surface a crash instead of hanging silently.
//
// Not an actor: FileHandle read callbacks land on arbitrary queues, so state is
// guarded by a plain lock — simpler to reason about than actor reentrancy, and
// Swift 5 language mode (Package tools 5.9) skips strict-concurrency checking,
// as the 4a verdict advised for a Swift-light path.

import Foundation

struct RpcError: Error, CustomStringConvertible {
    static let busy = -32003
    let code: Int
    let message: String
    var description: String {
        guard let r = message.range(of: ": "), message[..<r.lowerBound].hasSuffix("Error") else { return message }
        return String(message[r.upperBound...])
    }
}

struct AppError: Error, CustomStringConvertible {
    let message: String
    let details: String?
    init(_ message: String, details: String? = nil) { self.message = message; self.details = details }
    var description: String { message }
}

struct TranscriptionKey {
    let engine: TranscriptionEngine
    var owed: UUID? = UUID()
    var saved: UUID?
}

final class EngineClient: @unchecked Sendable {
    @MainActor var transcriptionKey: TranscriptionKey?
    private let proc = Process()
    private let stdIn = Pipe()
    private let stdOut = Pipe()
    private let stdErr = Pipe()

    private let lock = NSLock()
    private var nextId = 1
    private struct PendingRequest {
        let continuation: CheckedContinuation<Data, Error>
        let foreground: Bool
    }

    private var pending: [Int: PendingRequest] = [:]
    private var outBuf = Data()
    private var errTail: [String] = []
    private var terminated = false
    private var closing = false
    private var exitFailure: AppError?
    private var injectedForeground = 0
    private var runningOperations: [String] = []
    private var openSequence = MainSequence.id
    private var mediaLists = 0
    @MainActor var adoptedMediaOrder = 0
    private let requestHandler: (@Sendable (String, [String: Any]?) async throws -> Data)?
    private let writeLine: (Data) throws -> Void

    init(requestHandler: (@Sendable (String, [String: Any]?) async throws -> Data)? = nil,
         writeLine: ((Data) throws -> Void)? = nil) {
        self.requestHandler = requestHandler
        self.writeLine = writeLine ?? { [stdIn] in try stdIn.fileHandleForWriting.write(contentsOf: $0) }
    }

    private func beginInjectedRequest(foreground: Bool) throws {
        lock.lock()
        defer { lock.unlock() }
        guard !terminated else { throw AppError("engine is not running") }
        if foreground { injectedForeground += 1 }
    }

    private func endInjectedRequest() {
        lock.lock()
        defer { lock.unlock() }
        injectedForeground -= 1
    }

    var sequence: String {
        lock.lock()
        defer { lock.unlock() }
        return openSequence
    }

    func setSequence(_ id: String) {
        lock.lock()
        openSequence = id
        lock.unlock()
    }

    var onProgress: ((String) -> Void)?   // fired off the read queue; hop to main in the UI
    var onOutput: ((Data) -> Void)?
    var onBrollNotification: ((String, Data) -> Void)?
    var onChatEvent: ((Data) -> Void)?
    var onGraphicsNotification: ((String, Data) -> Void)?
    var onTimelineChanged: ((Data) -> Void)?
    var onStop: (() -> Void)?
    var isRunning: Bool { terminationError == nil && (requestHandler != nil || proc.isRunning) }
    var terminationError: AppError? {
        lock.lock()
        defer { lock.unlock() }
        return exitFailure
    }
    var isIdle: Bool {
        lock.lock()
        defer { lock.unlock() }
        return !terminated && injectedForeground == 0 && !pending.values.contains(where: \.foreground)
    }

    static let asyncMethods: Set = ["align", "ai.prepare", "ai.run", "ai.details", "ai.providers", "ai.models", "ai.check", "render", "render.preflight",
                                    "qa.run", "model.download", "media.prepare", "broll.run", "broll.keep", "broll.emphasize", "plan.coverage", "export",
                                    "motion_graphics.import", "footage.map", "shorts.find", "camera.run"]
    var runsOperation: Bool {
        lock.lock()
        defer { lock.unlock() }
        return !runningOperations.isEmpty
    }
    var operationBesidesMediaPreparation: String? {
        lock.lock()
        defer { lock.unlock() }
        return runningOperations.first { $0 != "media.prepare" }
    }

    private func beginOperation(_ method: String) {
        lock.lock()
        defer { lock.unlock() }
        runningOperations.append(method)
    }

    private func endOperation(_ method: String) {
        lock.lock()
        defer { lock.unlock() }
        if let index = runningOperations.firstIndex(of: method) { runningOperations.remove(at: index) }
    }

    // Engine resolution order, highest precedence first:
    //   1. GRAYCUT_ENGINE_PY — a python interpreter path used VERBATIM as one argv
    //      element (space-safe; works for paths inside "The Gray Cut.app")
    //   2. GRAYCUT_ENGINE_CMD / _CWD — legacy full-command override; splits on
    //      spaces, so it cannot express paths containing spaces
    //   3. a bundled engine inside the .app (Resources/engine/python)
    //   4. dev default: `uv run graycut serve` from the repo (GraycutRepo / cwd)
    static func bundledPython() -> String? {
        guard let res = Bundle.main.resourceURL else { return nil }
        let bin = res.appendingPathComponent("engine/python/bin")
        let fm = FileManager.default
        // no hardcoded minor version: make-app.sh decides which Python it bundles,
        // we take whatever python3* landed in the bundle's bin
        let names = ((try? fm.contentsOfDirectory(atPath: bin.path)) ?? []).sorted()
        for name in ["python3"] + names.filter({ $0.hasPrefix("python3.") }) {
            let py = bin.appendingPathComponent(name).path
            if fm.isExecutableFile(atPath: py) { return py }
        }
        return nil
    }
    static func defaultCommand() -> [String] {
        let env = ProcessInfo.processInfo.environment
        if let py = env["GRAYCUT_ENGINE_PY"], !py.isEmpty {
            return [py, "-m", "graycut.cli", "serve"]
        }
        if let cmd = env["GRAYCUT_ENGINE_CMD"], !cmd.isEmpty {
            return cmd.split(separator: " ").map(String.init)
        }
        if let py = bundledPython() { return [py, "-m", "graycut.cli", "serve"] }
        return ["uv", "run", "graycut", "serve"]
    }
    static func defaultCwd() -> String {
        if let cwd = ProcessInfo.processInfo.environment["GRAYCUT_ENGINE_CWD"] { return cwd }
        if bundledPython() != nil, let res = Bundle.main.resourceURL {
            return res.appendingPathComponent("engine").path   // graycut is in site-packages; cwd is incidental
        }
        return Bundle.main.object(forInfoDictionaryKey: "GraycutRepo") as? String  // dev .app launch
            ?? FileManager.default.currentDirectoryPath
    }

    static func processEnvironment() -> [String: String] {
        // Finder-launched apps get a minimal PATH that misses uv — extend it
        var env = ProcessInfo.processInfo.environment
        let extra = ["\(NSHomeDirectory())/.local/bin", "/opt/homebrew/bin", "/usr/local/bin"]
        env["PATH"] = (extra + [(env["PATH"] ?? "")]).joined(separator: ":")
        // Strip it so a stale shell variable cannot override a key the user
        // just deleted in Settings; the key travels as an initialize param only.
        for name in APIKeyStore.engineEnvironmentVariables { env.removeValue(forKey: name) }
        return env
    }

    static func helperCommand() -> [String] {
        var command = defaultCommand()
        if command.last == "serve" { command.removeLast() }
        return command + ["graphics-render"]
    }

    func start(command: [String] = EngineClient.defaultCommand(),
               cwd: String = EngineClient.defaultCwd()) throws {
        if requestHandler != nil { return }
        proc.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        proc.arguments = command
        proc.currentDirectoryURL = URL(fileURLWithPath: cwd)
        proc.environment = EngineClient.processEnvironment()
        proc.standardInput = stdIn
        proc.standardOutput = stdOut
        proc.standardError = stdErr

        stdOut.fileHandleForReading.readabilityHandler = { [weak self] h in
            self?.onData(h.availableData)
        }
        stdErr.fileHandleForReading.readabilityHandler = { [weak self] h in
            guard let self else { return }
            let data = h.availableData
            self.onOutput?(data)
            guard let s = String(data: data, encoding: .utf8), !s.isEmpty else { return }
            self.lock.lock()
            self.errTail.append(s)
            if self.errTail.count > 60 { self.errTail.removeFirst(self.errTail.count - 60) }
            self.lock.unlock()
        }
        proc.terminationHandler = { [weak self] p in self?.onExit(p.terminationStatus) }
        try proc.run()
    }

    // MARK: JSON-RPC calls

    /// Call a method and return its `result` as JSON Data (decode per-method).
    func call(_ method: String, _ params: [String: Any]? = nil) async throws -> Data {
        #if DEBUG
        let traceStart = ProcessInfo.processInfo.environment["GRAYCUT_RPC_TRACE"] == "1" ? DispatchTime.now().uptimeNanoseconds : nil
        defer { if let traceStart { fputs("rpc \(method) \(Double(DispatchTime.now().uptimeNanoseconds - traceStart) / 1e6)\n", stderr) } }
        #endif
        let operation = Self.asyncMethods.contains(method)
        if operation { beginOperation(method) }
        defer { if operation { endOperation(method) } }
        let foreground = method != "shorts.fill"
        var params = params ?? [:]
        if params["sequence"] == nil { params["sequence"] = sequence }
        if let requestHandler {
            try beginInjectedRequest(foreground: foreground)
            defer { if foreground { endInjectedRequest() } }
            return try await requestHandler(method, params)
        }
        return try await withCheckedThrowingContinuation { send(method, params, foreground: foreground, to: $0) }
    }

    @MainActor
    func fillShort(_ params: [String: Any]) async throws -> ShortFillReply {
        let data: Data
        if let requestHandler {
            try beginInjectedRequest(foreground: false)
            data = try await requestHandler("shorts.fill", params)
        } else {
            data = try await withCheckedThrowingContinuation { send("shorts.fill", params, foreground: false, to: $0) }
        }
        return try Self.decoder().decode(ShortFillReply.self, from: data)
    }

    private func send(_ method: String, _ params: [String: Any], foreground: Bool,
                      to continuation: CheckedContinuation<Data, Error>) {
        let id = nextRequestId()
        let msg: [String: Any] = ["jsonrpc": "2.0", "id": id, "method": method, "params": params]
        do {
            let line = try JSONSerialization.data(withJSONObject: msg) + Data("\n".utf8)
            lock.lock()
            if terminated {
                lock.unlock()
                continuation.resume(throwing: AppError("engine is not running"))
                return
            }
            pending[id] = PendingRequest(continuation: continuation, foreground: foreground)
            lock.unlock()
            do {
                try writeLine(line)
            } catch {
                lock.lock(); let waiter = pending.removeValue(forKey: id); lock.unlock()
                waiter?.continuation.resume(throwing: error)
            }
        } catch {
            continuation.resume(throwing: error)
        }
    }

    /// The one decoder configuration every typed call uses. Exposed so a check
    /// that needs the raw JSON as well can decode it exactly as the app does,
    /// rather than reimplementing the strategy and drifting from it.
    static func decoder() -> JSONDecoder {
        let dec = JSONDecoder()
        dec.keyDecodingStrategy = .convertFromSnakeCase
        return dec
    }

    func call<T: Decodable>(_ method: String, _ params: [String: Any]? = nil, as type: T.Type) async throws -> T {
        let data = try await call(method, params)
        return try EngineClient.decoder().decode(T.self, from: data)
    }

    func callBeforeStopping(_ method: String, _ params: [String: Any], seconds: Double) {
        let ended = DispatchSemaphore(value: 0)
        let attempts = Task.detached {
            defer { ended.signal() }
            while !Task.isCancelled {
                do {
                    _ = try await self.call(method, params)
                    return
                } catch {
                    guard (error as? RpcError)?.code == RpcError.busy else { return }
                    _ = try? await self.call("cancel")
                    try? await Task.sleep(nanoseconds: 50_000_000)
                }
            }
        }
        _ = ended.wait(timeout: .now() + seconds)
        attempts.cancel()
    }

    /// Fire-and-forget cancel of the running async op (align/render).
    func cancel() { Task { _ = try? await self.call("cancel") } }

    func shutdown() async { _ = try? await call("shutdown") }

    func terminate() {
        lock.lock()
        closing = true
        lock.unlock()
        stdOut.fileHandleForReading.readabilityHandler = nil
        stdErr.fileHandleForReading.readabilityHandler = nil
        if proc.isRunning { proc.terminate() }
    }

    // MARK: wire plumbing

    private func nextRequestId() -> Int {
        lock.lock(); defer { lock.unlock() }
        let i = nextId; nextId += 1; return i
    }

    private func onData(_ data: Data) {
        guard !data.isEmpty else { return }
        onOutput?(data)
        lock.lock()
        var scanFrom = outBuf.endIndex
        outBuf.append(data)
        var lines: [Data] = []
        while let nl = outBuf[scanFrom...].firstIndex(of: 0x0A) {           // NDJSON: one message per line
            lines.append(outBuf.subdata(in: outBuf.startIndex..<nl))
            outBuf.removeSubrange(outBuf.startIndex...nl)
            scanFrom = outBuf.startIndex
        }
        lock.unlock()
        for line in lines { handleLine(line) }
    }

    func handleLine(_ line: Data) {
        guard let obj = try? JSONSerialization.jsonObject(with: line) as? [String: Any] else { return }
        if let method = obj["method"] as? String {            // notification (no id)
            if method == "progress",
               let p = obj["params"] as? [String: Any],
               let msg = p["message"] as? String {
                onProgress?(msg)
            }
            if method == "ai.progress", let p = obj["params"] as? [String: Any] {
                if let text = p["text"] as? String { onProgress?(text) }
                else if let tool = p["name"] as? String { onProgress?("Inspecting: \(tool)") }
                else if let model = p["model"] as? String { onProgress?("Editing with \(model)") }
            }
            if ["media.progress", "broll.progress", "footage.progress", "shorts.fill.step"].contains(method),
               let params = obj["params"], let data = try? JSONSerialization.data(withJSONObject: params) {
                onBrollNotification?(method, data)
            }
            if ["graphics.state", "graphics.preview", "graphics.job", "chat.graphics", "graphics.progress", "graphics.operation", "graphics.drained"].contains(method),
               let params = obj["params"], let data = try? JSONSerialization.data(withJSONObject: params) {
                onGraphicsNotification?(method, data)
            }
            if method == "chat.event", let params = obj["params"],
               let data = try? JSONSerialization.data(withJSONObject: params) {
                onChatEvent?(data)
            }
            if method == "timeline.changed" {
                let result = (obj["params"] as? [String: Any])?["result"] as? [String: Any]
                onTimelineChanged?(result.flatMap { try? JSONSerialization.data(withJSONObject: numberMediaList($0)) } ?? Data())
            }
            return
        }
        guard let id = obj["id"] as? Int else { return }
        lock.lock(); let cont = pending.removeValue(forKey: id)?.continuation; lock.unlock()
        guard let cont else { return }
        if let err = obj["error"] as? [String: Any] {
            cont.resume(throwing: RpcError(code: err["code"] as? Int ?? -1,
                                           message: err["message"] as? String ?? "unknown"))
        } else {
            let result = numberMediaList(obj["result"] ?? [:])
            let data = (try? JSONSerialization.data(withJSONObject: result)) ?? Data("{}".utf8)
            cont.resume(returning: data)
        }
    }

    // Replies are decoded in parallel, so only this queue knows their order.
    private func numberMediaList(_ result: Any) -> Any {
        guard var reply = result as? [String: Any], reply["media"] != nil else { return result }
        lock.lock()
        defer { lock.unlock() }
        mediaLists += 1
        reply["media_order"] = mediaLists
        return reply
    }

    func onExit(_ status: Int32) {
        lock.lock()
        terminated = true
        let waiters = pending; pending.removeAll()
        let details = "Exit status \(status)\n\(errTail.joined().suffix(800))"
        let err = exitFailure ?? AppError("The editing engine stopped.", details: details)
        exitFailure = err
        let crashed = status != 0 && !closing
        lock.unlock()
        if crashed { NSLog("%@", "The editing engine stopped. \(details)") }
        for request in waiters.values { request.continuation.resume(throwing: err) }
        onStop?()
    }
}
