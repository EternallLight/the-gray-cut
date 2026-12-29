import SwiftUI

struct LexiconWord: Identifiable, Equatable {
    let id = UUID()
    var term: String
    var forms: [String]
    var dictionary: Bool
}

struct LexiconDraft: Equatable {
    var words: [LexiconWord]
    let baseHash: String?

    init(_ result: LexiconResult) {
        baseHash = result.hash
        words = result.vocabulary.map { LexiconWord(term: $0, forms: [], dictionary: true) }
        for (term, forms) in result.lexicon.sorted(by: { $0.key < $1.key }) {
            let exact = words.firstIndex { $0.term.lowercased() == term.lowercased() }
            let canonical = words.indices.filter { !Self.key(term).isEmpty && Self.key(words[$0].term) == Self.key(term) }
            if let index = exact ?? (canonical.count == 1 ? canonical.first : nil) {
                words[index].forms = AppModel.vocabularyTerms((words[index].forms + forms).joined(separator: ","))
            } else {
                words.append(LexiconWord(term: term, forms: AppModel.vocabularyTerms(forms.joined(separator: ",")), dictionary: false))
            }
        }
    }

    private static func key(_ term: String) -> String {
        term.lowercased().replacingOccurrences(of: "[^a-z0-9]", with: "", options: .regularExpression)
    }

    var vocabulary: [String] { words.filter(\.dictionary).map(\.term) }
    var lexicon: [String: [String]] { Dictionary(words.map { ($0.term, $0.forms) }, uniquingKeysWith: { first, _ in first }) }
    var validation: String? {
        if words.contains(where: { AppModel.vocabularyTerms($0.term) != [$0.term] }) { return "Each row needs one word or name. Use commas only between spoken forms." }
        if Set(words.map { $0.term.lowercased() }).count != words.count { return "That word is already in the list. Use one row for each word." }
        return nil
    }

    mutating func add(_ text: String) -> (added: [LexiconWord], skipped: Int) {
        let before = words.count
        var skipped = 0
        for term in AppModel.vocabularyCandidates(text) {
            if words.contains(where: { $0.term.lowercased() == term.lowercased() }) { skipped += 1 }
            else { words.append(LexiconWord(term: term, forms: [], dictionary: true)) }
        }
        return (Array(words[before...]), skipped)
    }
}

struct LexiconTranscription: Decodable, Equatable {
    let engine: String
    let talkingHead: Int
    let screencasts: Int
    let savedTalkingHead: Int
    var total: Int { talkingHead + screencasts }
    var paid: Bool { engine == "elevenlabs" && total > 0 }
    func primaryTitle(changed: Bool) -> String {
        let action = total > 0 ? "transcribe \(total) \(total == 1 ? "file" : "files")\(paid ? " · Paid" : "")" : "reprocess"
        return changed ? "Save and \(action)" : action.prefix(1).uppercased() + action.dropFirst()
    }
    var workText: String {
        total == 0 ? "Free: matching runs again, no new transcription."
            : "\(TranscriptionEngine.resolve(engine).displayName) transcribes \(total) \(total == 1 ? "file" : "files") (\(talkingHead) talking head, \(screencasts) screencasts)."
    }

    func cost(changed: Bool, dictionaryChanged: Bool) -> String {
        var text = (!changed ? "" : dictionaryChanged ? "Dictionary changed · " : "Spoken forms only · ") + workText
        if dictionaryChanged { text += " The next run transcribes any files counted here." }
        if savedTalkingHead > 0 { text += " Saved talking-head transcripts stay unchanged; start a new project to transcribe those takes again." }
        return text
    }
}

struct LexiconEditor: View {
    @EnvironmentObject var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @State private var draft: LexiconDraft?
    @State private var original: LexiconDraft?
    @State private var preview: LexiconTranscription?
    @State private var previewVocabulary: [String]?
    @State private var newTerm = ""
    @State private var editing: UUID?
    @State private var formDraft = ""
    @State private var note: String?
    @State private var saving = false
    @State private var chatAnswering = false
    @FocusState private var formFocused: Bool
    @FocusState private var focusedForm: String?

