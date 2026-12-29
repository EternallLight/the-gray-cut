import AppKit
import SwiftUI

private struct ChatStillReply: Decodable {
    let accepted: Bool
}

extension AppModel {
    func answerChatRequest(_ event: [String: Any]) {
        guard event["kind"] as? String == "still", let id = event["id"] as? String,
              let seconds = event["time_s"] as? Double, seconds.isFinite, seconds >= 0,
              let revision = event["revision"] as? Int, let path = event["path"] as? String,
              let width = event["width"] as? Int, (1...1280).contains(width), let owner = engine else { return }
        let crop = event["crop"] as? [Double]
        if event["crop"] != nil {
            guard let crop, crop.count == 4, crop.allSatisfy({ $0.isFinite && $0 >= 0 }),
                  crop[2] > 0, crop[3] > 0, crop[0] + crop[2] <= 1 + 1e-9, crop[1] + crop[3] <= 1 + 1e-9
            else { return }
        }
        let url = URL(fileURLWithPath: path)
        Task { @MainActor in
            var response = ["id": id]
            do {
                let clock = ContinuousClock()
                let deadline = clock.now.advanced(by: .seconds(15))
                while self.engine === owner && editRevision < revision && clock.now < deadline {
                    try await Task.sleep(nanoseconds: 50_000_000)
                }
                let moved = AppError("The timeline changed again before the picture was made.")
                guard self.engine === owner, editRevision == revision else { throw moved }
                guard let timeline else { throw AppError("The editor has no timeline.") }
                let image = try await renderTimelineStill(configureGreenScreen(timeline), at: seconds, crop: crop, width: width)
                guard self.engine === owner, editRevision == revision else { throw moved }
                try writeJPEG(image, to: url)
                response["path"] = path
            } catch {
                response["error"] = (error as? AppError)?.description ?? error.localizedDescription
            }
            let reply = try? await owner.call("chat.reply", response, as: ChatStillReply.self)
            if response["path"] != nil && reply?.accepted != true { try? FileManager.default.removeItem(at: url) }
        }
    }
}

struct TimelinePictureTile: View {
    let seconds: Double
    @ObservedObject var model: AppModel
    let maxWidth: Double
    @State private var loaded: (TimelineStills.Key, NSImage)?
    @State private var hovering = false

    var body: some View {
        let naturalWidth = Self.width(for: model.timeline)
        let width = min(maxWidth, naturalWidth)
        let key = TimelineStills.key(model: model, seconds: seconds)
        let clock = AppModel.clock(seconds)
        let caption = "Timeline · \(clock)"
        Group {
            if let (ready, image) = loaded, ready == key {
                Button {
                    model.seek(toSeconds: seconds)
                } label: {
                    ChatPictureTile.tile(caption, width: width, highlighted: hovering) {
                        Image(nsImage: image).resizable().scaledToFit()
                    }
                }
                .buttonStyle(.plain)
                .accessibilityLabel(caption)
                .help("Move the playhead to \(clock)")
                .onHover { inside in
                    hovering = inside
                    (inside ? NSCursor.pointingHand : NSCursor.arrow).set()
                }
            } else {
                ChatPictureTile.tile(caption, width: width, highlighted: false) { EmptyView() }
            }
        }
        .task(id: key) {
            let image = await TimelineStills.shared.image(model: model, seconds: seconds, width: Int((2 * naturalWidth).rounded()))
            if !Task.isCancelled { loaded = image.map { (key, $0) } }
        }
    }

    static func width(for timeline: Timeline?) -> Double {
        guard let format = timeline?.sequenceFormat, format.width > 0, format.height > 0 else { return 213 }
        return min(240, max(68, 120 * Double(format.width) / Double(format.height)))
    }
}

@MainActor
final class TimelineStills {
    struct Key: Hashable {
        let engine: ObjectIdentifier?
        let timelineVersion: Int
        let seconds: Double
    }

    static let shared = TimelineStills()
    private weak var model: AppModel?
    private var renders: [Key: Task<CGImage?, Never>] = [:]

    static func key(model: AppModel, seconds: Double) -> Key {
        Key(engine: model.engine.map(ObjectIdentifier.init), timelineVersion: model.timelineVersion, seconds: seconds)
    }

    func image(model: AppModel, seconds: Double, width: Int) async -> NSImage? {
        guard let timeline = model.timeline else { return nil }
        if self.model !== model {
            renders.removeAll()
            self.model = model
        }
        let key = Self.key(model: model, seconds: seconds)
        let render: Task<CGImage?, Never>
        if let cached = renders[key] {
            render = cached
        } else {
            if renders.count >= 64 { renders.removeAll() }
            let configured = model.configureGreenScreen(timeline)
            render = Task { try? await renderTimelineStill(configured, at: seconds, crop: nil, width: width) }
            renders[key] = render
        }
        return (await render.value).map { NSImage(cgImage: $0, size: .zero) }
    }
}
