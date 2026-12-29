import AppKit
import Foundation
import os

private enum MadeUp {
    static func text(_ count: Int, from alphabet: String) -> String { String((0..<count).map { _ in alphabet.randomElement()! }) }
    static let letters = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
    static let key = "sk" + "-proj-" + text(40, from: letters)
    static let classicKey = "gh" + "p_" + text(36, from: letters)
    static let mail = "made.up." + text(6, from: "abcdefghkmnp") + "@" + "example.com"
    static let commit = text(40, from: "0123456789abcdef")
    static let uuid = UUID().uuidString.lowercased()
    static let values = [key, classicKey, mail]
}

private struct PageLine {
    let text: String
    var size: CGFloat = 24
}

private let code = [
    "import Foundation", "", "func loadToken(for user: User) async throws -> Token {",
    "    let token = try await store.token(for: user.id)", "    guard token.isValid else { throw LoginError.expired }",
    "    return token", "}", "", "let passwordField = NSSecureTextField(frame: .zero)", "for key in dictionary.keys.sorted() { print(key) }",
].map { PageLine(text: $0) }

@MainActor
func runScreenTextSelfCheck(scratch: String) async -> Bool {
    do {
        try checkRules()
        try await checkExport(in: URL(fileURLWithPath: scratch))
        print("screen text selfcheck OK")
        return true
    } catch {
        print("screen text selfcheck FAILED: \(error)")
        return false
    }
}

private func check(_ condition: Bool, _ message: String) throws {
    guard condition else { throw AppError(message) }
}

private func checkRules() throws {
    let long = MadeUp.text(48, from: MadeUp.letters)
    let hidden: [(String, String, PrivateKind)] = [
        ("project key", MadeUp.key, .key), ("classic key", "token \(MadeUp.classicKey) here", .key),
        ("fine-grained key", "github" + "_pat_" + MadeUp.text(40, from: MadeUp.letters), .key),
        ("chat key", "xox" + "b-" + MadeUp.text(30, from: MadeUp.letters), .key),
        ("cloud key", "AK" + "IA" + MadeUp.text(16, from: "ABCDEFGHJKLMNPQRSTUVWXYZ234567"), .key),
        ("maps key", "AI" + "za" + MadeUp.text(35, from: MadeUp.letters), .key),
        ("web token", "ey" + "J" + MadeUp.text(60, from: MadeUp.letters), .key),
        ("setting", "DB_PASSWORD=" + MadeUp.text(14, from: MadeUp.letters), .assignment),
        ("setting with a bracket", "DB_PASSWORD=" + MadeUp.text(7, from: "abcdefgh2345") + "(9[" + MadeUp.text(6, from: MadeUp.letters), .assignment),
        ("setting with a dollar", "DB_PASSWORD=$" + MadeUp.text(6, from: MadeUp.letters) + "!7" + MadeUp.text(6, from: MadeUp.letters), .assignment),
        ("quoted setting", "\"client_secret\": \"" + MadeUp.text(20, from: MadeUp.letters) + "\"", .assignment),
        ("address", "Write to \(MadeUp.mail).", .email), ("long code", long, .longString),
    ]
    for (name, line, kind) in hidden {
        try check(PrivateText.matches(in: line).map(\.kind) == [kind], "The \(name) line did not give one \(kind.rawValue) hit")
    }
    let open = ["commit \(MadeUp.commit)", "id: \(MadeUp.uuid)", "API_KEY=\(MadeUp.uuid)", "PASSWORD=" + String(repeating: "•", count: 16),
                "API_TOKEN=" + String(repeating: "*", count: 20), "\"password\": \"" + String(repeating: ".", count: 14) + "\"",
                String(repeating: "a", count: 40), "git@" + "github.com:owner/repository.git", "let token = try await store.token(for: user.id)",
                "if key == selectedKeyIdentifier { return }", "API_KEY=${SECRET_FROM_VAULT}", "API_KEY=$SECRET_FROM_VAULT", "API_KEY=$(cat ~/secret-file.txt)",
                "API_KEY=<your-key-goes-here>", "API_KEY=os.environ.get(name)", "DEFAULT_KEY: [item.to_dict()", "CACHE_KEY: self.cache_key_name",
                "const accessToken = response.data.accessToken"]
        + code.map(\.text)
    for (index, line) in open.enumerated() {
        try check(PrivateText.matches(in: line).isEmpty, "Harmless line \(index) was taken for private text")
    }
    print("rules: \(hidden.count) private lines found, \(open.count) harmless lines left alone")
}

