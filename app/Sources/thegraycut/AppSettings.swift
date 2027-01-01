// App-scoped settings in UserDefaults; project tuning lives in Settings.swift.
// Nothing secret goes here — UserDefaults is a world-readable plist that crash
// reports sweep up. Keys go to APIKeyStore.swift.

import Foundation

/// The transcription engine the app runs takes through. Raw values are the
/// identifiers persisted, sent over JSON-RPC and passed on the command line.
enum TranscriptionEngine: String, CaseIterable, Identifiable {
    case local = "local"
    case elevenlabs = "elevenlabs"

    /// A fresh install with nothing stored behaves exactly as the app does today.
    static let fallback: TranscriptionEngine = .local

    var id: String { rawValue }
    var identifier: String { rawValue }

    var displayName: String {
        switch self {
        case .local: return "Local (MLX Whisper)"
        case .elevenlabs: return "ElevenLabs"
        }
    }

    /// Never fails: an unknown identifier (a value written by a newer build, or
    /// garbage) resolves to the default rather than propagating nil.
    static func resolve(_ identifier: String?) -> TranscriptionEngine {
        guard let identifier else { return fallback }
        return TranscriptionEngine(rawValue: identifier) ?? fallback
    }
}

/// App-scoped settings store. Observable so the Settings UI can bind to it;
/// every write goes straight through to UserDefaults, so there is no save step
/// and nothing to lose on a crash.
final class AppSettings: ObservableObject {
    static let engineKey = "transcriptionEngine"
    /// Where the "Save & Run" panel starts. Already written by the setup screen
    /// since long before this store existed — the key is kept verbatim so an
    /// existing install's remembered folder is not lost.
    static let newProjectDirectoryKey = "lastProjectDir"
    static let shortsCaptionFontKey = "shortsCaptionFont"
    static let shortsSpokenColorKey = "shortsSpokenColor"

    /// The instance the app uses. Tests and the headless drive build their own
    /// against a scratch suite.
    static var shared = AppSettings()

    private let defaults: UserDefaults

    @Published var aiProvider: String { didSet { defaults.set(aiProvider, forKey: "aiProvider") } }
    @Published var aiModel: String { didSet { defaults.set(aiModel, forKey: "aiModel") } }
    @Published var chatProvider: String { didSet { defaults.set(chatProvider, forKey: "chatProvider") } }
    @Published var chatModel: String { didSet { defaults.set(chatModel, forKey: "chatModel") } }
    @Published var aiExecutable: String { didSet { defaults.set(aiExecutable, forKey: "aiExecutable") } }
    @Published var aiMinutes: Int { didSet { defaults.set(aiMinutes, forKey: "aiMinutes") } }
    @Published var aiEfforts: [String: String] { didSet { defaults.set(aiEfforts, forKey: "aiEfforts") } }

    var aiEffort: String {
        get { aiEfforts["\(aiProvider):\(aiModel)"] ?? "" }
        set { aiEfforts["\(aiProvider):\(aiModel)"] = newValue }
    }

    @Published var subtitleMaxChars: Int { didSet { defaults.set(subtitleMaxChars, forKey: "subtitleMaxChars") } }
    @Published var subtitleLines: Int { didSet { defaults.set(subtitleLines, forKey: "subtitleLines") } }
    @Published var subtitleMinSeconds: Double { didSet { defaults.set(subtitleMinSeconds, forKey: "subtitleMinSeconds") } }
    @Published var subtitleGapFrames: Int { didSet { defaults.set(subtitleGapFrames, forKey: "subtitleGapFrames") } }

    var subtitleParams: [String: Int] {
        ["max_chars": subtitleMaxChars, "lines": subtitleLines,
         "min_ms": Int((subtitleMinSeconds * 1000).rounded()), "gap_frames": subtitleGapFrames]
    }

    @Published var greenScreen: GreenScreenSettings {
        didSet { defaults.set(try? JSONEncoder().encode(greenScreen), forKey: "greenScreen") }
    }

    @Published var finishingKit: String { didSet { defaults.set(finishingKit, forKey: "finishingKit") } }

    @Published var focuseeFolder: String { didSet { defaults.set(focuseeFolder, forKey: "focuseeFolder") } }

    var mediaListParams: [String: Any] { ["focusee_folder": focuseeFolder] }
    var aiExecutables: [String: String] { aiExecutable.isEmpty ? [:] : [aiProvider: aiExecutable] }

    @Published var shortsCaptionFont: String { didSet { defaults.set(shortsCaptionFont, forKey: AppSettings.shortsCaptionFontKey) } }
    @Published var shortsSpokenColor: String { didSet { defaults.set(shortsSpokenColor, forKey: AppSettings.shortsSpokenColorKey) } }

    @Published var transcriptionEngine: TranscriptionEngine {
        didSet { AppSettings.store(transcriptionEngine, in: defaults) }
    }

