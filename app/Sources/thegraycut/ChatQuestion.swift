import AppKit
import CoreFoundation
import SwiftUI

struct ChatAsk: Equatable {
    struct Choice: Equatable {
        let label: String
        let picture: ChatPictureTarget?
    }

    let question: String
    let choices: [Choice]
    var sequence = MainSequence.id

    init?(_ json: Any?) {
        guard let json = json as? [String: Any], let question = json["question"] as? String,
              !question.allSatisfy(\.isWhitespace), let items = json["choices"] as? [Any],
              (2...4).contains(items.count) else { return nil }

        func seconds(_ value: Any?) -> Double? {
            guard let value = value as? NSNumber, CFGetTypeID(value) != CFBooleanGetTypeID(),
                  (0...360_000).contains(value.doubleValue) else { return nil }
            return value.doubleValue
        }

        var choices: [Choice] = []
        for item in items {
            guard let item = item as? [String: Any], let label = item["label"] as? String,
                  !label.allSatisfy(\.isWhitespace) else { return nil }
            switch Set(item.keys) {
            case ["label", "asset_id", "seconds"]:
                guard let id = item["asset_id"] as? String, !id.isEmpty,
                      let time = seconds(item["seconds"]) else { return nil }
                choices.append(Choice(label: label, picture: .source(assetId: id, seconds: time)))
            case ["label", "at"]:
                guard let time = seconds(item["at"]) else { return nil }
                choices.append(Choice(label: label, picture: .timeline(seconds: time)))
            case ["label"]:
                choices.append(Choice(label: label, picture: nil))
            default:
                return nil
            }
        }
        self.question = question
        self.choices = choices
        sequence = json["sequence"] as? String ?? MainSequence.id
    }
}

struct ChatQuestionView: View {
    let ask: ChatAsk
    let message: ChatMessage
    let model: AppModel
    let blocker: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(verbatim: ask.question)
                .font(.system(size: 13, weight: .medium))
                .foregroundColor(GC.text)
                .fixedSize(horizontal: false, vertical: true)
            ChatFlow(spacing: 6) {
                ForEach(ask.choices.indices, id: \.self) { index in
                    let number = index + 1
                    ChatChoiceCard(choice: ask.choices[index], number: number, model: model,
                                   live: blocker == nil, help: blocker ?? "Answer: Option \(number)") {
                        model.answerChatChoice(index, in: message)
                    }
                }
            }
        }
    }
}

struct ChatChoiceCard: View {
    let choice: ChatAsk.Choice
    let number: Int
    let model: AppModel
    let live: Bool
    let help: String
    let action: () -> Void
    @State private var hovering = false

    private let width = 213.0

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: 6)
        let highlighted = live && hovering
        Button(action: action) {
            VStack(alignment: .leading, spacing: 6) {
                picture
                HStack(alignment: .firstTextBaseline, spacing: 6) {
                    Text("\(number)")
                        .font(.system(size: 11, weight: .semibold))
                        .frame(width: 16, height: 16)
                        .background(Circle().fill(GC.surface))
                        .overlay(Circle().strokeBorder(GC.border2, lineWidth: 0.5))
                    Text(verbatim: choice.label)
                        .font(.system(size: 13))
                        .fixedSize(horizontal: false, vertical: true)
                }
                .foregroundColor(GC.text)
            }
            .frame(width: width, alignment: .leading)
            .padding(6)
            .background(shape.fill(GC.surface))
            .overlay(shape.strokeBorder(highlighted ? GC.warn : GC.border2, lineWidth: highlighted ? 1 : 0.5))
            .contentShape(shape)
        }
        .buttonStyle(.plain)
        .disabled(!live)
        .help(help)
        .accessibilityLabel("Option \(number): \(choice.label)")
        .onContinuousHover { phase in
            guard live || hovering else { return }
            switch phase {
            case .active: hovering = live
            case .ended: hovering = false
            }
            (hovering ? NSCursor.pointingHand : NSCursor.arrow).set()
        }
        .onChange(of: live) { enabled in
            if !enabled && hovering {
                hovering = false
                NSCursor.arrow.set()
            }
        }
    }

    @ViewBuilder private var picture: some View {
        if let target = choice.picture {
            ChatPictureTile(target: target, model: model, maxWidth: width)
                .frame(width: width)
                .allowsHitTesting(false)
                .accessibilityHidden(true)
        }
    }
}
