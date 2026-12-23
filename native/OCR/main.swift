import Foundation
import Vision

guard CommandLine.arguments.count >= 2 else {
    fputs("Usage: kotonote-ocr <image_path>\n", stderr)
    exit(2)
}

let imagePath = CommandLine.arguments[1]
let imageURL = URL(fileURLWithPath: imagePath)

let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.usesLanguageCorrection = true
request.recognitionLanguages = ["ja-JP", "zh-Hans", "zh-Hant", "en-US"]

let handler = VNImageRequestHandler(url: imageURL, options: [:])
do {
    try handler.perform([request])
    let lines = (request.results ?? []).compactMap { obs in
        obs.topCandidates(1).first?.string
    }
    let payload: [String: Any] = ["ok": true, "lines": lines, "text": lines.joined(separator: "\n")]
    let data = try JSONSerialization.data(withJSONObject: payload, options: [])
    if let s = String(data: data, encoding: .utf8) {
        print(s)
    }
} catch {
    let payload: [String: Any] = ["ok": false, "error": error.localizedDescription]
    if let data = try? JSONSerialization.data(withJSONObject: payload),
       let s = String(data: data, encoding: .utf8) {
        print(s)
    }
    exit(1)
}
