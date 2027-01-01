import Foundation
import WebKit

final class LivePictureGate: @unchecked Sendable {
    private let lock = NSLock()
    private var hidden: String?

    func hides(_ id: String) -> Bool { lock.withLock { hidden == id } }
    func set(_ id: String?) { lock.withLock { hidden = id } }
}

struct GraphicsScene: Decodable, Equatable {
    let id: String
    let file: String?
    let preview: String
    let label: String
    let usesWebgl: Bool
    var section = ""
    var name = ""
    var startS = 0.0
    var endS = 0.0
    var source = "present"
    var media = "none"
    var blocked: String?
    var overlay = false
    var hint = false
}

struct GraphicsProblem: Decodable, Equatable {
    let kind: String
    let message: String
    let blocking: Bool
    var id: String? = nil
}

struct GraphicsState: Decodable, Equatable {
    let slug: String?
    let published: String?
    let problems: [GraphicsProblem]
    let scenes: [GraphicsScene]
    var jobs: [String: String] = [:]
    var looks: [String]? = nil
    var look: String? = nil
}

enum LiveVerdict: Equatable {
    case none
    case off(String)
    case live(clipID: String, sceneID: String, preview: String, frame: Int)
}

func liveFrame(sourceInS: Double, clipStartS: Double, speed: Double, playheadS: Double, fps: Int) -> Int {
    Int(exactly: ((sourceInS + (playheadS - clipStartS) * speed) * Double(fps)).rounded()) ?? -1
}

func liveVerdict(_ timeline: Timeline?, playheadS: Double, state: GraphicsState?, fps: Int = 60, mainSequence: Bool = true) -> LiveVerdict {
    guard let timeline, let layout = timeline.trackLayout else { return .none }
    let rate = Double(max(timeline.timebase, 1))
    let order = Dictionary(layout.tracks.enumerated().map { ($1.id, $0) }, uniquingKeysWith: { a, _ in a })
    let videoTracks = Dictionary(layout.tracks.filter { $0.kind == "video" }.map { ($0.id, $0) }, uniquingKeysWith: { a, _ in a })
    func covers(_ clip: TrackClip) -> Bool {
        Double(clip.startFrame)/rate <= playheadS && playheadS < Double(clip.startFrame+clip.durationFrames)/rate
    }
    func shown(_ clip: TrackClip) -> Bool { videoTracks[clip.trackId]?.visible == true && clip.visible && !clip.suppressed }
    func top(_ clips: [TrackClip]) -> TrackClip? { clips.max(by: { order[$0.trackId, default: 0] < order[$1.trackId, default: 0] }) }
    let candidates = layout.clips.filter { $0.kind == "video" && $0.policy == "motion_graphics" && videoTracks[$0.trackId] != nil && covers($0) }
    guard let state else { return .none }
    let oldManifest = state.problems.first(where: { $0.kind == "old-manifest" }).map { LiveVerdict.off("Live preview off: \($0.message)") }
    func drawnOver(_ scene: GraphicsScene, fromMs: Double, toMs: Double) -> LiveVerdict? {
        if timeline.captions?.cues.contains(where: { Double($0.startMs) < toMs && fromMs < Double($0.endMs) && !$0.words.isEmpty }) == true {
            return .off("Live preview off: captions are drawn over this scene")
        }
        return scene.usesWebgl ? .off(liveWebGLText) : nil
    }
    guard let clip = top(candidates.filter(shown)) ?? top(candidates) else {
        guard mainSequence, let scene = state.scenes.first(where: { $0.label == "Missing" && $0.startS <= playheadS && playheadS < $0.endS }) else { return .none }
        return oldManifest ?? drawnOver(scene, fromMs: scene.startS * 1000, toMs: scene.endS * 1000)
            ?? .live(clipID: "standin:\(scene.id)", sceneID: scene.id, preview: scene.preview,
                     frame: liveFrame(sourceInS: 0, clipStartS: scene.startS, speed: 1, playheadS: playheadS, fps: fps))
    }
    guard let published = state.published, let asset = timeline.assets[clip.assetId] else { return .none }
    let file = URL(fileURLWithPath: asset.path).resolvingSymlinksInPath()
    guard file.deletingLastPathComponent().path == URL(fileURLWithPath: published).resolvingSymlinksInPath().path,
          let scene = state.scenes.first(where: { $0.file == file.lastPathComponent }), scene.label == "Changed" else { return .none }
    if let oldManifest { return oldManifest }
    let level = order[clip.trackId, default: 0]
    if !shown(clip) { return .off("Live preview off: the clip is hidden") }
    if clip.opacity < 1 || (clip.videoFadeInFrames ?? 0) > 0 || (clip.videoFadeOutFrames ?? 0) > 0 || clip.keyframePlan?.opacity != nil {
        return .off("Live preview off: the clip has opacity or a fade")
    }
    if (clip.motion != nil && clip.motion != ClipMotion()) || clip.keyframePlan?.scale != nil || clip.keyframePlan?.position != nil {
        return .off(liveMovedText)
    }
    if clip.effectPlan.map({ $0.zooms.contains { $0.status == "applied" } || !$0.highlights.isEmpty }) == true
        || clip.effects?.contains(where: \.enabled) == true {
        return .off("Live preview off: the clip has a zoom or highlight")
    }
    if layout.clips.contains(where: { other in
        other.kind == "video" && shown(other) && order[other.trackId, default: 0] > level
            && (other.opacity > 0 || other.keyframePlan?.opacity != nil) && covers(other)
    }) {
        return .off("Live preview off: a clip on a track above covers it")
    }
    if let off = drawnOver(scene, fromMs: Double(clip.startFrame) * 1000 / rate, toMs: Double(clip.startFrame + clip.durationFrames) * 1000 / rate) {
        return off
    }
    return .live(clipID: clip.id, sceneID: scene.id, preview: scene.preview,
                 frame: liveFrame(sourceInS: clip.sourceIn.seconds, clipStartS: Double(clip.startFrame)/rate,
                                  speed: clip.speed, playheadS: playheadS, fps: fps))
}

