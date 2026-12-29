import Accelerate
import AVFoundation
import CryptoKit
import Foundation

struct CaptionClipKey: Encodable {
    let version: Int
    let cues: [CaptionCue]
    let look: CaptionLook
    let width: Int
    let height: Int
    let frames: Int
    let tall: Bool
    let seam: CaptionSeam?
}

struct CaptionClip {
    let url: URL
    let rendered: Bool
}

func captionClipFrames(_ timeline: Timeline) -> Int {
    timeline.trackLayout?.clips.map { $0.startFrame + $0.durationFrames }.max() ?? 0
}

func captionClipURL(_ timeline: Timeline, track: CaptionTrack, xml: URL) throws -> URL {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    let key = CaptionClipKey(version: track.tall ? 4 : 3, cues: track.cues, look: track.look, width: timeline.sequenceFormat.width,
                             height: timeline.sequenceFormat.height, frames: captionClipFrames(timeline), tall: track.tall, seam: track.seam)
    let hash = SHA256.hash(data: try encoder.encode(key)).prefix(8).map { String(format: "%02x", $0) }.joined()
    return xml.deletingLastPathComponent().appendingPathComponent("\(xml.deletingPathExtension().lastPathComponent) captions \(hash).mov")
}

func validCaptionClip(_ url: URL, width: Int, height: Int, frames: Int) -> Bool {
    guard let size = try? url.resourceValues(forKeys: [.fileSizeKey]).fileSize, size > 0 else { return false }
    let asset = AVURLAsset(url: url)
    guard asset.isReadable, let track = (asset as SyncTrackAccess).tracks(withMediaType: .video).first,
          let format = (track.formatDescriptions as? [CMFormatDescription])?.first else { return false }
    return Int(track.naturalSize.width) == width && Int(track.naturalSize.height) == height
        && CMFormatDescriptionGetMediaSubType(format) == kCMVideoCodecType_AppleProRes4444
        && CMTimeConvertScale(track.timeRange.duration, timescale: 30, method: .roundHalfAwayFromZero).value == frames
}

func writeCaptionClip(_ timeline: Timeline, xml: URL, progress: (Double) -> Void = { _ in }) throws -> CaptionClip? {
    let frames = captionClipFrames(timeline)
    guard let track = captionTrack(timeline), frames > 0 else { return nil }
    let width = timeline.sequenceFormat.width, height = timeline.sequenceFormat.height
    let url = try captionClipURL(timeline, track: track, xml: xml)
    let folder = url.deletingLastPathComponent()
    let tail = String(url.lastPathComponent.dropFirst(xml.deletingPathExtension().lastPathComponent.count))
    let siblings = ((try? FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: nil)) ?? [])
        .filter { $0.lastPathComponent.hasSuffix(tail) && $0.lastPathComponent != url.lastPathComponent }
        .sorted { $0.lastPathComponent < $1.lastPathComponent }
    if let found = ([url] + siblings).first(where: { validCaptionClip($0, width: width, height: height, frames: frames) }) {
        return CaptionClip(url: found, rendered: false)
    }
    let partial = folder.appendingPathComponent(".\(url.lastPathComponent).partial.mov")
    try? FileManager.default.removeItem(at: partial)
    defer { try? FileManager.default.removeItem(at: partial) }
    try renderCaptionClip(track, width: width, height: height, frames: frames, to: partial, progress: progress)
    try? FileManager.default.removeItem(at: url)
    try FileManager.default.moveItem(at: partial, to: url)
    return CaptionClip(url: url, rendered: true)
}

