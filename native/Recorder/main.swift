import AVFoundation
import CoreAudio
import Foundation

// MARK: - Helpers

struct DeviceInfo: Codable {
    let uid: String
    let name: String
    let isDefault: Bool
}

struct PartMeta: Codable {
    let index: Int
    let filename: String
    let startSample: Int64
    var numSamples: Int64
}

struct AudioManifest: Codable {
    let sampleRate: Int
    let channels: Int
    let bitsPerSample: Int
    let segmentSeconds: Int
    var recording: Bool
    var totalSamples: Int64
    var durationSec: Double
    var lastSavedTs: Double
    var rms: Double
    var rmsDb: Double
    var diskFreeGb: Double
    var parts: [PartMeta]
}

func emitJSON(_ dict: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: dict, options: []),
       let line = String(data: data, encoding: .utf8) {
        fputs(line + "\n", stdout)
        fflush(stdout)
    }
}

func emitError(_ message: String) {
    emitJSON(["type": "error", "message": message, "ts": Date().timeIntervalSince1970])
}

func diskFreeGB(at path: String) -> Double {
    let url = URL(fileURLWithPath: path)
    if let values = try? url.resourceValues(forKeys: [.volumeAvailableCapacityForImportantUsageKey]),
       let bytes = values.volumeAvailableCapacityForImportantUsage {
        return Double(bytes) / 1_073_741_824.0
    }
    if let attrs = try? FileManager.default.attributesOfFileSystem(forPath: path),
       let free = attrs[.systemFreeSize] as? NSNumber {
        return free.doubleValue / 1_073_741_824.0
    }
    return -1.0
}

// MARK: - CoreAudio Device Listing

func listInputDevices() -> [DeviceInfo] {
    var defaultId = AudioDeviceID(0)
    var defaultAddr = AudioObjectPropertyAddress(
        mSelector: kAudioHardwarePropertyDefaultInputDevice,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain
    )
    var defaultSize = UInt32(MemoryLayout<AudioDeviceID>.size)
    AudioObjectGetPropertyData(
        AudioObjectID(kAudioObjectSystemObject),
        &defaultAddr,
        0,
        nil,
        &defaultSize,
        &defaultId
    )

    var propAddr = AudioObjectPropertyAddress(
        mSelector: kAudioHardwarePropertyDevices,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain
    )
    var dataSize: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(
        AudioObjectID(kAudioObjectSystemObject),
        &propAddr,
        0,
        nil,
        &dataSize
    ) == noErr else {
        return []
    }

    let count = Int(dataSize) / MemoryLayout<AudioDeviceID>.size
    var deviceIds = [AudioDeviceID](repeating: 0, count: count)
    guard AudioObjectGetPropertyData(
        AudioObjectID(kAudioObjectSystemObject),
        &propAddr,
        0,
        nil,
        &dataSize,
        &deviceIds
    ) == noErr else {
        return []
    }

    var results: [DeviceInfo] = []
    for devId in deviceIds {
        // Check input channels
        var streamAddr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreamConfiguration,
            mScope: kAudioDevicePropertyScopeInput,
            mElement: kAudioObjectPropertyElementMain
        )
        var streamSize: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(devId, &streamAddr, 0, nil, &streamSize) == noErr,
              streamSize > 0 else {
            continue
        }
        let rawPtr = UnsafeMutableRawPointer.allocate(
            byteCount: Int(streamSize),
            alignment: MemoryLayout<AudioBufferList>.alignment
        )
        defer { rawPtr.deallocate() }
        guard AudioObjectGetPropertyData(devId, &streamAddr, 0, nil, &streamSize, rawPtr) == noErr else {
            continue
        }
        let bufferList = rawPtr.assumingMemoryBound(to: AudioBufferList.self)
        let buffers = UnsafeMutableAudioBufferListPointer(bufferList)
        let inputChannels = buffers.reduce(0) { $0 + Int($1.mNumberChannels) }
        if inputChannels <= 0 { continue }

        // Name
        var nameRef: CFString = "" as CFString
        var nameSize = UInt32(MemoryLayout<CFString>.size)
        var nameAddr = AudioObjectPropertyAddress(
            mSelector: kAudioObjectPropertyName,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        _ = withUnsafeMutablePointer(to: &nameRef) { ptr in
            AudioObjectGetPropertyData(devId, &nameAddr, 0, nil, &nameSize, ptr)
        }

        // UID
        var uidRef: CFString = "" as CFString
        var uidSize = UInt32(MemoryLayout<CFString>.size)
        var uidAddr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyDeviceUID,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        _ = withUnsafeMutablePointer(to: &uidRef) { ptr in
            AudioObjectGetPropertyData(devId, &uidAddr, 0, nil, &uidSize, ptr)
        }

        results.append(DeviceInfo(
            uid: uidRef as String,
            name: nameRef as String,
            isDefault: devId == defaultId
        ))
    }
    return results
}

