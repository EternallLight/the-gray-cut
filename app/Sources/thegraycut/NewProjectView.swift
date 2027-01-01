import AppKit
import SwiftUI
import UniformTypeIdentifiers

struct NewProjectView: View {
    @EnvironmentObject var model: AppModel
    @State private var targeted: String?
    @State private var hovered: URL?
    @State private var compact = false
    @State private var templates: [ProjectTemplate] = []
    @State private var optionalHeight: CGFloat = 0
    @FocusState private var nameFocused: Bool
    init(dropTarget: String? = nil) {
        _targeted = State(initialValue: dropTarget)
    }
    private var media: NewProjectMedia { model.newProjectMedia }
    private var head: Bool { model.has("talking_head") }
    private var busy: Bool { model.inspectingNewProject || model.aiContextImporting || model.importingDictionary }
    private var ready: Bool { !busy && (!head || !media.allURLs.isEmpty && !needsModel) }
    private var needsModel: Bool { model.runGate == .needsModel }
    private var total: Double { media.allURLs.compactMap { model.newProjectInfo[$0]?.duration }.reduce(0, +) }
    private var scriptHeight: CGFloat { media.script == nil ? 117 : (media.pendingScripts.isEmpty ? 111 : 162) }
    private var introHeight: CGFloat { media.intro == nil ? 117 : 85 }

