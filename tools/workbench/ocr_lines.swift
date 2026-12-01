// 使用 macOS 自带的 Vision 在本机读取横排文字，坐标以原图左上角为原点。
import Foundation
import Vision

struct Line: Encodable {
    let text: String
    let firstTokenWidth: CGFloat?
    let confidence: Float
    let x, y, width, height: CGFloat
}

let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.recognitionLanguages = ["zh-Hans", "en-US"]
request.usesLanguageCorrection = false
let url = URL(fileURLWithPath: CommandLine.arguments[1])
try VNImageRequestHandler(url: url).perform([request])
let lines = (request.results ?? []).compactMap { observation -> Line? in
    guard let text = observation.topCandidates(1).first else { return nil }
    let box = observation.boundingBox
    let token = text.string.prefix { !$0.isWhitespace }
    let range = text.string.startIndex..<token.endIndex
    let firstTokenWidth = (try? text.boundingBox(for: range))?.boundingBox.maxX
    return Line(text: text.string, firstTokenWidth: firstTokenWidth.map { $0 - box.minX }, confidence: text.confidence,
                x: box.minX, y: 1 - box.maxY, width: box.width, height: box.height)
}
try FileHandle.standardOutput.write(contentsOf: JSONEncoder().encode(lines))
