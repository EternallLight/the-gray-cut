import AVFoundation
import os
import Vision

enum PrivateKind: String, CaseIterable, Encodable {
    case key, assignment, email
    case longString = "long-string"
}

enum PrivateText {
    static func matches(in line: String) -> [(kind: PrivateKind, range: Range<String.Index>)] {
        let text = String(line.map { misread[$0] ?? $0 })
        var found: [(kind: PrivateKind, range: Range<String.Index>)] = []
        for kind in PrivateKind.allCases {
            for range in ranges(of: kind, in: text) where !found.contains(where: { $0.range.overlaps(range) }) {
                found.append((kind, range))
            }
        }
        func same(_ index: String.Index) -> String.Index {
            line.index(line.startIndex, offsetBy: text.distance(from: text.startIndex, to: index))
        }
        return found.map { ($0.kind, same($0.range.lowerBound)..<same($0.range.upperBound)) }
    }

    private static let misread: [Character: Character] = ["|": "l", "Ø": "0", "ø": "0", "–": "-", "—": "-"]

    private static func ranges(of kind: PrivateKind, in line: String) -> [Range<String.Index>] {
        switch kind {
        case .key:
            return line.matches(of: keyPrefix).filter { hasDigit($0.output.body) || longestRun($0.output.body) >= 16 }.map(\.range)
                + line.matches(of: casedKey).map(\.range)
        case .assignment:
            return line.matches(of: assignment).filter {
                isSecretValue($0.output.value, name: $0.output.name, attached: $0.output.gap.isEmpty, quoted: !$0.output.quote.isEmpty)
            }.map(\.range)
        case .email:
            return line.matches(of: #/[\w.%+\-]+@(?!\d+x\.)[\w\-]+(?:\.[\w\-]+)*\.[A-Za-z]{2,}/#)
                .filter { !$0.output.lowercased().hasPrefix("git@") }.map(\.range)
        case .longString:
            return line.matches(of: #/[A-Za-z0-9]{32,}/#).filter { isRandom($0.output) && !isCommit($0.output) }.map(\.range)
        }
    }

    private static let keyPrefix = #/\b(?:sk|gh[opsur]|github[\-_]pat|xox[a-z]|g[Il1]pat)[\-_](?<body>[\w\-]{12,})/#
        .ignoresCase().wordBoundaryKind(.simple)
    private static let casedKey = #/\b(?:AK[Il1]A\w{8,}|A[Il1]za[\w\-]{10,}|ey[Jj][\w\-]{16,}(?:\.[\w\-]+)*)/#.wordBoundaryKind(.simple)
    private static let assignment = #/(?<name>[\w.\-]*(?:key|token|secret|password)[\w.\-]*)["'”’\])]{0,2}(?<gap>\s*)(?::\s*\w+\??\s*(?==))?[:=](?![:=>])\s*(?<quote>["'`“‘]?)(?<value>[^\s"'`“”‘’,;]{12,})/#.ignoresCase()
    private static let secretName = #/secret|password|(?:api|access|private|auth)[\-_]?(?:key|token)/#.ignoresCase()

    private static func isSecretValue(_ value: Substring, name: Substring, attached: Bool, quoted: Bool) -> Bool {
        if isMasked(value) || isCommit(value) || value.contains(#/^\{?\w{8}(?:-\w{4}){3}-\w{12}(?!\w)/#) { return false }
        let shouted = name == name.uppercased(), named = name.contains(secretName)
        let code = shouted && attached ? #/^\$[({]|^\$\w+$|^(?:[A-Za-z_.]+[(\[]|[<(\[{])\D*$/# : #/^[$&%]|[(\[{<]/#
        if value.contains("${") || value.contains("\\(") { return false }
        if !quoted, value.contains(code) || value.contains(#/^[A-Za-z_]\w*(?:\??\.[A-Za-z_]\w*)+$/#) { return false }
        return shouted && attached || quoted && (shouted || named) || named && hasDigit(value) || isRandom(value)
    }

    private static func isMasked(_ value: Substring) -> Bool {
        Set(value).count <= 2 || value.filter { "*•·●∙⋅◦○.…".contains($0) }.count * 2 >= value.count
    }

    private static func isCommit(_ value: Substring) -> Bool {
        (33...41).contains(value.count) && value.filter { !$0.isHexDigit }.count <= 4
    }

    private static func isRandom(_ value: Substring) -> Bool {
        guard hasDigit(value), value.contains(where: \.isLetter) else { return false }
        let wordLetters = value.matches(of: #/[a-z]{3,}/#).reduce(0) { $0 + $1.output.count }
        return value.matches(of: #/[0-9]+/#).count >= 4 || wordLetters * 5 <= value.count * 2
    }

    private static func hasDigit(_ value: Substring) -> Bool { value.contains(where: \.isNumber) }

    private static func longestRun(_ value: Substring) -> Int {
        value.split { !$0.isLetter && !$0.isNumber }.map(\.count).max() ?? 0
    }
}

struct ScreenTextBox: Encodable {
    let x: Double
    let y: Double
    let width: Double
    let height: Double

    init(_ rect: CGRect) {
        (x, y, width, height) = (rect.minX, rect.minY, rect.width, rect.height)
    }
}

struct ScreenTextHit: Encodable {
    let kind: PrivateKind
    let startS: Double
    let endS: Double
    let box: ScreenTextBox
}

final class ScreenTextScanner: @unchecked Sendable {
    private typealias Sighting = (kind: PrivateKind, rect: CGRect)
    private struct Frame {
        let bytes: CFData
        let bytesPerRow: Int
        let areas: [CGRect]
        var sightings: [[Sighting]] = []
    }

    private static let step = 0.25
    private let generator: AVAssetImageGenerator
    private let origin: CMTime
    private let pictures: [CMTimeRange]
    private var last: Frame?

    init(path: String) throws {
        let asset = AVURLAsset(url: URL(fileURLWithPath: path))
        guard let track = (asset as SyncTrackAccess).tracks(withMediaType: .video).first else {
            throw AppError("The screencast has no picture to check.")
        }
        generator = AVAssetImageGenerator(asset: asset)
        generator.appliesPreferredTrackTransform = true
        generator.requestedTimeToleranceBefore = .zero
        generator.requestedTimeToleranceAfter = .zero
        origin = sourceTime(.zero, in: asset)
        pictures = track.shownRanges
    }

    func hits(from start: Double, to end: Double, progress: (Double) -> Void) throws -> [ScreenTextHit] {
        let finish = max(start, end - 0.01)
        let times = Array(stride(from: start, to: finish, by: Self.step)) + [finish]
        var hits: [ScreenTextHit] = []
        for first in stride(from: 0, to: times.count, by: 8) {
            let batch = first..<min(first + 8, times.count)
            for (index, image) in zip(batch, try images(at: times[batch])) {
                try Task.checkCancellation()
                if let image {
                    try autoreleasepool {
                        for sighting in try read(image) {
                            hits.append(ScreenTextHit(kind: sighting.kind, startS: times[index],
                                                      endS: index + 1 < times.count ? times[index + 1] : end, box: ScreenTextBox(sighting.rect)))
                        }
                    }
                }
                progress(times[index] - start)
            }
        }
        return hits
    }

    // Single reads restart at a keyframe, which is ten times slower.
    private func images(at seconds: ArraySlice<Double>) throws -> [CGImage?] {
        let times = seconds.map { origin + CMTime(seconds: $0, preferredTimescale: 60_000) }
        let shown = times.filter { time in pictures.contains { $0.containsTime(time) } }
        let images = OSAllocatedUnfairLock(uncheckedState: [CMTime: CGImage]())
        let done = DispatchSemaphore(value: 0)
        generator.generateCGImagesAsynchronously(forTimes: shown.map { NSValue(time: $0) }) { time, image, _, _, _ in
            if let image { images.withLockUnchecked { $0[time] = image } }
            done.signal()
        }
        shown.forEach { _ in done.wait() }
        // A batch returns a frame that is held for several times only once.
        for time in shown where images.withLockUnchecked({ $0[time] }) == nil {
            guard let image = try? generator.copyCGImage(at: time, actualTime: nil) else { throw AppError("A screencast frame could not be read.") }
            images.withLockUnchecked { $0[time] = image }
        }
        let found = images.withLockUnchecked { $0 }
        return times.map { found[$0] }
    }

    private func read(_ image: CGImage) throws -> [Sighting] {
        guard let bytes = image.dataProvider?.data else { throw AppError("A screencast frame could not be read.") }
        var frame = Frame(bytes: bytes, bytesPerRow: image.bytesPerRow, areas: Self.areas(width: image.width, height: image.height))
        for (index, area) in frame.areas.enumerated() {
            if let last, Self.same(last, frame, area: area, bytesPerPixel: image.bitsPerPixel / 8) {
                frame.sightings.append(last.sightings[index])
            } else {
                frame.sightings.append(try Self.sightings(in: image, area: area))
            }
        }
        last = frame
        var kept: [Sighting] = []
        for kind in PrivateKind.allCases {
            for sighting in frame.sightings.joined() where sighting.kind == kind
                && !kept.contains(where: { Self.samePlace($0.rect, sighting.rect) }) {
                kept.append(sighting)
            }
        }
        return kept
    }

    private static func samePlace(_ a: CGRect, _ b: CGRect) -> Bool {
        let shared = a.intersection(b)
        return !shared.isNull && shared.width * shared.height >= 0.3 * min(a.width * a.height, b.width * b.height)
    }

    // Vision shrinks large frames, so small 4K text needs separate parts.
    static func areas(width: Int, height: Int) -> [CGRect] {
        func starts(_ length: Int, _ part: Int, overlap: Int) -> [Int] {
            let count = Int((Double(length - overlap) / Double(part - overlap)).rounded(.up))
            return (0..<count).map { $0 * (length - part) / (count - 1) }
        }
        let size = (width: min(width * 2 / 3, 2560), height: min(height * 2 / 3, 1440))
        return [CGRect(x: 0, y: 0, width: width, height: height)] + starts(height, size.height, overlap: size.height / 10).flatMap { y in
            starts(width, size.width, overlap: size.width / 2).map { CGRect(x: $0, y: y, width: size.width, height: size.height) }
        }
    }

    private static func same(_ a: Frame, _ b: Frame, area: CGRect, bytesPerPixel: Int) -> Bool {
        guard a.areas == b.areas, a.bytesPerRow == b.bytesPerRow, CFDataGetLength(a.bytes) == CFDataGetLength(b.bytes),
              let old = CFDataGetBytePtr(a.bytes), let new = CFDataGetBytePtr(b.bytes) else { return false }
        return (Int(area.minY)..<Int(area.maxY)).allSatisfy { row in
            let offset = row * a.bytesPerRow + Int(area.minX) * bytesPerPixel
            return memcmp(old + offset, new + offset, Int(area.width) * bytesPerPixel) == 0
        }
    }

    private static func sightings(in image: CGImage, area: CGRect) throws -> [Sighting] {
        guard let part = image.cropping(to: area) else { throw AppError("A screencast frame could not be read.") }
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.usesLanguageCorrection = false
        request.minimumTextHeight = 0
        try VNImageRequestHandler(cgImage: part, options: [:]).perform([request])
        let (width, height) = (CGFloat(image.width), CGFloat(image.height))
        return (request.results ?? []).flatMap { observation -> [Sighting] in
            guard let text = observation.topCandidates(1).first else { return [] }
            return PrivateText.matches(in: text.string).compactMap { match in
                let box = ((try? text.boundingBox(for: match.range)) ?? nil)?.boundingBox ?? observation.boundingBox
                // A cut-off commit ID looks secret; another part holds it whole.
                if match.kind == .longString, box.minX < 0.01 && area.minX > 0 || box.maxX > 0.99 && area.maxX < width { return nil }
                let rect = CGRect(x: (area.minX + box.minX * area.width) / width, y: (area.minY + (1 - box.maxY) * area.height) / height,
                                  width: box.width * area.width / width, height: box.height * area.height / height)
                return (match.kind, rect.intersection(CGRect(x: 0, y: 0, width: 1, height: 1)))
            }
        }
    }
}
