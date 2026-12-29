import SwiftUI

struct LiveGraphicsLayer: NSViewRepresentable {
    @ObservedObject var live: LiveGraphics

    func makeNSView(context: Context) -> LiveWebView { live.webView }

    func updateNSView(_ view: LiveWebView, context: Context) {
        view.alphaValue = live.showsLive ? 1 : 0
    }
}

struct LivePreviewBadge: View {
    @ObservedObject var live: LiveGraphics

    var body: some View {
        if let label = live.badge {
            Text(label)
                .font(.system(size: 11, weight: .semibold)).foregroundColor(.white).lineLimit(1)
                .padding(.vertical, 3).padding(.horizontal, 7)
                .background(RoundedRectangle(cornerRadius: 4).fill(Color.black.opacity(0.62)))
                .help(label)
        }
    }
}
