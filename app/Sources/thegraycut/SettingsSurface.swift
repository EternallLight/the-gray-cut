// The Settings surface as plain values, kept out of the views so `--drive` can
// assert it without a click. Application scope (UserDefaults, Keychain) is
// always writable; project scope has nowhere to write until a bundle exists, so
// with no project open it is unavailable rather than merely disabled.

import Foundation

enum SettingsPane: String, CaseIterable, Identifiable {
    case aiEditing
    case apiKey
    case transcription
    case shorts
    case greenScreen
    case newProjects
    case project

    enum Group: String, CaseIterable {
        case application
        case thisProject

        var title: String {
            switch self {
            case .application: return "Application"
            case .thisProject: return "This project"
            }
        }

        var panes: [SettingsPane] { SettingsPane.allCases.filter { $0.group == self } }
    }

    var id: String { rawValue }

    var group: Group {
        switch self {
        case .aiEditing, .apiKey, .transcription, .shorts, .greenScreen: return .application
        case .newProjects, .project: return .thisProject
        }
    }

    var title: String {
        switch self {
        case .aiEditing: return "AI editing"
        case .apiKey: return "API key"
        case .transcription: return "Transcription"
        case .shorts: return "Shorts"
        case .greenScreen: return "Green screen"
        case .newProjects: return "New projects"
        case .project: return "Project"
        }
    }

    var savesAutomatically: Bool { self != .project }

    func isAvailable(hasProject: Bool) -> Bool {
        self == .project ? hasProject : true
    }

    func unavailableReason(hasProject: Bool) -> String? {
        guard !isAvailable(hasProject: hasProject) else { return nil }
        return "Engine tuning is stored inside the project bundle, so there is nowhere "
             + "to save it until a project is open. Drop takes and press Run, "
             + "or open an existing project — this pane comes back with it."
    }

    static func initial(hasProject: Bool) -> SettingsPane {
        hasProject ? .project : .aiEditing
    }
}

/// What a Save actually did. Modelled as a value rather than an early `return`
/// so a refusal is observable — a project-scoped save with no project must be
/// provably a no-op, not a silent discard.
enum SettingsSaveOutcome: Equatable {
    case saved
    case savedAndReprocessing
    case refusedNoProject
    case failed(String)

    var wrote: Bool {
        switch self {
        case .saved, .savedAndReprocessing: return true
        case .refusedNoProject, .failed: return false
        }
    }
}

/// Every way into Settings. The views render from this list, so a screen cannot
/// quietly lose its entry point without this table saying so.
enum SettingsEntryPoint: String, CaseIterable {
    case appMenu
    case setupScreen
    case runScreen
    case reviewToolbar
    case aiModelRow

    var phases: Set<AppModel.Phase> {
        switch self {
        case .appMenu:       return [.setup, .running, .review]
        case .setupScreen:   return [.setup]
        case .runScreen:     return [.running]
        case .reviewToolbar: return [.review]
        case .aiModelRow:    return [.setup]
        }
    }

    static func entryPoints(in phase: AppModel.Phase) -> [SettingsEntryPoint] {
        allCases.filter { $0.phases.contains(phase) }
    }

    /// An on-screen control (not just the menu) exists in every phase.
    static func hasOnScreenControl(in phase: AppModel.Phase) -> Bool {
        entryPoints(in: phase).contains { $0 != .appMenu }
    }
}