func findDeviceID(byUID targetUID: String) -> AudioDeviceID? {
    var propAddr = AudioObjectPropertyAddress(
        mSelector: kAudioHardwarePropertyDevices,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain
    )
    var dataSize: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(
        AudioObjectID(kAudioObjectSystemObject), &propAddr, 0, nil, &dataSize
    ) == noErr else { return nil }

    let count = Int(dataSize) / MemoryLayout<AudioDeviceID>.size
    var deviceIds = [AudioDeviceID](repeating: 0, count: count)
    guard AudioObjectGetPropertyData(
        AudioObjectID(kAudioObjectSystemObject), &propAddr, 0, nil, &dataSize, &deviceIds
    ) == noErr else { return nil }

    for devId in deviceIds {
        var uidRef: CFString = "" as CFString
        var uidSize = UInt32(MemoryLayout<CFString>.size)
        var uidAddr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyDeviceUID,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let status = withUnsafeMutablePointer(to: &uidRef) { ptr in
            AudioObjectGetPropertyData(devId, &uidAddr, 0, nil, &uidSize, ptr)
        }
        if status == noErr && (uidRef as String) == targetUID {
            return devId
        }
    }
    return nil
}

// MARK: - Rolling WAV Writer (Crash-Safe, Zero Race Condition)

final class RollingWavWriter {
    let sessionDir: String
    let audioDir: String
    let sampleRate: Int
    let segmentSeconds: Int
    let maxSamplesPerPart: Int64

    private let lock = NSLock()
    private var currentFD: Int32 = -1
    private var currentPartIndex: Int = 0
    private var currentPartSamples: Int64 = 0
    private var totalSamples: Int64 = 0
    private var parts: [PartMeta] = []
    private var lastHeaderFlushTs: Double = 0
    private var lastFsyncTs: Double = 0
    private var lastEmitTs: Double = 0
    private var latestRms: Double = 0
    private var latestRmsDb: Double = -60.0
    private var isStopped: Bool = false

    init(sessionDir: String, sampleRate: Int, segmentSeconds: Int) throws {
        self.sessionDir = sessionDir
        self.audioDir = (sessionDir as NSString).appendingPathComponent("audio")
        self.sampleRate = sampleRate
        self.segmentSeconds = max(10, segmentSeconds)
        self.maxSamplesPerPart = Int64(self.segmentSeconds) * Int64(sampleRate)

        try FileManager.default.createDirectory(atPath: audioDir, withIntermediateDirectories: true)
        try loadExistingStateIfAny()
        try openPartIfNeeded()
        writeManifest(recording: true)
    }

    private func loadExistingStateIfAny() throws {
        let manifestPath = (audioDir as NSString).appendingPathComponent("manifest.json")
        guard let data = FileManager.default.contents(atPath: manifestPath),
              let existing = try? JSONDecoder().decode(AudioManifest.self, from: data) else {
            return
        }
        self.parts = existing.parts
        self.totalSamples = existing.totalSamples
        self.currentPartIndex = existing.parts.count
        self.currentPartSamples = 0
    }

