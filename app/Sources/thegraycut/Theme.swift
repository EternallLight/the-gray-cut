// Visual theme foundation — the SwiftUI translation of the mockup's CSS
// variables (The Gray Cat App.html). Every color is DYNAMIC: one NSColor
// dynamic provider per token re-resolves for the system light/dark appearance,
// so views just reference `GC.text` etc. and get the right value in both.
// Component styles (button/segmented/field) live here so all screens share one
// look. Restyle only — nothing here changes behavior.

import AppKit
import SwiftUI

// MARK: color tokens

enum GC {
    // dynamic (light, dark) — from the mockup's :root[data-theme] vars
    static let winBg        = dyn(hex(0xececec), hex(0x232325))
    static let surface      = dyn(hex(0xffffff), hex(0x2c2c2e))
    static let fieldInset   = dyn(hex(0xffffff), hex(0x1a1a1c))
    static let border       = dyn(black(0.12), white(0.10))
    static let borderStrong = dyn(black(0.22), white(0.22))
    static let text         = dyn(hex(0x1d1d1f), hex(0xf2f2f5))
    static let text2        = dyn(hex(0x4a4a4f), hex(0xc4c4c9))
    static let muted        = dyn(hex(0x76767b), hex(0x96969b))
    static let dim          = dyn(hex(0xa6a6ab), hex(0x6c6c71))
    static let btnBg        = dyn(hex(0xffffff), hex(0x48484a))
    static let btnBorder    = dyn(black(0.14), white(0.08))
    static let btnShadow    = dyn(black(0.12), black(0.50))
    static let segTrack     = track
    static let segActive    = btnBg
    static let track        = dyn(hex(0xe2e2e5), hex(0x3a3a3c))
    static let scroll       = dyn(hex(0xc4c4c8), hex(0x57575b))
    static let wave         = dyn(hex(0xb6b6ba), hex(0x6a6a6e))
    static let mainBg       = dyn(hex(0xffffff), hex(0x1f1f21))
    static let sideBg       = dyn(hex(0xf5f5f6), hex(0x252527))
    static let groupBg      = surface
    static let border2      = dyn(black(0.07), white(0.06))
    static let hoverRow     = dyn(black(0.045), white(0.055))
    static let toolbarBg    = dyn(hex(0xececee), hex(0x2b2b2d))
    static let lane         = dyn(hex(0xf0f0f2), hex(0x28282a))
    static let laneAlt      = dyn(hex(0xf6f6f7), hex(0x252527))
    static let accentText   = dyn(hex(0x9a5600), hex(0xf0a640))
    static let playerBg     = dyn(hex(0xe9e9ec), hex(0x121214))
    static let toastBg      = dyn(hex(0x2c2c2e), hex(0x3a3a3d))
    static let audioOffA    = dyn(hex(0xe8dac8), hex(0x483c2d))
    static let audioOffB    = dyn(hex(0xede6dd), hex(0x37312a))
    static let audioTile    = dyn(hex(0xdccab3), hex(0x5f503c))
    static let screencastText = dyn(hex(0x388a98), hex(0x68b8c6))

    // fixed (same in both appearances) — the design's chosen defaults
    static let accent     = Color(nsColor: nsAccent)   // amber #e0952b
    static let onAccent   = hexC(0x241604)
    static let selRow     = accent.opacity(0.16)
    static let ring       = accent.opacity(0.5)
    static let talkingHead = hexC(0x58b84b)
    static let screencast = hexC(0x3aa9bb)
    static let graphics   = hexC(0x8c76e2)
    static let intro      = hexC(0xc46bd0)
    static let audio      = hexC(0xc48a35)
    static let audioClip  = accent.opacity(0.65)
    static let graphicsTile = LinearGradient(colors: [hexC(0x55478c), hexC(0x1b1633)],
                                             startPoint: .topLeading, endPoint: .bottomTrailing)
    static let solo       = hexC(0xffd60a)
    static let onSolo     = hexC(0x2a2200)
    static let onWarn     = hexC(0x2a1800)
    static let playhead   = hexC(0xff3b30)
    static let coverage   = hexC(0x34c759)             // script coverage dot
    static let chipPurple = hexC(0x9a5cd0)
    static let chipOrange = hexC(0xe0852b)
    static let zoomDot    = hexC(0xb7a4f5)
    static let warn       = hexC(0xff9f0a)
    static let protect    = hexC(0x5e5ce6)
    static let danger     = dyn(hex(0xd70015), hex(0xff453a))
}