let liveWebGLText = "Live preview off: this scene uses WebGL"
let liveMovedText = "Live preview off: the clip is moved, scaled or keyframed"

func liveMessageAllowed(protocol scheme: String, host: String, port: Int, isMainFrame: Bool, serverPort: Int?) -> Bool {
    scheme == "http" && host == "127.0.0.1" && port == serverPort && isMainFrame
}

enum LiveMessage: Equatable {
    case ready(generation: Int, durationInFrames: Int, fps: Int, usesWebGL: Bool, slug: String, scene: String?)
    case painted(generation: Int, frame: Int, usesWebGL: Bool)
    case reloaded(generation: Int)
    case error(String)

    init?(_ body: Any) {
        guard let body = body as? [String: Any], let type = body["type"] as? String else { return nil }
        func int(_ key: String) -> Int? {
            guard let n = body[key] as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID() else { return nil }
            return n as? Int
        }
        func text(_ key: String) -> String? { (body[key] as? String).flatMap { $0.count <= 500 ? $0 : nil } }
        func flag(_ key: String) -> Bool? {
            guard let n = body[key] as? NSNumber, CFGetTypeID(n) == CFBooleanGetTypeID() else { return nil }
            return n.boolValue
        }
        switch type {
        case "ready":
            guard let generation = int("generation"), let duration = int("durationInFrames"), let fps = int("fps"),
                  let webgl = flag("usesWebGL"), let slug = text("slug"), duration > 0, (1...1000).contains(fps) else { return nil }
            self = .ready(generation: generation, durationInFrames: duration, fps: fps, usesWebGL: webgl, slug: slug,
                          scene: text("scene"))
        case "painted":
            guard let generation = int("generation"), let frame = int("frame") else { return nil }
            self = .painted(generation: generation, frame: frame, usesWebGL: flag("usesWebGL") ?? false)
        case "reloaded":
            guard let generation = int("generation") else { return nil }
            self = .reloaded(generation: generation)
        case "error":
            guard let message = text("message") else { return nil }
            self = .error(message)
        default: return nil
        }
    }
}

@MainActor
protocol LivePage: AnyObject {
    func load(_ url: URL)
    func seek(frame: Int, generation: Int)
}