    private func makeWavHeader(dataBytes: UInt32) -> Data {
        var header = Data(capacity: 44)
        func appendLE32(_ v: UInt32) {
            var le = v.littleEndian
            withUnsafeBytes(of: &le) { header.append(contentsOf: $0) }
        }
        func appendLE16(_ v: UInt16) {
            var le = v.littleEndian
            withUnsafeBytes(of: &le) { header.append(contentsOf: $0) }
        }
        let channels: UInt16 = 1
        let bitsPerSample: UInt16 = 16
        let byteRate = UInt32(sampleRate) * UInt32(channels) * UInt32(bitsPerSample / 8)
        let blockAlign = channels * (bitsPerSample / 8)

        header.append(contentsOf: [0x52, 0x49, 0x46, 0x46]) // RIFF
        appendLE32(36 &+ dataBytes)
        header.append(contentsOf: [0x57, 0x41, 0x56, 0x45]) // WAVE
        header.append(contentsOf: [0x66, 0x6D, 0x74, 0x20]) // fmt 
        appendLE32(16)
        appendLE16(1) // PCM
        appendLE16(channels)
        appendLE32(UInt32(sampleRate))
        appendLE32(byteRate)
        appendLE16(blockAlign)
        appendLE16(bitsPerSample)
        header.append(contentsOf: [0x64, 0x61, 0x74, 0x61]) // data
        appendLE32(dataBytes)
        return header
    }

