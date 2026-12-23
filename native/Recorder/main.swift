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
    /// Wall-clock outages. Audio positions never include them, so they are recorded separately.
    var interruptions: [Interruption]?
}

struct Interruption: Codable {
    let atSample: Int64
    let startTs: Double
    let endTs: Double
    let reason: String
}

// MARK: - Telemetry (best effort: must never block or kill capture)

/// The backend may die (closed pipe) or hang (full pipe). manifest.json on disk is the source of truth;
/// stdout is only a hint, so lines are dropped rather than waited for.
final class Telemetry {
    static let shared = Telemetry()
    private let lock = NSLock()
    private var leftover: [UInt8] = []

    func makeNonBlocking() {
        signal(SIGPIPE, SIG_IGN)
        var st = stat()
        if fstat(STDOUT_FILENO, &st) == 0, (st.st_mode & S_IFMT) == S_IFIFO {
            _ = fcntl(STDOUT_FILENO, F_SETFL, fcntl(STDOUT_FILENO, F_GETFL) | O_NONBLOCK)
        }
    }

    func send(_ line: [UInt8]) {
        lock.lock()
        defer { lock.unlock() }
        // Finish a partially written line first so the reader never sees two lines glued together
        leftover = unwritten(of: leftover)
        guard leftover.isEmpty else { return }
        let rest = unwritten(of: line)
        leftover = rest.count == line.count ? [] : rest
    }

    private func unwritten(of bytes: [UInt8]) -> [UInt8] {
        var offset = 0
        while offset < bytes.count {
            let n = bytes.withUnsafeBytes { Darwin.write(STDOUT_FILENO, $0.baseAddress! + offset, bytes.count - offset) }
            if n > 0 { offset += n } else if n < 0 && errno == EINTR { continue } else { break }
        }
        return Array(bytes[offset...])
    }
}