final class LiveWebView: WKWebView, LivePage {
    var hosts: [String] = []
    private var rules: (port: Int, hosts: [String])?
    private var requested: URL?
    private static let oldRuleListsRemoved: Void = {
        guard let store = WKContentRuleListStore.default() else { return }
        store.getAvailableContentRuleListIdentifiers { ids in
            for id in ids ?? [] where id.hasPrefix("graycut-live-") { store.removeContentRuleList(forIdentifier: id) { _ in } }
        }
    }()

    override func hitTest(_ point: NSPoint) -> NSView? { nil }

    func load(_ url: URL) {
        requested = url
        guard url.scheme == "http", let port = url.port else {
            load(URLRequest(url: url))
            return
        }
        let wanted = (port, hosts)
        _ = Self.oldRuleListsRemoved
        Task { @MainActor in
            if rules.map({ $0.port != wanted.0 || $0.hosts != wanted.1 }) ?? true {
                let escape = { (text: String) in NSRegularExpression.escapedPattern(for: text) }
                let allowed = ["^http://127\\.0\\.0\\.1:\(wanted.0)/", "^ws://127\\.0\\.0\\.1:\(wanted.0)/"]
                    + wanted.1.map { "^https://\(escape($0))/" }
                let json = [["trigger": ["url-filter": ".*"], "action": ["type": "block"]]]
                    + allowed.map { ["trigger": ["url-filter": $0], "action": ["type": "ignore-previous-rules"]] }
                guard let data = try? JSONSerialization.data(withJSONObject: json),
                      let list = try? await WKContentRuleListStore.default().compileContentRuleList(
                        forIdentifier: "graycut-live", encodedContentRuleList: String(decoding: data, as: UTF8.self)) else { return }
                guard requested == url else { return }
                configuration.userContentController.removeAllContentRuleLists()
                configuration.userContentController.add(list)
                rules = wanted
            }
            if requested == url { load(URLRequest(url: url)) }
        }
    }

    func seek(frame: Int, generation: Int) {
        callAsyncJavaScript("await window.graycutPreview.seek(frame, generation)", arguments: ["frame": frame, "generation": generation],
                            in: nil, in: .page, completionHandler: nil)
    }
}

private final class LiveMessageRelay: NSObject, WKScriptMessageHandler {
    weak var live: LiveGraphics?

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        MainActor.assumeIsolated { live?.bridge(message) }
    }
}

@MainActor
final class LiveGraphics: NSObject, ObservableObject, WKNavigationDelegate, WKUIDelegate {
    @Published private(set) var state: GraphicsState? { didSet { model?.noteGraphicsDrafts(graphicsDraftPaths(state)) } }
    @Published private(set) var label: String?
    @Published private(set) var showsLive = false
    var badge: String? { label ?? (showsLive ? "Live preview" : nil) }
    let gate = LivePictureGate()
    lazy var webView: LiveWebView = makeWebView()
    lazy var page: LivePage = webView
    var readyTimeout = 10.0, seekTimeout = 0.5
    weak var model: AppModel?

    private struct Seek: Equatable { let clip: String; let frame: Int; let page: URL; let generation: Int }
    private struct PageInfo { var generation: Int; let durationInFrames: Int; let fps: Int }

    private var playheadS = 0.0
    private var server: (url: URL, hosts: [String])?
    private var starting = false, startBlocked = false
    private var loaded: URL?
    private var loadFailed = false
    private var crashed: (page: URL, dead: Bool)?
    private var broken = false
    private var info: PageInfo?
    private var pageOff: String?
    private var failure: String?
    private var target: String?
    private var inFlight: Seek?
    private var pending: Seek?
    private var shown: Seek?
    private var readyTimer: Task<Void, Never>?
    private var seekTimer: Task<Void, Never>?
    private var epoch = 0

    private func makeWebView() -> LiveWebView {
        let configuration = WKWebViewConfiguration()
        configuration.mediaTypesRequiringUserActionForPlayback = .all
        let relay = LiveMessageRelay()
        relay.live = self
        configuration.userContentController.add(relay, name: "graycut")
        let view = LiveWebView(frame: .zero, configuration: configuration)
        view.setValue(false, forKey: "drawsBackground")
        view.navigationDelegate = self
        view.uiDelegate = self
        return view
    }

