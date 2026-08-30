import AVFoundation
import SoundAnalysis

final class CoughObserver: NSObject, SNResultsObserving {
    func request(_ request: SNRequest, didProduce result: SNResult) {
        guard let result = result as? SNClassificationResult else { return }
        for c in result.classifications.prefix(10) {
            let id = c.identifier.lowercased()
            guard id.contains("cough") || id.contains("throat_clear") else { continue }
            guard c.confidence > 0.45 else { continue }
            let ts = Date().timeIntervalSince1970
            print("{\"type\":\"\(c.identifier)\",\"confidence\":\(String(format:"%.3f",c.confidence)),\"ts\":\(String(format:"%.3f",ts))}")
            fflush(stdout)
        }
    }

    func request(_ request: SNRequest, didFailWithError error: Error) {
        fputs("[sound_classifier] analysis error: \(error)\n", stderr)
    }
}

let engine = AVAudioEngine()
let inputNode = engine.inputNode
let format = inputNode.outputFormat(forBus: 0)

let analyzeQueue = DispatchQueue(label: "jarvis.cough-analysis", qos: .userInteractive)
let streamAnalyzer = SNAudioStreamAnalyzer(format: format)

let request: SNClassifySoundRequest
do {
    request = try SNClassifySoundRequest(classifierIdentifier: .version1)
} catch {
    fputs("[sound_classifier] Failed to create SNClassifySoundRequest: \(error)\n", stderr)
    exit(1)
}

let observer = CoughObserver()
do {
    try streamAnalyzer.add(request, withObserver: observer)
} catch {
    fputs("[sound_classifier] Failed to add observer: \(error)\n", stderr)
    exit(1)
}

inputNode.installTap(onBus: 0, bufferSize: 8192, format: format) { buffer, time in
    analyzeQueue.async {
        streamAnalyzer.analyze(buffer, atAudioFramePosition: time.sampleTime)
    }
}

do {
    try engine.start()
} catch {
    fputs("[sound_classifier] Failed to start AVAudioEngine: \(error)\n", stderr)
    exit(1)
}

fputs("[sound_classifier] Listening for coughs...\n", stderr)
RunLoop.main.run()
