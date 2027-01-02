import AVFoundation
import Foundation
import ImageIO
import UniformTypeIdentifiers

func renderTimelineStill(_ timeline: Timeline, at seconds: Double, crop: [Double]?, width: Int) async throws -> CGImage {
    return try await Task.detached(priority: .userInitiated) {
        let composition: AVMutableComposition
        let video: AVMutableVideoComposition
        if var layout = timeline.trackLayout {
            layout.tracks.removeAll { $0.kind != "video" }
            layout.clips.removeAll { $0.kind != "video" }
            let built = try buildTrackComposition(timeline, layout: layout, skipLostFiles: true)
            (composition, video) = (built.comp, built.video)
        } else {
            (composition, video, _) = try buildComposition(timeline)
        }
        // AVFoundation ends the app when no video track is left.
        guard !composition.tracks(withMediaType: .video).isEmpty else { throw AppError("There is no picture on the timeline.") }
        let lastFrame = max(0, timeline.totalSeconds - 1 / Double(timeline.timebase))
        let generator = AVAssetImageGenerator(asset: composition)
        generator.videoComposition = video
        generator.requestedTimeToleranceBefore = .zero
        generator.requestedTimeToleranceAfter = .zero
        let time = pictureTime(min(seconds, lastFrame))
        var image = try generator.copyCGImage(at: time, actualTime: nil)
        if let crop {
            let w = Double(image.width), h = Double(image.height)
            let region = CGRect(x: crop[0] * w, y: crop[1] * h, width: crop[2] * w, height: crop[3] * h)
            guard let cropped = image.cropping(to: region.integral) else { throw AppError("Could not crop the picture.") }
            image = cropped
        }
        let scale = min(Double(width) / Double(image.width), 1280 / Double(image.height))
        let width = max(1, Int((Double(image.width) * scale).rounded()))
        let height = max(1, Int((Double(image.height) * scale).rounded()))
        if image.width == width && image.height == height { return image }
        let space = image.colorSpace ?? CGColorSpaceCreateDeviceRGB()
        guard let context = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8,
                                      bytesPerRow: 0, space: space, bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue)
        else { throw AppError("Could not scale the picture.") }
        context.interpolationQuality = .high
        context.draw(image, in: CGRect(x: 0, y: 0, width: width, height: height))
        guard let scaled = context.makeImage() else { throw AppError("Could not scale the picture.") }
        return scaled
    }.value
}

func writeJPEG(_ image: CGImage, to url: URL) throws {
    let bytes = NSMutableData()
    guard let writer = CGImageDestinationCreateWithData(bytes, UTType.jpeg.identifier as CFString, 1, nil)
    else { throw AppError("Could not write the picture.") }
    CGImageDestinationAddImage(writer, image, [kCGImageDestinationLossyCompressionQuality: 0.85] as CFDictionary)
    guard CGImageDestinationFinalize(writer) else { throw AppError("Could not write the picture.") }
    try (bytes as Data).write(to: url, options: .atomic)
}