func segFill(_ seg: Segment) -> Color {
    seg.isExternal ? GC.intro : clipColor(seg.confidence)
}

func clipColor(_ confidence: Double) -> Color {
    let t = max(0, min(1, (confidence - 0.4) / 0.45))
    return hexLerp(0xa7d94f, 0x58b84b, t)
}

enum ClipType: String {
    case talkingHead, intro, graphics = "motion_graphics", screencast, video, audio

    init(mediaRole: String?) {
        self = mediaRole.flatMap(ClipType.init(rawValue:)) ?? .talkingHead
    }

    init(_ clip: TrackClip, segment: Segment?, mediaRole: String?) {
        switch (clip.kind, clip.originKind) {
        case ("audio", _): self = .audio
        case (_, "segment"): self = segment?.isExternal == true ? .intro : .talkingHead
        case (_, "overlay"): self = clip.policy == "motion_graphics" ? .graphics : .screencast
        default: self.init(mediaRole: mediaRole ?? clip.policy)
        }
    }

    var color: Color {
        switch self {
        case .talkingHead: GC.talkingHead
        case .intro: GC.intro
        case .graphics: GC.graphics
        case .screencast, .video: GC.screencast
        case .audio: GC.audio
        }
    }
}

// MARK: button style — regular / sm / primary / icon

struct GCButtonStyle: ButtonStyle {
    enum Variant { case regular, sm, primary, icon }
    var variant: Variant = .regular

    func makeBody(configuration: Configuration) -> some View {
        StyleBody(configuration: configuration, variant: variant)
    }

    struct StyleBody: View {
        let configuration: Configuration
        let variant: Variant
        @Environment(\.isEnabled) private var isEnabled

        var body: some View {
            let primary = variant == .primary
            let sm = variant == .sm
            let radius: CGFloat = sm ? 6 : 7
            configuration.label
                .font(.system(size: sm ? 13 : 14))
                .foregroundColor(primary ? GC.onAccent : GC.text)
                .padding(.vertical, sm ? 5 : 6)
                .padding(.horizontal, variant == .icon ? 9 : (sm ? 12 : 15))
                .background(RoundedRectangle(cornerRadius: radius)
                    .fill(primary ? GC.accent : GC.btnBg))
                .overlay(RoundedRectangle(cornerRadius: radius)
                    .strokeBorder(primary ? Color.clear : GC.btnBorder, lineWidth: 0.5))
                .shadow(color: primary ? .black.opacity(0.18) : GC.btnShadow, radius: 0.75, y: 0.5)
                .opacity(isEnabled ? (configuration.isPressed ? 0.7 : 1) : 0.45)
                .contentShape(Rectangle())
        }
    }
}

// MARK: segmented control — capsule-less macOS style (foundation for B/C)

struct GCSegmented<T: Hashable>: View {
    let options: [(value: T, label: String)]
    @Binding var selection: T