private func renderCaptionClip(_ track: CaptionTrack, width: Int, height: Int, frames: Int, to output: URL, progress: (Double) -> Void) throws {
    let writer = try AVAssetWriter(outputURL: output, fileType: .mov)
    let input = AVAssetWriterInput(mediaType: .video, outputSettings: [AVVideoCodecKey: AVVideoCodecType.proRes4444,
        AVVideoWidthKey: width, AVVideoHeightKey: height])
    input.expectsMediaDataInRealTime = false
    let adaptor = AVAssetWriterInputPixelBufferAdaptor(assetWriterInput: input, sourcePixelBufferAttributes: [
        kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA,
        kCVPixelBufferWidthKey as String: width,
        kCVPixelBufferHeightKey as String: height])
    guard writer.canAdd(input) else { throw AppError("Cannot write the caption clip") }
    writer.add(input)
    guard writer.startWriting() else { throw writer.error ?? AppError("Cannot start the caption clip") }
    writer.startSession(atSourceTime: .zero)
    var completed = false
    defer { if !completed { writer.cancelWriting() } }
    guard let pool = adaptor.pixelBufferPool else { throw writer.error ?? AppError("Cannot make caption frames") }
    func clearBuffer() throws -> CVPixelBuffer {
        var made: CVPixelBuffer?
        guard CVPixelBufferPoolCreatePixelBuffer(nil, pool, &made) == kCVReturnSuccess, let buffer = made else { throw AppError("Cannot make a caption frame") }
        CVPixelBufferLockBaseAddress(buffer, [])
        memset(CVPixelBufferGetBaseAddress(buffer), 0, CVPixelBufferGetBytesPerRow(buffer) * height)
        CVPixelBufferUnlockBaseAddress(buffer, [])
        return buffer
    }
    func draw(_ picture: CaptionPicture) throws -> CVPixelBuffer {
        let buffer = try clearBuffer()
        CVPixelBufferLockBaseAddress(buffer, [])
        defer { CVPixelBufferUnlockBaseAddress(buffer, []) }
        let base = CVPixelBufferGetBaseAddress(buffer), row = CVPixelBufferGetBytesPerRow(buffer)
        guard let context = CGContext(data: base, width: width, height: height, bitsPerComponent: 8, bytesPerRow: row,
                                      space: CGColorSpace(name: CGColorSpace.sRGB)!,
                                      bitmapInfo: CGImageAlphaInfo.premultipliedFirst.rawValue | CGBitmapInfo.byteOrder32Little.rawValue) else {
            throw AppError("Cannot draw a caption frame")
        }
        let image = picture.image
        context.draw(image, in: CGRect(x: picture.origin.x, y: CGFloat(height) - picture.origin.y - CGFloat(image.height),
                                       width: CGFloat(image.width), height: CGFloat(image.height)))
        var pixels = vImage_Buffer(data: base, height: vImagePixelCount(height), width: vImagePixelCount(width), rowBytes: row)
        // Swift cannot import the BGRA macro; alpha is last in both orders.
        vImageUnpremultiplyData_RGBA8888(&pixels, &pixels, vImage_Flags(kvImageNoFlags))
        return buffer
    }
    let empty = try clearBuffer()
    let size = CGSize(width: width, height: height)
    var previous: (picture: CaptionPicture, buffer: CVPixelBuffer)?
    var percent = -1
    for n in 0..<frames {
        try Task.checkCancellation()
        var frame = empty
        if let picture = captionFrame(track, time: Double(n) / 30, size: size) {
            if let previous, previous.picture.image === picture.image, previous.picture.origin == picture.origin {
                frame = previous.buffer
            } else {
                frame = try draw(picture)
            }
            previous = (picture, frame)
        } else {
            previous = nil
        }
        while !input.isReadyForMoreMediaData {
            try Task.checkCancellation()
            if writer.status == .failed { throw writer.error ?? AppError("Caption encoder failed") }
            Thread.sleep(forTimeInterval: 0.002)
        }
        guard adaptor.append(frame, withPresentationTime: CMTime(value: Int64(n), timescale: 30)) else {
            throw writer.error ?? AppError("Cannot write a caption frame")
        }
        if n * 100 / frames > percent {
            percent = n * 100 / frames
            progress(Double(n) / Double(frames))
        }
    }
    writer.endSession(atSourceTime: CMTime(value: Int64(frames), timescale: 30))
    input.markAsFinished()
    let finished = DispatchSemaphore(value: 0)
    writer.finishWriting { finished.signal() }
    guard finished.wait(timeout: .now() + 30) == .success else { throw AppError("Caption encoder did not finish") }
    guard writer.status == .completed else { throw writer.error ?? AppError("Caption clip export failed") }
    completed = true
}
