import AVFoundation
import Foundation

func runMP4ExportSelfCheck(folder: String) async -> Bool {
    do {
        func check(_ ok: Bool, _ message: String) throws {
            guard ok else { throw AppError(message) }
            print("PASS  \(message)")
        }
        let root = URL(fileURLWithPath: folder)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let source = root.appendingPathComponent("numbers.mov"), noise = root.appendingPathComponent("noise.mov")
        try generate(["-f", "lavfi", "-i", "color=c=black:s=320x180:r=30:d=4,geq=lum='if(mod(floor(N/pow(2,floor(X*8/W))),2),235,16)':cb=128:cr=128",
                      "-f", "lavfi", "-i", "aevalsrc='0.5*sin(2*PI*1000*t)*lt(mod(t,1),0.05)':s=48000:d=4",
                      "-c:v", "libx264", "-crf", "5", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", source.path], source)
        try generate(["-f", "lavfi", "-i", "color=c=gray:s=1920x1080:r=30:d=4,noise=alls=90:allf=t", "-c:v", "libx264", "-preset", "ultrafast",
                      "-pix_fmt", "yuv420p", noise.path], noise)

        func timeline(_ media: URL, _ width: Int, _ height: Int, fps: Int = 30, frames: Int = 30, speed: Int = 1, hidden: String = "", kinds: [String] = ["video", "audio"]) -> Timeline {
            var value = Timeline(timebase: fps, segments: [],
                assets: ["clip": AssetInfo(id: "clip", path: media.path, filename: media.lastPathComponent, width: 320, height: 180,
                                           fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: true)],
                sequenceFormat: SequenceFormat(width: width, height: height, fps: fps), audioPaths: ["clip": ["source": media.path]])
            value.trackLayout = TrackLayout(version: 1, tracks: kinds.map { TimelineTrack(id: $0, kind: $0, name: $0, muted: false, gainDb: 0) }, clips: kinds.map {
                TrackClip(id: $0, originId: $0, originKind: "placed", kind: $0, trackId: $0, assetId: "clip", startFrame: 0, durationFrames: frames,
                          sourceIn: Rational(num: 0, den: fps), sourceOut: Rational(num: frames*speed, den: fps), speed: Double(speed),
                          visible: !hidden.contains($0), opacity: 1, policy: "source", talkingHead: false, suppressed: false)
            })
            return value
        }
        func tracks(_ url: URL, _ type: AVMediaType) -> [AVAssetTrack] { (AVURLAsset(url: url) as SyncTrackAccess).tracks(withMediaType: type) }
        func samples(_ url: URL, _ type: AVMediaType, _ settings: [String: Any], _ body: (CMSampleBuffer) -> Void) throws {
            let asset = AVURLAsset(url: url)
            let track = (asset as SyncTrackAccess).tracks(withMediaType: type)[0]
            let reader = try MovieReader(asset, AVAssetReaderTrackOutput(track: track, outputSettings: settings))
            while let sample = try reader.next() { body(sample) }
        }
        func numbers(_ url: URL) throws -> [Int] {
            var found: [Int] = []
            try samples(url, .video, [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA]) { sample in
                guard let buffer = CMSampleBufferGetImageBuffer(sample) else { return }
                CVPixelBufferLockBaseAddress(buffer, .readOnly)
                defer { CVPixelBufferUnlockBaseAddress(buffer, .readOnly) }
                let middle = CVPixelBufferGetBaseAddress(buffer)! + CVPixelBufferGetBytesPerRow(buffer)*(CVPixelBufferGetHeight(buffer)/2)
                found.append((0..<8).reduce(0) { number, bar in
                    let x = CVPixelBufferGetWidth(buffer)*(2*bar+1)/16
                    return number + (middle.load(fromByteOffset: x*4, as: UInt8.self) > 128 ? 1 << bar : 0)
                })
            }
            return found
        }
        func beeps(_ url: URL) throws -> [Double] {
            var found: [Double] = [], last = -1.0
            try samples(url, .audio, [AVFormatIDKey: kAudioFormatLinearPCM, AVSampleRateKey: 48_000, AVNumberOfChannelsKey: 1,
                                                 AVLinearPCMBitDepthKey: 32, AVLinearPCMIsFloatKey: true, AVLinearPCMIsNonInterleaved: false]) { sample in
                guard let block = CMSampleBufferGetDataBuffer(sample) else { return }
                var values = [Float](repeating: 0, count: CMBlockBufferGetDataLength(block)/4)
                let bytes = values.count*4
                _ = values.withUnsafeMutableBytes { CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: bytes, destination: $0.baseAddress!) }
                for (index, value) in values.enumerated() where abs(value) > 0.1 {
                    let time = CMSampleBufferGetPresentationTimeStamp(sample).seconds+Double(index)/48_000
                    if time-last > 0.1 { found.append(time) }
                    last = time
                }
            }
            return found
        }
        func refused(_ value: Timeline, to url: URL) async throws -> String {
            do { try await writeNativeMovie(value, to: url) } catch { return "\(error)" }
            throw AppError("\(url.lastPathComponent) was written")
        }

        try check([(1920, 1080, 30), (3840, 2160, 30), (1920, 1080, 60)].map { MP4Settings.youTube(SequenceFormat(width: $0.0, height: $0.1, fps: $0.2)).videoRate }
                  == [10_000_000, 40_000_000, 15_000_000], "the video rate follows the size and the pictures per second")
        for (width, height, fps) in [(1920, 1080, 30), (3840, 2160, 30), (5120, 2880, 30), (1080, 1080, 30), (1080, 1920, 30), (1920, 1080, 60)] {
            let name = "\(width)x\(height) at \(fps)", output = root.appendingPathComponent("\(width)x\(height)-\(fps).mp4")
            try await writeNativeMovie(timeline(source, width, height, fps: fps), to: output)
            let picture = tracks(output, .video)[0], sound = tracks(output, .audio)[0]
            let format = (picture.formatDescriptions as! [CMFormatDescription])[0], shown = CMVideoFormatDescriptionGetDimensions(format)
            try check(shown.width == width && shown.height == height && CMFormatDescriptionGetMediaSubType(format) == kCMVideoCodecType_H264, "\(name) keeps its size in H.264")
            try check([kCMFormatDescriptionExtension_ColorPrimaries, kCMFormatDescriptionExtension_TransferFunction, kCMFormatDescriptionExtension_YCbCrMatrix]
                .allSatisfy { CMFormatDescriptionGetExtension(format, extensionKey: $0) as? String == "ITU_R_709_2" }, "\(name) is marked as Rec. 709")
            let found = try numbers(output)
            try check(found == (0..<30).map { $0*30/fps }, "\(name) has 30 pictures, each at its place: \(found)")
            try check(abs(sound.timeRange.duration.seconds-30/Double(fps)) < 0.002, "\(name) has \(sound.timeRange.duration.seconds) s of sound")
        }

        let small = root.appendingPathComponent("small.mp4")
        try await writeNativeMovie(timeline(source, 3840, 2160), to: small,
                                   settings: MP4Settings(width: 1280, height: 720, format: .hevc, videoRate: 2_000_000, soundRate: 192_000))
        let scaled = (tracks(small, .video)[0].formatDescriptions as! [CMFormatDescription])[0]
        try check(CMVideoFormatDescriptionGetDimensions(scaled).width == 1280 && CMFormatDescriptionGetMediaSubType(scaled) == kCMVideoCodecType_HEVC
                  && numbers(small) == Array(0..<30), "a 4K sequence fits a smaller HEVC file with everything in the same place")

        let fast = root.appendingPathComponent("fast.mp4")
        try await writeNativeMovie(timeline(source, 640, 360, frames: 60, speed: 2), to: fast)
        let heard = try beeps(fast)
        try check(heard.count == 4 && heard.enumerated().allSatisfy { abs($1-Double($0)/2) < 0.02 }, "a sped-up first clip has its sound on time: \(heard)")
        try check(try numbers(fast) == (0..<60).map { $0*2 }, "a sped-up first clip shows the right pictures")

        for (name, value) in [("silent", timeline(noise, 640, 360, kinds: ["video"])), ("hidden-sound", timeline(source, 640, 360, hidden: "audio"))] {
            let output = root.appendingPathComponent("\(name).mp4")
            try await writeNativeMovie(value, to: output)
            try check(tracks(output, .audio).isEmpty && numbers(output).count == 30, "a video without sound exports: \(name)")
        }
        let soundOnly = root.appendingPathComponent("sound-only.mp4")
        try await writeNativeMovie(timeline(source, 640, 360, kinds: ["audio"]), to: soundOnly)
        try check(tracks(soundOnly, .video).isEmpty && beeps(soundOnly).count == 1, "a timeline with only sound exports")
        let nothing = try await refused(timeline(source, 640, 360, hidden: "video audio"), to: root.appendingPathComponent("nothing.mp4"))
        try check(nothing.contains("Every clip is hidden"), "hidden clips only: \(nothing)")

        let kept = try Data(contentsOf: small)
        let taken = try await refused(timeline(source, 640, 360), to: small)
        try check(taken.contains("already exists") && Data(contentsOf: small) == kept, "a taken name is never replaced: \(taken)")

        let stopped = root.appendingPathComponent("stopped")
        try FileManager.default.createDirectory(at: stopped, withIntermediateDirectories: true)
        func left(_ folder: URL) throws -> [String] {
            try FileManager.default.contentsOfDirectory(atPath: folder.path).filter { ![".fseventsd", ".Trashes"].contains($0) }
        }
        let long = timeline(noise, 3840, 2160, frames: 120, kinds: ["video"])
        let export = Task { try await writeNativeMovie(long, to: stopped.appendingPathComponent("movie.mp4")) }
        while try left(stopped).isEmpty { try await Task.sleep(nanoseconds: 1_000_000) }
        try await Task.sleep(nanoseconds: 200_000_000)
        export.cancel()
        do { try await export.value; throw AppError("a canceled export finished") } catch is CancellationError {}
        try check(try left(stopped).isEmpty, "Cancel leaves no file")

        func hdiutil(_ arguments: String...) throws {
            let process = try Process.run(URL(fileURLWithPath: "/usr/bin/hdiutil"), arguments: arguments)
            process.waitUntilExit()
            guard process.terminationStatus == 0 else { throw AppError("hdiutil \(arguments[0]) failed") }
        }
        let image = root.appendingPathComponent("tiny.dmg").path, disk = root.appendingPathComponent("tiny")
        try FileManager.default.createDirectory(at: disk, withIntermediateDirectories: true)
        try hdiutil("create", "-quiet", "-ov", "-size", "2m", "-fs", "HFS+", "-volname", "tiny", image)
        try hdiutil("attach", "-quiet", "-nobrowse", "-mountpoint", disk.path, image)
        defer { try? hdiutil("detach", "-quiet", "-force", disk.path) }
        let full = try await refused(timeline(noise, 1920, 1080, frames: 120, kinds: ["video"]), to: disk.appendingPathComponent("movie.mp4"))
        try check(full.contains("disk is full") && left(disk).isEmpty, "a full disk leaves no file: \(full)")
        return true
    } catch {
        print("FAIL  MP4 export selfcheck: \(error)")
        return false
    }
}
