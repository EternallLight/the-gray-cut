import Foundation

struct CameraRequest: Equatable {
    let sequence: String
    let fillRunID: String
    let revision: Int

    static func after(_ result: EditResult, method: String, tall: Bool) -> CameraRequest? {
        guard method == "broll.run", tall, let sequence = result.sequence, let runID = result.broll?.runId,
              let revision = result.broll?.revision,
              (result.broll?.results ?? []).reduce(0, { $0 + $1.clips.count }) > 0 else { return nil }
        return CameraRequest(sequence: sequence, fillRunID: runID, revision: revision)
    }
}

struct CameraReply: Decodable {
    let clips: Int
}

struct ShortCamera: Decodable, Equatable {
    let status: String
    let clips: Int
    let shots: Int
    let cost: ShortsCost
    let error: String?

    static func text(_ camera: ShortCamera) -> String {
        switch camera.status {
        case "framed": return "camera \(camera.clips) \(camera.clips == 1 ? "clip" : "clips")"
        case "nothing": return "The camera kept the plain view."
        case "stale": return "The camera did not run: the short changed after the Fill."
        case "cancelled": return "The camera was stopped."
        default: return "The camera did not run: \(camera.error ?? "it failed.")"
        }
    }
}

extension AppModel {
    func frameShort(_ request: CameraRequest, on engine: EngineClient) async -> ChatJobOutcome {
        var params = aiProviderParams()
        params["sequence"] = request.sequence
        params["fill_run_id"] = request.fillRunID
        params["revision"] = request.revision
        params["timeout"] = AppSettings.shared.aiMinutes * 60
        do {
            let result = try await engine.call("camera.run", params, as: EditResult.self)
            guard self.engine === engine else { throw CancellationError() }
            await applyEditResult(result)
            let clips = result.camera?.clips ?? 0
            return ChatJobOutcome(ok: true, text: clips > 0 ? "Framed \(clips) \(clips == 1 ? "clip" : "clips")."
                                                            : "The camera kept the plain view.")
        } catch {
            if cameraStopped || (error as? RpcError)?.code == -32004 {
                return ChatJobOutcome(ok: false, text: "The camera was stopped.")
            }
            let text = "The camera did not run: \(error)"
            if self.engine === engine { reportJobFailure(text) }
            return ChatJobOutcome(ok: false, text: text)
        }
    }

    func cancelCamera() {
        guard cameraRunning else { return }
        cameraStopped = true
        engine?.cancel()
    }
}
