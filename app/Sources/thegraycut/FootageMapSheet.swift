import SwiftUI
import AppKit

struct FootageMapDocument: Decodable {
    let state: String
    let doneS: Double
    let durationS: Double
    let text: String

    var label: String {
        state == "partial" ? "Mapped \(AppModel.clock(doneS)) of \(AppModel.clock(durationS))"
            : FootageMapState(state: state, doneS: doneS).label
    }
}

@MainActor
final class FootageMapReader: ObservableObject {
    @Published var document: FootageMapDocument?
    @Published var error: String?

    func load(mediaID: String, engine: EngineClient?) async {
        document = nil
        error = nil
        do {
            guard let engine else { throw AppError("The engine is not running.") }
            document = try await engine.call("footage.read", ["media_id": mediaID], as: FootageMapDocument.self)
        } catch {
            self.error = String(describing: error)
        }
    }
}

struct FootageMapSheet: View {
    let entry: MediaEntry
    @EnvironmentObject private var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @StateObject private var reader = FootageMapReader()

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            VStack(alignment: .leading, spacing: 5) {
                Text(entry.asset.filename).font(.system(size: 18, weight: .bold)).lineLimit(2)
                Text(reader.document?.label ?? entry.footageMap?.label ?? "Footage map")
                    .font(.system(size: 13)).foregroundColor(GC.muted)
            }
            ScrollView {
                if let document = reader.document {
                    Text(document.text).font(.system(size: 12.5, design: .monospaced)).textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                } else if let error = reader.error {
                    Text(error).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
                } else {
                    ProgressView().controlSize(.small).frame(maxWidth: .infinity)
                }
            }.padding(12).gcInset(radius: 6)
            HStack {
                Button("Copy") {
                    guard let text = reader.document?.text else { return }
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(text, forType: .string)
                }.disabled(reader.document == nil)
                Spacer()
                Button("Done") { dismiss() }.keyboardShortcut(.cancelAction)
            }
        }.padding(24).frame(width: 640, height: 480).foregroundColor(GC.text).background(GC.surface)
            .buttonStyle(GCButtonStyle())
            .task { await reader.load(mediaID: entry.id, engine: model.engine) }
    }
}