private func draw(_ lines: [PageLine], to url: URL) throws {
    guard let context = CGContext(data: nil, width: 1920, height: 1080, bitsPerComponent: 8, bytesPerRow: 0,
                                  space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else {
        throw AppError("could not draw a page")
    }
    context.setFillColor(CGColor(red: 0.1, green: 0.1, blue: 0.12, alpha: 1))
    context.fill(CGRect(x: 0, y: 0, width: 1920, height: 1080))
    for (row, line) in lines.enumerated() {
        let font = NSFont.monospacedSystemFont(ofSize: line.size, weight: .regular)
        context.textPosition = CGPoint(x: 80, y: 980 - row * 44)
        CTLineDraw(CTLineCreateWithAttributedString(NSAttributedString(
            string: line.text, attributes: [.font: font, .foregroundColor: NSColor(white: 0.85, alpha: 1)])), context)
    }
    guard let image = context.makeImage(), let png = NSBitmapImageRep(cgImage: image).representation(using: .png, properties: [:]) else {
        throw AppError("could not draw a page")
    }
    try png.write(to: url)
}

private func clip(_ name: String, seconds: Int, fps: Int = 30, page: [PageLine],
                  changes: [(page: [PageLine], from: Double, to: Double)] = [], in folder: URL) throws -> URL {
    var inputs: [String] = [], filter = "[0]null[v0]"
    for (index, lines) in ([page] + changes.map(\.page)).enumerated() {
        let png = folder.appendingPathComponent("\(name)-\(index).png")
        try draw(lines, to: png)
        inputs += ["-loop", "1", "-framerate", "\(fps)", "-i", png.path]
        if index > 0 {
            let change = changes[index - 1]
            filter += ";[v\(index - 1)][\(index)]overlay=enable='gte(t,\(change.from))*lt(t,\(change.to))'[v\(index)]"
        }
    }
    let output = folder.appendingPathComponent("\(name).mp4")
    try generate(inputs + ["-filter_complex", filter, "-map", "[v\(changes.count)]", "-t", "\(seconds)",
                           "-c:v", "libx264", "-pix_fmt", "yuv420p", output.path], output)
    return output
}

private struct Traffic {
    var said = Data()
    var scannedFrom: [Double] = []
    var cancelAfterSave = false
}

@MainActor
private func checkExport(in scratch: URL) async throws {
    let clips = scratch.appendingPathComponent("clips")
    try FileManager.default.createDirectory(at: clips, withIntermediateDirectories: true)
    let flash = try clip("flash", seconds: 20, page: code, changes: [
        (code + [PageLine(text: "OPENAI_API_KEY=" + MadeUp.key)], 7, 7.5), (code + [PageLine(text: "contact: " + MadeUp.mail)], 12, 14),
    ], in: clips)
    let still = try clip("still", seconds: 6, fps: 1, page: code, changes: [(code + [PageLine(text: MadeUp.classicKey, size: 15)], 3, 6)], in: clips)
    let clean = try clip("clean", seconds: 4, page: [
        "commit \(MadeUp.commit)", "id: \(MadeUp.uuid)", "PASSWORD=" + String(repeating: "•", count: 16),
        "API_TOKEN=" + String(repeating: "*", count: 20),
    ].map { PageLine(text: $0) } + code, in: clips)

    let traffic = OSAllocatedUnfairLock(initialState: Traffic())
    let model = AppModel(), real = EngineClient()
    defer { model.teardown(); real.terminate() }
    real.onOutput = { data in traffic.withLock { $0.said.append(data) } }
    let engine = EngineClient(requestHandler: { method, params in
        let sent = try JSONSerialization.data(withJSONObject: params ?? [:])
        let from = params?["start_s"] as? Double
        let cancel = traffic.withLock { state in
            state.said.append(sent)
            guard method == "screen_text.save", let from else { return false }
            state.scannedFrom.append(from)
            defer { state.cancelAfterSave = false }
            return state.cancelAfterSave
        }
        let reply = try await real.call(method, params)
        if cancel { await model.cancelExport() }
        return reply
    })
    try real.start()
    let (bundle, metadata) = try ProjectBundle.create(at: scratch.appendingPathComponent("private.thegraycut"), scriptSource: nil, inputs: [])
    model.adopt(bundle, metadata)
    model.engine = engine
    let _: Data = try await engine.call("initialize", ["engine": "local"])
    let _: Data = try await engine.call("project.open", ["project": bundle.dir.path, "inputs": [String]()])
    let _: Data = try await engine.call("align")
    let _: Data = try await engine.call("media.add", ["paths": [flash, still, clean].map(\.path), "role": "screencast"])
    let list = try JSONSerialization.jsonObject(with: await engine.call("media.list")) as? [String: Any]
    let assets = (list?["media"] as? [[String: Any]] ?? []).compactMap { $0["asset"] as? [String: Any] }
    for (name, frame) in [("flash.mp4", 0), ("still.mp4", 600), ("clean.mp4", 780)] {
        guard let id = assets.first(where: { $0["filename"] as? String == name })?["id"] as? String else { throw AppError("\(name) was not added") }
        let _: Data = try await engine.call("edits.apply", ["op": ["kind": "timeline_edit", "action": "place", "asset_id": id,
                                                                    "track_id": "v2", "start_frame": frame] as [String: Any]])
    }
    model.timeline = try await engine.call("timeline.get", as: Timeline.self)

    var shown: [String] = []
    func export(_ name: String) async throws -> (result: AppModel.ExportResult?, scannedFrom: [Double]) {
        traffic.withLock { $0.scannedFrom = [] }
        if let refusal = model.runExports([(.xml, bundle.exportsDir.appendingPathComponent("\(name).xml"))]) { throw AppError(refusal) }
        let deadline = Date().addingTimeInterval(600)
        while model.isExporting {
            shown.append(model.exportPhaseText)
            guard Date() < deadline else { model.cancelExport(); throw AppError("The \(name) export timed out") }
            try await Task.sleep(nanoseconds: 50_000_000)
        }
        shown += model.exportWarnings + model.reviewItems.flatMap { [$0.key, $0.text, $0.detail] } + ["\(String(describing: model.exportResult))"]
        return (model.exportResult, traffic.withLock { $0.scannedFrom })
    }
    func finished(_ name: String) async throws -> [Double] {
        let (result, scannedFrom) = try await export(name)
        guard case .finished(let written, let missing) = result, written.count == 1, missing.isEmpty else {
            throw AppError("The \(name) export did not finish: \(String(describing: result))")
        }
        return scannedFrom
    }
    func hits() -> [ReviewItem] { model.reviewItems.filter { $0.kind == "private-text" } }
    func warned(_ count: Int) -> Bool { model.exportWarnings.contains { $0.hasPrefix("\(count) possible private text") } }

    traffic.withLock { $0.cancelAfterSave = true }
    let stopped = try await export("stopped")
    try check(stopped.result == .canceled(written: []) && stopped.scannedFrom == [0], "Cancel did not stop the scan after its first part")
    print("cancel: stopped after the first 10 seconds")

    let resumed = try await finished("first")
    try check(!resumed.isEmpty && resumed.first == 10, "The next export did not continue the scan: \(resumed)")
    let found = hits()
    for item in found { print("hit: \(item.key.split(separator: ":")[2]) at \(item.atS ?? -1) s") }
    let expected: [(kind: String, at: Double)] = [("key", 7), ("email", 12), ("key", 23)]
    try check(found.count == expected.count && zip(found, expected).allSatisfy { item, hit in
        item.key.contains(":\(hit.kind):") && abs((item.atS ?? -1) - hit.at) <= 0.25
    }, "Review did not list one key, one email and one key at the right times")
    try check(warned(3), "The export did not warn about three hits")
    let list2 = try JSONSerialization.jsonObject(with: Data(contentsOf: bundle.exportsDir.appendingPathComponent("first redactions.json"))) as? [String: Any]
    let rows = list2?["redactions"] as? [[String: Any]] ?? []
    try check(rows.compactMap { $0["kind"] as? String } == expected.map(\.kind) && rows.allSatisfy { $0["box"] is [String: Double] },
              "The redactions file does not hold the three hits")

    try check(try await finished("second").isEmpty, "A second export scanned again")
    model.markReviewed(found[0], true)
    for _ in 0..<100 where hits().first?.reviewed != true { try await Task.sleep(nanoseconds: 50_000_000) }
    try check(try await finished("third").isEmpty && warned(2), "A reviewed hit was still counted")

    let layoutClips = model.timeline?.trackLayout?.clips.filter { $0.kind == "video" } ?? []
    let kept = assets.first { $0["filename"] as? String == "clean.mp4" }?["id"] as? String
    let removed = layoutClips.filter { $0.assetId != kept }.map(\.id)
    try check(removed.count == 2, "The clips with hits were not on the timeline")
    let _: Data = try await engine.call("edits.apply", ["op": ["kind": "timeline_edit", "action": "delete_clips", "clip_ids": removed] as [String: Any]])
    model.timeline = try await engine.call("timeline.get", as: Timeline.self)
    try check(try await finished("fourth").isEmpty && model.exportWarnings.isEmpty && hits().isEmpty
              && model.exportNote == "No private text found in the frames checked.", "Removing the clips did not clear the warning")
    print("export: continued, not repeated, counted 3 then 2 hits, then none")

    let files = (FileManager.default.enumerator(at: bundle.dir, includingPropertiesForKeys: [.isRegularFileKey])?.allObjects as? [URL] ?? [])
        .filter { (try? $0.resourceValues(forKeys: [.isRegularFileKey]))?.isRegularFile == true }
    try check(files.contains { $0.path.contains("/cache/screen-text/") }, "The scan saved no result")
    let places = try files.map { try Data(contentsOf: $0) } + [traffic.withLock { $0.said }, Data(shown.joined(separator: "\n").utf8)]
    func placesHolding(_ text: String) -> Int { places.filter { $0.range(of: Data(text.utf8)) != nil }.count }
    try check(placesHolding("flash.mp4") >= 3, "The search does not reach the project files, the engine traffic and the messages")
    for value in MadeUp.values {
        try check(placesHolding(String(value.dropFirst(8).prefix(12))) == 0, "A made-up value was left in the project, the logs or a message")
    }
    print("privacy: no made-up value in \(files.count) project files, the engine traffic or the messages")
}
