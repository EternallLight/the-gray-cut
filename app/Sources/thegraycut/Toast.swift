import AppKit
import SwiftUI

struct ToastHost: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        ZStack {
            if let toast = model.toast {
                ToastView(toast: toast, undo: { model.toast = nil; model.undo() }, dismiss: { model.toast = nil })
                    .transition(.opacity.combined(with: .offset(y: 6)))
                    .task(id: toast.id) {
                        announce([toast.title, toast.detail].compactMap { $0 }.joined(separator: ". "), urgent: toast.kind == .error)
                        guard !toast.sticky, (try? await Task.sleep(nanoseconds: toast.kind == .error ? 6_000_000_000 : 4_000_000_000)) != nil else { return }
                        if model.toast?.id == toast.id { model.toast = nil }
                    }
            }
        }
        .animation(.easeOut(duration: 0.18), value: model.toast?.id)
        .padding(.bottom, 18)
    }
}

extension AppModel {
    func reportJobFailure(_ text: String) {
        errorMessage = text
        toast?.sticky = true
    }
}

func announce(_ text: String, urgent: Bool) {
    NSAccessibility.post(element: NSApp as Any, notification: .announcementRequested, userInfo: [
        .announcement: text,
        .priority: (urgent ? NSAccessibilityPriorityLevel.high : .medium).rawValue,
    ])
}

private struct ToastView: View {
    let toast: Toast
    let undo: () -> Void
    let dismiss: () -> Void

    var body: some View {
        HStack(spacing: 10) {
            Image(systemName: toast.kind == .error ? "exclamationmark.circle.fill" : "checkmark.circle.fill")
                .font(.system(size: 16))
                .foregroundColor(toast.kind == .error ? Color(red: 1, green: 0.41, blue: 0.38) : GC.coverage)
            VStack(alignment: .leading, spacing: 1) {
                Text(toast.title).fontWeight(.semibold).foregroundColor(Color(red: 0.95, green: 0.95, blue: 0.96))
                if let detail = toast.detail {
                    Text(detail).font(.system(size: 12)).foregroundColor(Color(red: 0.73, green: 0.73, blue: 0.75))
                }
            }
            .fixedSize(horizontal: false, vertical: true)
            .frame(minWidth: 262, alignment: .leading)
            if toast.offersUndo {
                Button(action: undo) {
                    Text("Undo").font(.system(size: 12, weight: .medium)).foregroundColor(.white)
                        .padding(.horizontal, 10).frame(height: 24)
                        .background(RoundedRectangle(cornerRadius: 6).fill(Color.white.opacity(0.12)))
                }
                .buttonStyle(.plain)
            }
            Button(action: dismiss) {
                Image(systemName: "xmark").font(.system(size: 9, weight: .bold))
                    .foregroundColor(Color(red: 0.63, green: 0.63, blue: 0.65))
                    .frame(width: 22, height: 24).contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Dismiss")
        }
        .font(.system(size: 12.5))
        .padding(.vertical, 9).padding(.leading, 12).padding(.trailing, 8)
        .background(RoundedRectangle(cornerRadius: 10).fill(GC.toastBg))
        .overlay(RoundedRectangle(cornerRadius: 10).strokeBorder(Color.white.opacity(0.1), lineWidth: 0.5))
        .shadow(color: .black.opacity(0.45), radius: 17, y: 12)
        .frame(maxWidth: 560)
        .accessibilityElement(children: .contain)
    }
}
