import AppKit
import SwiftUI

struct FakeMac {
    let home: URL
    let defaults: UserDefaults
    var engine: [String] {
        (EngineClient.bundledPython().map { [$0] } ?? ["uv", "run", "python"]) + [URL(fileURLWithPath: "tests/fake_mac.py").path, home.path]
    }

    init(_ home: URL) throws {
        self.home = home
        defaults = UserDefaults(suiteName: home.appendingPathComponent("settings").path)!
        try? FileManager.default.removeItem(at: home)
        try write("shell", #"printf "GRAYCUT_PATH=%s" "$PATH""#)
    }

    func write(_ path: String, _ script: String) throws {
        let file = home.appendingPathComponent(path)
        try FileManager.default.createDirectory(at: file.deletingLastPathComponent(), withIntermediateDirectories: true)
        try Data("#!/bin/sh\n\(script)\n".utf8).write(to: file)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: file.path)
    }

    func install(_ names: String...) throws { for name in names { try write(".local/bin/\(name)", "exit 0") } }

    func installClaude(signedIn: Bool) throws {
        let account = signedIn ? #"echo '{ "loggedIn": true, "email": "person@example.com" }'"# : #"echo '{ "loggedIn": false }'; exit 1"#
        try write(".local/bin/claude", "[ \"$1\" = --version ] && echo '2.1.358 (Claude Code)' && exit\n\(account)")
    }

    func installModel() throws {
        let model = "hf/hub/models--mlx-community--whisper-large-v3-turbo"
        for name in ["config.json", "weights.safetensors"] { try write("\(model)/snapshots/fake/\(name)", "") }
        let refs = home.appendingPathComponent("\(model)/refs")
        try FileManager.default.createDirectory(at: refs, withIntermediateDirectories: true)
        try Data("fake".utf8).write(to: refs.appendingPathComponent("main"))
    }

    @MainActor func checklist() -> SetupChecklist {
        SetupChecklist(settings: AppSettings(defaults: defaults), defaults: defaults) { try $0.start(command: engine) }
    }
}

