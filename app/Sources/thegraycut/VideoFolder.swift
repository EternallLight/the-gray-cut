import Foundation

struct VideoFolder: Equatable {
    let url: URL
    var slug: String { url.lastPathComponent }
    var scriptURL: URL { url.appendingPathComponent("script.md") }
    var dictionaryURL: URL { url.appendingPathComponent("transcription-dictionary.txt") }

    var exists: Bool {
        var directory: ObjCBool = false
        return FileManager.default.fileExists(atPath: url.path, isDirectory: &directory) && directory.boolValue
    }

    func script() throws -> String? {
        guard FileManager.default.fileExists(atPath: scriptURL.path) else { return nil }
        let text = try String(contentsOf: scriptURL, encoding: .utf8).replacingOccurrences(of: "\r\n", with: "\n")
        return text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? nil : text
    }

    func dictionary() throws -> String? {
        guard FileManager.default.fileExists(atPath: dictionaryURL.path) else { return nil }
        return try AppModel.readVocabularyFile(dictionaryURL)
    }
}

enum VideoFolderScriptRoute { case newProjectScript, projectScript, sectionMapping }

struct VideoFolderRefresh: Equatable {
    var script: String?
    var newTerms: [String] = []
    var missing: [String] = []
    var isEmpty: Bool { script == nil && newTerms.isEmpty }

    init(folderScript: String?, projectScript: String?, folderDictionary: String?, projectTerms: [String]) {
        let unix = { (text: String?) in text?.replacingOccurrences(of: "\r\n", with: "\n") }
        if let folderScript {
            if unix(folderScript) != unix(projectScript) { script = folderScript }
        } else { missing.append("script.md") }
        if let folderDictionary {
            let known = Set(projectTerms.map { $0.lowercased() })
            newTerms = AppModel.vocabularyTerms(folderDictionary).filter { !known.contains($0.lowercased()) }
        } else { missing.append("transcription-dictionary.txt") }
    }
}
