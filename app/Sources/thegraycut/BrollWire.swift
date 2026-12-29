import Foundation

enum BrollValue: Codable, Equatable {
    case object([String: BrollValue]), array([BrollValue]), string(String), number(Double), bool(Bool), null

    init(from decoder: Decoder) throws {
        let container = try decoder.singleValueContainer()
        if container.decodeNil() { self = .null }
        else if let value = try? container.decode(Bool.self) { self = .bool(value) }
        else if let value = try? container.decode(Double.self) { self = .number(value) }
        else if let value = try? container.decode(String.self) { self = .string(value) }
        else if let value = try? container.decode([BrollValue].self) { self = .array(value) }
        else { self = .object(try container.decode([String: BrollValue].self)) }
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.singleValueContainer()
        switch self {
        case .object(let value): try container.encode(value)
        case .array(let value): try container.encode(value)
        case .string(let value): try container.encode(value)
        case .number(let value): try container.encode(value)
        case .bool(let value): try container.encode(value)
        case .null: try container.encodeNil()
        }
    }
}

struct OverlayClip: Codable, Identifiable, Equatable {
    let clipId: String
    let assetId: String
    let sourceIn: Rational
    let sourceOut: Rational
    let timelineStart: Rational
    let duration: Rational
    let speed: Double
    let ownerSectionId: String?
    let runId: String?
    var talkingHead = true
    var visible = true
    var opacity = 1.0
    var effects: [OverlayEffect] = []
    var effectPlan: EffectPlan? = nil
    var kind = "screencast"
    var id: String { clipId }
    var endSeconds: Double { timelineStart.seconds + duration.seconds }
    var isGraphics: Bool { kind == "motion_graphics" }
}

extension OverlayClip {
    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        clipId = try c.decode(String.self, forKey: .clipId)
        assetId = try c.decode(String.self, forKey: .assetId)
        sourceIn = try c.decode(Rational.self, forKey: .sourceIn)
        sourceOut = try c.decode(Rational.self, forKey: .sourceOut)
        timelineStart = try c.decode(Rational.self, forKey: .timelineStart)
        duration = try c.decode(Rational.self, forKey: .duration)
        speed = try c.decode(Double.self, forKey: .speed)
        ownerSectionId = try c.decodeIfPresent(String.self, forKey: .ownerSectionId)
        runId = try c.decodeIfPresent(String.self, forKey: .runId)
        talkingHead = try c.decode(Bool.self, forKey: .talkingHead)
        visible = try c.decode(Bool.self, forKey: .visible)
        opacity = try c.decode(Double.self, forKey: .opacity)
        effects = try c.decodeIfPresent([OverlayEffect].self, forKey: .effects) ?? []
        effectPlan = try c.decodeIfPresent(EffectPlan.self, forKey: .effectPlan)
        kind = try c.decodeIfPresent(String.self, forKey: .kind) ?? "screencast"
    }
}

struct OverlayEffect: Codable, Equatable {
    let id: String
    let kind: String
    let inS: Double
    let outS: Double
    let rect: [Double]
    let enabled: Bool
    let staysIn: Bool?
}

struct EffectTransform: Codable, Equatable {
    let scale: Double
    let centerX: Double
    let centerY: Double
}

struct ZoomPlan: Codable, Equatable {
    let effectId: String
    let status: String
    let rect: [Double]
    let amount: Double
    let hold: EffectTransform
    let startS: Double
    let inEndS: Double
    let outStartS: Double
    let endS: Double
}

struct HighlightPlan: Codable, Equatable {
    let effectId: String
    let status: String
    let startS: Double
    let endS: Double
    let fadeInS: Double
    let fadeOutS: Double
    let zoomId: String?
    let transform: EffectTransform
    let frameRect: [Double]
    let glow: [[Double]]
    var pad: [Double]? = nil
}

struct EffectPlan: Codable, Equatable {
    let conform: EffectTransform
    let zooms: [ZoomPlan]
    let highlights: [HighlightPlan]
}

struct BrollAsset: Codable, Equatable {
    let id: String
    let path: String
    let filename: String
    let sha256: String
    let size: Int
    let mtime: Double
    let durationS: Double
    let timebase: Int
    let width: Int
    let height: Int
    let rFrameRate: String
    let avgFrameRate: String
    let isVfr: Bool
    let hasAudio: Bool
    let audioChannels: Int
    let audioSampleRate: Int
    let rotation: Int
    let wavPath: String
    let isExternal: Bool
}

struct MediaEntry: Codable, Identifiable, Equatable {
    let id: String
    let role: String
    let asset: BrollAsset
    var readiness: String
    var progress: Double
    var error: String?
    let available: Bool
    let usageCount: Int
    var enabled: Bool? = nil
    var footageMap: FootageMapState? = nil
    var clicksNote: String? = nil
    var errorKind: String? = nil

    var failedOnKey: Bool { readiness == "failed" && ["missing_key", "auth_rejected"].contains(errorKind) }
}

struct SpokenRange: Codable, Equatable {
    let startFrame: Int
    let endFrame: Int
}

struct SectionSlot: Codable, Equatable {
    let sectionId: String
    let startFrame: Int
    let endFrame: Int
    let text: String
}

struct ScriptSection: Codable, Identifiable, Equatable {
    let id: String
    let title: String
    let headingIndex: Int
    let spanIds: [Int]
    let spokenRanges: [SpokenRange]
    let slots: [SectionSlot]
}

struct BrollRedoRequest: Codable, Equatable, Identifiable {
    let section: ScriptSection
    let revision: Int
    var feedback: String
    var id: String { section.id }

    func parameters() throws -> [String: Any] {
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        return try JSONSerialization.jsonObject(with: encoder.encode(self)) as! [String: Any]
    }
}