    func tick(playheadS: Double) {
        self.playheadS = playheadS
        evaluate()
    }

    func adopt(state: GraphicsState?) {
        if self.state != state {
            self.state = state
            crashed = nil
        }
        startBlocked = false
        evaluate()
    }

    func previewNotice(_ params: [String: Any]) {
        guard params["url"] == nil || server != nil else { return }
        previewNotification(params)
    }

    func previewNotification(_ params: [String: Any]) {
        if params["stopped"] as? Bool == true {
            server = nil
            loaded = nil
            info = nil
            startBlocked = true
            failure = "Live preview failed: \(params["reason"] as? String ?? "the preview server stopped")"
            leave()
            evaluate()
        } else if let text = params["url"] as? String, let url = URL(string: text) {
            server = (url, params["hosts"] as? [String] ?? [])
            crashed = nil
            if loadFailed { loaded = nil }
            evaluate()
        }
    }

    func receive(_ body: [String: Any]) {
        guard let message = LiveMessage(body) else { return }
        switch message {
        case let .ready(generation, duration, fps, webgl, slug, scene):
            guard let loaded else { return }
            let wanted = URLComponents(url: loaded, resolvingAgainstBaseURL: false)?.queryItems?.first { $0.name == "scene" }?.value
            if let wanted, scene != wanted { return }
            readyTimer?.cancel()
            inFlight = nil
            broken = false
            if slug != state?.slug {
                pageOff = "Live preview failed: the preview page shows \(slug), not \(state?.slug ?? "")"
                info = nil
            } else if webgl {
                pageOff = liveWebGLText
                info = nil
            } else {
                pageOff = nil
                info = PageInfo(generation: generation, durationInFrames: duration, fps: fps)
            }
            failure = nil
            evaluate()
        case let .painted(generation, frame, webgl):
            guard let seek = inFlight, generation == info?.generation, seek.generation == generation, seek.frame == frame,
                  seek.page == loaded else { return }
            seekTimer?.cancel()
            inFlight = nil
            if webgl {
                pageOff = liveWebGLText
                info = nil
            } else if seek.clip == target {
                shown = seek
                failure = nil
                if !showsLive { showsLive = true }
                if !gate.hides(seek.clip) {
                    gate.set(seek.clip)
                    model?.repaintPausedFrame()
                }
            }
            evaluate()
        case let .reloaded(generation):
            leave()
            inFlight = nil
            broken = false
            info?.generation = generation
            evaluate()
        case let .error(text):
            failure = "Live preview failed: \(text)"
            broken = true
            seekTimer?.cancel()
            inFlight = nil
            leave()
            evaluate()
        }
    }

    func reset() {
        epoch += 1
        leave()
        readyTimer?.cancel()
        seekTimer?.cancel()
        if loaded != nil { page.load(URL(string: "about:blank")!) }
        server = nil
        state = nil
        starting = false
        startBlocked = false
        loaded = nil
        loadFailed = false
        crashed = nil
        info = nil
        pageOff = nil
        failure = nil
        inFlight = nil
        target = nil
        setLabel(nil)
    }

    func serverStopped() {
        server = nil
        loaded = nil
        info = nil
        leave()
        evaluate()
    }

    func evaluate() {
        var verdict = model?.graphicsBuilding == true ? .off("Live preview is off while scenes are built.")
            : liveVerdict(model?.timeline, playheadS: playheadS, state: state, fps: info?.fps ?? 60,
                          mainSequence: model?.activeSequenceID == MainSequence.id)
        if case let .live(clip, _, _, _) = verdict, model?.clipMotionPreview?.drafts(clip) == true { verdict = .off(liveMovedText) }
        switch verdict {
        case .none:
            target = nil
            crashed = nil
            leave()
            setLabel(nil)
        case let .off(text):
            target = nil
            crashed = nil
            leave()
            setLabel(text)
        case let .live(clip, _, preview, frame):
            if target != clip {
                crashed = nil
                leave()
            }
            target = clip
            goLive(clip: clip, preview: preview, frame: frame)
        }
    }

