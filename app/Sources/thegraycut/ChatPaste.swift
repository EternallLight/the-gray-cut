import AppKit
import ImageIO
import SwiftUI
import UniformTypeIdentifiers

struct ChatPicture: Identifiable, Equatable {
    let hash: String
    let suffix: String

    var id: String { hash }
    var part: [String: Any] { ["picture": hash, "suffix": suffix] }

    init?(_ part: [String: Any]) {
        guard part.count == 2, let hash = part["picture"] as? String,
              hash.utf8.count == 64, hash.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }),
              let suffix = part["suffix"] as? String, [".png", ".jpg"].contains(suffix) else { return nil }
        self.hash = hash
        self.suffix = suffix
    }
}

enum ChatPaste {
    static let longSide = 1568
    static let limit = 4
    static let tooMany = "A message holds at most 4 pictures."
    static let notPicture = "Paste a PNG or JPEG picture."
    static let onlyPictures = "Only PNG and JPEG pictures can be added."
    static let imageTypes: [NSPasteboard.PasteboardType] = [.png, .init(UTType.jpeg.identifier), .tiff]
    private static let cache = NSCache<NSString, NSImage>()

    static func scaled(_ data: Data) -> (data: Data, suffix: String)? {
        guard let source = CGImageSourceCreateWithData(data as CFData, nil),
              let type = CGImageSourceGetType(source) as String?,
              [UTType.png.identifier, UTType.jpeg.identifier, UTType.tiff.identifier].contains(type),
              let image = thumbnail(source, maxPixels: longSide) else { return nil }
        let jpeg = type == UTType.jpeg.identifier
        let result = NSMutableData()
        guard let destination = CGImageDestinationCreateWithData(result, (jpeg ? UTType.jpeg : .png).identifier as CFString,
                                                                  1, nil) else { return nil }
        let quality = [kCGImageDestinationLossyCompressionQuality: 0.85] as CFDictionary
        CGImageDestinationAddImage(destination, image, jpeg ? quality : nil)
        guard CGImageDestinationFinalize(destination) else { return nil }
        return (result as Data, jpeg ? ".jpg" : ".png")
    }

    private static func fileURLs(_ pasteboard: NSPasteboard) -> [URL] {
        pasteboard.readObjects(forClasses: [NSURL.self], options: [.urlReadingFileURLsOnly: true]) as? [URL] ?? []
    }

    private static func isPicture(_ url: URL) -> Bool {
        ["png", "jpg", "jpeg"].contains(url.pathExtension.lowercased())
    }

    private static func pictureType(_ pasteboard: NSPasteboard) -> NSPasteboard.PasteboardType? {
        guard pasteboard.availableType(from: [.string]) == nil else { return nil }
        return pasteboard.availableType(from: imageTypes)
    }

    static func accepts(_ pasteboard: NSPasteboard) -> Bool {
        let files = fileURLs(pasteboard)
        return files.isEmpty ? pictureType(pasteboard) != nil : files.contains(where: isPicture)
    }

    static func items(from pasteboard: NSPasteboard) -> (pictures: [Data], skipped: Bool)? {
        let files = fileURLs(pasteboard)
        if !files.isEmpty {
            let pictures = files.filter(isPicture)
            guard !pictures.isEmpty else { return nil }
            return (pictures.map { (try? Data(contentsOf: $0, options: .mappedIfSafe)) ?? Data() },
                    pictures.count != files.count)
        }
        guard let type = pictureType(pasteboard), let data = pasteboard.data(forType: type) else { return nil }
        return ([data], false)
    }

    static func thumbnail(_ url: URL, height: CGFloat) -> NSImage? {
        guard let file = try? url.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey]),
              file.isRegularFile == true, file.isSymbolicLink != true else { return nil }
        let key = "\(url.path)-\(height)" as NSString
        if let cached = cache.object(forKey: key) { return cached }
        guard let source = CGImageSourceCreateWithURL(url as CFURL, nil),
              let image = thumbnail(source, maxPixels: Int(height * 2)) else { return nil }
        let thumbnail = NSImage(cgImage: image, size: .zero)
        cache.setObject(thumbnail, forKey: key)
        return thumbnail
    }

    private static func thumbnail(_ source: CGImageSource, maxPixels: Int) -> CGImage? {
        let options = [kCGImageSourceCreateThumbnailFromImageAlways: true,
                       kCGImageSourceCreateThumbnailWithTransform: true,
                       kCGImageSourceThumbnailMaxPixelSize: maxPixels] as CFDictionary
        return CGImageSourceCreateThumbnailAtIndex(source, 0, options)
    }
}

struct ChatPictureThumb: View {
    let url: URL?
    let height: CGFloat
    let onOpen: () -> Void
    var onRemove: (() -> Void)? = nil
    @State private var hovering = false
    @FocusState private var removeFocused: Bool

    var body: some View {
        let image = url.flatMap { ChatPaste.thumbnail($0, height: height) }
        ZStack(alignment: .topTrailing) {
            if let image {
                let width = height * min(2.4, max(0.6, image.size.width / image.size.height))
                Button(action: onOpen) {
                    tile(width: width, highlighted: hovering) {
                        Image(nsImage: image).resizable().scaledToFit()
                    }
                }
                .buttonStyle(.plain)
                .help("Open in Quick Look")
                .accessibilityLabel("Open in Quick Look")
            } else {
                tile(width: height * 1.6, highlighted: false) {
                    Image(systemName: "photo").foregroundColor(GC.muted)
                }
                .accessibilityLabel("Picture missing")
            }
            if let onRemove {
                Button(action: onRemove) {
                    Image(systemName: "xmark").font(.system(size: 8, weight: .semibold))
                        .foregroundColor(GC.text)
                        .frame(width: 16, height: 16)
                        .background(Circle().fill(GC.surface))
                        .overlay(Circle().strokeBorder(GC.border2, lineWidth: 0.5))
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Remove picture")
                .focused($removeFocused)
                .opacity(hovering || removeFocused ? 1 : 0)
                .offset(x: 4, y: -4)
            }
        }
        .onHover { inside in
            hovering = inside
            if image != nil { (inside ? NSCursor.pointingHand : NSCursor.arrow).set() }
        }
    }

    private func tile<Content: View>(width: CGFloat, highlighted: Bool, @ViewBuilder content: () -> Content) -> some View {
        let shape = RoundedRectangle(cornerRadius: 4)
        return content()
            .frame(width: width, height: height)
            .background(GC.track)
            .clipShape(shape)
            .overlay(shape.strokeBorder(highlighted ? GC.warn : GC.border2, lineWidth: highlighted ? 1 : 0.5))
    }
}
