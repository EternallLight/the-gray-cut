import Foundation

struct NewProjectMedia {
    struct Duplicate: Equatable {
        let filename: String
        let paths: [URL]
    }
    var script: URL?
    var talkingHead: [URL] = []
    var screencasts: [URL] = []
    var motionGraphics: [URL] = []
    var intro: URL?
    var selection: Set<URL> = []
    var pendingScripts: [URL] = []
    var duplicate: Duplicate?
    var allURLs: [URL] { talkingHead + (script.map { [$0] } ?? []) + motionGraphics + screencasts + (intro.map { [$0] } ?? []) }
    var sortLabel: String { numericSequence(talkingHead) ? "By number" : "By date modified" }
    private func number(_ url: URL) -> Int? {
        let stem = url.deletingPathExtension().lastPathComponent
        guard !stem.isEmpty, stem.allSatisfy({ $0.isASCII && $0.isNumber }), let value = Int(stem), value > 0 else { return nil }
        return value
    }
    private func numericSequence(_ urls: [URL]) -> Bool {
        let values = urls.compactMap(number)
        return !urls.isEmpty && values.count == urls.count && values.sorted() == Array(1...urls.count)
    }
    private func date(_ url: URL) -> Date {
        (try? url.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? .distantPast
    }
    func orderedByDate(_ urls: [URL]) -> [URL] {
        urls.sorted { date($0) == date($1) ? $0.path < $1.path : date($0) < date($1) }
    }
    func orderedTalkingHead(_ urls: [URL]) -> [URL] {
        numericSequence(urls) ? urls.sorted { number($0)! < number($1)! } : orderedByDate(urls)
    }
    mutating func add(_ urls: [URL], destination: String?) {
        let candidates = urls.map { $0.standardizedFileURL }
        var known = allURLs + pendingScripts
        var accepted: [URL] = []
        for url in candidates where Self.supported(url) {
            if known.contains(url) { continue }
            if let conflict = known.first(where: { $0.lastPathComponent == url.lastPathComponent }) {
                duplicate = Duplicate(filename: url.lastPathComponent, paths: [conflict, url])
                return
            }
            known.append(url)
            accepted.append(url)
        }
        duplicate = nil
        for url in accepted {
            if ["md", "txt"].contains(url.pathExtension.lowercased()) {
                if script == nil { script = url } else { pendingScripts.append(url) }
            } else {
                let role = destination == "script" ? nil : destination
                assign(url, to: role ?? (url.lastPathComponent.lowercased().contains("intro") ? "intro" : (number(url) != nil ? "talkingHead" : "screencast")))
            }
        }
        sort()
    }
    static func supported(_ url: URL) -> Bool {
        ["md", "txt", "mp4", "mov", "m4v", "mkv"].contains(url.pathExtension.lowercased())
    }
    static func expanded(_ urls: [URL], includingAudio: Bool = false) throws -> [URL] {
        var files: [URL] = []
        for url in urls {
            if url.hasDirectoryPath || (try? url.resourceValues(forKeys: [.isDirectoryKey]).isDirectory) == true {
                files += try FileManager.default.contentsOfDirectory(at: url, includingPropertiesForKeys: [.isRegularFileKey], options: [.skipsHiddenFiles])
                    .filter { url in
                        guard supported(url) || includingAudio && ["wav", "aif", "aiff", "mp3", "m4a", "aac", "flac", "ogg"].contains(url.pathExtension.lowercased()) else { return false }
                        return try url.resourceValues(forKeys: [.isRegularFileKey]).isRegularFile == true
                    }
                    .sorted { $0.lastPathComponent.localizedStandardCompare($1.lastPathComponent) == .orderedAscending }
            } else { files.append(url) }
        }
        return files
    }
    private mutating func assign(_ url: URL, to role: String) {
        if role == "talkingHead" { talkingHead.append(url) }
        else if role == "motion_graphics" { motionGraphics.append(url) }
        else if role == "intro", intro == nil { intro = url }
        else { screencasts.append(url) }
    }
    private mutating func sort() {
        talkingHead = orderedTalkingHead(talkingHead)
        screencasts = orderedByDate(screencasts)
        motionGraphics.sort { $0.lastPathComponent.localizedStandardCompare($1.lastPathComponent) == .orderedAscending }
    }
    mutating func move(_ urls: Set<URL>, to role: String) {
        guard role != "script" else { return }
        let selected = allURLs.filter { urls.contains($0) && !["md", "txt"].contains($0.pathExtension.lowercased()) }
        let existing: Set<URL>
        switch role {
        case "intro": existing = Set(intro.map { [$0] } ?? [])
        case "talkingHead": existing = Set(talkingHead)
        case "motion_graphics": existing = Set(motionGraphics)
        default: existing = Set(screencasts)
        }
        let moving = selected.filter { !existing.contains($0) }
        remove(Set(moving))
        for url in moving { assign(url, to: role) }
        selection = Set(selected)
        sort()
    }
    mutating func remove(_ urls: Set<URL>) {
        talkingHead.removeAll { urls.contains($0) }
        screencasts.removeAll { urls.contains($0) }
        motionGraphics.removeAll { urls.contains($0) }
        if let script, urls.contains(script) { self.script = nil }
        if let intro, urls.contains(intro) { self.intro = nil }
        pendingScripts.removeAll { urls.contains($0) }
        selection.subtract(urls)
        sort()
    }
    mutating func resolveScript(replace: Bool) {
        guard !pendingScripts.isEmpty else { return }
        let next = pendingScripts.removeFirst()
        if replace { script = next }
    }
}