    var body: some View {
        HStack(spacing: 2) {
            ForEach(options, id: \.value) { opt in
                let on = selection == opt.value
                Button {
                    selection = opt.value
                } label: {
                    Text(opt.label)
                        .font(.system(size: 14, weight: on ? .medium : .regular))
                        .foregroundColor(GC.text)
                        .padding(.vertical, 4).padding(.horizontal, 14)
                        .background(RoundedRectangle(cornerRadius: 6)
                            .fill(on ? GC.segActive : Color.clear)
                            .shadow(color: .black.opacity(on ? 0.18 : 0), radius: 1, y: 0.5))
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel(opt.label)
                .accessibilityAddTraits(on ? .isSelected : [])
            }
        }
        .padding(2)
        .background(RoundedRectangle(cornerRadius: 8).fill(GC.segTrack))
    }
}

// MARK: field — inset box style for text fields (foundation for B/C)

struct GCFieldStyle: TextFieldStyle {
    func _body(configuration: TextField<Self._Label>) -> some View {
        configuration
            .textFieldStyle(.plain)
            .font(.system(size: 15))
            .foregroundColor(GC.text)
            .gcInset(padded: true)
    }
}

extension View {
    // fieldInset fill + hairline border; `padded` adds the field's 11×14 inset so
    // display-only content (e.g. the Import script line) matches an editable field.
    func gcInset(radius: CGFloat = 8, padded: Bool = false) -> some View {
        self
            .padding(.vertical, padded ? 11 : 0)
            .padding(.horizontal, padded ? 14 : 0)
            .background(RoundedRectangle(cornerRadius: radius).fill(GC.fieldInset))
            .overlay(RoundedRectangle(cornerRadius: radius).strokeBorder(GC.border, lineWidth: 0.5))
    }
}

extension View {
    func gcGroup() -> some View {
        self
            .background(RoundedRectangle(cornerRadius: 10).fill(GC.groupBg))
            .clipShape(RoundedRectangle(cornerRadius: 10))
            .overlay(RoundedRectangle(cornerRadius: 10).strokeBorder(GC.border2, lineWidth: 0.5))
    }

    func gcRowDivider(_ visible: Bool = true) -> some View {
        overlay(alignment: .top) { if visible { Rectangle().fill(GC.border2).frame(height: 0.5) } }
    }
}

func noticeParts(_ text: String) -> (title: String, help: String) {
    guard let cut = text.range(of: "[.:] |[.:]?\\s*(\\n|$)", options: .regularExpression) else { return (text, "") }
    var title = String(text[..<cut.lowerBound])
    // File names and names like macOS must keep their exact spelling.
    if !title.prefix(while: { $0 != " " }).contains(where: { $0 == "." || $0.isUppercase }) { title = title.prefix(1).uppercased() + title.dropFirst() }
    return (title, text[cut.upperBound...].trimmingCharacters(in: .whitespacesAndNewlines))
}

struct GCNotice<Action: View>: View {
    private let text: String
    private let tint: Color
    private let compact: Bool
    private let dismiss: (() -> Void)?
    private let action: Action

    init(_ text: String, tone: KeyStatusTone = .problem, compact: Bool = false, dismiss: (() -> Void)? = nil,
         @ViewBuilder action: () -> Action = { EmptyView() }) {
        self.text = text
        self.tint = tone == .problem ? GC.danger : GC.warn
        self.compact = compact
        self.dismiss = dismiss
        self.action = action()
    }

    var body: some View {
        let parts = noticeParts(text)
        HStack(spacing: 10) {
            HStack(alignment: .firstTextBaseline, spacing: compact ? 6 : 10) {
                Image(systemName: "exclamationmark.triangle.fill").foregroundColor(tint)
                VStack(alignment: .leading, spacing: 3) {
                    Text(parts.title).fontWeight(.medium).foregroundColor(GC.text)
                    if !parts.help.isEmpty {
                        Text(parts.help).font(.system(size: compact ? 11 : 12)).foregroundColor(GC.text2)
                    }
                    if compact { action }
                }
                .lineLimit(6).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            if !compact { action }
            if let dismiss {
                Button(action: dismiss) { Image(systemName: "xmark").font(.system(size: 11)).foregroundColor(GC.muted) }
                    .buttonStyle(.plain).accessibilityLabel("Dismiss")
            }
        }
        .font(.system(size: compact ? 11.5 : 13))
        .padding(compact ? 8 : 12)
        .background(RoundedRectangle(cornerRadius: compact ? 7 : 10).fill(tint.opacity(0.1)))
        .overlay(RoundedRectangle(cornerRadius: compact ? 7 : 10).strokeBorder(tint.opacity(0.35), lineWidth: 0.5))
        .help(text)
    }
}

struct GCToolbar<Trailing: View>: View {
    let title: String
    let subtitle: String
    @ViewBuilder let trailing: Trailing

