import AVFoundation
import SwiftUI

enum FilmstripLayout {
    static func showsPictures(width: Double) -> Bool { width >= 24 }
    static func showsName(width: Double) -> Bool { width > 40 }
    static func pictureHeight(blockHeight: Double) -> Double { blockHeight - 16 }
    static func aspect(width: Int, height: Int, rotation: Int) -> Double {
        guard width > 0, height > 0 else { return 16/9 }
        return rotation % 180 == 90 ? Double(height)/Double(width) : Double(width)/Double(height)
    }

    static func second(sourceIn: Double, sourceOut: Double, rate: Double) -> Double {
        min(max(sourceIn, sourceOut-1/rate), max(sourceIn, ((sourceIn+sourceOut)*2).rounded()/4))
    }
}

protocol FilmstripSource: Sendable {
    func ready(path: String, second: Double) -> CGImage?
    func picture(path: String, second: Double) async -> CGImage?
}

actor FilmstripLoader: FilmstripSource {
    static let shared = FilmstripLoader()
    nonisolated(unsafe) private let cache: NSCache<NSString, CGImage> = {
        let cache = NSCache<NSString, CGImage>()
        cache.totalCostLimit = 64 << 20
        return cache
    }()
    nonisolated(unsafe) private let lastKeys = NSCache<NSString, NSString>()
    private(set) var tails: [String: Task<Void, Never>] = [:]
    private var generators: [String: AVAssetImageGenerator] = [:]
    private(set) var decodeCount = 0
    private(set) var mostRunningForOneFile = 0
    private(set) var running: [String: Int] = [:]

    private func fileKey(path: String) -> String? {
        guard let attributes = try? FileManager.default.attributesOfItem(atPath: (path as NSString).resolvingSymlinksInPath),
              let size = attributes[.size] as? Int, let date = attributes[.modificationDate] as? Date else {
            lastKeys.removeObject(forKey: path as NSString)
            return nil
        }
        let key = "\(date.timeIntervalSinceReferenceDate) \(size) \(path)"
        lastKeys.setObject(key as NSString, forKey: path as NSString)
        return key
    }

    nonisolated func ready(path: String, second: Double) -> CGImage? {
        lastKeys.object(forKey: path as NSString).flatMap { cache.object(forKey: "\($0) @\(second)" as NSString) }
    }

    func picture(path: String, second: Double) async -> CGImage? {
        guard let key = fileKey(path: path) else { return nil }
        let entry = "\(key) @\(second)" as NSString
        if let hit = cache.object(forKey: entry) { return hit }
        let previous = tails[key]
        let task = Task { () -> CGImage? in
            await previous?.value
            if let hit = cache.object(forKey: entry) { return hit }
            guard let image = await decode(path: path, key: key, second: second) else { return nil }
            cache.setObject(image, forKey: entry, cost: image.bytesPerRow*image.height)
            return image
        }
        let tail = Task { _ = await task.value }
        tails[key] = tail
        let image = await task.value
        if tails[key] == tail { tails[key] = nil }
        return image
    }

    private func decode(path: String, key: String, second: Double) async -> CGImage? {
        decodeCount += 1
        running[key, default: 0] += 1
        mostRunningForOneFile = max(mostRunningForOneFile, running[key] ?? 0)
        defer { running[key] = running[key] == 1 ? nil : running[key, default: 1] - 1 }
        let generator = generator(path: path, key: key)
        let time = sourceTime(CMTime(seconds: second, preferredTimescale: 600), in: generator.asset)
        return try? await generator.image(at: time).image
    }

    private func generator(path: String, key: String) -> AVAssetImageGenerator {
        if let generator = generators[key] { return generator }
        if generators.count >= 32 { generators.removeAll() }
        let generator = AVAssetImageGenerator(asset: AVURLAsset(url: URL(fileURLWithPath: path)))
        generator.appliesPreferredTrackTransform = true
        generator.maximumSize = CGSize(width: 0, height: 72)
        generator.requestedTimeToleranceBefore = CMTime(seconds: 0.25, preferredTimescale: 600)
        generator.requestedTimeToleranceAfter = CMTime(seconds: 0.25, preferredTimescale: 600)
        generators[key] = generator
        return generator
    }
}

private struct FilmstripSourceKey: EnvironmentKey {
    static let defaultValue: any FilmstripSource = FilmstripLoader.shared
}

extension EnvironmentValues {
    var filmstripSource: any FilmstripSource {
        get { self[FilmstripSourceKey.self] }
        set { self[FilmstripSourceKey.self] = newValue }
    }
}
