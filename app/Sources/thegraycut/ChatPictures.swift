import AppKit
import SwiftUI

enum ChatPictureTarget: Equatable {
    case source(assetId: String, seconds: Double)
    case timeline(seconds: Double)
    case stored(ChatPicture)
}

enum ChatPiece: Equatable {
    case text(String)
    case pictures([ChatPictureTarget])
}

enum ChatBlock {
    case text([(index: Int, text: String?)])
    case pictures([ChatPictureTarget])
}

enum ChatPictures {
    private static let marker = try! NSRegularExpression(pattern: #"\[\[picture ([^\r\n]*?)\]\]"#)

    static func target(_ inner: String) -> ChatPictureTarget? {
        if inner.hasPrefix("@") {
            return seconds(inner.dropFirst()).map { .timeline(seconds: $0) }
        }
        guard let split = inner.lastIndex(of: " "), split != inner.startIndex,
              let time = seconds(inner[inner.index(after: split)...]) else { return nil }
        return .source(assetId: String(inner[..<split]), seconds: time)
    }

    private static func seconds(_ value: Substring) -> Double? {
        guard value.range(of: #"\A[0-9]{1,9}(\.[0-9]{1,6})?\z"#, options: .regularExpression) != nil else { return nil }
        return Double(value)
    }

    static func pieces(_ text: String) -> [ChatPiece] {
        var out: [ChatPiece] = []
        var end = text.startIndex
        for match in marker.matches(in: text, range: NSRange(text.startIndex..., in: text)) {
            guard let range = Range(match.range, in: text), let inner = Range(match.range(at: 1), in: text),
                  let picture = target(String(text[inner])) else { continue }
            var between = text[end..<range.lowerBound]
            end = range.upperBound
            if case let .pictures(previous) = out.last, between.allSatisfy(\.isWhitespace) {
                out[out.count - 1] = .pictures(previous + [picture])
                continue
            }
            if !out.isEmpty, between.first?.isNewline == true { between = between.dropFirst() }
            if between.last?.isNewline == true { between = between.dropLast() }
            if !between.isEmpty { out.append(.text(String(between))) }
            out.append(.pictures([picture]))
        }
        guard !out.isEmpty else { return [.text(text)] }
        var tail = text[end...]
        if tail.first?.isNewline == true { tail = tail.dropFirst() }
        if !tail.isEmpty { out.append(.text(String(tail))) }
        return out
    }

    static func blocks(_ message: ChatMessage) -> [ChatBlock] {
        if message.role == "user" { return [.text(message.parts.indices.map { ($0, nil) })] }
        var out: [ChatBlock] = []
        var words: [(index: Int, text: String?)] = []
        for (index, part) in message.parts.enumerated() {
            guard let text = part["text"] as? String else {
                if part["label"] is String { words.append((index, nil)) }
                continue
            }
            for piece in pieces(text) {
                switch piece {
                case .text(let fragment):
                    words.append((index, fragment))
                case .pictures(let targets):
                    if !words.isEmpty {
                        out.append(.text(words))
                        words.removeAll()
                    }
                    out.append(.pictures(targets))
                }
            }
        }
        if !words.isEmpty { out.append(.text(words)) }
        return out
    }
}

struct ChatPictureTile: View {
    let target: ChatPictureTarget
    let model: AppModel
    var maxWidth: Double = 240
    @State private var hovering = false

    var body: some View {
        switch target {
        case .timeline(let seconds):
            TimelinePictureTile(seconds: seconds, model: model, maxWidth: maxWidth)
        case .stored(let picture):
            Self.tile("Option", width: maxWidth, highlighted: false) {
                ChatPictureThumb(url: model.chatPictureURL(picture), height: 120, onOpen: {})
            }
        case .source(let assetId, let seconds):
            if let file = model.chatPictureFile(assetId), FileManager.default.fileExists(atPath: file.path) {
                let width = file.width > 0 && file.height > 0
                    ? min(maxWidth, max(68, 120 * Double(file.width) / Double(file.height))) : 213
                let clock = AppModel.clock(seconds)
                let title = "\(file.name) · \(clock)"
                Button {
                    model.previewSource(assetId: assetId, at: seconds)
                } label: {
                    Self.tile(title, width: width, highlighted: hovering) {
                        SegThumb(path: file.path, midS: seconds, width: width, height: 120)
                    }
                }
                .buttonStyle(.plain)
                .accessibilityLabel(title)
                .help("Open \(file.name) at \(clock)")
                .onHover { inside in
                    hovering = inside
                    (inside ? NSCursor.pointingHand : NSCursor.arrow).set()
                }
            } else {
                Self.tile("File not found", width: 213, highlighted: false) {
                    Image(systemName: NSImage(systemSymbolName: "photo.slash", accessibilityDescription: nil) == nil
                          ? "photo.badge.exclamationmark" : "photo.slash")
                        .font(.system(size: 20)).foregroundColor(GC.muted)
                        .accessibilityHidden(true)
                }
            }
        }
    }

    static func tile<Picture: View>(_ caption: String, width: Double, highlighted: Bool,
                                     @ViewBuilder picture: () -> Picture) -> some View {
        let shape = RoundedRectangle(cornerRadius: 4)
        return VStack(alignment: .leading, spacing: 4) {
            shape.fill(GC.track)
                .frame(width: width, height: 120)
                .overlay { picture() }
                .clipShape(shape)
                .overlay(shape.strokeBorder(highlighted ? GC.warn : GC.border2, lineWidth: highlighted ? 1 : 0.5))
            Text(verbatim: caption).font(.system(size: 11)).foregroundColor(GC.muted)
                .lineLimit(1).truncationMode(.middle).frame(width: width, alignment: .leading)
        }
    }
}

struct ChatPictureStrip: View {
    let targets: [ChatPictureTarget]
    let model: AppModel

    var body: some View {
        ChatFlow(spacing: 6) {
            ForEach(targets.indices, id: \.self) { index in
                ChatPictureTile(target: targets[index], model: model)
            }
        }
    }
}
