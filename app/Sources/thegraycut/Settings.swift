// Engine tuning knobs surfaced in the Engine Tuning sheet. The JSON keys MUST
// match src/graycut/settings.py verbatim — that file is the other half of the
// contract (it clamps again server-side, warns on unknown keys, and treats a
// missing file or key as the engine default). Durations are integer
// milliseconds; the rescue/margin knobs are 0–1 fractions.

import Foundation

struct Knob: Identifiable {
    let key: String            // JSON key, verbatim from settings.py
    let label: String
    let help: String
    let unit: String           // "ms" / "words" / "frames" / "" for fractions
    let def: Double
    let min: Double
    let max: Double
    let advanced: Bool
    var id: String { key }
}

enum EngineTuning {
    static let knobs: [Knob] = [
        // pauses & timing — the perceived-tightness dials
        Knob(key: "pause_after_sentence_ms", label: "Pause after a sentence",
             help: "Breath kept after each sentence's last word before the cut.",
             unit: "ms", def: 240, min: 0, max: 2000, advanced: false),
        Knob(key: "pause_after_paragraph_ms", label: "Pause after a paragraph",
             help: "Same, for the last sentence of a paragraph.",
             unit: "ms", def: 240, min: 0, max: 3000, advanced: false),
        Knob(key: "pre_roll_ms", label: "Pre-roll before speech",
             help: "Lead-in kept before a clip's first word when its onset is well anchored.",
             unit: "ms", def: 100, min: 0, max: 1000, advanced: false),
        Knob(key: "cut_handle_ms", label: "Safety handle at cuts",
             help: "Wider lead-in used when the word boundary is uncertain.",
             unit: "ms", def: 300, min: 0, max: 1000, advanced: false),
        Knob(key: "max_pause_ms", label: "Longest pause kept",
             help: "Silence inside a clip longer than this gets compressed.",
             unit: "ms", def: 800, min: 100, max: 5000, advanced: false),
        Knob(key: "kept_pause_ms", label: "Pause kept after compression",
             help: "The breath left in place of a compressed pause.",
             unit: "ms", def: 350, min: 0, max: 5000, advanced: false),
        Knob(key: "kept_pause_paragraph_ms", label: "…kept at paragraph ends",
             help: "Slightly longer beat left at paragraph boundaries.",
             unit: "ms", def: 500, min: 0, max: 5000, advanced: false),
        // advanced — changes WHAT gets cut or flagged, not just how tight
        Knob(key: "restart_slack_words", label: "Restart filler tolerance",
             help: "Filler words tolerated between an aborted opening and its restart.",
             unit: "words", def: 4, min: 0, max: 10, advanced: true),
        Knob(key: "retake_gap_ms", label: "Retake gap",
             help: "A wordless gap this long between kept words is a superseded retake or mumble — removed.",
             unit: "ms", def: 1200, min: 500, max: 10000, advanced: true),
        Knob(key: "redo_pause_ms", label: "Word-redo pause",
             help: "A re-said single word separated by at least this is a redo to cut.",
             unit: "ms", def: 300, min: 0, max: 2000, advanced: true),
        Knob(key: "rescue_coverage", label: "Rescue: coverage",
             help: "Fraction of a paraphrased sentence's words that must match to rescue it.",
             unit: "", def: 0.70, min: 0.5, max: 1.0, advanced: true),
        Knob(key: "rescue_density", label: "Rescue: density",
             help: "How tightly the matched words must sit in the audio (1 = no stray words).",
             unit: "", def: 0.85, min: 0.5, max: 1.0, advanced: true),
        Knob(key: "rescue_rare_recall", label: "Rescue: rare-word recall",
             help: "Fraction of the sentence's distinctive words that must be present.",
             unit: "", def: 0.76, min: 0.5, max: 1.0, advanced: true),
        Knob(key: "alternate_margin", label: "Alternate-take margin",
             help: "Rival takes scoring within this fraction of the winner get an Alternates flag.",
             unit: "", def: 0.06, min: 0, max: 0.5, advanced: true),
        Knob(key: "hesitation_gap_ms", label: "Hesitation penalty gap",
             help: "A mid-take gap longer than this counts against that take's score.",
             unit: "ms", def: 700, min: 100, max: 3000, advanced: true),
        Knob(key: "repeat_min_run_words", label: "Repeat flag: run length",
             help: "How many identical words in a row count as \"same sentence twice\".",
             unit: "words", def: 3, min: 2, max: 8, advanced: true),
        Knob(key: "repeat_window_ms", label: "Repeat flag: window",
             help: "Output-time window within which a repeated run is flagged.",
             unit: "ms", def: 15000, min: 1000, max: 60000, advanced: true),
        Knob(key: "ai_max_quiet_db", label: "AI quiet threshold ceiling",
             help: "Maximum audio level accepted as quiet at an AI cut. Quieter consonants still require word and speech checks.",
             unit: "dB", def: -42, min: -70, max: -20, advanced: true),
        Knob(key: "ai_noise_margin_db", label: "AI quiet margin above local noise",
             help: "How far above the local noise floor an AI cut may be, subject to the quiet threshold ceiling.",
             unit: "dB", def: 6, min: 0, max: 20, advanced: true),
        Knob(key: "microfade_frames", label: "Audio microfade",
             help: "Fade at discontinuities in preview and MP4. AI fades stay within their verified quiet handles.",
             unit: "frames", def: 3, min: 0, max: 10, advanced: true),
    ]

    static func byKey(_ key: String) -> Knob? { knobs.first { $0.key == key } }

    /// Overrides present in settings.json (missing file → empty → engine defaults).
    static func load(from url: URL) -> [String: Double] {
        guard let data = try? Data(contentsOf: url),
              let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { return [:] }
        var out: [String: Double] = [:]
        for k in knobs { if let n = obj[k.key] as? NSNumber { out[k.key] = n.doubleValue } }
        return out
    }

    /// Writes only the overrides; an empty diff deletes the file so the project is
    /// provably back on engine defaults (future default retunes then apply).
    /// The only save path the UI uses. `url == nil` means "no project open": the
    /// write is REFUSED and said so, rather than being dropped on the floor by a
    /// `guard let bundle else { return }` the user never sees. Nothing anywhere
    /// on disk is touched in that case.
    static func commit(_ overrides: [String: Double], to url: URL?,
                       reprocess: Bool) -> SettingsSaveOutcome {
        guard let url else { return .refusedNoProject }
        do { try save(overrides, to: url) } catch { return .failed("\(error)") }
        return reprocess ? .savedAndReprocessing : .saved
    }

    static func save(_ overrides: [String: Double], to url: URL) throws {
        if overrides.isEmpty {
            do { try FileManager.default.removeItem(at: url) }
            catch CocoaError.fileNoSuchFile {}
            return
        }
        let obj = overrides.mapValues { v -> Any in v == v.rounded() ? Int(v) : v }
        let data = try JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys])
        try data.write(to: url)
    }
}
