import SwiftUI

extension AppModel {
    var captionSetting: SequenceCaptions? { sequences.first { $0.id == activeSequenceID }?.captions }

    var captionsBlocker: String? { timeline?.segments.isEmpty ?? true ? "Captions need talking-head pieces." : nil }

    func setCaptions(on: Bool, style: String) async {
        let id = activeSequenceID, revision = editRevision
        guard let engine else { return }
        do {
            let data = try await engine.call("sequences.update", ["id": id, "captions": ["on": on, "style": style]])
            await refreshSequences()
            guard self.engine === engine else { return }
            if let reply = try EngineClient.decoder().decode(SequenceUpdated.self, from: data).timeline {
                if reply.sequence == id, id == activeSequenceID, revision == editRevision { await applyInsetTimeline(reply) }
            } else {
                await reloadInsetTimeline(using: engine)
            }
        } catch {
            showError("Could not change the captions: \(error)", from: engine)
        }
    }

    func toggleCaptions() async {
        await setCaptions(on: !(captionSetting?.on ?? false), style: captionSetting?.style ?? "default")
    }
}

struct SequenceUpdated: Decodable { let timeline: Timeline? }

struct CaptionsControl: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        if model.timeline != nil, model.has("talking_head") {
            let on = model.captionSetting?.on ?? false
            let style = model.captionSetting?.style ?? "default"
            let current = model.timeline?.captions?.look.id ?? (style == "default" ? model.defaultCaptionLook : style)
            HStack(spacing: 6) {
                Button { Task { await model.toggleCaptions() } } label: {
                    HStack(spacing: 5) {
                        Image(systemName: on ? "captions.bubble.fill" : "captions.bubble")
                            .foregroundColor(on ? GC.accent : GC.muted)
                        Text(on ? "Captions · \(model.timeline?.captions?.look.name ?? "")" : "Captions")
                            .foregroundColor(on ? GC.text : GC.text2)
                    }
                    .font(.system(size: 11.5))
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                Menu {
                    Toggle("Show Captions", isOn: Binding(get: { on }, set: { _ in Task { await model.toggleCaptions() } }))
                    Divider()
                    ForEach(model.captionLooks) { look in
                        Toggle(look.name, isOn: Binding(get: { look.id == current },
                                                        set: { _ in Task { await model.setCaptions(on: true, style: look.id) } }))
                    }
                } label: {
                    Image(systemName: "chevron.down").font(.system(size: 8, weight: .bold))
                }
                .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize()
                .foregroundColor(GC.muted)
                .accessibilityLabel("Caption looks")
            }
            .padding(.horizontal, 8).padding(.vertical, 3)
            .background(RoundedRectangle(cornerRadius: 5).fill(GC.track))
            .disabled(model.captionsBlocker != nil)
            .help(model.captionsBlocker ?? "Show captions in the player and the MP4.")
            .accessibilityIdentifier("captions-control")
        }
    }
}