    var body: some View {
        HStack(spacing: 12) {
            HStack(spacing: 10) {
                AppIcon().frame(width: 28, height: 28)
                VStack(alignment: .leading, spacing: 1) {
                    Text(title).font(.system(size: 13.5, weight: .semibold)).foregroundColor(GC.text)
                        .lineLimit(1)
                    Text(subtitle).font(.system(size: 11.5).monospacedDigit()).foregroundColor(GC.muted).lineLimit(1)
                }
            }
            Spacer(minLength: 12)
            HStack(spacing: 8) { trailing }
        }
        .padding(.leading, 92).padding(.trailing, 12)
        .frame(height: 52)
        .background(WindowDragArea())
        .background(GC.toolbarBg)
        .overlay(alignment: .bottom) { Rectangle().fill(GC.border).frame(height: 0.5) }
    }
}

private struct WindowDragArea: NSViewRepresentable {
    final class DragView: NSView {
        override func mouseDown(with event: NSEvent) {
            guard event.clickCount == 2 else { window?.performDrag(with: event); return }
            switch UserDefaults.standard.string(forKey: "AppleActionOnDoubleClick") {
            case "Minimize": window?.performMiniaturize(nil)
            case "None": break
            default: window?.performZoom(nil)
            }
        }
    }

    func makeNSView(context: Context) -> NSView { DragView() }
    func updateNSView(_ view: NSView, context: Context) {}
}

// SwiftUI split views otherwise stretch under the title bar and cover GCToolbar.
final class TitlebarHostingView<Content: View>: NSHostingView<Content> {
    override var safeAreaInsets: NSEdgeInsets { NSEdgeInsetsZero }
    override var safeAreaRect: NSRect { bounds }
}

struct AppIcon: View {
    var body: some View {
        if let url = Bundle.module.url(forResource: "icon", withExtension: "png"),
           let logo = NSImage(contentsOf: url) {
            Image(nsImage: logo).resizable().interpolation(.high)
        } else {
            RoundedRectangle(cornerRadius: 7).fill(GC.track)
        }
    }
}

struct GCIconButton: View {
    let symbol: String
    let help: String
    var active = false
    let action: () -> Void
    @Environment(\.isEnabled) private var isEnabled

    var body: some View {
        Button(action: action) {
            Image(systemName: symbol).font(.system(size: 15)).foregroundColor(isEnabled ? GC.text2 : GC.dim)
                .frame(width: 32, height: 28)
                .background(RoundedRectangle(cornerRadius: 7).fill(active ? GC.track : Color.clear))
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .help(help)
        .accessibilityLabel(help)
    }
}

struct GCSwitch: View {
    @Binding var isOn: Bool
    let label: String
    var size: ControlSize = .small
    var body: some View {
        Toggle(label, isOn: $isOn).toggleStyle(.switch).labelsHidden().tint(GC.accent)
            .controlSize(size)
            .accessibilityLabel(label)
    }
}

// MARK: color helpers

private let nsAccent = hex(0xe0952b)

private func hex(_ v: Int) -> NSColor {
    NSColor(srgbRed: Double((v >> 16) & 0xff) / 255,
            green: Double((v >> 8) & 0xff) / 255,
            blue: Double(v & 0xff) / 255, alpha: 1)
}
private func hexC(_ v: Int) -> Color { Color(nsColor: hex(v)) }
private func black(_ a: Double) -> NSColor { NSColor(white: 0, alpha: a) }
private func white(_ a: Double) -> NSColor { NSColor(white: 1, alpha: a) }

private func dyn(_ light: NSColor, _ dark: NSColor) -> Color {
    Color(nsColor: NSColor(name: nil) { appearance in
        appearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua ? dark : light
    })
}

private func hexLerp(_ a: Int, _ b: Int, _ t: Double) -> Color {
    func ch(_ v: Int, _ shift: Int) -> Double { Double((v >> shift) & 0xff) }
    return Color(nsColor: NSColor(
        srgbRed: (ch(a, 16) + (ch(b, 16) - ch(a, 16)) * t) / 255,
        green: (ch(a, 8) + (ch(b, 8) - ch(a, 8)) * t) / 255,
        blue: (ch(a, 0) + (ch(b, 0) - ch(a, 0)) * t) / 255, alpha: 1))
}
