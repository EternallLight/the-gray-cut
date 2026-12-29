// The Transcription section's wording as values, so `--drive` can assert it
// without a click. Write-only: nothing here can read the stored key back, and
// the only plaintext is APIKeyEntry.draft.
//
// A Keychain that cannot answer becomes `.unknown`, never `.absent` — rendering
// a failure as "no key stored" sends the user hunting for a key they saved.

import Foundation
import Security

/// What the app knows about the stored ElevenLabs key. Presence only — no case
/// carries the key, and `.unknown` carries the Keychain's own display text.
enum StoredKeyState: Equatable {
    case stored
    case absent
    /// The Keychain could not answer. The payload is `APIKeyStoreError.description`,
    /// which names the system message and the OSStatus.
    case unknown(String)

    /// Asks the store for presence only. A failure becomes `.unknown`, never
    /// `.absent`.
    static func probe(_ store: APIKeyStore) -> StoredKeyState {
        do { return try store.hasKey() ? .stored : .absent }
        catch let error as APIKeyStoreError { return .unknown(error.description) }
        catch { return .unknown("The macOS Keychain could not be read. \(error)") }
    }

    var isKnown: Bool { if case .unknown = self { return false }; return true }
}

/// How loudly a status line should read. The view maps these to a symbol and a
/// color; they exist as values so a test can assert that "the Keychain failed"
/// never renders with the same tone as "no key stored".
enum KeyStatusTone: String, Equatable {
    case ok
    case attention      // the user must do something
    case problem        // the system is broken; doing something may not help
}

/// Everything the Transcription section says. Takes no project input, so it
/// reads identically with a project open and with none.
struct TranscriptionStatus: Equatable {
    let engine: TranscriptionEngine
    let keyState: StoredKeyState

    init(engine: TranscriptionEngine, keyState: StoredKeyState) {
        self.engine = engine
        self.keyState = keyState
    }

    var activeSummary: String {
        switch engine {
        case .local:
            return "Active: Local (MLX Whisper). Takes are transcribed on this Mac; no API key is needed."
        case .elevenlabs:
            return "Active: ElevenLabs. Takes are sent to the ElevenLabs speech-to-text API, "
                 + "which needs an API key."
        }
    }

    /// Can the chosen engine actually run right now?
    var isReady: Bool {
        switch engine {
        case .local: return true
        case .elevenlabs: return keyState == .stored
        }
    }

    // MARK: the key status row — shown whichever engine is selected, so a key
    // stored while ElevenLabs was active can still be replaced or removed after
    // switching back to local.

    var keyHeadline: String {
        switch keyState {
        case .stored: return "A key is stored in your Keychain"
        case .absent: return "No ElevenLabs API key is stored"
        case .unknown: return "Can’t tell whether an API key is stored"
        }
    }

    /// What the user should do about the key state. Never contains the key —
    /// there is no code path here that could obtain it.
    var keyDetail: String {
        switch keyState {
        case .stored:
            return "It is held in your macOS Keychain and is never shown again, not even partly. "
                 + "You can replace it by entering a new one, or remove it."
        case .absent:
            return "Paste a key below and press Save key. It goes straight into your macOS "
                 + "Keychain and is never displayed afterwards."
        case .unknown(let why):
            return why + " Your key may still be stored — do not assume it is gone. Try again once "
                 + "the Keychain is available; entering a new key now may fail the same way."
        }
    }

    var keyTone: KeyStatusTone {
        switch keyState {
        case .stored: return .ok
        case .absent: return engine == .elevenlabs ? .attention : .ok
        case .unknown: return .problem
        }
    }

    /// SF Symbol for the key status row.
    var keySymbol: String {
        switch keyState {
        case .stored: return "checkmark.seal"
        case .absent: return engine == .elevenlabs ? "exclamationmark.triangle" : "key"
        case .unknown: return "questionmark.circle"
        }
    }

    // MARK: the readiness banner — nil keeps the section quiet.

    var notReadyBanner: (headline: String, detail: String, tone: KeyStatusTone)? {
        guard engine == .elevenlabs else { return nil }
        switch keyState {
        case .stored:
            return nil
        case .absent:
            return ("ElevenLabs is selected but not ready to run",
                    "Add an ElevenLabs API key, or switch back to Local (MLX Whisper).",
                    .attention)
        case .unknown(let why):
            return ("ElevenLabs is selected, but macOS can’t confirm the API key",
                    why + " A run may still work if a key is stored. Switch to Local (MLX Whisper) "
                    + "if you need to transcribe right now.",
                    .problem)
        }
    }

    /// Spelled out so a self-check can assert on it; holds no secret.
    var debugSummary: String {
        "TranscriptionStatus(engine: \(engine.identifier), key: \(keyStateLabel))"
    }

    private var keyStateLabel: String {
        switch keyState {
        case .stored: return "stored"
        case .absent: return "absent"
        case .unknown: return "unknown"
        }
    }
}

/// What a Save key press did.
enum KeyCommitOutcome: Equatable {
    case saved
    /// Nothing was typed. Not a Keychain failure, and nothing stored was touched.
    case rejectedEmpty(String)
    case failed(String)

    var message: String {
        switch self {
        case .saved:
            return "API key saved to your Keychain. It will not be shown again."
        case .rejectedEmpty(let why), .failed(let why):
            return why
        }
    }
}

/// What a Remove key press did. "There was nothing to remove" is not an error.
enum KeyRemovalOutcome: Equatable {
    case removed
    case nothingStored
    case failed(String)

    var message: String {
        switch self {
        case .removed: return "API key removed from your Keychain."
        case .nothingStored: return "There was no API key stored."
        case .failed(let why): return why
        }
    }
}

/// The SecureField buffer — cleared on a successful commit and on discard(); a
/// FAILED commit keeps it so a Keychain hiccup does not force a retype.
final class APIKeyEntry: ObservableObject, CustomStringConvertible, CustomDebugStringConvertible {
    @Published var draft: String = ""

    var hasDraft: Bool { !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }

    var description: String { "APIKeyEntry(draft: \(hasDraft ? "<redacted>" : "empty"))" }
    var debugDescription: String { description }

    /// Writes the draft to the Keychain, replacing any existing key, and empties
    /// the buffer on success.
    func commit(to store: APIKeyStore) -> KeyCommitOutcome {
        guard hasDraft else {
            draft = ""                                  // whitespace-only: nothing worth keeping
            return .rejectedEmpty("Enter your ElevenLabs API key before pressing Save key.")
        }
        do {
            try store.save(draft)
            draft = ""                                  // committed → the buffer dies here
            return .saved
        } catch let error as APIKeyStoreError {
            return .failed(error.description)
        } catch {
            return .failed("The API key could not be saved. \(error)")
        }
    }

    func discard() { draft = "" }
}

/// Removes the stored key. Never reads it, and "there was nothing there" is a
/// benign outcome rather than an error.
func removeStoredKey(from store: APIKeyStore) -> KeyRemovalOutcome {
    do { return try store.delete() ? .removed : .nothingStored }
    catch let error as APIKeyStoreError { return .failed(error.description) }
    catch { return .failed("The API key could not be removed. \(error)") }
}
