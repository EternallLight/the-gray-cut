import Foundation

@MainActor
func runChapterExportSelfCheck() -> Bool {
    let fm = FileManager.default
    let root = fm.temporaryDirectory.appendingPathComponent("graycut-chapter-export-\(UUID().uuidString)")
    defer { try? fm.removeItem(at: root) }
    do {
        func expect(_ condition: Bool, _ message: String) throws {
            guard condition else { throw AppError(message) }
        }
        let first = Data("0:00 Hook\n0:05 Demo\n".utf8)
        let second = Data("0:00 Hook\n0:06 Demo\n".utf8)
        let third = Data("0:00 Hook\n0:07 Demo\n".utf8)
        try expect(FolderExport.decision(existing: nil, new: first, lastDigest: nil) == .write,
                   "a missing file is not written")
        try expect(FolderExport.decision(existing: first, new: first, lastDigest: nil) == .unchanged,
                   "a file with the new bytes is not left unchanged")
        try expect(FolderExport.decision(existing: first, new: second, lastDigest: FolderExport.digest(first)) == .write,
                   "the app's own file is not replaced")
        try expect(FolderExport.decision(existing: first, new: second, lastDigest: nil) == .ask,
                   "a file without a record does not ask")
        try expect(FolderExport.decision(existing: first, new: second, lastDigest: FolderExport.digest(third)) == .ask,
                   "a changed file does not ask")
        try expect(FolderExport.digest(Data("abc".utf8)) == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
                   "the digest is not lowercase SHA-256 hex")

        let folder = root.appendingPathComponent("videos/demo-video")
        try fm.createDirectory(at: folder, withIntermediateDirectories: true)
        let script = root.appendingPathComponent("script.md")
        try "# Demo\n\n### Hook\n\nFirst sentence.\n".write(to: script, atomically: true, encoding: .utf8)
        func project(_ name: String) throws -> (URL, ProjectBundle, AppModel) {
            let dir = root.appendingPathComponent(name)
            let (bundle, meta) = try ProjectBundle.create(at: dir, scriptSource: script, inputs: [])
            let model = AppModel()
            model.adopt(bundle, meta)
            model.videoFolder = folder
            return (dir, bundle, model)
        }
        let (dirA, bundle, model) = try project("A.thegraycut")
        var asked = 0
        var answer = false
        model.confirmFolderOverwrite = { _ in asked += 1; return answer }
        let target = folder.appendingPathComponent("chapters.txt")
        func record(_ dir: URL) throws -> String? { try ProjectBundle.open(dir).1.folderExports?["chapters.txt"] }
        func saved() throws -> Data { try Data(contentsOf: target) }
        func export(_ data: Data, from model: AppModel) throws -> FolderExportOutcome {
            try model.exportToVideoFolder(data, as: "chapters.txt")
        }

        try expect(export(first, from: model) == .written(target), "the first copy was not written")
        try expect(saved() == first && record(dirA) == FolderExport.digest(first) && asked == 0,
                   "the first copy or its record is wrong")
        try expect(export(first, from: model) == .unchanged(target) && asked == 0, "the same content was not left as it is")
        try expect(export(second, from: model) == .written(target), "the app's own file was not replaced")
        try expect(saved() == second && record(dirA) == FolderExport.digest(second) && asked == 0,
                   "replacing the app's own file asked or kept the old record")

        let hand = Data("0:00 My own chapter\n".utf8)
        try hand.write(to: target)
        try expect(export(third, from: model) == .kept(target), "a hand-changed file was not kept")
        try expect(saved() == hand && record(dirA) == FolderExport.digest(second) && asked == 1,
                   "keeping a hand-changed file changed the file or the record")
        try expect(export(third, from: model) == .kept(target) && asked == 2, "the app did not ask again")
        answer = true
        try expect(export(third, from: model) == .written(target), "a confirmed replacement was not written")
        try expect(saved() == third && record(dirA) == FolderExport.digest(third) && asked == 3,
                   "a confirmed replacement left the old file or record")

        let (dirB, _, modelB) = try project("B.thegraycut")
        var askedB = 0
        modelB.confirmFolderOverwrite = { _ in askedB += 1; return false }
        try expect(export(first, from: modelB) == .kept(target) && askedB == 1, "a file this project never wrote was not asked about")
        try first.write(to: target)
        try expect(export(first, from: modelB) == .unchanged(target) && askedB == 1, "a file with the new content was asked about")
        try expect(record(dirB) == FolderExport.digest(first), "the unchanged file was not recorded")

        let nowhere = root.appendingPathComponent("videos/nowhere")
        model.videoFolder = nowhere
        try expect(export(first, from: model) == .folderMissing(nowhere), "a missing folder was not reported")
        try expect(!fm.fileExists(atPath: nowhere.path), "a missing folder was created")
        model.videoFolder = nil
        try expect(export(first, from: model) == .noFolder, "an unlinked project did not report the missing link")
        model.videoFolder = bundle.exportsDir
        let ownExport = bundle.exportsDir.appendingPathComponent("chapters.txt")
        try third.write(to: ownExport)
        try expect(export(second, from: model) == .noFolder && Data(contentsOf: ownExport) == third,
                   "a video folder that is the exports folder replaced the earlier export")
        try fm.removeItem(at: ownExport)
        model.videoFolder = nil

        let old = root.appendingPathComponent("Old.thegraycut")
        try fm.createDirectory(at: old, withIntermediateDirectories: true)
        try Data(#"{"name": "Old", "inputs": [], "script": "script.md"}"#.utf8).write(to: old.appendingPathComponent("project.json"))
        let (oldBundle, oldMeta) = try ProjectBundle.open(old)
        try expect(oldMeta.folderExports == nil, "an old project decoded a folder export record")
        try oldBundle.write(oldMeta)
        try expect(!String(contentsOf: oldBundle.metaPath, encoding: .utf8).contains("folderExports"),
                   "saving an old project wrote a folderExports key")

        model.videoFolder = folder
        try expect(model.chaptersFolderNote.contains("also saved as chapters.txt in the video folder demo-video"),
                   "unexpected note for a linked folder: \(model.chaptersFolderNote)")
        model.videoFolder = nowhere
        try expect(model.chaptersFolderNote.contains("was not found"), "unexpected note for a missing folder: \(model.chaptersFolderNote)")
        model.videoFolder = nil
        try expect(model.chaptersFolderNote.hasPrefix("Link a video folder"), "unexpected note without a link: \(model.chaptersFolderNote)")
        try expect(model.exportDisplayName(bundle.exportsDir.appendingPathComponent("chapters.txt")) == "chapters.txt",
                   "an exports file is not shown by its name")
        try expect(model.exportDisplayName(target) == "demo-video/chapters.txt", "the folder copy is not shown with its folder")

        model.videoFolder = folder
        try fm.removeItem(at: target)
        let stub = ChapterExportStub()
        model.engine = EngineClient(requestHandler: { method, params in
            stub.calls.append(method)
            if method == "render", let path = params?["out"] as? String {
                try Data("mp4".utf8).write(to: URL(fileURLWithPath: path))
                return Data("{}".utf8)
            }
            guard method == "export", let path = params?["out_chapters"] as? String else {
                throw AppError("unexpected request \(method)")
            }
            try Data(stub.chapters.utf8).write(to: URL(fileURLWithPath: path))
            return Data("{\"chapters\": \"written\"}".utf8)
        })
        func run(_ url: URL, _ kind: ExportKind = .chapters) throws {
            model.runExports([(kind, url)])
            let deadline = Date().addingTimeInterval(3)
            while model.isExporting, Date() < deadline { RunLoop.main.run(until: Date().addingTimeInterval(0.01)) }
            try expect(!model.isExporting, "the export did not finish")
        }
        let exported = bundle.exportsDir.appendingPathComponent("chapters.txt")
        try run(exported)
        try expect(model.exportResult == .finished(written: [exported, target], notExported: [:]),
                   "unexpected export result: \(String(describing: model.exportResult))")
        try expect(saved() == first && model.exportWarnings.isEmpty, "the export did not copy chapters.txt cleanly: \(model.exportWarnings)")

        let handAgain = Data("0:00 Hand edit\n".utf8)
        try handAgain.write(to: target)
        answer = false
        let exportedAgain = bundle.exportsDir.appendingPathComponent("chapters (1).txt")
        try run(exportedAgain)
        try expect(model.exportResult == .finished(written: [exportedAgain], notExported: [:]),
                   "unexpected result over a hand-changed file: \(String(describing: model.exportResult))")
        try expect(saved() == handAgain, "the export replaced a hand-changed file")
        try expect(model.exportWarnings.count == 1 && model.exportWarnings[0].contains("was kept as it is"),
                   "unexpected warnings: \(model.exportWarnings)")

        try first.write(to: target)
        stub.chapters = "0:00 A short\n"
        model.activeSequenceID = "short"
        let fromShort = bundle.exportsDir.appendingPathComponent("chapters (2).txt")
        try run(fromShort)
        try expect(model.exportResult == .finished(written: [fromShort], notExported: [:]) && model.exportWarnings.isEmpty,
                   "a short's chapters went to the video folder: \(String(describing: model.exportResult)) \(model.exportWarnings)")
        try expect(saved() == first, "a short's chapters replaced the first sequence's chapters.txt")
        try expect(model.chaptersFolderNote.contains("only in the exports folder"),
                   "unexpected note outside the first sequence: \(model.chaptersFolderNote)")

        model.activeSequenceID = MainSequence.id
        model.timeline = Timeline(timebase: 30, segments: [], assets: [:],
                                  sequenceFormat: SequenceFormat(width: 1920, height: 1080, fps: 30))
        let mainMP4 = bundle.exportsDir.appendingPathComponent("main.mp4")
        try run(mainMP4, .mp4)
        model.activeSequenceID = "short"
        try run(bundle.exportsDir.appendingPathComponent("short.mp4"), .mp4)
        try expect(ProjectBundle.open(dirA).1.lastExports?["mp4"] == mainMP4.path,
                   "a short's MP4 replaced the first sequence's Output QA record: \(try ProjectBundle.open(dirA).1.lastExports ?? [:])")
        model.runOutputQA()
        try expect(!model.isExporting && model.exportResult == .failed(model.firstSequenceBlocker ?? "-") && !stub.calls.contains("qa.run"),
                   "Output QA in a short was not refused: \(String(describing: model.exportResult)) \(stub.calls)")
        model.teardown()

        print("PASS  chapter export: the video folder copy is guarded and recorded")
        return true
    } catch {
        print("FAIL  chapter export: \(error)")
        return false
    }
}

private final class ChapterExportStub {
    var chapters = "0:00 Hook\n0:05 Demo\n"
    var calls: [String] = []
}
