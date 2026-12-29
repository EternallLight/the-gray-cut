import AppKit
import CoreImage
import SwiftUI
import UniformTypeIdentifiers

struct GreenScreenPane: View {
    @ObservedObject private var settings = AppSettings.shared
    @EnvironmentObject private var model: AppModel
    @State private var failure: String?

    var body: some View {
        SettingsHeader(title: "Green screen", lede: "Choose a background in each project to apply the look to its talking head.")
        VStack(spacing: 0) {
            GCFormRow(label: "LUT file", detail: settings.greenScreen.lut.map(name)) {
                Button("Choose…") { chooseLUT() }
                if settings.greenScreen.lut != nil {
                    Button("Clear") { settings.greenScreen.lut = nil }
                }
            }
            number("LUT intensity (%)", \.intensity, in: 0...200)
            GCFormRow(label: "Key colour", detail: String(format: "#%06X", settings.greenScreen.key)) {
                ColorPicker("Key colour", selection: Binding(get: {
                    Color(cgColor: captionColor(String(format: "#%06X", settings.greenScreen.key)))
                }, set: { colour in
                    guard let hex = captionHex(colour.cgColor ?? NSColor(colour).cgColor),
                          let rgb = Int(hex.dropFirst(), radix: 16) else { return }
                    settings.greenScreen.key = rgb
                }), supportsOpacity: false)
                .labelsHidden()
            }
            number("Left crop (%)", \.left, in: 0...100)
            number("Right crop (%)", \.right, in: 0...100)
            number("Background blur (px at 4K)", \.blur, in: 0...3840)
            GCFormRow(label: "Backgrounds", divider: !settings.greenScreen.backgrounds.isEmpty) {
                Button("Add pictures…") { addPictures() }
            }
            ForEach(settings.greenScreen.backgrounds, id: \.self) { path in
                GCFormRow(label: name(path), divider: path != settings.greenScreen.backgrounds.last) {
                    Button("Remove") {
                        if model.greenScreenBackground == path {
                            do { try model.setGreenScreenBackground(nil) }
                            catch { failure = error.localizedDescription; return }
                        }
                        settings.greenScreen.backgrounds.removeAll { $0 == path }
                    }
                    .accessibilityLabel("Remove \(name(path))")
                }
            }
        }
        .gcGroup()
        .disabled(model.isExporting || model.switchingSequence)
        .onChange(of: model.currentGreenScreen) { _ in model.refreshGreenScreen() }
        if let lut = settings.greenScreen.lut, !FileManager.default.fileExists(atPath: lut) {
            GCNotice("LUT file not found: \(name(lut)) is missing, so no LUT is applied.", tone: .attention)
        }
        if let failure { GCNotice(failure) }
        GCFormRow(label: "Premiere finishing kit", detail: "Path to a finishing-kit JSON file. Leave empty for none.", divider: false) {
            TextField("Premiere finishing kit", text: $settings.finishingKit)
                .frame(width: 260)
        }
        .gcGroup()
    }

    private func number(_ label: String, _ field: WritableKeyPath<GreenScreenSettings, Double>,
                        in range: ClosedRange<Double>) -> some View {
        let value = Binding(get: { settings.greenScreen[keyPath: field] }, set: { value in
            guard value.isFinite else { return }
            settings.greenScreen[keyPath: field] = min(range.upperBound, max(range.lowerBound, value))
        })
        return GCFormRow(label: label) {
            TextField(label, value: value, format: .number)
                .frame(width: 62)
            Stepper(label, value: value, in: range).labelsHidden()
        }
    }

    private func name(_ path: String) -> String { URL(fileURLWithPath: path).lastPathComponent }

    private func chooseLUT() {
        let panel = NSOpenPanel()
        if let cube = UTType(filenameExtension: "cube") { panel.allowedContentTypes = [cube] }
        guard panel.runModal() == .OK, let url = panel.url else { return }
        do {
            _ = try CubeLUT(url: url)
            settings.greenScreen.lut = url.path
            failure = nil
        } catch { failure = error.localizedDescription }
    }

    private func addPictures() {
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.png, .jpeg]
        panel.allowsMultipleSelection = true
        guard panel.runModal() == .OK else { return }
        var backgrounds = settings.greenScreen.backgrounds
        failure = nil
        for url in panel.urls where !backgrounds.contains(url.path) {
            if CIImage(contentsOf: url) != nil { backgrounds.append(url.path) }
            else { failure = "Could not read \(url.lastPathComponent)." }
        }
        settings.greenScreen.backgrounds = backgrounds
    }
}

struct ProjectGreenScreenPicker: View {
    @ObservedObject private var settings = AppSettings.shared
    @EnvironmentObject private var model: AppModel
    @State private var failure: String?

    var body: some View {
        GCFormRow(label: "Green screen", divider: false) {
            Picker("Green screen", selection: Binding(get: { model.greenScreenBackground }, set: { path in
                do { try model.setGreenScreenBackground(path); failure = nil }
                catch { failure = error.localizedDescription }
            })) {
                Text("Off").tag(nil as String?)
                if let path = model.greenScreenBackground, !settings.greenScreen.backgrounds.contains(path) {
                    Text(URL(fileURLWithPath: path).lastPathComponent).tag(Optional(path))
                }
                ForEach(settings.greenScreen.backgrounds, id: \.self) { path in
                    Text(URL(fileURLWithPath: path).lastPathComponent).tag(Optional(path))
                }
            }
            .labelsHidden()
            .frame(maxWidth: 220)
            .disabled(model.isExporting || model.switchingSequence)
        }
        .gcGroup()
        if let path = model.greenScreenBackground, !FileManager.default.fileExists(atPath: path) {
            GCNotice("Background not found: \(URL(fileURLWithPath: path).lastPathComponent) is missing, so the green screen is off.", tone: .attention)
        }
        if let failure { GCNotice(failure) }
    }
}