    private func openPartIfNeeded() throws {
        if currentFD >= 0 { return }
        let filename = String(format: "part_%04d.wav", currentPartIndex)
        let path = (audioDir as NSString).appendingPathComponent(filename)
        let fd = open(path, O_RDWR | O_CREAT | O_TRUNC, S_IRUSR | S_IWUSR | S_IRGRP | S_IROTH)
        if fd < 0 {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno), userInfo: [
                NSLocalizedDescriptionKey: "Cannot open wav file \(path)"
            ])
        }
        let header = makeWavHeader(dataBytes: 0)
        _ = header.withUnsafeBytes { raw in
            Darwin.write(fd, raw.baseAddress!, 44)
        }
        currentFD = fd
        currentPartSamples = 0
        parts.append(PartMeta(
            index: currentPartIndex,
            filename: filename,
            startSample: totalSamples,
            numSamples: 0
        ))
    }

    private func flushHeaderLocked(doFsync: Bool) {
        guard currentFD >= 0 else { return }
        let dataBytes = UInt32(min(Int64(UInt32.max - 44), currentPartSamples * 2))
        let header = makeWavHeader(dataBytes: dataBytes)
        _ = header.withUnsafeBytes { raw in
            pwrite(currentFD, raw.baseAddress!, 44, 0)
        }
        if doFsync {
            if fcntl(currentFD, F_FULLFSYNC) != 0 {
                fsync(currentFD)
            }
        }
        if !parts.isEmpty {
            parts[parts.count - 1].numSamples = currentPartSamples
        }
    }

    private func closeCurrentPartLocked() {
        if currentFD >= 0 {
            flushHeaderLocked(doFsync: true)
            close(currentFD)
            currentFD = -1
            currentPartIndex += 1
            currentPartSamples = 0
        }
    }

    private func writeManifest(recording: Bool) {
        let now = Date().timeIntervalSince1970
        let manifest = AudioManifest(
            sampleRate: sampleRate,
            channels: 1,
            bitsPerSample: 16,
            segmentSeconds: segmentSeconds,
            recording: recording,
            totalSamples: totalSamples,
            durationSec: Double(totalSamples) / Double(sampleRate),
            lastSavedTs: now,
            rms: latestRms,
            rmsDb: latestRmsDb,
            diskFreeGb: diskFreeGB(at: audioDir),
            parts: parts
        )
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        guard let data = try? encoder.encode(manifest) else { return }
        let tmpPath = (audioDir as NSString).appendingPathComponent("manifest.json.tmp")
        let finalPath = (audioDir as NSString).appendingPathComponent("manifest.json")
        if FileManager.default.createFile(atPath: tmpPath, contents: data) {
            rename(tmpPath, finalPath)
        }
    }

    func appendSamples(_ samples: UnsafeBufferPointer<Int16>) {
        guard samples.count > 0 else { return }
        lock.lock()
        defer { lock.unlock() }
        if isStopped { return }

        // Compute RMS
        var sumSq: Double = 0
        for i in 0..<samples.count {
            let v = Double(samples[i]) / 32768.0
            sumSq += v * v
        }
        let rms = sqrt(sumSq / Double(samples.count))
        latestRms = rms
        latestRmsDb = rms > 1e-6 ? max(-60.0, 20.0 * log10(rms)) : -60.0

        var offset = 0
        let totalCount = samples.count
        while offset < totalCount {
            do {
                try openPartIfNeeded()
            } catch {
                emitError("Failed to open WAV part: \(error.localizedDescription)")
                return
            }

            let remainingInPart = Int(maxSamplesPerPart - currentPartSamples)
            let toWrite = min(totalCount - offset, remainingInPart)
            let byteCount = toWrite * 2
            let base = UnsafeRawPointer(samples.baseAddress!.advanced(by: offset))

            var written = 0
            while written < byteCount {
                let n = Darwin.write(currentFD, base.advanced(by: written), byteCount - written)
                if n <= 0 {
                    emitError("Short write to WAV part: errno=\(errno)")
                    break
                }
                written += n
            }

            let samplesWritten = Int64(written / 2)
            currentPartSamples += samplesWritten
            totalSamples += samplesWritten
            offset += toWrite

            if currentPartSamples >= maxSamplesPerPart {
                closeCurrentPartLocked()
            }
        }

        let now = Date().timeIntervalSince1970
        let needFsync = (now - lastFsyncTs) >= 6.0
        if (now - lastHeaderFlushTs) >= 0.2 || needFsync {
            flushHeaderLocked(doFsync: needFsync)
            writeManifest(recording: true)
            lastHeaderFlushTs = now
            if needFsync { lastFsyncTs = now }
        }
        if (now - lastEmitTs) >= 0.12 {
            lastEmitTs = now
            emitJSON([
                "type": "progress",
                "recording": true,
                "total_samples": totalSamples,
                "duration_sec": Double(totalSamples) / Double(sampleRate),
                "part_index": max(0, parts.count - 1),
                "part_samples": currentPartSamples,
                "rms": latestRms,
                "rms_db": latestRmsDb,
                "last_saved_ts": now,
                "disk_free_gb": diskFreeGB(at: audioDir),
            ])
        }
    }

    func stop() -> (Int64, Double) {
        lock.lock()
        defer { lock.unlock() }
        if isStopped {
            return (totalSamples, Double(totalSamples) / Double(sampleRate))
        }
        isStopped = true
        closeCurrentPartLocked()
        writeManifest(recording: false)
        return (totalSamples, Double(totalSamples) / Double(sampleRate))
    }
}

// MARK: - Live Microphone Recorder

final class LiveMicRecorder {
    private let engine = AVAudioEngine()
    private let writer: RollingWavWriter
    private let sampleRate: Int
    private let deviceUID: String?
    private var converter: AVAudioConverter?
    private var targetFormat: AVAudioFormat
    private var configObserver: NSObjectProtocol?

    init(writer: RollingWavWriter, sampleRate: Int, deviceUID: String?) {
        self.writer = writer
        self.sampleRate = sampleRate
        // Pin to explicit UID, or snapshot the current default input UID at session start
        // so connecting AirPods mid-class won't silently hijack input to Bluetooth HFP
        if let uid = deviceUID, !uid.isEmpty {
            self.deviceUID = uid
        } else {
            self.deviceUID = listInputDevices().first(where: { $0.isDefault })?.uid
        }
        self.targetFormat = AVAudioFormat(
            commonFormat: .pcmFormatInt16,
            sampleRate: Double(sampleRate),
            channels: 1,
            interleaved: true
        )!
    }