struct PendingBrollRun {
    let sectionIDs: [String]
    var redo: BrollRedoRequest? = nil
    var providerParams: [String: Any] = [:]
    var notes: String? = nil
    var method = "broll.run"
    var params: [String: Any] = [:]
}

struct BrollSettings: Codable, Equatable {
    let notes: String
    let selectedSectionIds: [String]
    var includeTalkingHead: Bool? = nil
    var hideHeadOnZooms: Bool? = nil
}

struct BrollSectionResult: Codable, Equatable, Identifiable {
    let sectionId: String
    let draft: BrollValue
    let clips: [BrollValue]
    var emphasisWarning: String? = nil
    var droppedEffects: Int? = nil
    var stoppedEarly: String? = nil
    var error: String? = nil
    var clipIds: [String]? = nil
    var effectCount: Int? = nil
    var choice: CoverageChoice? = nil
    var isNoMatch: Bool { error == nil && clips.isEmpty && clipIds == nil }
    var id: String { sectionId }
}

extension BrollSectionResult {
    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        sectionId = try c.decode(String.self, forKey: .sectionId)
        draft = try c.decodeIfPresent(BrollValue.self, forKey: .draft) ?? .null
        clips = try c.decodeIfPresent([BrollValue].self, forKey: .clips) ?? []
        emphasisWarning = try c.decodeIfPresent(String.self, forKey: .emphasisWarning)
        droppedEffects = try c.decodeIfPresent(Int.self, forKey: .droppedEffects)
        stoppedEarly = try c.decodeIfPresent(String.self, forKey: .stoppedEarly)
        error = try c.decodeIfPresent(String.self, forKey: .error)
        clipIds = try c.decodeIfPresent([String].self, forKey: .clipIds)
        effectCount = try c.decodeIfPresent(Int.self, forKey: .effectCount)
        choice = try c.decodeIfPresent(CoverageChoice.self, forKey: .choice)
    }
}

struct BrollSectionFailure: Decodable {
    let sectionId: String
    let error: String
}

struct BrollRunResult: Codable, Equatable {
    let runId: String
    let revision: Int
    let results: [BrollSectionResult]
    var elapsedS: Double? = nil
    var report: MoveReport? = nil
    var choice: CoverageChoice = .startOver

    static func active(log: [OpRecord], revision: Int) -> BrollRunResult? {
        var sections: [String: BrollSectionResult] = [:]
        var order: [String] = []
        var runId: String?
        var elapsedS: Double?
        var report: MoveReport?
        var choice = CoverageChoice.startOver
        for op in log where op.status == "applied" && ["broll_replace", "screencast_update"].contains(op.kind) {
            let fill = op.kind == "broll_replace" || op.fill != nil
            choice = fill ? .startOver : op.keepRunId == nil ? .zooms : .keep
            for id in (op.fill?.sectionIds ?? op.sectionIds ?? []) where fill {
                if sections[id] == nil { order.append(id) }
                sections[id] = BrollSectionResult(sectionId: id, draft: .null, clips: [], choice: choice)
            }
            for var result in op.fill?.results ?? op.results ?? [] {
                if sections[result.sectionId] == nil { order.append(result.sectionId) }
                if !fill, var previous = sections[result.sectionId] {
                    previous.emphasisWarning = result.emphasisWarning
                    previous.droppedEffects = result.droppedEffects
                    previous.effectCount = result.effectCount
                    previous.error = nil
                    previous.choice = choice
                    if choice == .keep { previous.clipIds = result.clipIds }
                    sections[result.sectionId] = previous
                } else {
                    result.choice = choice
                    sections[result.sectionId] = result
                }
            }
            for failure in op.fill?.failed ?? op.failed ?? [] {
                if sections[failure.sectionId] == nil { order.append(failure.sectionId) }
                var result = sections[failure.sectionId] ?? BrollSectionResult(sectionId: failure.sectionId, draft: .null, clips: [])
                result.error = failure.error
                result.emphasisWarning = nil
                result.droppedEffects = nil
                result.stoppedEarly = nil
                result.choice = choice
                sections[failure.sectionId] = result
            }
            runId = op.runId
            elapsedS = op.elapsedS
            report = op.report
        }
        guard let runId else { return nil }
        return BrollRunResult(runId: runId, revision: revision, results: order.compactMap { sections[$0] },
                              elapsedS: elapsedS, report: report, choice: choice)
    }
}

struct BrollMediaReply: Decodable { let media: [MediaEntry]; var mediaOrder: Int? }
struct BrollSectionsReply: Decodable {
    let sections: [ScriptSection]
    var sectionScriptName: String? = nil
    var capabilities: [String: String?]? = nil
    var estimatedRanges: [String: [SpokenRange]] = [:]

    enum CodingKeys: String, CodingKey { case sections, sectionScriptName, capabilities, estimatedRanges }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        sections = try c.decode([ScriptSection].self, forKey: .sections)
        sectionScriptName = try c.decodeIfPresent(String.self, forKey: .sectionScriptName)
        capabilities = try c.decodeIfPresent([String: String?].self, forKey: .capabilities)
        estimatedRanges = try c.decodeIfPresent([String: [SpokenRange]].self, forKey: .estimatedRanges) ?? [:]
    }
}
struct BrollProgress: Decodable, Equatable {
    let sectionId: String
    let phase: String?
    let text: String?
    var clipCount: Int? = nil
    var totalSections: Int? = nil
}
struct BrollPreview: Decodable {
    let timeline: Timeline
}
struct BrollMediaProgress: Decodable {
    let mediaId: String
    let readiness: String
    let progress: Double
    let error: String?
    let errorKind: String?
}
