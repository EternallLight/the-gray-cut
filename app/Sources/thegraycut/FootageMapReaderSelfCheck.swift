import Foundation

@MainActor
func runFootageMapReaderSelfCheck() async -> Bool {
    do {
        let cases = [
            (#"{"state":"mapped","done_s":360,"duration_s":360,"text":"0:00.0-0:59.9 Editor\n0:59.9-6:00.0 Browser"}"#,
             "Mapped", "0:00.0-0:59.9 Editor\n0:59.9-6:00.0 Browser"),
            (#"{"state":"partial","done_s":250,"duration_s":360,"text":"This footage is partly mapped. Only saved parts are shown.\n\n0:00.0-4:10.0 Editor"}"#,
             "Mapped 4:10 of 6:00", "This footage is partly mapped. Only saved parts are shown.\n\n0:00.0-4:10.0 Editor"),
            (#"{"state":"none","done_s":0,"duration_s":360,"text":"This footage has not been mapped yet."}"#,
             "Not mapped", "This footage has not been mapped yet.")
        ]
        for (wire, label, text) in cases {
            let reader = FootageMapReader()
            guard reader.document == nil, reader.error == nil else { throw AppError("The reader did not start loading") }
            let engine = EngineClient(requestHandler: { method, params in
                guard method == "footage.read", params?["media_id"] as? String == "media:screen" else {
                    throw AppError("Unexpected footage reader request: \(method) \(params ?? [:])")
                }
                return Data(wire.utf8)
            })
            await reader.load(mediaID: "media:screen", engine: engine)
            guard let document = reader.document, reader.error == nil else {
                throw AppError("The reader did not load: \(reader.error ?? "no document")")
            }
            guard document.label == label, document.text == text else {
                throw AppError("The sheet text was \(document.label): \(document.text)")
            }
        }
        let reader = FootageMapReader()
        let failed = EngineClient(requestHandler: { _, _ in throw RpcError(code: -32000, message: "The project is closed") })
        await reader.load(mediaID: "media:screen", engine: failed)
        guard reader.document == nil, reader.error == "The project is closed" else {
            throw AppError("The reader hid the engine error: \(reader.error ?? "none")")
        }
        await reader.load(mediaID: "media:screen", engine: nil)
        guard reader.document == nil, reader.error == "The engine is not running." else {
            throw AppError("The reader kept loading without an engine")
        }
        print("PASS footage map reader: request and media ID, loading, mapped and partial text, empty map, and engine errors")
        return true
    } catch {
        print("FAIL footage map reader: \(error)")
        return false
    }
}
