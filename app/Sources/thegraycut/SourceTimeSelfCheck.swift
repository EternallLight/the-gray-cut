import AVFoundation
import CoreGraphics
import Foundation

func runSourceTimeSelfCheck(_ timelinePath: String) async -> Bool {
    do {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let timeline = try decoder.decode(Timeline.self, from: Data(contentsOf: URL(fileURLWithPath: timelinePath)))
        guard let segment = timeline.segments.first, let info = timeline.assets[segment.assetId] else {
            throw AppError("Source-time fixture has no source")
        }
        func pixel(_ generator: AVAssetImageGenerator, at time: CMTime) throws -> [UInt8] {
            generator.requestedTimeToleranceBefore = .zero
            generator.requestedTimeToleranceAfter = .zero
            let image = try generator.copyCGImage(at: time, actualTime: nil)
            var bytes = [UInt8](repeating: 0, count: 4)
            guard let context = CGContext(data: &bytes, width: 1, height: 1, bitsPerComponent: 8,
                                          bytesPerRow: 4, space: CGColorSpaceCreateDeviceRGB(),
                                          bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else {
                throw AppError("Could not read source-time pixels")
            }
            context.draw(image, in: CGRect(x: 0, y: 0, width: 1, height: 1))
            return bytes
        }
        func checkFrames(_ generator: AVAssetImageGenerator, origin: CMTime = .zero, label: String) throws {
            let first = try pixel(generator, at: origin + CMTime(seconds: 0.5, preferredTimescale: 600))
            let middle = try pixel(generator, at: origin + CMTime(seconds: 1.25, preferredTimescale: 600))
            let later = try pixel(generator, at: origin + CMTime(seconds: 2.5, preferredTimescale: 600))
            guard first[0] > 150, first[2] < 80, middle[0] > 150, middle[2] < 80, later[2] > 150, later[0] < 80 else {
                throw AppError("\(label) frames shifted: first \(first), middle \(middle), later \(later)")
            }
        }
        func checkPreview(_ value: Timeline, label: String) throws {
            let built = try buildComposition(value)
            let generator = AVAssetImageGenerator(asset: built.comp)
            generator.videoComposition = built.video
            try checkFrames(generator, label: label)
        }
        try checkPreview(timeline, label: "V1")
        var overlay = timeline
        overlay.overlays = [OverlayClip(clipId: "source-time", assetId: segment.assetId,
            sourceIn: segment.sourceIn, sourceOut: segment.sourceOut,
            timelineStart: segment.timelineStart, duration: segment.duration, speed: 1,
            ownerSectionId: nil, runId: nil)]
        try checkPreview(overlay, label: "V2")
        overlay.insets = [InsetAppearance(id: "source-time", startFrame: 0, endFrame: 90)]
        overlay.insetCrops = [segment.assetId: InsetCrop(x: 0, y: 0, width: 1, height: 1)]
        try checkPreview(overlay, label: "inset")
        let asset = AVURLAsset(url: URL(fileURLWithPath: info.path))
        try checkFrames(AVAssetImageGenerator(asset: asset), origin: sourceTime(segment.sourceIn.cm, in: asset), label: "source samples")
        let sampleTimes = [0.5, 1.25, 2.5].map { $0 + segment.sourceIn.seconds }
        let samples = try await InsetSampler.samples(path: info.path, times: sampleTimes)
        guard samples.map(\.time) == sampleTimes else {
            throw AppError("Native reads changed canonical sample times")
        }
        let pcm = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-source-time-\(UUID().uuidString).pcm")
        defer { try? FileManager.default.removeItem(at: pcm) }
        guard writePreviewAudio(timelinePath, pcm.path) == 0 else {
            throw AppError("Could not read matching source-time audio")
        }
        let data = try Data(contentsOf: pcm)
        let audio = data.withUnsafeBytes { Array($0.bindMemory(to: Int16.self)) }
        guard audio.count == 3 * 48000 * 2 else { throw AppError("Native audio has the wrong duration") }
        if segment.sourceIn.num == 0 {
            guard audio[..<48000].allSatisfy({ $0 == 0 }),
                  audio[120000..<144000].contains(where: { abs(Int($0)) > 1000 }) else {
                throw AppError("Native audio lost source silence or later tone")
            }
        } else {
            guard sourceTime(.zero, in: asset) == .zero,
                  audio[..<48000].contains(where: { abs(Int($0)) > 1000 }),
                  audio[240000...].allSatisfy({ $0 == 0 }) else {
                throw AppError("Native reads shifted the source video gap or audio tail")
            }
        }
        print("source-time selfcheck passed: V1, V2, inset, original frames, source gaps, canonical samples and matching audio")
        return true
    } catch {
        print("source-time selfcheck FAILED: \(error)")
        return false
    }
}
