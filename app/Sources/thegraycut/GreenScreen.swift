import AVFoundation
import CoreImage

struct GreenScreenSettings: Codable, Equatable {
    var lut: String?
    var intensity = 70.0
    var key = 0x35702F
    var left = 17.0
    var right = 25.0
    var backgrounds: [String] = []
    var blur = 20.0
}

extension GreenScreenSettings {
    init(from decoder: Decoder) throws {
        self.init()
        let values = try decoder.container(keyedBy: CodingKeys.self)
        lut = try values.decodeIfPresent(String.self, forKey: .lut)
        intensity = try values.decodeIfPresent(Double.self, forKey: .intensity) ?? intensity
        key = try values.decodeIfPresent(Int.self, forKey: .key) ?? key
        left = try values.decodeIfPresent(Double.self, forKey: .left) ?? left
        right = try values.decodeIfPresent(Double.self, forKey: .right) ?? right
        backgrounds = try values.decodeIfPresent([String].self, forKey: .backgrounds) ?? backgrounds
        blur = try values.decodeIfPresent(Double.self, forKey: .blur) ?? blur
    }
}

struct GreenScreenConfiguration: Encodable, Equatable {
    let background: String
    let settings: GreenScreenSettings
}

struct CubeLUT {
    let size: Int
    let data: Data
    let minimum: [Double]
    let maximum: [Double]

    init(url: URL) throws {
        let invalid = AppError("Expected a 3D .cube LUT with size 2–64: \(url.lastPathComponent)")
        var dimension = 0
        var values: [Float] = []
        var low = [0.0, 0, 0], high = [1.0, 1, 1]
        for line in try String(contentsOf: url, encoding: .utf8).split(whereSeparator: \.isNewline) {
            let fields = line.prefix(while: { $0 != "#" }).split(whereSeparator: \.isWhitespace)
            guard let first = fields.first else { continue }
            switch first {
            case "TITLE": continue
            case "LUT_3D_SIZE":
                guard dimension == 0, fields.count == 2, let size = Int(fields[1]), (2...64).contains(size) else { throw invalid }
                dimension = size
                values.reserveCapacity(size * size * size * 4)
            case "DOMAIN_MIN", "DOMAIN_MAX":
                let vector = fields.dropFirst().compactMap { Double($0) }
                guard fields.count == 4, vector.count == 3, vector.allSatisfy(\.isFinite) else { throw invalid }
                if first == "DOMAIN_MIN" { low = vector } else { high = vector }
            case "LUT_3D_INPUT_RANGE":
                let range = fields.dropFirst().compactMap { Double($0) }
                guard fields.count == 3, range.count == 2, range.allSatisfy(\.isFinite) else { throw invalid }
                low = Array(repeating: range[0], count: 3)
                high = Array(repeating: range[1], count: 3)
            default:
                let rgb = fields.compactMap { Float($0) }
                guard dimension > 0, values.count < dimension * dimension * dimension * 4,
                      fields.count == 3, rgb.count == 3, rgb.allSatisfy(\.isFinite) else { throw invalid }
                values.append(contentsOf: rgb)
                values.append(1)
            }
        }
        guard dimension > 0, values.count == dimension * dimension * dimension * 4,
              zip(low, high).allSatisfy({ $0 < $1 && (1 / ($1 - $0)).isFinite }) else { throw invalid }
        size = dimension
        data = values.withUnsafeBytes { Data($0) }
        minimum = low
        maximum = high
    }

    func apply(to image: CIImage) -> CIImage {
        var coordinates = image
        if minimum != [0, 0, 0] || maximum != [1, 1, 1] {
            let scale = zip(minimum, maximum).map { 1 / ($1 - $0) }
            coordinates = image.applyingFilter("CIColorMatrix", parameters: [
                "inputRVector": CIVector(x: scale[0], y: 0, z: 0, w: 0),
                "inputGVector": CIVector(x: 0, y: scale[1], z: 0, w: 0),
                "inputBVector": CIVector(x: 0, y: 0, z: scale[2], w: 0),
                "inputBiasVector": CIVector(x: -minimum[0]*scale[0], y: -minimum[1]*scale[1], z: -minimum[2]*scale[2], w: 0)
            ])
        }
        return coordinates.applyingFilter("CIColorCube", parameters: ["inputCubeDimension": size, "inputCubeData": data])
    }
}

final class GreenScreenLook {
    // AVFoundation tags decoded frames CoreMedia709; itur_709 would shift the code values.
    private static let rec709 = CGColorSpace(name: "kCGColorSpaceCoreMedia709" as CFString) ?? CGColorSpace(name: CGColorSpace.itur_709)!
    private static let srgb = CGColorSpace(name: CGColorSpace.sRGB)!
    private static let backgroundContext = CIContext(options: [.cacheIntermediates: false])
    private static let backgroundLock = NSLock()
    private static let backgrounds: NSCache<NSString, CIImage> = {
        let cache = NSCache<NSString, CIImage>()
        cache.totalCostLimit = 128 * 1024 * 1024
        return cache
    }()