    private var changed: Bool { draft != original || !formDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
    private var dictionaryChanged: Bool { draft?.vocabulary != original?.vocabulary }
    private var canReprocess: Bool { draft?.validation == nil && !saving && !chatAnswering && model.canSaveLexicon && draft != nil }
    private var previewCurrent: Bool { preview != nil && previewVocabulary == draft?.vocabulary }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("Lexicon").font(.system(size: 20, weight: .bold)).foregroundColor(GC.text)
            Text("Every word this project knows and how it sounds when spoken.")
                .font(.system(size: 12)).foregroundColor(GC.muted)
            HStack {
                TextField("Add a word…", text: $newTerm).textFieldStyle(GCFieldStyle()).onSubmit { add(submitted: true) }
                    .accessibilityLabel("Add a lexicon word")
                    .onChange(of: newTerm) { text in
                        if text.rangeOfCharacter(from: CharacterSet(charactersIn: ",;\t\n\r")) != nil { add(submitted: false) }
                    }
                Button("Add") { add(submitted: true) }.disabled(newTerm.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || draft == nil)
            }
            ScrollView {
                LazyVStack(spacing: 0) {
                    if let draft {
                        ForEach(draft.words.sorted { $0.term.localizedCaseInsensitiveCompare($1.term) == .orderedAscending }) { word in
                            row(word)
                            Rectangle().fill(GC.border2).frame(height: 0.5)
                        }
                        if draft.words.isEmpty { Text("Add your first word above.").foregroundColor(GC.muted).padding(24) }
                    } else { ProgressView().padding(24) }
                }
            }.frame(maxWidth: .infinity, maxHeight: .infinity)
                .background(GC.groupBg).cornerRadius(10)
                .overlay(RoundedRectangle(cornerRadius: 10).stroke(GC.border2, lineWidth: 0.5))
            HStack(spacing: 6) {
                dictionaryTag
                Text("Sent to transcription as a key term. Changing these means transcribing again.")
                    .font(.system(size: 12)).foregroundColor(GC.muted)
            }
            VStack(alignment: .leading, spacing: 10) {
                HStack(alignment: .top, spacing: 6) {
                    Text(note ?? draft?.validation ?? (previewCurrent ? preview!.cost(changed: changed, dictionaryChanged: dictionaryChanged) : "Checking transcription cost…"))
                        .font(.system(size: 12)).foregroundColor(GC.muted).fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("lexicon-cost")
                    if previewCurrent && preview?.paid == true {
                        Text("Paid").font(.system(size: 11)).foregroundColor(GC.accentText)
                            .padding(.horizontal, 5).background(GC.accent.opacity(0.18)).cornerRadius(4)
                    }
                }.frame(minHeight: 30, alignment: .topLeading)
                HStack(spacing: 10) {
                    Button("Cancel") { dismiss() }.disabled(saving)
                    Spacer()
                    Button("Save only") { save(reprocess: false) }.disabled(!changed || !canReprocess)
                    Button(preview?.primaryTitle(changed: changed) ?? "Reprocess") { save(reprocess: true) }
                        .buttonStyle(GCButtonStyle(variant: .primary)).disabled(!canReprocess || !previewCurrent)
                }
            }
        }.padding(26).frame(width: 680, height: 600).background(GC.surface)
            .buttonStyle(GCButtonStyle()).disabled(saving)
            .onReceive(model.chat.$turn.map { $0 != nil }.removeDuplicates()) { chatAnswering = $0 }
            .task {
                do {
                    let result = try await model.loadLexicon()
                    draft = LexiconDraft(result); original = draft
                    preview = result.transcription; previewVocabulary = draft?.vocabulary
                    note = result.transcriptionError.map { "Could not check transcription cost: \($0)" }
                } catch { note = "Could not load the lexicon: \(error)" }
            }
            .task(id: draft?.vocabulary) {
                guard let vocabulary = draft?.vocabulary, vocabulary != previewVocabulary else { return }
                do {
                    let result = try await model.loadLexicon(vocabulary: vocabulary)
                    guard !Task.isCancelled else { return }
                    preview = result.transcription; previewVocabulary = vocabulary
                    if let error = result.transcriptionError { note = "Could not check transcription cost: \(error)" }
                    else if note?.hasPrefix("Could not check transcription cost") == true { note = nil }
                } catch { if !Task.isCancelled { note = "Could not check transcription cost: \(error)" } }
            }
    }

    private var dictionaryTag: some View {
        Text("Dictionary").font(.system(size: 11)).foregroundColor(GC.accentText)
            .padding(.horizontal, 5).padding(.vertical, 2).background(GC.accent.opacity(0.18)).cornerRadius(4)
    }

    @ViewBuilder
    private func row(_ word: LexiconWord) -> some View {
        if editing == word.id {
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    TextField("Word", text: wordBinding(word.id, \.term, fallback: word.term)).textFieldStyle(GCFieldStyle())
                        .frame(width: 140).accessibilityLabel("Edit lexicon word")
                    Toggle("Dictionary word (sent to transcription)", isOn: wordBinding(word.id, \.dictionary, fallback: word.dictionary))
                        .toggleStyle(.checkbox).font(.system(size: 12))
                    Spacer(minLength: 0)
                    Button("Done") { commitForms(); editing = nil }.buttonStyle(.plain).foregroundColor(GC.accent)
                }
                FlowLayout(spacing: 5) {
                    Text("heard as").font(.system(size: 12)).foregroundColor(GC.muted)
                    forms(word)
                    TextField("Add a form…", text: $formDraft).textFieldStyle(.plain).font(.system(size: 12.5))
                        .frame(width: 140, height: 22).focused($formFocused).onSubmit { commitForms() }
                        .accessibilityLabel("Add spoken form for \(word.term)")
                        .onChange(of: formDraft) { text in
                            if text.rangeOfCharacter(from: CharacterSet(charactersIn: ",;\t\n\r")) != nil { commitForms() }
                        }
                }
            }.padding(10).background(GC.fieldInset).cornerRadius(8)
                .overlay(RoundedRectangle(cornerRadius: 8).stroke(GC.accent, lineWidth: 1)).padding(5)
        } else {
            HStack(spacing: 8) {
                HStack(spacing: 4) {
                    Button(word.term) { edit(word.id) }.buttonStyle(.plain)
                        .font(.system(size: 13, weight: .semibold)).lineLimit(2).accessibilityLabel("Edit word \(word.term)")
                    if original?.words.first(where: { $0.id == word.id }) != word { Circle().fill(GC.accent).frame(width: 5, height: 5) }
                }.frame(width: 140, alignment: .leading)
                FlowLayout(spacing: 5) {
                    if word.forms.isEmpty { Text("no spoken forms").font(.system(size: 12)).foregroundColor(GC.muted) }
                    forms(word)
                    Button("+ form") { edit(word.id) }.buttonStyle(.plain).font(.system(size: 12)).foregroundColor(GC.muted)
                }.frame(maxWidth: .infinity, alignment: .leading)
                if word.dictionary { dictionaryTag }
                Button { draft?.words.removeAll { $0.id == word.id } } label: { Image(systemName: "trash").foregroundColor(GC.muted) }
                    .buttonStyle(.plain).accessibilityLabel("Remove word \(word.term)")
            }.padding(10).contentShape(Rectangle()).onTapGesture { edit(word.id) }
                .accessibilityElement(children: .contain).accessibilityLabel("Lexicon word \(word.term)")
        }
    }

    private func forms(_ word: LexiconWord) -> some View {
        ForEach(word.forms, id: \.self) { form in
            HStack(spacing: 3) {
                Button(form) { edit(word.id) }.buttonStyle(.plain).lineLimit(1)
                    .focusable().focused($focusedForm, equals: "\(word.id):\(form)")
                Button { update(word.id) { $0.forms.removeAll { $0 == form } } } label: {
                    Image(systemName: "xmark").font(.system(size: 8, weight: .semibold)).frame(width: 17, height: 17)
                }.buttonStyle(.plain).accessibilityLabel("Remove spoken form \(form) from \(word.term)")
            }.modifier(DictionaryChipStyle(selected: focusedForm == "\(word.id):\(form)", flashed: false))
        }
    }

    private func wordBinding<Value>(_ id: UUID, _ key: WritableKeyPath<LexiconWord, Value>, fallback: Value) -> Binding<Value> {
        Binding(get: { draft?.words.first { $0.id == id }?[keyPath: key] ?? fallback },
                set: { value in update(id) { $0[keyPath: key] = value } })
    }

    private func update(_ id: UUID, _ action: (inout LexiconWord) -> Void) {
        guard let index = draft?.words.firstIndex(where: { $0.id == id }) else { return }
        action(&draft!.words[index]); note = nil
    }

    private func edit(_ id: UUID) {
        commitForms(); editing = id; formFocused = true
    }

    private func commitForms() {
        guard let editing else { return }
        let forms = AppModel.vocabularyTerms(formDraft)
        update(editing) { word in word.forms = AppModel.vocabularyTerms((word.forms + forms).joined(separator: ",")) }
        formDraft = ""
    }

    private func add(submitted: Bool) {
        guard draft != nil else { return }
        commitForms()
        let (added, skipped) = draft!.add(newTerm)
        newTerm = ""
        note = skipped == 0 ? nil : "Added \(added.count) · \(skipped) already in the list"
        if submitted, skipped == 0, added.count == 1 { editing = added[0].id; formFocused = true }
    }

    private func save(reprocess: Bool) {
        commitForms()
        guard let draft, draft.validation == nil else { return }
        saving = true
        Task {
            if await model.saveLexicon(draft, reprocess: reprocess, expectedTranscription: preview) { dismiss() }
            else { note = model.errorMessage ?? "Could not save the lexicon." }
            saving = false
        }
    }
}
