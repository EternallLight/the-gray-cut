import AppKit
import SwiftUI
import UniformTypeIdentifiers

extension AppModel {
    nonisolated static func vocabularyCandidates(_ text: String) -> [String] {
        text.components(separatedBy: CharacterSet(charactersIn: ",;\t\n\r")).compactMap { raw in
            let term = raw.split(whereSeparator: { $0.isWhitespace }).joined(separator: " ")
                .trimmingCharacters(in: CharacterSet(charactersIn: "\"'“”‘’ "))
                .replacingOccurrences(of: "^(?:(?:[-*•]|\\d+[.)])(?:\\s+|$)|[\"'“”‘’]\\s*)+", with: "", options: .regularExpression)
            return term.isEmpty ? nil : term
        }
    }

    nonisolated static func vocabularyTerms(_ text: String) -> [String] {
        var seen = Set<String>()
        return vocabularyCandidates(text).filter { seen.insert($0.lowercased()).inserted }
    }

    @discardableResult
    func addVocabulary(_ text: String) -> (added: Int, duplicates: Int, duplicate: String?) {
        var terms = Self.vocabularyTerms(vocabularyText)
        var existing = Dictionary(uniqueKeysWithValues: terms.map { ($0.lowercased(), $0) })
        var added = 0, duplicates = 0
        var duplicate: String?
        for candidate in Self.vocabularyCandidates(text) {
            let key = candidate.lowercased()
            if let term = existing[key] {
                duplicates += 1
                if duplicate == nil { duplicate = term }
            } else {
                existing[key] = candidate
                terms.append(candidate)
                added += 1
            }
        }
        vocabularyText = terms.joined(separator: ", ")
        return (added, duplicates, duplicate)
    }

    nonisolated static func readVocabularyFile(_ url: URL) throws -> String {
        guard ["txt", "md", "markdown", "csv"].contains(url.pathExtension.lowercased()) else {
            throw AppError("Drop a .txt, .md, or .csv dictionary file.")
        }
        let info = try url.resourceValues(forKeys: [.fileSizeKey, .isRegularFileKey])
        let limit = 2 * 1024 * 1024
        guard info.isRegularFile == true, (info.fileSize ?? 0) <= limit else {
            throw AppError("Dictionary files must be text files under 2 MB.")
        }
        let file = try FileHandle(forReadingFrom: url)
        defer { try? file.close() }
        var data = Data()
        while data.count <= limit {
            guard let chunk = try file.read(upToCount: limit + 1 - data.count), !chunk.isEmpty else { break }
            data.append(chunk)
        }
        guard data.count <= limit else { throw AppError("Dictionary files must be under 2 MB.") }
        guard let text = String(data: data, encoding: .utf8) else { throw AppError("Dictionary files must use UTF-8 text.") }
        return text
    }

    @discardableResult
    func importDictionaryFiles(_ providers: [NSItemProvider],
                               receive: @escaping (Result<(added: Int, duplicates: Int, duplicate: String?), Error>) -> Void) -> Task<Void, Never> {
        let importID = dictionaryImportID
        dictionaryImports += 1
        return Task { [weak self] in
            guard let self else { return }
            defer { if dictionaryImportID == importID { dictionaryImports -= 1 } }
            for provider in providers {
                let url: URL? = await withCheckedContinuation { continuation in
                    provider.loadItem(forTypeIdentifier: UTType.fileURL.identifier, options: nil) { item, _ in
                        if let data = item as? Data { continuation.resume(returning: URL(dataRepresentation: data, relativeTo: nil)) }
                        else { continuation.resume(returning: item as? URL) }
                    }
                }
                guard phase == .setup, dictionaryImportID == importID, !Task.isCancelled else { return }
                do {
                    guard let url else { throw AppError("Could not read the dropped file") }
                    let text = try await Task.detached { try AppModel.readVocabularyFile(url) }.value
                    guard phase == .setup, dictionaryImportID == importID, !Task.isCancelled else { return }
                    commitVocabularyDraft()
                    receive(.success(addVocabulary(text)))
                } catch {
                    guard phase == .setup, dictionaryImportID == importID, !Task.isCancelled else { return }
                    receive(.failure(error))
                }
            }
        }
    }

    @discardableResult
    func commitVocabularyDraft() -> (added: Int, duplicates: Int, duplicate: String?) {
        let draft = vocabularyDraft
        vocabularyDraft = ""
        return addVocabulary(draft)
    }
}