    // Chroma differences account for the screen's uneven lighting.
    private static let matte = CIColorKernel(source: """
        vec2 chroma(vec3 rgb) {
            float y = dot(rgb, vec3(0.2126, 0.7152, 0.0722));
            return vec2((rgb.b-y)/1.8556, (rgb.r-y)/1.5748);
        }
        kernel vec4 keyFrame(__sample pixel, vec3 key) {
            vec3 rgb = unpremultiply(pixel).rgb;
            float keep = smoothstep(0.055, 0.12, distance(chroma(rgb), chroma(key)));
            float spill = max(0.0, rgb.g - max(rgb.r, rgb.b));
            rgb.g -= spill * (1.0 - keep);
            return premultiply(vec4(rgb, keep * pixel.a));
        }
        """)!
    private static let grade = CIColorKernel(source: """
        kernel vec4 mixGrade(__sample original, __sample graded, float intensity) {
            vec3 rgb = mix(unpremultiply(original).rgb, unpremultiply(graded).rgb, intensity);
            return premultiply(vec4(clamp(rgb, 0.0, 1.0), original.a));
        }
        """)!

    private let background: CIImage
    private let lut: CubeLUT?
    private let intensity: Double
    private let key: CIVector
    private let left: Double
    private let right: Double

    init(_ configuration: GreenScreenConfiguration, sourceSize: CGSize, lut: CubeLUT?) throws {
        let settings = configuration.settings
        self.lut = lut
        intensity = min(200, max(0, settings.intensity)) / 100
        key = CIVector(x: Double((settings.key >> 16) & 255) / 255,
                       y: Double((settings.key >> 8) & 255) / 255, z: Double(settings.key & 255) / 255)
        left = min(100, max(0, settings.left)) / 100
        right = min(1 - left, max(0, settings.right) / 100)
        background = try Self.prepareBackground(configuration.background, size: sourceSize, blur: max(0, settings.blur))
    }

    private static func prepareBackground(_ path: String, size: CGSize, blur: Double) throws -> CIImage {
        let url = URL(fileURLWithPath: path)
        let date = try url.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate
        let id = "\(size.width)x\(size.height):\(blur):\(date?.timeIntervalSinceReferenceDate ?? 0):\(path)" as NSString
        return try backgroundLock.withLock {
            if let cached = backgrounds.object(forKey: id) { return cached }
            guard let image = CIImage(contentsOf: url, options: [.applyOrientationProperty: true]),
                  image.extent.width > 0, image.extent.height > 0, size.width > 0, size.height > 0 else {
                throw AppError("Could not read green screen background \(url.lastPathComponent)")
            }
            let bounds = CGRect(origin: .zero, size: size)
            let centered = fill(image, into: bounds)
            let softened = blur > 0 ? centered.clampedToExtent().applyingGaussianBlur(sigma: blur * size.width / 3840).cropped(to: bounds) : centered
            let opaque = softened.composited(over: CIImage(color: .black).cropped(to: bounds))
            guard let raster = backgroundContext.createCGImage(opaque, from: bounds, format: .RGBA8, colorSpace: srgb) else {
                throw AppError("Could not prepare green screen background \(url.lastPathComponent)")
            }
            let cached = CIImage(cgImage: raster)
            backgrounds.setObject(cached, forKey: id, cost: raster.bytesPerRow * raster.height)
            return cached
        }
    }

    private static func fill(_ image: CIImage, into bounds: CGRect) -> CIImage {
        let scale = max(bounds.width / image.extent.width, bounds.height / image.extent.height)
        let scaled = image.transformed(by: CGAffineTransform(scaleX: scale, y: scale))
        return scaled.transformed(by: CGAffineTransform(translationX: bounds.midX - scaled.extent.midX,
                                                        y: bounds.midY - scaled.extent.midY)).cropped(to: bounds)
    }

    func apply(to image: CIImage) -> CIImage {
        let bounds = image.extent
        let back = bounds == background.extent ? background : Self.fill(background, into: bounds)
        let x = (bounds.minX + bounds.width * left).rounded(.up)
        let width = (bounds.maxX - bounds.width * right).rounded(.down) - x
        guard width > 0 else { return back }
        let crop = CGRect(x: x, y: bounds.minY, width: width, height: bounds.height)
        let codes = image.matchedFromWorkingSpace(to: Self.rec709)!.cropped(to: crop)
        let matte = Self.matte.apply(extent: crop, arguments: [codes, key])!
        let foreground: CIImage
        if let lut, intensity > 0 {
            foreground = Self.grade.apply(extent: crop, arguments: [matte, lut.apply(to: matte), intensity])!
        } else {
            foreground = matte
        }
        return foreground.matchedToWorkingSpace(from: Self.rec709)!.composited(over: back).cropped(to: bounds)
    }
}

struct GreenScreenPreparation {
    let configuration: GreenScreenConfiguration?
    private let lut: CubeLUT?
    private var looks: [String: GreenScreenLook] = [:]

    init(_ configuration: GreenScreenConfiguration?) {
        self.configuration = configuration
        if let settings = configuration?.settings, let path = settings.lut, !path.isEmpty, settings.intensity > 0 {
            lut = try? CubeLUT(url: URL(fileURLWithPath: path))
        } else {
            lut = nil
        }
    }

    mutating func look(for size: CGSize) -> GreenScreenLook? {
        guard let configuration else { return nil }
        if let cached = looks["\(size)"] { return cached }
        let look = try? GreenScreenLook(configuration, sourceSize: size, lut: lut)
        looks["\(size)"] = look
        return look
    }
}