    func start() throws {
        try configureAndStartEngine()
        configObserver = NotificationCenter.default.addObserver(
            forName: .AVAudioEngineConfigurationChange,
            object: engine,
            queue: nil
        ) { [weak self] _ in
            guard let self else { return }
            emitJSON(["type": "info", "message": "Audio device configuration changed; restarting capture"])
            self.engine.stop()
            self.engine.inputNode.removeTap(onBus: 0)
            do {
                try self.configureAndStartEngine()
            } catch {
                emitError("Failed to restart audio engine after device change: \(error.localizedDescription)")
            }
        }
    }

    private func configureAndStartEngine() throws {
        let inputNode = engine.inputNode
        if let uid = deviceUID, !uid.isEmpty, let devId = findDeviceID(byUID: uid), let audioUnit = inputNode.audioUnit {
            var mutableId = devId
            let status = AudioUnitSetProperty(
                audioUnit,
                kAudioOutputUnitProperty_CurrentDevice,
                kAudioUnitScope_Global,
                0,
                &mutableId,
                UInt32(MemoryLayout<AudioDeviceID>.size)
            )
            if status != noErr {
                emitJSON(["type": "warn", "message": "Could not bind device \(uid), using default input"])
            }
        }

        let inputFormat = inputNode.outputFormat(forBus: 0)
        guard inputFormat.sampleRate > 0 && inputFormat.channelCount > 0 else {
            throw NSError(domain: "KotoNoteRecorder", code: 2, userInfo: [
                NSLocalizedDescriptionKey: "Invalid microphone input format (check macOS Microphone permission)"
            ])
        }

        guard let conv = AVAudioConverter(from: inputFormat, to: targetFormat) else {
            throw NSError(domain: "KotoNoteRecorder", code: 3, userInfo: [
                NSLocalizedDescriptionKey: "Cannot create AVAudioConverter from \(inputFormat) to 16kHz Int16 mono"
            ])
        }
        self.converter = conv

        let tapBufferFrames = AVAudioFrameCount(inputFormat.sampleRate * 0.1) // ~100ms
        inputNode.installTap(onBus: 0, bufferSize: tapBufferFrames, format: inputFormat) { [weak self] buffer, _ in
            guard let self, let conv = self.converter else { return }
            let ratio = self.targetFormat.sampleRate / inputFormat.sampleRate
            let outCapacity = max(128, AVAudioFrameCount(ceil(Double(buffer.frameLength) * ratio)) + 64)
            guard let outBuffer = AVAudioPCMBuffer(pcmFormat: self.targetFormat, frameCapacity: outCapacity) else {
                return
            }

            var provided = false
            var convError: NSError?
            let status = conv.convert(to: outBuffer, error: &convError) { _, outStatus in
                if provided {
                    outStatus.pointee = .noDataNow
                    return nil
                }
                provided = true
                outStatus.pointee = .haveData
                return buffer
            }

            if status != .error, outBuffer.frameLength > 0, let channelData = outBuffer.int16ChannelData {
                let ptr = UnsafeBufferPointer(start: channelData[0], count: Int(outBuffer.frameLength))
                self.writer.appendSamples(ptr)
            }
        }

        engine.prepare()
        try engine.start()
        emitJSON([
            "type": "started",
            "mode": "microphone",
            "input_sample_rate": inputFormat.sampleRate,
            "input_channels": inputFormat.channelCount,
            "output_sample_rate": sampleRate,
            "pid": ProcessInfo.processInfo.processIdentifier,
        ])
    }

    func stop() {
        if let obs = configObserver {
            NotificationCenter.default.removeObserver(obs)
            configObserver = nil
        }
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
    }
}

// MARK: - Simulated WAV Replay (For Deterministic Testing)