    private func goLive(clip: String, preview: String, frame: Int) {
        guard let server else {
            setLabel(failure)
            if !starting && !startBlocked { start() }
            return
        }
        guard let wanted = URL(string: server.url.absoluteString + "?" + preview) else { return }
        if let crashed, crashed.dead, crashed.page == wanted {
            leave()
            setLabel(failure)
            return
        }
        if loaded != wanted { load(wanted) }
        if let pageOff {
            leave()
            setLabel(pageOff)
            return
        }
        setLabel(failure)
        guard let info, !broken else { return }
        guard (0..<info.durationInFrames).contains(frame) else {
            leave()
            setLabel("Live preview off: the clip shows frames outside the scene")
            return
        }
        let seek = Seek(clip: clip, frame: frame, page: wanted, generation: info.generation)
        guard seek != shown, seek != inFlight else {
            pending = nil
            return
        }
        pending = seek
        send()
    }

    private func load(_ url: URL) {
        leave()
        loaded = url
        loadFailed = false
        broken = false
        info = nil
        pageOff = nil
        failure = nil
        inFlight = nil
        webViewHosts()
        page.load(url)
        readyTimer?.cancel()
        let timeout = readyTimeout, epoch = epoch
        readyTimer = Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(timeout * 1e9))
            guard let self, !Task.isCancelled, self.epoch == epoch, self.loaded == url, self.info == nil, self.pageOff == nil else { return }
            self.failure = "Live preview failed: the preview page did not get ready in \(Self.seconds(timeout))"
            self.evaluate()
        }
    }

    private func webViewHosts() {
        if let view = page as? LiveWebView { view.hosts = server?.hosts ?? [] }
    }

    private func send() {
        guard inFlight == nil, let seek = pending else { return }
        pending = nil
        inFlight = seek
        page.seek(frame: seek.frame, generation: seek.generation)
        seekTimer?.cancel()
        let timeout = seekTimeout
        seekTimer = Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(timeout * 1e9))
            guard let self, !Task.isCancelled, self.inFlight == seek else { return }
            self.inFlight = nil
            self.failure = "Live preview failed: the preview page did not answer a seek in \(Self.seconds(timeout))"
            self.leave()
            self.evaluate()
        }
    }

    private func start() {
        guard let engine = model?.engine else { return }
        starting = true
        let epoch = epoch
        Task { [weak self] in
            do {
                let data = try await engine.call("graphics.preview.start")
                guard let self, self.epoch == epoch else { return }
                self.starting = false
                self.previewNotification((try JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:])
            } catch {
                guard let self, self.epoch == epoch else { return }
                self.starting = false
                self.startBlocked = true
                self.failure = "Live preview failed: \((error as? RpcError)?.description ?? error.localizedDescription)"
                self.evaluate()
            }
        }
    }

    private func leave() {
        pending = nil
        shown = nil
        guard showsLive else { return }
        showsLive = false
        gate.set(nil)
        model?.repaintPausedFrame()
    }

    private func setLabel(_ text: String?) {
        if label != text { label = text }
    }

    private static func seconds(_ value: Double) -> String { "\(String(format: "%g", value)) s" }

    fileprivate func bridge(_ message: WKScriptMessage) {
        let origin = message.frameInfo.securityOrigin
        guard message.webView === webView,
              liveMessageAllowed(protocol: origin.protocol, host: origin.host, port: origin.port,
                                 isMainFrame: message.frameInfo.isMainFrame, serverPort: server?.url.port),
              let body = message.body as? [String: Any] else { return }
        receive(body)
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction, decisionHandler: @escaping @MainActor (WKNavigationActionPolicy) -> Void) {
        let url = action.request.url
        let allowed = url?.absoluteString == "about:blank"
            || (url?.scheme == "http" && url?.host == "127.0.0.1" && url?.port != nil && url?.port == server?.url.port)
        decisionHandler(allowed ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        loadFailed = true
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        guard let loaded else { return }
        if crashed?.page == loaded {
            crashed = (loaded, true)
            self.loaded = nil
        } else {
            crashed = (loaded, false)
            load(loaded)
        }
        failure = "Live preview failed: the preview page stopped"
        evaluate()
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for action: WKNavigationAction,
                 windowFeatures: WKWindowFeatures) -> WKWebView? { nil }
}
