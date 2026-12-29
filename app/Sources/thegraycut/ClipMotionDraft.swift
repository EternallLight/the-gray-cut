import Foundation
import SwiftUI

@MainActor
final class ClipMotionDraft: ObservableObject {
    @Published var texts: [String]
    @Published var invalid = false
    @Published var cancellation = 0
    @Published var inside = false
    @Published var keysHere: Set<String> = []
    private weak var model: AppModel?
    private let clipID: String
    private let size: CGSize
    private let keys: Bool
    private var clip: TrackClip
    private var frame: Int?
    private var editFrame: Int?
    private var owner: EngineClient?
    private var generation: Int
    private var revision: Int
    private var accepted: ClipMotion?
    private var editedFields: Set<Int> = []
    private var preview: ClipMotionPreview?
    private var version = 0
    private var submittedVersion = 0
    private var pending: [Submission] = []
    private var inFlight: Submission?
    private var task: Task<Void, Never>?
    private var runID = UUID()

    private struct Submission {
        let motion: ClipMotion?
        let keys: [String: [[Double]]]
        let raw: KeyframePlan?
        let motionChanged: Bool
        let version: Int
    }

    init(model: AppModel, clip: TrackClip, size: CGSize, keys: Bool = true) {
        self.model = model
        clipID = clip.id
        self.clip = clip
        self.size = size
        self.keys = keys
        owner = model.engine
        generation = model.timelineGestureGeneration
        revision = model.editRevision
        accepted = clip.motion
        texts = Self.values(clip.motion, centre: restingCentre(clip, tall: model.timeline?.tall, size: size))
        follow(model.playheadS)
    }

    private var rate: Double { Double(max(model?.timeline?.timebase ?? 30, 1)) }

    private func centre(at frame: Int?) -> CGPoint {
        restingCentre(clip, tall: model?.timeline?.tall, size: size, frame: keyed("position") ? frame : nil)
    }

    private var baseClip: TrackClip {
        var value = clip
        if let submission = pending.last ?? inFlight {
            value.motion = submission.motion
            value.keyframes = submission.raw
        }
        return value
    }

    func keyed(_ setting: String) -> Bool { keys && keyPoints(baseClip, setting) != nil }

    func follow(_ playheadS: Double) {
        guard keys else { return }
        frame = keyFrame(clip, playheadS: playheadS, rate: rate)
        if inside != (frame != nil) { inside = frame != nil }
        let here = Set(["scale", "position", "opacity"].filter { setting in
            guard let frame, let points = keyPoints(baseClip, setting) else { return false }
            return points.contains { keySits($0, clip: clip, frame: frame, rate: rate) }
        })
        if keysHere != here { keysHere = here }
        if (keyed("scale") || keyed("position")), editedFields.isEmpty, pending.isEmpty, inFlight == nil {
            let values = values(accepted)
            if texts != values { texts = values }
        }
    }

    private static func values(_ motion: ClipMotion?, centre: CGPoint) -> [String] {
        let motion = motion ?? ClipMotion()
        return [centre.x+motion.offsetX, centre.y+motion.offsetY, motion.scale*100].map { String(format: "%.0f", $0.rounded()) }
    }

    private func values(_ motion: ClipMotion?) -> [String] {
        var current = baseClip
        current.motion = motion
        let position = settingValues(current, "position", frame: frame ?? clip.startFrame, rate: rate)
        let scale = settingValues(current, "scale", frame: frame ?? clip.startFrame, rate: rate)
        let rest = centre(at: frame)
        return [rest.x+position[0], rest.y+position[1], scale[0]].map { String(format: "%.0f", $0.rounded()) }
    }

    private var editedSettings: [String] {
        ["scale", "position"].filter { setting in
            keyed(setting) && (setting == "scale" ? editedFields.contains(2) : !editedFields.isDisjoint(with: [0, 1]))
        }
    }