    /// Default folder offered when a new project bundle is created. nil = fall
    /// back to wherever the script lives, which is the behavior a fresh install
    /// has always had.
    @Published var newProjectDirectory: URL? {
        didSet { AppSettings.store(newProjectDirectory: newProjectDirectory, in: defaults) }
    }

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        self.greenScreen = defaults.data(forKey: "greenScreen")
            .flatMap { try? JSONDecoder().decode(GreenScreenSettings.self, from: $0) } ?? GreenScreenSettings()
        self.finishingKit = defaults.string(forKey: "finishingKit") ?? ""
        self.focuseeFolder = defaults.string(forKey: "focuseeFolder") ?? ""
        self.aiProvider = defaults.string(forKey: "aiProvider") ?? "claude"
        self.aiModel = defaults.string(forKey: "aiModel") ?? ""
        self.chatProvider = defaults.string(forKey: "chatProvider") ?? ""
        self.chatModel = defaults.string(forKey: "chatModel") ?? ""
        self.aiExecutable = defaults.string(forKey: "aiExecutable") ?? ""
        self.aiEfforts = defaults.dictionary(forKey: "aiEfforts") as? [String: String] ?? [:]
        let minutes = defaults.integer(forKey: "aiMinutes")
        self.aiMinutes = minutes > 0 ? min(minutes, 1440) : 60
        self.subtitleMaxChars = AppSettings.stored(defaults, "subtitleMaxChars", 42, 10...200)
        self.subtitleLines = AppSettings.stored(defaults, "subtitleLines", 1, 1...2)
        self.subtitleMinSeconds = AppSettings.stored(defaults, "subtitleMinSeconds", 1.0, 0...10)
        self.subtitleGapFrames = AppSettings.stored(defaults, "subtitleGapFrames", 0, 0...30)
        self.transcriptionEngine = AppSettings.storedEngine(in: defaults)
        self.newProjectDirectory = AppSettings.storedNewProjectDirectory(in: defaults)
        let shorts = AppSettings.shortsCaptionStyle(in: defaults)
        self.shortsCaptionFont = shorts.font
        self.shortsSpokenColor = shorts.spokenColor
    }

    // MARK: explicit save paths
    //
    // Assignment already writes through, so these add no persistence — what they
    // add is an ANSWER. The Settings sheet's Application pane calls them and
    // reports what came back, and neither consults a project: this is the path
    // that has to work on the home/import screen with nothing open. Each verifies
    // the value actually reached the store rather than assuming it did.

    @discardableResult
    func commit(transcriptionEngine engine: TranscriptionEngine) -> SettingsSaveOutcome {
        transcriptionEngine = engine
        guard AppSettings.storedEngine(in: defaults) == engine else {
            return .failed("the transcription engine did not reach UserDefaults")
        }
        return .saved
    }

    @discardableResult
    func commit(newProjectDirectory url: URL?) -> SettingsSaveOutcome {
        newProjectDirectory = url
        // Compare PATHS, not URLs: URL(fileURLWithPath:) stats the filesystem and
        // marks an existing directory with a trailing slash, so a round-tripped
        // folder is never `==` the URL that went in.
        let readBack = AppSettings.storedNewProjectDirectory(in: defaults)
        guard readBack?.path == url?.standardizedFileURL.path else {
            return .failed("the new-project folder did not reach UserDefaults")
        }
        return .saved
    }

    /// Reads the stored choice, tolerating everything: missing key, a non-string
    /// value written by something else, or an identifier this build does not
    /// know. All of those are the default engine — reading can never throw and
    /// can never stop the app launching.
    static func storedEngine(in defaults: UserDefaults = .standard) -> TranscriptionEngine {
        TranscriptionEngine.resolve(defaults.object(forKey: engineKey) as? String)
    }

    static func shortsCaptionStyle(in defaults: UserDefaults = .standard) -> ShortsCaptionStyle {
        let font = defaults.object(forKey: shortsCaptionFontKey) as? String ?? ""
        let colour = defaults.object(forKey: shortsSpokenColorKey) as? String ?? ""
        let valid = colour.count == 7 && colour.first == "#" && colour.dropFirst().allSatisfy { "0123456789abcdefABCDEF".contains($0) }
        return ShortsCaptionStyle(font: font.isEmpty ? ShortsCaptionStyle.standard.font : font,
                                  spokenColor: valid ? colour.uppercased() : ShortsCaptionStyle.standard.spokenColor)
    }

    private static func stored<T: Comparable>(_ defaults: UserDefaults, _ key: String, _ fallback: T,
                                              _ range: ClosedRange<T>) -> T {
        guard let value = defaults.object(forKey: key) as? T else { return fallback }
        return min(max(value, range.lowerBound), range.upperBound)
    }

    static func store(_ engine: TranscriptionEngine, in defaults: UserDefaults = .standard) {
        defaults.set(engine.identifier, forKey: engineKey)
    }

    /// Tolerant in the same way `storedEngine` is: a missing key, a value of the
    /// wrong shape, or a folder the user has since deleted all read as "no
    /// preference" rather than handing back a path that cannot be opened.
    static func storedNewProjectDirectory(in defaults: UserDefaults = .standard) -> URL? {
        guard let url = defaults.url(forKey: newProjectDirectoryKey) else { return nil }
        var isDir: ObjCBool = false
        guard FileManager.default.fileExists(atPath: url.path, isDirectory: &isDir), isDir.boolValue
        else { return nil }
        return url
    }

    /// Stored as a plain path string, not an archived URL, so `defaults read`
    /// (and the drive's cross-process check) can see it. `URL(forKey:)` reads a
    /// path string back as a file URL, so previously archived values still load.
    static func store(newProjectDirectory url: URL?, in defaults: UserDefaults = .standard) {
        guard let url else { defaults.removeObject(forKey: newProjectDirectoryKey); return }
        defaults.set(url.standardizedFileURL.path, forKey: newProjectDirectoryKey)
    }
}