@MainActor
func runSetupChecklistSelfCheck(_ output: String) async -> Bool {
    let folder = URL(fileURLWithPath: output)
    func expect(_ ok: Bool, _ message: String) throws { guard ok else { throw AppError(message) } }

    func finish(_ checklist: SetupChecklist) async throws {
        repeat { try await Task.sleep(nanoseconds: 200_000_000) } while checklist.checking
    }

    func show(_ checklist: SetupChecklist, _ name: String) throws -> InspectorHost {
        var hosts: [InspectorHost] = []
        for (look, appearance) in [("dark", NSAppearance.Name.darkAqua), ("light", .aqua)] {
            let view = SetupChecklistView(checklist: checklist, done: {})
            let host = InspectorHost(view, size: NSHostingController(rootView: view).view.fittingSize, appearance: NSAppearance(named: appearance))
            try host.snapshot(folder.appendingPathComponent("\(name)-\(look).png"))
            hosts.append(host)
        }
        hosts[0].close()
        return hosts[1]
    }

    do {
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        try expect(EngineClient.processEnvironment()["PATH"]?.hasPrefix("\(NSHomeDirectory())/.local/bin:/opt/homebrew/bin:") == true,
                   "An app started from the Dock does not look where the commands put the tools")

        let empty = try FakeMac(folder.appendingPathComponent("empty-mac"))
        let first = empty.checklist()
        try expect(await first.needsAttentionOnStart(), "An empty Mac did not open the checklist")
        try expect(first.failure == nil, "The check failed on an empty Mac: \(first.failure ?? "")")
        let host = try show(first, "1-empty")
        try expect(host.mentions("ffmpeg and ffprobe are missing") && host.mentions("micromamba create") && !host.mentions("Homebrew")
                   && host.mentions("https://claude.ai/install.sh | bash") && host.mentions("chatgpt.com/codex/install.sh") && host.mentions("about 1.6 GB"),
                   "An empty Mac does not say how to get every tool")
        try expect(await first.needsAttentionOnStart(), "A Mac without ffmpeg did not open the checklist on the next start")

        try expect(host.press("Copy") && NSPasteboard.general.string(forType: .string)?.hasSuffix("~/.local/share/ffmpeg/bin/ffprobe ~/.local/bin/") == true,
                   "Copy did not copy the ffmpeg command")

        try empty.install("ffmpeg", "ffprobe", "brew")
        try empty.installClaude(signedIn: true)
        try empty.installModel()
        try expect(host.press("Check again"), "Check again cannot be pressed")
        try await finish(first)
        host.settle()
        try expect(first.report?.complete == true && host.has("Everything is here") && !host.has("Copy"),
                   "Check again did not find the new tools without a restart")

        let half = try FakeMac(folder.appendingPathComponent("a user's half-ready Mac"))
        try half.install("ffmpeg", "brew")
        try half.installClaude(signedIn: false)
        let second = half.checklist()
        try expect(await second.needsAttentionOnStart(), "A half-ready Mac did not open the checklist")
        let halfHost = try show(second, "2-half-ready")
        try expect(halfHost.mentions("ffprobe is missing") && halfHost.mentions("HOMEBREW_NO_ASK=1") && halfHost.mentions("without Homebrew")
                   && halfHost.mentions(".local/bin/claude' auth login") && !halfHost.mentions("install.sh"),
                   "A half-ready Mac does not show only what is left")
        let signIn = second.report!.items(second.settings)[1].steps.last!.command!
        let terminal = try Process.run(URL(fileURLWithPath: "/bin/zsh"), arguments: ["-fc", "\(signIn) | grep -q loggedIn"])
        terminal.waitUntilExit()
        try expect(terminal.terminationStatus == 0, "Terminal cannot run: \(signIn)")

        try half.install("ffprobe")
        try expect(await second.needsAttentionOnStart(), "The first start with ffmpeg hid the missing AI tool")
        try expect(second.report?.info.tools.missing.isEmpty == true, "ffprobe was not found")
        _ = try show(second, "3-can-cut")
        try expect(!(await second.needsAttentionOnStart()), "The optional tools keep opening the checklist")

        let ready = try FakeMac(folder.appendingPathComponent("ready-mac"))
        try ready.install("ffmpeg", "ffprobe", "brew")
        try ready.installClaude(signedIn: true)
        try ready.installModel()
        let third = ready.checklist()
        try expect(!(await third.needsAttentionOnStart()), "A ready Mac opened the checklist")
        let readyHost = try show(third, "4-ready")
        try expect(readyHost.mentions("says you are signed in") && !readyHost.mentions("person@example.com"), "A ready Mac shows the wrong AI state")

        let broken = SetupChecklist(settings: third.settings, defaults: half.defaults) { _ in throw AppError("No engine here") }
        await broken.check()
        try expect(try show(broken, "5-failed").mentions("The check did not finish"), "A failed check is silent")

        third.settings.aiExecutable = "/gone/claude"
        await third.check()
        try expect(try show(third, "6-old-path").mentions("Clear Executable path"), "An old path in Settings gets install advice that cannot help")

        func launch(_ checklist: SetupChecklist) async throws -> AppDelegate {
            let delegate = AppDelegate()
            delegate.checklist = checklist
            delegate.applicationDidFinishLaunching(Notification(name: NSApplication.didFinishLaunchingNotification))
            try await finish(checklist)
            return delegate
        }
        for (mac, opens) in [(try FakeMac(folder.appendingPathComponent("new-mac")), true), (ready, false)] {
            let app = try await launch(mac.checklist())
            try expect(app.checklistWindow.isVisible == opens, "The first start \(opens ? "did not open" : "opened") the checklist")
            try expect(!opens || app.checklistWindow.screen?.visibleFrame.contains(app.checklistWindow.frame) == true, "The checklist does not fit the screen")
            if opens {
                app.newProjectPanel()
                let setup = InspectorHost(window: app.window)
                for _ in 0..<100 where !setup.has("Blank") { try await Task.sleep(nanoseconds: 50_000_000) }
                try expect(app.checklistWindow.isVisible && NSApp.modalWindow == nil && app.window.isVisible && setup.press("Blank")
                           && setup.has("Name") && setup.has("Create project  ⌘↩", enabled: true), "The checklist blocks the New Project window")
            }
            app.checklistWindow.close(); app.welcome.close(); app.window.orderOut(nil); app.model.teardown()
        }

        let delegate = AppDelegate()
        delegate.checklist = empty.checklist()
        let item = makeMainMenu(delegate: delegate).items.last?.submenu?.item(withTitle: "Setup Checklist")
        try expect(item?.target === delegate && item?.action == #selector(AppDelegate.showSetupChecklist), "Help has no Setup Checklist")
        delegate.showSetupChecklist()
        try expect(delegate.checklistWindow.isVisible, "Help did not open the checklist")
        try await finish(delegate.checklist)
        let size = delegate.checklistWindow.contentLayoutRect.size, wanted = delegate.checklistWindow.contentView!.fittingSize
        try expect(size == wanted, "The window is \(size), its content \(wanted)")
        let frame = delegate.checklistWindow.frame, screen = delegate.checklistWindow.screen!.visibleFrame
        try expect(abs(frame.midX - screen.midX) < 2 && screen.contains(frame), "The window is off centre: \(frame) on \(screen)")
        try expect(!delegate.checklistWindow.hidesOnDeactivate, "The checklist hides when the user goes to Terminal")
        delegate.checklistWindow.close()

        print("SETUP CHECKLIST OK, pictures in \(folder.path)")
        return true
    } catch {
        print("SETUP CHECKLIST FAILED: \(error)")
        return false
    }
}