    private var motion: ClipMotion? {
        var value = baseClip.motion ?? ClipMotion()
        var rounded = value
        var fields = editedFields
        if editedSettings.contains("position") { fields.formUnion([0, 1]) }
        let rest = centre(at: editFrame)
        for index in fields {
            guard let number = Double(texts[index]), number.isFinite else { return nil }
            switch index {
            case 0:
                value.offsetX = number-rest.x
                rounded.offsetX = number.rounded()-rest.x
            case 1:
                value.offsetY = number-rest.y
                rounded.offsetY = number.rounded()-rest.y
            default:
                value.scale = number/100
                rounded.scale = number.rounded()/100
            }
        }
        guard let timeline = model?.timeline, let clip = timeline.trackLayout?.clips.first(where: { $0.id == clipID }),
              validClipMotion(value, clip: clip, timeline: timeline), validClipMotion(rounded, clip: clip, timeline: timeline) else { return nil }
        return rounded
    }

    private func keyChanges(_ motion: ClipMotion) -> [String: [[Double]]] {
        guard let editFrame else { return [:] }
        return Dictionary(uniqueKeysWithValues: editedSettings.map { setting in
            let values = setting == "scale" ? [motion.scale*100] : [motion.offsetX, motion.offsetY]
            return (setting, placingKey(keyPoints(baseClip, setting), clip: clip, frame: editFrame, rate: rate, values: values))
        })
    }

    private func rawKeys(_ changes: [String: [[Double]]]) -> KeyframePlan? {
        var raw = baseClip.keyframes ?? KeyframePlan()
        for (setting, points) in changes {
            if setting == "scale" { raw.scale = points.isEmpty ? nil : points }
            if setting == "position" { raw.position = points.isEmpty ? nil : points }
        }
        return raw.scale == nil && raw.position == nil && raw.opacity == nil ? nil : raw
    }

    private func plainMotion(_ motion: ClipMotion) -> ClipMotion? {
        var value = motion
        let plain = baseClip.motion ?? ClipMotion()
        if keyed("scale") { value.scale = plain.scale }
        if keyed("position") { value.offsetX = plain.offsetX; value.offsetY = plain.offsetY }
        return value == plain ? baseClip.motion : value
    }

    var isCurrent: Bool {
        guard let model, let clip = model.inspectedTrackClip, clip.id == clipID,
              let track = model.timeline?.trackLayout?.tracks.first(where: { $0.id == clip.trackId }) else { return false }
        return model.engine === owner && model.timelineGestureGeneration == generation && model.canEditTimeline && !track.locked
    }

    func begin() {
        guard let model, model.engine === owner, model.inspectedTrackClip?.id == clipID,
              model.editRevision == revision else { return }
        if task == nil {
            owner = model.engine
            generation = model.timelineGestureGeneration
        }
        if preview?.isCurrent != true, let clip = model.inspectedTrackClip {
            preview?.cancel()
            preview = ClipMotionPreview(model: model, clip: clip)
        }
    }

    private func updatePreview(_ motion: ClipMotion) {
        if preview?.isCurrent != true { begin() }
        if !editedSettings.isEmpty, let raw = rawKeys(keyChanges(motion)), editFrame != nil {
            preview?.update(plainMotion(motion), keyframes: keyPlan(raw, clip: clip, rate: rate))
        } else {
            preview?.update(motion)
        }
    }

    func change(_ text: String, at index: Int) {
        guard isCurrent else { return }
        if version == submittedVersion { editedFields = []; editFrame = nil }
        if editedFields.isEmpty { editFrame = frame }
        texts[index] = text
        editedFields.insert(index)
        version += 1
        invalid = motion == nil
        if let motion { updatePreview(motion) }
    }

    func commit() {
        guard version != submittedVersion else { return }
        guard let motion else { discardDraft(); invalid = true; return }
        if editedSettings.isEmpty {
            texts = values(motion)
            enqueue(motion)
        } else {
            guard editFrame != nil else { discardDraft(); return }
            let changes = keyChanges(motion)
            texts = texts.map { String(format: "%.0f", Double($0)!.rounded()) }
            enqueue(plainMotion(motion), changes: changes)
        }
    }

    func reset() {
        begin()
        guard isCurrent else { return }
        preview?.update(nil)
        editedFields = []
        editFrame = nil
        texts = Self.values(nil, centre: centre(at: nil))
        invalid = false
        version += 1
        let changes = Dictionary(uniqueKeysWithValues: ["scale", "position"].compactMap { setting in
            keyPoints(baseClip, setting) == nil ? nil : (setting, [[Double]]())
        })
        enqueue(nil, changes: changes, reset: true)
    }