    var body: some View {
        VStack(spacing: 0) {
            GCToolbar(title: "New project", subtitle: "The Gray Cut") {
                if head {
                    Circle().fill(needsModel ? GC.warn : GC.coverage).frame(width: 7, height: 7)
                    Text(model.aiContextImporting ? "Importing references…" : model.importingDictionary ? "Importing dictionary…" : model.inspectingNewProject ? "Inspecting files…" : (media.allURLs.isEmpty ? "Drop everything at once — it gets sorted" : needsModel ? "Choose an AI model to run" : "Ready · \(media.allURLs.count) files"))
                        .font(.system(size: 12)).foregroundColor(GC.muted).lineLimit(1)
                    nameField
                }
                SettingsButton()
                if head {
                    GCIconButton(symbol: "questionmark.circle", help: "Setup help: dictionary, references, and transcription") { model.openHelp(.setup) }
                    createButton
                }
            }
            if let tutorial = templates.first { templateSwitch(tutorial) }
            if head, let duplicate = media.duplicate { duplicateBanner(duplicate) }
            ErrorNotice().padding(.horizontal, 18).padding(.top, 14)
            if head { bins } else {
                HStack(spacing: 12) { nameField; createButton }.frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .background(GC.mainBg).foregroundColor(GC.text)
        .buttonStyle(GCButtonStyle(variant: .sm))
        .onDrop(of: head ? [.fileURL] : [], isTargeted: nil) { providers in stage(providers, destination: nil); return true }
        .background { if head { shortcuts } }
        .onAppear { templates = ProjectTemplate.all() }
    }

    private func templateSwitch(_ tutorial: ProjectTemplate) -> some View {
        let picked = model.template ?? tutorial
        return VStack(spacing: 6) {
            GCSegmented(options: templates.map { ($0.url, $0.title) }, selection: Binding(
                get: { picked.url },
                set: { url in model.template = url == tutorial.url ? nil : templates.first { $0.url == url } }))
                .disabled(busy)
            Text(picked.description ?? "").font(.system(size: 12)).foregroundColor(GC.muted)
        }.padding(.top, 14)
    }

    private var nameField: some View {
        HStack(spacing: 6) {
            Text("Name").font(.system(size: 12)).foregroundColor(GC.muted)
            TextField("Untitled", text: $model.projectName).textFieldStyle(.plain).font(.system(size: 13))
                .focused($nameFocused)
        }.padding(.horizontal, 9).frame(width: compact ? 170 : 220, height: 26).background(GC.fieldInset).cornerRadius(6)
            .contentShape(Rectangle()).onTapGesture { nameFocused = true }
    }

    private var createButton: some View {
        Button("Create project  ⌘↩", action: create).buttonStyle(GCButtonStyle(variant: ready ? .primary : .regular)).disabled(!ready).keyboardShortcut(.return, modifiers: .command)
    }

    private var bins: some View {
        VStack(spacing: 0) {
            videoFolderRow
            GeometryReader { geometry in
                ScrollView {
                    VStack(spacing: 0) {
                        HStack(alignment: .top, spacing: 14) {
                            bin("Talking head", role: "talkingHead", key: "2", urls: media.talkingHead,
                                empty: "Drop talking-head clips", detail: "Numbered takes like 1.mp4 … 9.mp4 · sorted by number, otherwise by date")
                                .frame(width: (geometry.size.width - 50) * 1.1 / 2.1)
                            VStack(spacing: 14) {
                                bin("Script", role: "script", key: "1", urls: media.script.map { [$0] } ?? [],
                                    empty: "Drop a script", detail: "One Markdown file, .md")
                                    .frame(height: scriptHeight)
                                bin("Motion graphics", role: "motion_graphics", key: "5", urls: media.motionGraphics,
                                    empty: "Drop graphics files or a folder", detail: "Rendered video clips · added to the media bin")
                                    .frame(minHeight: 110)
                                bin("Screencasts", role: "screencast", key: "3", urls: media.screencasts,
                                    empty: "Drop screen recordings", detail: "Long narrated captures, usually 20 min or more · sorted by date")
                                    .frame(minHeight: 110)
                                bin("Intro", role: "intro", key: "4", urls: media.intro.map { [$0] } ?? [],
                                    empty: "Drop an intro", detail: "One short clip, around 7 seconds")
                                    .frame(height: introHeight)
                            }
                        }
                        .frame(height: max(scriptHeight + introHeight + 42 + 220, geometry.size.height - optionalHeight - 16))
                        .padding(.horizontal, 18).padding(.top, 16)
                        optionalInputs(width: geometry.size.width, compact: geometry.size.width < 1180)
                            .padding(.horizontal, 18).padding(.top, 12).padding(.bottom, 14)
                            .background(GeometryReader { strip in
                                Color.clear.onAppear { optionalHeight = strip.size.height }
                                    .onChange(of: strip.size.height) { optionalHeight = $0 }
                            })
                    }
                }
                .onAppear { compact = geometry.size.width < 1180 }
                .onChange(of: geometry.size.width) { compact = $0 < 1180 }
            }
            statusBar
        }
    }

    private var videoFolderRow: some View {
        HStack(spacing: 8) {
            Image(systemName: "folder").foregroundColor(GC.muted)
            Text("Video folder").font(.system(size: 13, weight: .semibold)).fixedSize()
            Text("Optional").font(.system(size: 11)).foregroundColor(GC.muted).padding(.horizontal, 6).background(GC.track).cornerRadius(4).fixedSize()
            if let folder = model.videoFolder {
                Text(folder.lastPathComponent).font(.system(size: 13, weight: .semibold)).lineLimit(1)
                if !compact {
                    Text((folder.deletingLastPathComponent().path as NSString).abbreviatingWithTildeInPath)
                        .foregroundColor(GC.dim).lineLimit(1).truncationMode(.middle)
                }
                Spacer(minLength: 8)
                Text(model.videoFolderNote).foregroundColor(GC.text2).lineLimit(1)
                Button("Change…") { model.chooseVideoFolder() }.disabled(busy).fixedSize()
                Button { model.linkVideoFolder(nil) } label: {
                    Image(systemName: "xmark").font(.system(size: 10, weight: .medium)).foregroundColor(GC.muted).frame(width: 20, height: 22).contentShape(Rectangle())
                }
                .buttonStyle(.plain).disabled(busy).accessibilityLabel("Remove video folder link")
            } else {
                Text("Link the video's folder to load its script.md and transcription-dictionary.txt.")
                    .foregroundColor(GC.muted).lineLimit(1).frame(maxWidth: .infinity, alignment: .leading)
                Button("Choose…") { model.chooseVideoFolder() }.disabled(busy).fixedSize()
            }
        }
        .font(.system(size: 11.5)).padding(.horizontal, 12).frame(height: 38)
        .background(GC.groupBg).cornerRadius(10)
        .overlay(RoundedRectangle(cornerRadius: 10).stroke(GC.border2, lineWidth: 0.5))
        .padding(.horizontal, 18).padding(.top, 14)
    }

    private func optionalInputs(width: CGFloat, compact: Bool) -> some View {
        HStack(alignment: .top, spacing: 14) {
            DictionaryCard(compact: compact)
                .frame(width: (width - 50) * 1.1 / 2.1)
            AIContextView(inCard: true, compact: compact).frame(maxWidth: .infinity)
        }.fixedSize(horizontal: false, vertical: true)
    }

    private func bin(_ title: String, role: String, key: String, urls: [URL], empty: String, detail: String) -> some View {
        VStack(spacing: 0) {
            HStack(spacing: 8) {
                Text(title).font(.system(size: 13, weight: .semibold))
                if !urls.isEmpty && role != "script" && role != "intro" {
                    Text("\(urls.count) · \(AppModel.clock(urls.compactMap { model.newProjectInfo[$0]?.duration }.reduce(0, +)))").foregroundColor(GC.muted)
                }
                Text("Optional").font(.system(size: 11)).foregroundColor(GC.muted).padding(.horizontal, 6).background(GC.track).cornerRadius(4)
                Spacer(minLength: 0)
                if targeted == role { Text("Drop to move \(model.setupDragURLs.count) clips here").foregroundColor(GC.accent) }
                else if !urls.isEmpty && (role == "talkingHead" || role == "screencast") { Text(role == "talkingHead" ? media.sortLabel : "By date modified").foregroundColor(GC.muted) }
                Text("⌥\(key)").foregroundColor(GC.dim).padding(.horizontal, 4).overlay(RoundedRectangle(cornerRadius: 4).stroke(GC.border, lineWidth: 0.5))
                Button { pick(role) } label: { Image(systemName: "plus") }.buttonStyle(.plain)
                    .disabled(model.inspectingNewProject || model.aiContextImporting)
            }.font(.system(size: 11.5)).padding(.horizontal, 12).frame(height: 38)
            Rectangle().fill(GC.border2).frame(height: 0.5)
            if urls.isEmpty {
                VStack(spacing: 4) {
                    Text(empty).font(.system(size: 13, weight: .medium)).foregroundColor(GC.text2)
                    Text(detail).font(.system(size: 12)).foregroundColor(GC.muted)
                }.frame(maxWidth: .infinity, maxHeight: .infinity).padding(12).overlay(RoundedRectangle(cornerRadius: 8).stroke(GC.border, style: StrokeStyle(lineWidth: 1.5, dash: [4, 3]))).padding(8)
            } else if role == "script" || role == "intro" {
                VStack(spacing: 0) { ForEach(urls, id: \.self) { row($0, role: role) } }.padding(4)
            } else {
                ScrollView {
                    LazyVStack(spacing: 0) {
                        ForEach(urls, id: \.self) { url in
                            row(url, role: role)
                            if targeted == role, role == "talkingHead", insertionAnchor == url { insertionHint }
                        }
                        if targeted == role, role == "talkingHead", !model.setupDragURLs.isEmpty, insertionAnchor == nil { insertionHint }
                    }.padding(4)
                }
            }
            if role == "script" { RetellToggle().padding(.horizontal, 12).padding(.bottom, 10) }
            if role == "script", let pending = media.pendingScripts.first {
                HStack(spacing: 6) {
                    Image(systemName: "exclamationmark.triangle.fill").foregroundColor(GC.warn)
                    Text(pending.lastPathComponent).fontWeight(.semibold)
                    Text("wasn’t added — a project takes one script.").foregroundColor(GC.muted)
                    Spacer(minLength: 0)
                    Button("Replace current") { model.newProjectMedia.resolveScript(replace: true); model.synchronizeNewProjectMedia() }
                    Button("Keep current") { model.newProjectMedia.resolveScript(replace: false) }
                }.font(.system(size: 12)).padding(9).background(GC.warn.opacity(0.1)).cornerRadius(7).padding(.horizontal, 8).padding(.bottom, 8)
            }
        }
        .background(GC.groupBg).cornerRadius(10)
        .overlay { if targeted == role { RoundedRectangle(cornerRadius: 10).fill(GC.accent.opacity(0.07)).padding(.top, 38).allowsHitTesting(false) } }
        .overlay(RoundedRectangle(cornerRadius: 12).stroke(targeted == role ? GC.accent.opacity(0.25) : .clear, lineWidth: 3).padding(-2))
        .overlay(RoundedRectangle(cornerRadius: 10).stroke(targeted == role ? GC.accent : GC.border2, lineWidth: targeted == role ? 2 : 0.5))
        .onDrop(of: [.utf8PlainText, .fileURL], isTargeted: Binding(get: { targeted == role }, set: { targeted = $0 ? role : nil })) { providers in
            if providers.contains(where: { $0.hasItemConformingToTypeIdentifier(UTType.utf8PlainText.identifier) }), !model.setupDragURLs.isEmpty {
                model.newProjectMedia.move(model.setupDragURLs, to: role); model.synchronizeNewProjectMedia(); model.setupDragURLs = []
            } else { stage(providers, destination: role) }
            return true
        }
    }

    private func row(_ url: URL, role: String) -> some View {
        let selected = media.selection.contains(url)
        let info = model.newProjectInfo[url]
        return HStack(spacing: 10) {
            Image(systemName: role == "script" ? "doc.text" : (role == "motion_graphics" ? "sparkles.tv" : (role == "screencast" ? "macwindow" : (role == "intro" ? "square.fill" : "person.fill"))))
                .foregroundColor(GC.muted).frame(width: 48, height: 27).background(role == "intro" ? GC.accent.opacity(0.3) : GC.track.opacity(0.4)).cornerRadius(4)
            Text(url.lastPathComponent).lineLimit(1).foregroundColor(selected ? .white : GC.text)
            if role == "screencast", info?.channels == 0 { Label("No audio", systemImage: "speaker.slash.fill").font(.system(size: 10.5, weight: .semibold)).foregroundColor(selected ? .white : GC.warn) }
            Spacer(minLength: 0)
            Text(role == "script" ? wordCount(url) : (info.map { AppModel.clock($0.duration) } ?? "—")).font(.system(size: 12).monospacedDigit()).foregroundColor(selected ? .white : GC.text2)
            Text(modified(url)).font(.system(size: 12)).foregroundColor(selected ? .white.opacity(0.82) : GC.muted).frame(width: 92, alignment: .trailing)
            Button { remove([url]) } label: { Image(systemName: "xmark.circle.fill").foregroundColor(GC.dim) }.buttonStyle(.plain).opacity(hovered == url || selected ? 1 : 0).frame(width: 18)
        }.font(.system(size: 13)).padding(.horizontal, 8).frame(maxWidth: .infinity).frame(height: 38)
        .background(selected ? GC.accent : (hovered == url ? GC.hoverRow : .clear)).cornerRadius(6).contentShape(Rectangle())
        .opacity(model.setupDragURLs.contains(url) ? 0.42 : 1)
        .onHover { hovered = $0 ? url : nil }
        .onTapGesture {
            if NSEvent.modifierFlags.contains(.command) { if selected { model.newProjectMedia.selection.remove(url) } else { model.newProjectMedia.selection.insert(url) } }
            else if NSEvent.modifierFlags.contains(.shift) { model.newProjectMedia.selection.insert(url) }
            else { model.newProjectMedia.selection = [url] }
        }
        .onDrag {
            if !selected { model.newProjectMedia.selection = [url] }
            model.setupDragURLs = model.newProjectMedia.selection
            return NSItemProvider(item: model.setupDragURLs.map(\.lastPathComponent).sorted().joined(separator: ", ") as NSString, typeIdentifier: UTType.utf8PlainText.identifier)
        } preview: {
            SetupDragCard(urls: model.setupDragURLs.sorted { $0.lastPathComponent < $1.lastPathComponent })
        }
    }

    private var insertionAnchor: URL? {
        let sorted = media.orderedTalkingHead(media.talkingHead + Array(model.setupDragURLs))
        guard let first = sorted.firstIndex(where: { model.setupDragURLs.contains($0) }) else { return nil }
        return sorted[..<first].last(where: { media.talkingHead.contains($0) })
    }

    private var insertionHint: some View {
        HStack(spacing: 8) {
            Circle().stroke(GC.accent, lineWidth: 2).frame(width: 7, height: 7)
            Rectangle().fill(GC.accent).frame(height: 2)
            Text("\(model.setupDragURLs.map(\.lastPathComponent).sorted().joined(separator: ", ")) sort in " + (insertionAnchor.map { "after \($0.lastPathComponent)" } ?? "before the first clip"))
        }.font(.system(size: 11.5, weight: .medium)).foregroundColor(GC.accent).padding(.horizontal, 8).padding(.vertical, 2)
    }

    private var statusBar: some View {
        HStack(spacing: 14) {
            Text(media.allURLs.isEmpty ? "No files" : "\(media.allURLs.count) files · \(AppModel.clock(total)) of footage")
            Text("\(model.vocabularyCount) dictionary terms")
            Text("\(model.aiAttachments.count + model.aiContextURLs.count) reference files")
            if !media.selection.isEmpty { Text("\(media.selection.count) selected · \(AppModel.clock(media.selection.compactMap { model.newProjectInfo[$0]?.duration }.reduce(0, +)))").foregroundColor(GC.text2) }
            if let url = media.screencasts.first(where: { media.selection.contains($0) && model.newProjectInfo[$0]?.channels == 0 }) { Text("\(url.lastPathComponent) has no audio track").foregroundColor(GC.warn) }
            Spacer(minLength: 0)
            Button("Script-free setup") { model.scriptFreeSetup = true }.disabled(model.importingDictionary || model.aiContextImporting || model.inspectingNewProject)
            Button("⌘O  Add files") { pick(nil) }.disabled(model.inspectingNewProject || model.aiContextImporting)
            if !compact { Text("⌫ Remove    ⌥1–⌥5 Move to bin    ⌘A Select all") }
        }.font(.system(size: 12)).foregroundColor(GC.muted).padding(.horizontal, 18).frame(height: 32).background(GC.sideBg).overlay(alignment: .top) { Rectangle().fill(GC.border2).frame(height: 0.5) }
    }

    private func duplicateBanner(_ duplicate: NewProjectMedia.Duplicate) -> some View {
        HStack(spacing: 12) {
            Image(systemName: "xmark.circle.fill").foregroundColor(GC.danger)
            VStack(alignment: .leading, spacing: 5) {
                Text("Drop refused — two files are named \(duplicate.filename)").fontWeight(.semibold)
                ForEach(duplicate.paths, id: \.self) { Text($0.path).font(.system(size: 12, design: .monospaced)) }
                Text("Nothing from this drop was added. Rename one of them and drop again.").foregroundColor(GC.text2)
            }
            Spacer()
            Button("Show in Finder") { NSWorkspace.shared.activateFileViewerSelecting(duplicate.paths) }
            Button("OK") { model.newProjectMedia.duplicate = nil }.buttonStyle(GCButtonStyle(variant: .primary))
        }.font(.system(size: 13)).padding(14).background(GC.danger.opacity(0.11)).cornerRadius(10).overlay(RoundedRectangle(cornerRadius: 10).stroke(GC.danger.opacity(0.45), lineWidth: 0.5)).padding(.horizontal, 18).padding(.top, 14)
    }

    private var shortcuts: some View {
        Group {
            Button("") { if mediaShortcutsAllowed { remove(media.selection) } }
                .keyboardShortcut(.delete, modifiers: []).disabled(model.dictionaryEditing)
            ForEach(Array(["script", "talkingHead", "screencast", "intro", "motion_graphics"].enumerated()), id: \.offset) { index, role in
                Button("") {
                    guard mediaShortcutsAllowed else { return }
                    model.newProjectMedia.move(media.selection, to: role); model.synchronizeNewProjectMedia()
                }.disabled(model.dictionaryEditing).keyboardShortcut(KeyEquivalent(Character(String(index + 1))), modifiers: .option)
            }
        }.hidden()
    }

    private var mediaShortcutsAllowed: Bool {
        !model.dictionaryEditing && !(NSApp.keyWindow?.firstResponder is NSTextView)
    }

    private func remove(_ urls: Set<URL>) { model.newProjectMedia.remove(urls); model.synchronizeNewProjectMedia() }
    private func pick(_ role: String?) {
        model.pickNewProjectFiles(destination: role)
    }
    private func stage(_ providers: [NSItemProvider], destination: String?) {
        model.inspectNewProjectDrop(providers, destination: destination)
    }

    private func create() {
        guard ready else { return }
        model.commitVocabularyDraft()
        let panel = NSSavePanel(); panel.prompt = "Create project"
        panel.allowedContentTypes = [UTType(filenameExtension: ProjectBundle.ext)!]
        panel.allowsOtherFileTypes = false
        panel.nameFieldStringValue = "\(model.projectName.isEmpty ? "Untitled" : model.projectName).\(ProjectBundle.ext)"
        panel.directoryURL = AppSettings.shared.newProjectDirectory
        guard panel.runModal() == .OK, let url = panel.url else { return }
        model.synchronizeNewProjectMedia(); model.newProject(at: url)
        if model.hasProject { model.run(aiEdit: false) }
    }
    private func modified(_ url: URL) -> String {
        guard let date = try? url.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate else { return "—" }
        let formatter = DateFormatter(); formatter.dateFormat = "MMM d, HH:mm"; return formatter.string(from: date)
    }
    private func wordCount(_ url: URL) -> String {
        let text = (try? String(contentsOf: url, encoding: .utf8)) ?? ""
        return "\(text.split(whereSeparator: { $0.isWhitespace }).count.formatted()) words"
    }
}

struct RetellToggle: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        if model.canSetRetell {
            Toggle("I retold the script in my own words", isOn: Binding(get: { model.retellMode }, set: { model.setRetell($0) }))
                .toggleStyle(.checkbox).font(.system(size: 12)).foregroundColor(GC.text)
                .disabled(!model.canEditTimeline)
                .help("Tick this if you said each part of the script in your own words. Build cut then sends the script and the transcript to your AI model, which puts the sentences you said under the script’s headings.")
                .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

struct SetupDragCard: View {
    let urls: [URL]
    private func card(_ url: URL) -> some View {
        HStack(spacing: 8) {
            Image(systemName: "film").frame(width: 40, height: 22).background(GC.track).cornerRadius(4)
            Text(url.lastPathComponent)
            Spacer()
        }.font(.system(size: 12.5)).foregroundColor(GC.text).padding(.leading, 6).padding(.trailing, 10)
            .frame(width: 210, height: 34).background(GC.surface).cornerRadius(7)
            .overlay(RoundedRectangle(cornerRadius: 7).stroke(GC.borderStrong, lineWidth: 0.5))
    }
    var body: some View {
        ZStack(alignment: .topLeading) {
            if urls.count > 1 { card(urls[1]).opacity(0.75).offset(x: 6, y: 6) }
            if let first = urls.first { card(first) }
        }.overlay(alignment: .topTrailing) {
            Text("\(urls.count)").font(.system(size: 11.5, weight: .bold)).foregroundColor(.white)
                .frame(minWidth: 20, minHeight: 20).background(GC.danger).clipShape(Circle()).offset(x: 9, y: -9)
        }.shadow(color: .black.opacity(0.35), radius: 12, y: 8)
    }
}