func runSimulatedWav(path: String, writer: RollingWavWriter, sampleRate: Int, speed: Double, shouldStop: @escaping () -> Bool) throws {
    let url = URL(fileURLWithPath: path)
    let file = try AVAudioFile(forReading: url)
    let targetFormat = AVAudioFormat(
        commonFormat: .pcmFormatInt16,
        sampleRate: Double(sampleRate),
        channels: 1,
        interleaved: true
    )!
    let srcFormat = file.processingFormat
    guard let converter = AVAudioConverter(from: srcFormat, to: targetFormat) else {
        throw NSError(domain: "KotoNoteRecorder", code: 10, userInfo: [
            NSLocalizedDescriptionKey: "Cannot convert simulated audio file"
        ])
    }

    emitJSON([
        "type": "started",
        "mode": "simulate",
        "source": path,
        "output_sample_rate": sampleRate,
        "speed": speed,
        "pid": ProcessInfo.processInfo.processIdentifier,
    ])

    let chunkFrames = AVAudioFrameCount(srcFormat.sampleRate * 0.1)
    let clampedSpeed = max(0.25, speed)
    while !shouldStop() {
        guard let inBuf = AVAudioPCMBuffer(pcmFormat: srcFormat, frameCapacity: chunkFrames) else { break }
        do {
            try file.read(into: inBuf, frameCount: chunkFrames)
        } catch {
            break
        }
        if inBuf.frameLength == 0 { break }

        let ratio = targetFormat.sampleRate / srcFormat.sampleRate
        let outCap = max(128, AVAudioFrameCount(ceil(Double(inBuf.frameLength) * ratio)) + 64)
        guard let outBuf = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: outCap) else { break }

        var sent = false
        var err: NSError?
        converter.convert(to: outBuf, error: &err) { _, outStatus in
            if sent {
                outStatus.pointee = .noDataNow
                return nil
            }
            sent = true
            outStatus.pointee = .haveData
            return inBuf
        }
        if outBuf.frameLength > 0, let ch = outBuf.int16ChannelData {
            let ptr = UnsafeBufferPointer(start: ch[0], count: Int(outBuf.frameLength))
            writer.appendSamples(ptr)
            let sleepSec = (Double(outBuf.frameLength) / Double(sampleRate)) / clampedSpeed
            if sleepSec > 0.001 {
                Thread.sleep(forTimeInterval: sleepSec)
            }
        }
    }
}

// MARK: - CLI Entrypoint

func parseArgs() -> [String: String] {
    var result: [String: String] = [:]
    let args = CommandLine.arguments
    var i = 1
    while i < args.count {
        let a = args[i]
        if a.hasPrefix("--") {
            let key = String(a.dropFirst(2))
            if i + 1 < args.count && !args[i + 1].hasPrefix("--") {
                result[key] = args[i + 1]
                i += 2
            } else {
                result[key] = "true"
                i += 1
            }
        } else {
            i += 1
        }
    }
    return result
}

let args = parseArgs()

if args["list-devices"] != nil {
    let devices = listInputDevices()
    let encoder = JSONEncoder()
    encoder.keyEncodingStrategy = .convertToSnakeCase
    if let data = try? encoder.encode(devices), let text = String(data: data, encoding: .utf8) {
        print(text)
    } else {
        print("[]")
    }
    exit(0)
}

if args["check-permission"] != nil {
    let status = AVCaptureDevice.authorizationStatus(for: .audio)
    let str: String
    switch status {
    case .authorized: str = "authorized"
    case .notDetermined: str = "notDetermined"
    case .denied: str = "denied"
    case .restricted: str = "restricted"
    @unknown default: str = "unknown"
    }
    emitJSON(["type": "permission", "status": str])
    exit(0)
}

guard let sessionDir = args["session-dir"], !sessionDir.isEmpty else {
    fputs("Usage: kotonote-recorder --session-dir <dir> [--segment-seconds 600] [--sample-rate 16000] [--device-uid <uid>] [--simulate-wav <path>]\n", stderr)
    exit(2)
}

let segmentSeconds = Int(args["segment-seconds"] ?? "600") ?? 600
let sampleRate = Int(args["sample-rate"] ?? "16000") ?? 16000
let deviceUID = args["device-uid"]
let simulateWav = args["simulate-wav"]
let speed = Double(args["speed"] ?? "1.0") ?? 1.0
let maxSeconds = args["max-seconds"].flatMap { Double($0) }