func emitJSON(_ dict: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: dict, options: []) {
        Telemetry.shared.send([UInt8](data) + [0x0A])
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

func builtInInputUID() -> String? {
    for dev in listInputDevices() {
        guard let id = findDeviceID(byUID: dev.uid) else { continue }
        var transport: UInt32 = 0
        var size = UInt32(MemoryLayout<UInt32>.size)
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyTransportType,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        if AudioObjectGetPropertyData(id, &addr, 0, nil, &size, &transport) == noErr,
           transport == kAudioDeviceTransportTypeBuiltIn {
            return dev.uid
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
    private var interruptions: [Interruption] = []
    private var resumedAfter: Double?  // when earlier audio ended, until the first new sample arrives
    private var storedAnything = false
    private var lastWriteErrorTs: Double = 0
    private var cachedDiskFreeGb: Double = -1
    private var lastDiskCheckTs: Double = 0

    init(sessionDir: String, sampleRate: Int, segmentSeconds: Int) throws {
        self.sessionDir = sessionDir
        self.audioDir = (sessionDir as NSString).appendingPathComponent("audio")
        self.sampleRate = sampleRate
        self.segmentSeconds = max(10, segmentSeconds)
        self.maxSamplesPerPart = Int64(self.segmentSeconds) * Int64(sampleRate)

        try FileManager.default.createDirectory(atPath: audioDir, withIntermediateDirectories: true)
        cachedDiskFreeGb = diskFreeGB(at: audioDir)
        lastDiskCheckTs = Date().timeIntervalSince1970
        // Parts are created when sound arrives, so failed starts leave no empty files behind
        if !loadExistingState() { writeManifest(recording: true) }
    }

    /// Resume a session without ever touching audio that is already on disk.
    /// Files are authoritative: the manifest may be missing, unreadable, or slightly behind them.
    /// Returns whether a readable manifest was found.
    private func loadExistingState() -> Bool {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let manifestPath = (audioDir as NSString).appendingPathComponent("manifest.json")
        let previous = FileManager.default.contents(atPath: manifestPath)
            .flatMap { try? decoder.decode(AudioManifest.self, from: $0) }

        var samplesOnDisk: [Int: Int64] = [:]
        var lastModified = 0.0
        for name in (try? FileManager.default.contentsOfDirectory(atPath: audioDir)) ?? [] {
            guard name.hasPrefix("part_"), name.hasSuffix(".wav"),
                  let index = Int(name.dropFirst(5).dropLast(4)) else { continue }
            let attrs = try? FileManager.default.attributesOfItem(atPath: (audioDir as NSString).appendingPathComponent(name))
            let bytes = (attrs?[.size] as? NSNumber)?.int64Value ?? 0
            samplesOnDisk[index] = max(0, (bytes - 44) / 2)
            lastModified = max(lastModified, (attrs?[.modificationDate] as? Date)?.timeIntervalSince1970 ?? 0)
        }

        let known = Dictionary(uniqueKeysWithValues: (previous?.parts ?? []).map { ($0.index, $0.numSamples) })
        var start: Int64 = 0
        for index in Set(known.keys).union(samplesOnDisk.keys).sorted() {
            // Take the larger count so positions already handed to transcription never move backwards
            let count = max(known[index] ?? 0, samplesOnDisk[index] ?? 0)
            let filename = String(format: "part_%04d.wav", index)
            parts.append(PartMeta(index: index, filename: filename, startSample: start, numSamples: count))
            repairHeader(filename: filename, samples: samplesOnDisk[index])
            start += count
            currentPartIndex = index + 1
        }
        totalSamples = start
        interruptions = previous?.interruptions ?? []
        if totalSamples > 0 { resumedAfter = max(previous?.lastSavedTs ?? 0, lastModified) }
        return previous != nil
    }

    private func repairHeader(filename: String, samples: Int64?) {
        guard let samples else { return }
        let fd = open((audioDir as NSString).appendingPathComponent(filename), O_WRONLY)
        guard fd >= 0 else { return }
        defer { close(fd) }
        let header = makeWavHeader(dataBytes: UInt32(min(Int64(UInt32.max - 44), samples * 2)))
        _ = header.withUnsafeBytes { pwrite(fd, $0.baseAddress!, 44, 0) }
    }

    func noteInterruption(startTs: Double, endTs: Double, reason: String) {
        lock.lock()
        defer { lock.unlock() }
        if isStopped { return }
        interruptions.append(Interruption(atSample: totalSamples, startTs: startTs, endTs: endTs, reason: reason))
        writeManifest(recording: true)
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
        // O_EXCL: fail loudly rather than ever truncating recorded audio
        let fd = open(path, O_RDWR | O_CREAT | O_EXCL, S_IRUSR | S_IWUSR | S_IRGRP | S_IROTH)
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
            diskFreeGb: cachedDiskFreeGb,
            parts: parts,
            interruptions: interruptions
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

    /// Asking macOS for free space can be slow, so never do it on the capture path.
    private func refreshDiskFreeIfStaleLocked(now: Double) {
        guard now - lastDiskCheckTs >= 15 else { return }
        lastDiskCheckTs = now
        DispatchQueue.global(qos: .utility).async { [weak self] in
            guard let self else { return }
            let free = diskFreeGB(at: self.audioDir)
            self.lock.lock()
            self.cachedDiskFreeGb = free
            self.lock.unlock()
        }
    }

    func appendSamples(_ samples: UnsafeBufferPointer<Int16>) {
        guard samples.count > 0 else { return }
        // Telemetry goes out only after the lock is released
        for event in storeSamples(samples) { emitJSON(event) }
    }

    private func storeSamples(_ samples: UnsafeBufferPointer<Int16>) -> [[String: Any]] {
        var events: [[String: Any]] = []
        lock.lock()
        defer { lock.unlock() }
        if isStopped { return events }

        func reportWriteError(_ message: String) {
            let now = Date().timeIntervalSince1970
            guard now - lastWriteErrorTs >= 5 else { return }
            lastWriteErrorTs = now
            events.append(["type": "error", "message": message, "ts": now])
        }

        if let endedAt = resumedAfter {
            resumedAfter = nil
            interruptions.append(Interruption(
                atSample: totalSamples,
                startTs: endedAt,
                endTs: Date().timeIntervalSince1970,
                reason: "recorder_restarted"
            ))
        }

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
                reportWriteError("Failed to open WAV part: \(error.localizedDescription)")
                return events
            }

            let remainingInPart = Int(maxSamplesPerPart - currentPartSamples)
            let toWrite = min(totalCount - offset, remainingInPart)
            let byteCount = toWrite * 2
            let base = UnsafeRawPointer(samples.baseAddress!.advanced(by: offset))

            var written = 0
            while written < byteCount {
                // Explicit offsets keep samples aligned even after a partial write on a full disk
                let position = off_t(44 + currentPartSamples * 2) + off_t(written)
                let n = pwrite(currentFD, base.advanced(by: written), byteCount - written, position)
                if n < 0 && errno == EINTR { continue }
                if n <= 0 {
                    reportWriteError("Short write to WAV part: errno=\(errno)")
                    break
                }
                written += n
            }

            let samplesWritten = Int64(written / 2)
            currentPartSamples += samplesWritten
            totalSamples += samplesWritten
            storedAnything = storedAnything || samplesWritten > 0
            offset += toWrite

            if currentPartSamples >= maxSamplesPerPart {
                closeCurrentPartLocked()
            }
        }

        let now = Date().timeIntervalSince1970
        refreshDiskFreeIfStaleLocked(now: now)
        let needFsync = (now - lastFsyncTs) >= 6.0
        if (now - lastHeaderFlushTs) >= 0.2 || needFsync {
            flushHeaderLocked(doFsync: needFsync)
            writeManifest(recording: true)
            lastHeaderFlushTs = now
            if needFsync { lastFsyncTs = now }
        }
        if (now - lastEmitTs) >= 0.12 {
            lastEmitTs = now
            events.append([
                "type": "progress",
                "recording": true,
                "total_samples": totalSamples,
                "duration_sec": Double(totalSamples) / Double(sampleRate),
                "part_index": max(0, parts.count - 1),
                "part_samples": currentPartSamples,
                "rms": latestRms,
                "rms_db": latestRmsDb,
                "last_saved_ts": now,
                "disk_free_gb": cachedDiskFreeGb,
            ])
        }
        return events
    }

    func stop() -> (Int64, Double) {
        lock.lock()
        defer { lock.unlock() }
        if isStopped {
            return (totalSamples, Double(totalSamples) / Double(sampleRate))
        }
        isStopped = true
        closeCurrentPartLocked()
        // Without new audio, keep the previous manifest: its save time marks when the outage began
        if storedAnything || totalSamples == 0 { writeManifest(recording: false) }
        return (totalSamples, Double(totalSamples) / Double(sampleRate))
    }
}

// MARK: - Live Microphone Recorder

/// Decides which microphone to use. Pure logic, so it can be tested without audio hardware.
struct MicrophonePolicy {
    enum Choice: String { case pinned, fallback, wait }
    static let fallbackAfter = 5.0  // a pinned mic may vanish briefly while macOS reconfigures
    static let returnAfter = 3.0    // require a stable return so a loose plug does not cause flapping

    private var pinnedSeen = false
    private var usingFallback = false
    private var missingSince: Double?
    private var backSince: Double?

    mutating func choose(now: Double, pinnedPresent: Bool) -> Choice {
        if pinnedPresent {
            pinnedSeen = true
            missingSince = nil
            guard usingFallback else { return .pinned }
            backSince = backSince ?? now
            if now - backSince! >= Self.returnAfter {
                usingFallback = false
                backSince = nil
                return .pinned
            }
            return .fallback
        }
        backSince = nil
        if usingFallback { return .fallback }
        missingSince = missingSince ?? now
        if !pinnedSeen || now - missingSince! >= Self.fallbackAfter {
            usingFallback = true
            return .fallback
        }
        return .wait
    }
}

/// Keeps a microphone running for the whole class: checked every second, rebuilt whenever it stops delivering audio.
final class LiveMicRecorder {
    private static let silentEngineLimit = 3.0

    private let writer: RollingWavWriter
    private let pinnedUID: String?
    private let targetFormat: AVAudioFormat
    private let control = DispatchQueue(label: "kotonote.capture.control")
    private var timer: DispatchSourceTimer?
    private var policy = MicrophonePolicy()
    private var engine: AVAudioEngine?
    private var configObserver: NSObjectProtocol?
    private var activeUID: String?
    private var bindFailures = 0
    private var lastErrorTs = 0.0

    private let bufferLock = NSLock()
    private var lastBufferTs = 0.0
    private var lostSince: Double?

    init(writer: RollingWavWriter, sampleRate: Int, deviceUID: String?) {
        self.writer = writer
        // Pin to explicit UID, or snapshot the current default input UID at session start
        // so connecting AirPods mid-class won't silently hijack input to Bluetooth HFP
        if let uid = deviceUID, !uid.isEmpty {
            self.pinnedUID = uid
        } else {
            self.pinnedUID = listInputDevices().first(where: { $0.isDefault })?.uid
        }
        self.targetFormat = AVAudioFormat(
            commonFormat: .pcmFormatInt16,
            sampleRate: Double(sampleRate),
            channels: 1,
            interleaved: true
        )!
    }

    func start() {
        let t = DispatchSource.makeTimerSource(queue: control)
        t.schedule(deadline: .now(), repeating: 1.0)
        t.setEventHandler { [weak self] in self?.check() }
        timer = t
        t.resume()
    }

    func stop() {
        control.sync {
            timer?.cancel()
            timer = nil
            tearDownEngine()
        }
    }

    private func check() {
        let now = Date().timeIntervalSince1970
        let present = pinnedUID.map { findDeviceID(byUID: $0) != nil } ?? false
        let choice = policy.choose(now: now, pinnedPresent: present)

        bufferLock.lock()
        let delivering = now - lastBufferTs < Self.silentEngineLimit
        bufferLock.unlock()
        let healthy = delivering && engine?.isRunning == true

        let wantedUID: String?
        switch choice {
        case .wait:
            if !healthy { tearDownEngine() }
            return
        case .pinned:
            wantedUID = pinnedUID
        case .fallback:
            wantedUID = builtInInputUID() ?? listInputDevices().first(where: { $0.isDefault })?.uid
        }
        if healthy && wantedUID == activeUID { return }

        tearDownEngine()
        do {
            guard let uid = wantedUID else { throw captureError("No microphone is connected") }
            try startEngine(uid: uid)
            if choice == .fallback {
                emitJSON(["type": "warn", "code": "mic_fallback", "message": "Selected microphone unavailable; using built-in microphone"])
            }
        } catch {
            tearDownEngine()
            if now - lastErrorTs >= 10 {
                lastErrorTs = now
                emitError("Microphone unavailable, retrying every second: \(error.localizedDescription)")
            }
        }
    }

    private func captureError(_ message: String) -> NSError {
        NSError(domain: "KotoNoteRecorder", code: 2, userInfo: [NSLocalizedDescriptionKey: message])
    }

    private func tearDownEngine() {
        if let obs = configObserver {
            NotificationCenter.default.removeObserver(obs)
            configObserver = nil
        }
        guard let old = engine else { return }
        old.inputNode.removeTap(onBus: 0)
        old.stop()
        engine = nil
        activeUID = nil
        bufferLock.lock()
        if lostSince == nil && lastBufferTs > 0 { lostSince = lastBufferTs }
        bufferLock.unlock()
    }

    private func startEngine(uid: String) throws {
        // A fresh engine each time: one that lived through a device change can keep a stale format
        let fresh = AVAudioEngine()
        let input = fresh.inputNode
        guard var deviceID = findDeviceID(byUID: uid), let unit = input.audioUnit else {
            throw captureError("Microphone \(uid) disappeared")
        }
        let status = AudioUnitSetProperty(
            unit, kAudioOutputUnitProperty_CurrentDevice, kAudioUnitScope_Global, 0,
            &deviceID, UInt32(MemoryLayout<AudioDeviceID>.size)
        )
        if status != noErr {
            bindFailures += 1
            if bindFailures < 5 { throw captureError("Could not select microphone \(uid) (\(status))") }
            emitJSON(["type": "warn", "message": "Could not bind device \(uid), using default input"])
        } else {
            bindFailures = 0
        }

        let inputFormat = input.outputFormat(forBus: 0)
        guard inputFormat.sampleRate > 0 && inputFormat.channelCount > 0 else {
            throw captureError("Invalid microphone input format (check macOS Microphone permission)")
        }

        // The converter follows the real buffer format, which can differ from the one reported before start
        var converter: AVAudioConverter?
        input.installTap(onBus: 0, bufferSize: AVAudioFrameCount(inputFormat.sampleRate * 0.1), format: nil) { [weak self] buffer, _ in
            guard let self else { return }
            if converter == nil || converter!.inputFormat != buffer.format {
                converter = AVAudioConverter(from: buffer.format, to: self.targetFormat)
            }
            if let converter { self.consume(buffer, with: converter) }
        }
        engine = fresh
        activeUID = uid
        configObserver = NotificationCenter.default.addObserver(
            forName: .AVAudioEngineConfigurationChange, object: fresh, queue: nil
        ) { [weak self] _ in
            // macOS stops the engine itself when a restart is needed; check() sees that and rebuilds it
            self?.control.asyncAfter(deadline: .now() + 0.2) { self?.check() }
        }

        fresh.prepare()
        try fresh.start()
        bufferLock.lock()
        lastBufferTs = Date().timeIntervalSince1970  // grace period for the first buffer
        bufferLock.unlock()
        emitJSON([
            "type": "started",
            "mode": "microphone",
            "device_uid": uid,
            "input_sample_rate": inputFormat.sampleRate,
            "input_channels": inputFormat.channelCount,
            "output_sample_rate": targetFormat.sampleRate,
            "pid": ProcessInfo.processInfo.processIdentifier,
        ])
    }

    private func consume(_ buffer: AVAudioPCMBuffer, with converter: AVAudioConverter) {
        let ratio = targetFormat.sampleRate / buffer.format.sampleRate
        let capacity = max(128, AVAudioFrameCount(ceil(Double(buffer.frameLength) * ratio)) + 64)
        guard let out = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: capacity) else { return }
        var provided = false
        var convError: NSError?
        let status = converter.convert(to: out, error: &convError) { _, outStatus in
            if provided {
                outStatus.pointee = .noDataNow
                return nil
            }
            provided = true
            outStatus.pointee = .haveData
            return buffer
        }
        guard status != .error, out.frameLength > 0, let channel = out.int16ChannelData else { return }

        let now = Date().timeIntervalSince1970
        bufferLock.lock()
        let outageStart = lostSince
        lostSince = nil
        lastBufferTs = now
        bufferLock.unlock()
        if let outageStart, now - outageStart > 1.0 {
            writer.noteInterruption(startTs: outageStart, endTs: now, reason: "microphone_lost")
        }
        writer.appendSamples(UnsafeBufferPointer(start: channel[0], count: Int(out.frameLength)))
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

// Test hook: "1,0,0,1" = pinned mic present/absent, one entry per second
if let timeline = args["simulate-mic-presence"] {
    var policy = MicrophonePolicy()
    let choices = timeline.split(separator: ",").enumerated().map {
        policy.choose(now: Double($0.offset), pinnedPresent: $0.element == "1").rawValue
    }
    print(choices.joined(separator: ","))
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
let heartbeatFile = args["heartbeat-file"]
let heartbeatTimeout = Double(args["heartbeat-timeout-sec"] ?? "3600") ?? 3600

Telemetry.shared.makeNonBlocking()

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

// Capture outlives a backend crash on purpose, but must not run forever if nothing ever comes back for it
let heartbeatTimer = DispatchSource.makeTimerSource(queue: .global(qos: .utility))
if let heartbeatFile {
    let launchedAt = Date().timeIntervalSince1970
    heartbeatTimer.schedule(deadline: .now() + 5, repeating: 5)
    heartbeatTimer.setEventHandler {
        let attrs = try? FileManager.default.attributesOfItem(atPath: heartbeatFile)
        let beat = (attrs?[.modificationDate] as? Date)?.timeIntervalSince1970 ?? 0
        if Date().timeIntervalSince1970 - max(beat, launchedAt) > heartbeatTimeout { triggerStop() }
    }
    heartbeatTimer.resume()
}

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
    emitJSON(["type": "awaiting_permission"])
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
recorder.start()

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