struct DictionaryCard: View {
    @EnvironmentObject var model: AppModel
    let compact: Bool
    @State private var expanded = false
    @State private var feedback = ""
    @State private var flashed: String?
    @State private var targeted = false
    @FocusState private var focus: Focus?
    private enum Focus: Hashable { case input, term(String) }
    private var terms: [String] { AppModel.vocabularyTerms(model.vocabularyText) }
    private var boxHeight: CGFloat { expanded ? (compact ? 120 : 156) : (compact ? 60 : 84) }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 7) {
                Image(systemName: "text.book.closed").foregroundColor(GC.accent)
                Text("Dictionary").fontWeight(.semibold)
                if !compact {
                    Text("\(terms.count) terms").foregroundColor(GC.muted)
                    Text("Optional").font(.system(size: 11)).foregroundColor(GC.muted)
                        .padding(.horizontal, 5).background(GC.track).cornerRadius(4)
                }
                Text(model.importingDictionary ? "Importing…" : feedback).font(.system(size: 11.5)).foregroundColor(GC.muted).lineLimit(1)
                    .accessibilityIdentifier("dictionary-feedback")
                Spacer(minLength: 0)
                if expanded || terms.count > 8 {
                    Button(expanded ? "Show less" : "Show all \(terms.count)") { expanded.toggle() }
                        .buttonStyle(.plain).foregroundColor(GC.accent)
                }
                if !terms.isEmpty || !model.vocabularyDraft.isEmpty {
                    Button("Clear") {
                        model.vocabularyText = ""; model.vocabularyDraft = ""
                        feedback = ""; focus = .input
                    }.buttonStyle(.plain).foregroundColor(GC.accent).disabled(model.importingDictionary)
                        .accessibilityLabel("Clear dictionary")
                }
            }.font(.system(size: 12.5)).padding(.horizontal, 12).frame(height: 38)
            Rectangle().fill(GC.border2).frame(height: 0.5)
            VStack(alignment: .leading, spacing: 6) {
                ScrollViewReader { proxy in
                    ScrollView {
                        FlowLayout(spacing: 5) {
                            ForEach(terms, id: \.self) { term in chip(term) }
                            TextField(terms.isEmpty ? "Type a term, or paste a list…" : "Add a term…", text: $model.vocabularyDraft)
                                .textFieldStyle(.plain).font(.system(size: 13))
                                .frame(width: compact ? 130 : 160, height: 22)
                                .focused($focus, equals: .input).id("dictionary-input")
                                .accessibilityLabel("Add dictionary term")
                                .onSubmit { commit() }
                                .onChange(of: model.vocabularyDraft) { draft in
                                    if draft.rangeOfCharacter(from: CharacterSet(charactersIn: ",;\t\n\r")) != nil { commit() }
                                }
                        }.padding(6).frame(maxWidth: .infinity, minHeight: boxHeight, alignment: .topLeading)
                            .background(Color.clear.contentShape(Rectangle()).onTapGesture { focus = .input })
                    }
                    .onChange(of: focus) { value in
                        if value == .input { proxy.scrollTo("dictionary-input", anchor: .bottom) }
                    }
                }
                .frame(height: boxHeight)
                .background(GC.fieldInset).cornerRadius(7)
                .overlay(RoundedRectangle(cornerRadius: 7).stroke(focus == nil ? GC.border : GC.accent, lineWidth: 1))
                Text("Names and technical terms in your recordings. Helps transcription spell them correctly.")
                    .font(.system(size: 12)).foregroundColor(GC.text2)
                Text("Saved with this project. Used for talking head and screencasts, with or without a script. Spelling hints only — nothing is replaced automatically.")
                    .font(.system(size: 11.5)).foregroundColor(GC.muted)
                if model.hasProject {
                    Text("Changing terms can transcribe recordings again; hosted transcription may cost money. Saved talking-head source transcripts stay unchanged. A run stops if new words no longer match saved cue corrections. Restore the prior dictionary or start a new project to transcribe those takes again.")
                        .font(.system(size: 11.5)).foregroundColor(GC.muted)
                }
            }.fixedSize(horizontal: false, vertical: true).padding(.horizontal, 10).padding(.top, 8).padding(.bottom, 10)
        }
        .foregroundColor(GC.text).background(GC.groupBg).cornerRadius(10)
        .overlay(RoundedRectangle(cornerRadius: 10).stroke(targeted ? GC.accent : GC.border2, lineWidth: targeted ? 2 : 0.5))
        .background(DictionaryKeyHandler(active: focus != nil, handle: handleKey))
        .onChange(of: focus) { model.dictionaryEditing = $0 != nil }
        .onDisappear { model.dictionaryEditing = false }
        .onChange(of: model.dictionaryImportID) { _ in
            feedback = ""; flashed = nil; expanded = false; focus = nil
        }
        .onDrop(of: [.fileURL], isTargeted: $targeted) { providers in
            model.importDictionaryFiles(providers) { result in
                switch result {
                case .success(let added): record(added)
                case .failure(let error): feedback = "\(error)"
                }
            }
            return true
        }
    }

    private func chip(_ term: String) -> some View {
        HStack(spacing: 3) {
            Button(term) { focus = .term(term) }
                .buttonStyle(.plain).lineLimit(1)
                .focusable().focused($focus, equals: .term(term))
                .simultaneousGesture(TapGesture(count: 2).onEnded { edit(term) })
                .accessibilityLabel("Dictionary term \(term)")
                .accessibilityHint("Press Return to edit, or Delete to remove.")
            Button { remove(term) } label: {
                Image(systemName: "xmark").font(.system(size: 8, weight: .semibold))
                    .frame(width: 17, height: 17)
            }.buttonStyle(.plain).accessibilityLabel("Remove dictionary term \(term)")
        }.modifier(DictionaryChipStyle(selected: focus == .term(term), flashed: flashed == term))
    }

    private func commit() {
        record(model.commitVocabularyDraft())
    }

    private func record(_ result: (added: Int, duplicates: Int, duplicate: String?)) {
        feedback = result.duplicates > 0
            ? "Added \(result.added) · \(result.duplicates) duplicate\(result.duplicates == 1 ? "" : "s") skipped"
            : (result.added > 1 ? "Added \(result.added)" : "")
        if result.added == 0, result.duplicates == 1, let duplicate = result.duplicate {
            flashed = duplicate
            Task { @MainActor in
                try? await Task.sleep(nanoseconds: 1_000_000_000)
                if flashed == duplicate { flashed = nil }
            }
        }
    }

    private func remove(_ term: String) {
        let index = terms.firstIndex(of: term) ?? 0
        let remaining = terms.filter { $0 != term }
        model.vocabularyText = remaining.joined(separator: ", ")
        focus = remaining.isEmpty ? .input : .term(remaining[min(index, remaining.count - 1)])
    }

    private func edit(_ term: String) {
        commit()
        model.vocabularyText = terms.filter { $0 != term }.joined(separator: ", ")
        model.vocabularyDraft = term
        focus = .input
    }

    private func handleKey(_ event: NSEvent) -> Bool {
        guard event.modifierFlags.intersection([.command, .control, .option]).isEmpty else { return false }
        if focus == .input {
            guard event.keyCode == 51, model.vocabularyDraft.isEmpty, let last = terms.last else { return false }
            focus = .term(last)
            return true
        }
        guard case let .term(term) = focus, let index = terms.firstIndex(of: term) else { return false }
        switch event.keyCode {
        case 51, 117: remove(term)
        case 123: focus = .term(terms[max(0, index - 1)])
        case 124: focus = index + 1 < terms.count ? .term(terms[index + 1]) : .input
        case 36, 76: edit(term)
        default: return false
        }
        return true
    }


}