    private func enqueue(_ motion: ClipMotion?, changes: [String: [[Double]]] = [:], reset: Bool = false) {
        guard isCurrent, version != submittedVersion else { return }
        submittedVersion = version
        let previous = baseClip.motion
        let raw = rawKeys(changes)
        let sameMotion = (previous ?? ClipMotion()) == (motion ?? ClipMotion())
        guard !sameMotion || raw != baseClip.keyframes || reset && previous != nil else {
            editedFields = []
            editFrame = nil
            if pending.isEmpty, inFlight == nil {
                preview?.cancel()
                preview = nil
            }
            follow(model?.playheadS ?? 0)
            return
        }
        pending.append(Submission(motion: motion, keys: changes, raw: raw,
                                  motionChanged: !sameMotion || reset, version: version))
        guard task == nil else { return }
        let run = runID
        task = Task { [weak self] in
            guard let self else { return }
            while !pending.isEmpty, !Task.isCancelled, runID == run {
                guard isCurrent, let model, let owner, model.editRevision == revision else { cancel(); return }
                let submission = pending.removeFirst()
                inFlight = submission
                let value: Any = submission.motion.map { ["offset_x": $0.offsetX, "offset_y": $0.offsetY, "scale": $0.scale] } as Any? ?? NSNull()
                let motionOp: [String: Any] = ["action": "clip_motion", "clip_id": clipID, "motion": value]
                var steps = ["scale", "position"].compactMap { setting in
                    submission.keys[setting].map { keyEdit(clip, setting, $0) }
                }
                if submission.motionChanged { steps.append(motionOp) }
                let op = steps.count == 1 ? steps[0].merging(["kind": "timeline_edit"]) { $1 }
                    : ["kind": "timeline_edit", "action": "batch", "steps": steps]
                let result = await model.sendEdit(op, on: owner, expectedRevision: revision)
                guard runID == run, !Task.isCancelled else { return }
                guard let result, isCurrent, model.editRevision == result.revision,
                      let updated = result.timeline.trackLayout?.clips.first(where: { $0.id == clipID }) else { cancel(); return }
                revision = result.revision
                clip = updated
                accepted = updated.motion
                inFlight = nil
                preview?.cancel()
                preview = nil
                if version == submittedVersion, pending.isEmpty {
                    editedFields = []
                    editFrame = nil
                    texts = values(accepted)
                } else if let motion {
                    begin()
                    updatePreview(motion)
                }
                follow(model.playheadS)
            }
            if runID == run { task = nil }
        }
    }

    func accept(_ motion: ClipMotion?, revision: Int) {
        guard let updated = model?.timeline?.trackLayout?.clips.first(where: { $0.id == clipID }) else { cancel(); return }
        if revision == self.revision, motion == accepted, updated.keyframes == clip.keyframes { return }
        accepted = motion
        clip = updated
        if let inFlight, revision == self.revision+1, (inFlight.motion ?? ClipMotion()) == (motion ?? ClipMotion()),
           inFlight.raw == updated.keyframes {
            if version == inFlight.version { texts = values(motion) }
        } else {
            cancel()
            self.revision = revision
            texts = values(motion)
        }
        follow(model?.playheadS ?? 0)
    }

    func discardDraft() {
        cancellation += 1
        editedFields = []
        editFrame = nil
        preview?.cancel()
        preview = nil
        texts = values(baseClip.motion)
        invalid = false
        version += 1
        submittedVersion = version
        follow(model?.playheadS ?? 0)
    }

    func cancel() {
        cancellation += 1
        editedFields = []
        editFrame = nil
        runID = UUID()
        task?.cancel()
        task = nil
        pending = []
        inFlight = nil
        preview?.cancel()
        preview = nil
        revision = model?.editRevision ?? revision
        if let updated = model?.timeline?.trackLayout?.clips.first(where: { $0.id == clipID }) { clip = updated }
        accepted = clip.motion
        texts = values(accepted)
        invalid = false
        version += 1
        submittedVersion = version
        follow(model?.playheadS ?? 0)
    }
}
