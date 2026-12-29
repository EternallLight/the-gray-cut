import CryptoKit
import Foundation

enum FolderExportDecision: Equatable { case write, unchanged, ask }

enum FolderExportOutcome: Equatable {
    case written(URL), unchanged(URL), kept(URL), folderMissing(URL), noFolder
}

enum FolderExport {
    static func digest(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    static func decision(existing: Data?, new: Data, lastDigest: String?) -> FolderExportDecision {
        guard let existing else { return .write }
        if existing == new { return .unchanged }
        return digest(existing) == lastDigest ? .write : .ask
    }
}