// Write PID file and acquire exclusive flock so two recorders can never corrupt one session
let pidPath = (sessionDir as NSString).appendingPathComponent("recorder.pid")
let lockPath = (sessionDir as NSString).appendingPathComponent("recorder.lock")
try? FileManager.default.createDirectory(atPath: sessionDir, withIntermediateDirectories: true)
let lockFD = open(lockPath, O_CREAT | O_RDWR, S_IRUSR | S_IWUSR)
if lockFD < 0 || flock(lockFD, LOCK_EX | LOCK_NB) != 0 {
    emitError("Another kotonote-recorder instance is already recording in \(sessionDir)")
    exit(4)
}
try? "\(ProcessInfo.processInfo.processIdentifier)\n".write(toFile: pidPath, atomically: true, encoding: .utf8)

// Prevent macOS idle sleep during 4-hour lecture capture
let sleepActivity = ProcessInfo.processInfo.beginActivity(
    options: [.userInitiated, .idleSystemSleepDisabled],
    reason: "KotoNote continuous lecture audio capture"
)
_ = sleepActivity

let writer: RollingWavWriter
do {
    writer = try RollingWavWriter(sessionDir: sessionDir, sampleRate: sampleRate, segmentSeconds: segmentSeconds)
} catch {
    emitError("Failed to initialize WAV writer: \(error.localizedDescription)")
    exit(1)
}

var stopRequested = false
let stopSem = DispatchSemaphore(value: 0)

signal(SIGINT, SIG_IGN)
signal(SIGTERM, SIG_IGN)

let sigIntSource = DispatchSource.makeSignalSource(signal: SIGINT, queue: .global())
let sigTermSource = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .global())

func triggerStop() {
    if !stopRequested {
        stopRequested = true
        stopSem.signal()
    }
}

sigIntSource.setEventHandler { triggerStop() }
sigTermSource.setEventHandler { triggerStop() }
sigIntSource.resume()
sigTermSource.resume()

if let simPath = simulateWav {
    do {
        try runSimulatedWav(path: simPath, writer: writer, sampleRate: sampleRate, speed: speed) {
            stopRequested
        }
    } catch {
        emitError("Simulation failed: \(error.localizedDescription)")
    }
    let (samples, dur) = writer.stop()
    try? FileManager.default.removeItem(atPath: pidPath)
    emitJSON(["type": "stopped", "total_samples": samples, "duration_sec": dur])
    exit(0)
}

// Request microphone permission if not determined
let authStatus = AVCaptureDevice.authorizationStatus(for: .audio)
if authStatus == .notDetermined {
    let permSem = DispatchSemaphore(value: 0)
    var granted = false
    AVCaptureDevice.requestAccess(for: .audio) { ok in
        granted = ok
        permSem.signal()
    }
    permSem.wait()
    if !granted {
        emitError("Microphone permission denied by user")
        _ = writer.stop()
        try? FileManager.default.removeItem(atPath: pidPath)
        exit(3)
    }
} else if authStatus == .denied || authStatus == .restricted {
    emitError("Microphone permission is denied or restricted. Enable it in System Settings -> Privacy & Security -> Microphone.")
    _ = writer.stop()
    try? FileManager.default.removeItem(atPath: pidPath)
    exit(3)
}

let recorder = LiveMicRecorder(writer: writer, sampleRate: sampleRate, deviceUID: deviceUID)
do {
    try recorder.start()
} catch {
    emitError("Failed to start microphone recorder: \(error.localizedDescription)")
    _ = writer.stop()
    try? FileManager.default.removeItem(atPath: pidPath)
    exit(1)
}

if let maxSec = maxSeconds, maxSec > 0 {
    DispatchQueue.global().asyncAfter(deadline: .now() + maxSec) {
        triggerStop()
    }
}

stopSem.wait()
recorder.stop()
let (samples, dur) = writer.stop()
try? FileManager.default.removeItem(atPath: pidPath)
emitJSON(["type": "stopped", "total_samples": samples, "duration_sec": dur])
exit(0)
