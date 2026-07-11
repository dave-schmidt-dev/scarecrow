import AVFoundation
import CoreAudio
import Foundation

@_silgen_name("ScarecrowTapCapture")
private func ScarecrowTapCapture(_ seconds: Double, _ frames: UnsafeMutablePointer<UInt64>?, _ rms: UnsafeMutablePointer<Double>?) -> Int32

private final class MicProbe: NSObject, AVCaptureAudioDataOutputSampleBufferDelegate {
    private(set) var frames = 0
    private(set) var sumSquares = 0.0

    func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer,
                       from connection: AVCaptureConnection) {
        guard let block = CMSampleBufferGetDataBuffer(sampleBuffer) else { return }
        var length = 0
        var data: UnsafeMutablePointer<Int8>?
        guard CMBlockBufferGetDataPointer(block, atOffset: 0, lengthAtOffsetOut: nil,
                                          totalLengthOut: &length, dataPointerOut: &data) == noErr,
              let data else { return }
        let samples = data.withMemoryRebound(to: Int16.self, capacity: length / 2) { ptr in
            Array(UnsafeBufferPointer(start: ptr, count: length / 2))
        }
        for sample in samples {
            let value = Double(sample) / Double(Int16.max)
            sumSquares += value * value
        }
        frames += samples.count
    }

    var rms: Double { frames == 0 ? 0 : sqrt(sumSquares / Double(frames)) }
}

private let micProbe = MicProbe()
private let session = AVCaptureSession()
private let audioOutput = AVCaptureAudioDataOutput()
private let queue = DispatchQueue(label: "dev.zdelta.scarecrow.companion.mic-probe")
audioOutput.setSampleBufferDelegate(micProbe, queue: queue)

if let microphone = AVCaptureDevice.default(for: .audio),
   let input = try? AVCaptureDeviceInput(device: microphone), session.canAddInput(input),
   session.canAddOutput(audioOutput) {
    session.addInput(input)
    session.addOutput(audioOutput)
    session.startRunning()
}

private var tapFrames: UInt64 = 0
private var tapRMS = 0.0
let tapStatus = ScarecrowTapCapture(1.0, &tapFrames, &tapRMS)
RunLoop.current.run(until: Date().addingTimeInterval(1.0))
session.stopRunning()
// The delegate mutates MicProbe only on this serial queue. Draining it before
// reading makes the bounded health line deterministic rather than racing late
// audio buffers against result serialization.
queue.sync {}

// Zero frames/RMS is unavailable, denied, or silent playback — never a claim
// of permission. The parent companion grants only non-silent observed samples.
let result: [String: Any] = [
    "mic_frames": micProbe.frames,
    "mic_rms": micProbe.rms,
    "tap_frames": tapFrames,
    "tap_rms": tapRMS,
    "tap_api_status": Int(tapStatus),
    "ts": ISO8601DateFormatter().string(from: Date()),
]
let data = try JSONSerialization.data(withJSONObject: result, options: [.sortedKeys])
if let outputIndex = CommandLine.arguments.firstIndex(of: "--output"),
   CommandLine.arguments.indices.contains(outputIndex + 1) {
    let output = URL(fileURLWithPath: CommandLine.arguments[outputIndex + 1])
    try data.write(to: output, options: .atomic)
}
FileHandle.standardOutput.write(data)
FileHandle.standardOutput.write(Data("\n".utf8))