private struct DictionaryKeyHandler: NSViewRepresentable {
    let active: Bool
    let handle: (NSEvent) -> Bool
    func makeNSView(context: Context) -> KeyView { KeyView() }
    func updateNSView(_ view: KeyView, context: Context) { view.active = active; view.handle = handle }

    final class KeyView: NSView {
        var active = false
        var handle: ((NSEvent) -> Bool)?
        private var monitor: Any?
        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            if let monitor { NSEvent.removeMonitor(monitor); self.monitor = nil }
            if window != nil {
                monitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] event in
                    guard let self, self.active, let window = self.window, event.window === window else { return event }
                    return self.handle?(event) == true ? nil : event
                }
            }
        }
        deinit { if let monitor { NSEvent.removeMonitor(monitor) } }
    }
}

struct DictionaryChipStyle: ViewModifier {
    let selected: Bool
    let flashed: Bool
    func body(content: Content) -> some View {
        content.font(.system(size: 12.5)).foregroundColor(selected ? GC.onAccent : GC.text)
            .padding(.leading, 8).padding(.trailing, 2).frame(height: 22)
            .background(selected ? GC.accent : GC.accent.opacity(0.18)).cornerRadius(5)
            .overlay(RoundedRectangle(cornerRadius: 5).stroke(flashed ? GC.accent : .clear, lineWidth: 2))
    }
}
