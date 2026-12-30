import Foundation

@MainActor
func runScreencastExportSelfCheck() -> Bool {
    let fm = FileManager.default
    let root = fm.temporaryDirectory.appendingPathComponent("graycut-screencast-export-\(UUID().uuidString)")
    defer { try? fm.removeItem(at: root) }
    do {
        func expect(_ condition: Bool, _ message: String) throws {
            guard condition else { throw AppError(message) }
        }
        try expect(ExportKind.screencasts.label == "Screencast transcripts (TXT)", "unexpected label: \(ExportKind.screencasts.label)")
        try expect(ExportKind.screencasts.filename(project: "Demo") == "screencasts.txt", "unexpected exports file name")
        try expect(ExportKind.screencasts.videoFolderName == "input/screencasts.txt"
                   && ExportKind.chapters.videoFolderName == "chapters.txt"
                   && ExportKind.xml.videoFolderName == nil && ExportKind.resolve.videoFolderName == nil,
                   "unexpected videoFolderName: \(String(describing: ExportKind.screencasts.videoFolderName))")
        let kinds = ExportKind.allCases
        try expect(kinds.firstIndex(of: .screencasts) == kinds.firstIndex(of: .chapters).map { $0 + 1 },
                   "screencasts does not come right after chapters")

        let folder = root.appendingPathComponent("videos/demo-video")
        try fm.createDirectory(at: folder, withIntermediateDirectories: true)
        let dir = root.appendingPathComponent("A.thegraycut")
        let (bundle, meta) = try ProjectBundle.create(at: dir, scriptSource: nil, inputs: [])
        let model = AppModel()
        model.adopt(bundle, meta)
        model.videoFolder = folder
        var asked = 0
        var answer = false
        model.confirmFolderOverwrite = { _ in asked += 1; return answer }
        let stub = ScreencastExportStub()
        model.engine = EngineClient(requestHandler: { method, params in try await stub.call(method, params) })

        let target = folder.appendingPathComponent("input/screencasts.txt")
        func record() throws -> String? { try ProjectBundle.open(dir).1.folderExports?["input/screencasts.txt"] }
        func saved() throws -> String { try String(contentsOf: target, encoding: .utf8) }
        func digest(_ text: String) -> String { FolderExport.digest(Data(text.utf8)) }
        func run(_ name: String) throws -> URL {
            let url = bundle.exportsDir.appendingPathComponent(name)
            model.runExports([(.screencasts, url)])
            let deadline = Date().addingTimeInterval(3)
            while model.isExporting, Date() < deadline { RunLoop.main.run(until: Date().addingTimeInterval(0.01)) }
            try expect(!model.isExporting, "the export did not finish")
            return url
        }
        func result() -> String { String(describing: model.exportResult) }

        let first = try run("screencasts.txt")
        try expect(model.exportResult == .finished(written: [first, target], notExported: [:]), "unexpected first result: \(result())")
        try expect(stub.paths == [first.path], "unexpected engine paths: \(stub.paths)")
        try expect(saved() == "first\n" && record() == digest("first\n"), "the first copy or its record is wrong")
        try expect(asked == 0 && model.exportWarnings.isEmpty, "the first export asked or warned: \(model.exportWarnings)")
        try expect(model.exportDisplayName(target) == "input/screencasts.txt",
                   "the folder copy is shown as \(model.exportDisplayName(target))")

        stub.content = "second\n"
        _ = try run("screencasts (1).txt")
        try expect(saved() == "second\n" && record() == digest("second\n") && asked == 0,
                   "the app's own file was not replaced quietly")

        try "hand\n".write(to: target, atomically: true, encoding: .utf8)
        stub.content = "third\n"
        answer = false
        let kept = try run("screencasts (2).txt")
        try expect(model.exportResult == .finished(written: [kept], notExported: [:]), "unexpected result over a hand edit: \(result())")
        try expect(saved() == "hand\n" && record() == digest("second\n") && asked == 1,
                   "keeping a hand-changed file changed the file or the record")
        try expect(model.exportWarnings.count == 1
                   && model.exportWarnings[0].contains("screencasts.txt in the video folder was kept as it is"),
                   "unexpected warnings: \(model.exportWarnings)")
        answer = true
        _ = try run("screencasts (3).txt")
        try expect(saved() == "third\n" && record() == digest("third\n") && asked == 2,
                   "a confirmed replacement left the old file or record")

        let nowhere = root.appendingPathComponent("videos/nowhere")
        model.videoFolder = nowhere
        let only = try run("screencasts (4).txt")
        try expect(model.exportResult == .finished(written: [only], notExported: [:]), "unexpected result for a missing folder: \(result())")
        try expect(model.exportWarnings.count == 1
                   && model.exportWarnings[0].contains("was not found, so screencasts.txt was saved only"),
                   "unexpected warnings for a missing folder: \(model.exportWarnings)")
        try expect(!fm.fileExists(atPath: nowhere.path), "a missing video folder was created")

        model.videoFolder = nil
        let unlinked = try run("screencasts (5).txt")
        try expect(model.exportResult == .finished(written: [unlinked], notExported: [:]) && model.exportWarnings.isEmpty,
                   "unexpected result without a link: \(result()) \(model.exportWarnings)")

        model.videoFolder = folder
        let refusal = "2 screencasts are still being transcribed. Export again when they are ready."
        stub.refusal = refusal
        _ = try run("screencasts (6).txt")
        try expect(model.exportResult == .finished(written: [], notExported: [.screencasts: refusal]),
                   "unexpected result for a refusal: \(result())")
        try expect(saved() == "third\n", "a refused export changed the folder copy")

        try expect(model.screencastsFolderNote.contains("also saved as input/screencasts.txt in the video folder demo-video"),
                   "unexpected note for a linked folder: \(model.screencastsFolderNote)")
        model.videoFolder = nowhere
        try expect(model.screencastsFolderNote.contains("was not found"), "unexpected note for a missing folder: \(model.screencastsFolderNote)")
        model.videoFolder = nil
        try expect(model.screencastsFolderNote.hasPrefix("Link a video folder"), "unexpected note without a link: \(model.screencastsFolderNote)")
        model.mediaEntries = [MediaEntry(id: "screen", role: "screencast",
                                         asset: BrollAsset(id: "screen", path: "/nonexistent/screen.mp4", filename: "screen.mp4", sha256: "", size: 0, mtime: 0,
                                                           durationS: 60, timebase: 30, width: 1920, height: 1080, rFrameRate: "30/1", avgFrameRate: "30/1",
                                                           isVfr: false, hasAudio: true, audioChannels: 1, audioSampleRate: 48000, rotation: 0, wavPath: "", isExternal: false),
                                         readiness: "pending", progress: 0, available: true, usageCount: 0)]
        try expect(model.screencastsFolderNote.hasPrefix("Waiting for screencasts: 0 of 1 ready"),
                   "unexpected note while transcribing: \(model.screencastsFolderNote)")
        model.teardown()

        print("PASS  screencast export: the video folder copy lands in input and is guarded")
        return true
    } catch {
        print("FAIL  screencast export: \(error)")
        return false
    }
}

@MainActor
private final class ScreencastExportStub {
    var content = "first\n"
    var refusal: String?
    var paths: [String] = []
    func call(_ method: String, _ params: [String: Any]?) throws -> Data {
        guard method == "export", let path = params?["out_screencasts"] as? String else {
            throw AppError("unexpected request \(method)")
        }
        paths.append(path)
        if let refusal { throw AppError(refusal) }
        try Data(content.utf8).write(to: URL(fileURLWithPath: path))
        return Data(#"{"screencasts": "written"}"#.utf8)
    }
}
