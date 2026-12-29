import SwiftUI

struct BrollRedoSheet: View {
    @EnvironmentObject var model: AppModel
    @ObservedObject private var settings = AppSettings.shared
    @FocusState private var editing: Bool

    private var canSubmit: Bool {
        model.engine != nil && model.phase == .review && model.canEditTimeline && !model.aiContextImporting
            && model.readyScreencastCount > 0 && !settings.aiModel.isEmpty
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("Redo \(model.brollRedoDraft?.section.title ?? "section")").font(.headline)
            Text("What went wrong, and what should appear instead?").font(.subheadline)
            TextEditor(text: Binding(get: { model.brollRedoDraft?.feedback ?? "" },
                                    set: { model.brollRedoDraft?.feedback = $0 }))
                .font(.body).frame(height: 110).padding(6).gcInset()
                .focused($editing).disabled(model.brollBusy)
                .accessibilityLabel("Section correction").accessibilityIdentifier("broll-redo-feedback")
            Text("You can name a screencast file or a source time, such as Demo.mp4 at 02:15. This correction is used only for this redo.")
                .font(.callout).foregroundColor(GC.muted)
            Text("Replaces all generated clips owned by this section, including trimmed or moved fragments. Manual clips and other sections stay. Undo restores the whole previous result.")
                .font(.callout).foregroundColor(GC.text2)
            ErrorNotice(inSheet: true)
            HStack(spacing: 10) {
                Button("Cancel") { model.brollRedoDraft = nil }.keyboardShortcut(.cancelAction)
                Spacer()
                Button("Rerun without feedback") { model.submitBrollRedo(withFeedback: false) }
                    .disabled(!canSubmit)
                Button("Redo section") { model.submitBrollRedo(withFeedback: true) }
                    .keyboardShortcut(.return, modifiers: .command)
                    .disabled(!canSubmit || (model.brollRedoDraft?.feedback.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ?? true))
            }
        }.padding(20).frame(width: 520).foregroundColor(GC.text).background(GC.sideBg)
            .interactiveDismissDisabled(model.brollBusy)
            .onAppear { editing = true }
    }
}
