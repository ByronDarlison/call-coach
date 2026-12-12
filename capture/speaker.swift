import AppKit
import AudioToolbox
import AVFoundation
import CoreAudio
import Foundation

// Live-test speaker. One binary, three modes:
//   play <folder> [device name]  show a small window and play audio paths posted in the folder
//   volume <name> [0-1]          read or set an output device's scalar volume
//   mic-in-use <name>            print yes, no, missing, or unknown for that input device
// The play mode polls the folder so nothing has to keep a pipe open.
// A device name plays every file into that output. No device name uses the system default output.
// A file named quit asks the process to exit. A file ending in .play holds an audio path.

let args = CommandLine.arguments

func deviceIDs() -> [AudioDeviceID] {
    var address = AudioObjectPropertyAddress(
        mSelector: kAudioHardwarePropertyDevices,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain)
    var size: UInt32 = 0
    let system = AudioObjectID(kAudioObjectSystemObject)
    if AudioObjectGetPropertyDataSize(system, &address, 0, nil, &size) != 0 || size == 0 {
        return []
    }
    let count = Int(size) / MemoryLayout<AudioDeviceID>.size
    var ids = [AudioDeviceID](repeating: 0, count: count)
    if AudioObjectGetPropertyData(system, &address, 0, nil, &size, &ids) != 0 {
        return []
    }
    return ids
}

func deviceName(_ id: AudioDeviceID) -> String {
    var address = AudioObjectPropertyAddress(
        mSelector: kAudioObjectPropertyName,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain)
    var name: Unmanaged<CFString>?
    var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    if AudioObjectGetPropertyData(id, &address, 0, nil, &size, &name) != 0 {
        return ""
    }
    return (name?.takeRetainedValue() as String?) ?? ""
}

func matchingDevice(_ query: String) -> AudioDeviceID? {
    let named = deviceIDs().map { ($0, deviceName($0)) }
    if let exact = named.first(where: { $0.1 == query }) {
        return exact.0
    }
    if let folded = named.first(where: { $0.1.caseInsensitiveCompare(query) == .orderedSame }) {
        return folded.0
    }
    return named.first(where: { $0.1.range(of: query, options: .caseInsensitive) != nil })?.0
}

func volumeAddresses(_ id: AudioDeviceID) -> [AudioObjectPropertyAddress] {
    var found: [AudioObjectPropertyAddress] = []
    var seen = Set<UInt32>()
    for element in [UInt32(kAudioObjectPropertyElementMain), 1, 2] {
        if seen.contains(element) {
            continue
        }
        seen.insert(element)
        var address = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyVolumeScalar,
            mScope: kAudioDevicePropertyScopeOutput,
            mElement: element)
        if AudioObjectHasProperty(id, &address) {
            found.append(address)
        }
    }
    return found
}

func readVolume(_ id: AudioDeviceID, _ address: AudioObjectPropertyAddress) -> Float32? {
    var address = address
    var value: Float32 = 0
    var size = UInt32(MemoryLayout<Float32>.size)
    if AudioObjectGetPropertyData(id, &address, 0, nil, &size, &value) != 0 {
        return nil
    }
    return value
}

func writeVolume(_ id: AudioDeviceID, _ address: AudioObjectPropertyAddress, _ value: Float32) -> Bool {
    var address = address
    var value = value
    let size = UInt32(MemoryLayout<Float32>.size)
    return AudioObjectSetPropertyData(id, &address, 0, nil, size, &value) == 0
}

func runVolume() -> Never {
    guard args.count >= 3, let id = matchingDevice(args[2]) else {
        print("missing")
        exit(1)
    }
    let addresses = volumeAddresses(id)
    guard let first = addresses.first, var current = readVolume(id, first) else {
        print("missing")
        exit(1)
    }
    if args.count >= 4 {
        guard let next = Float32(args[3]), next >= 0, next <= 1 else {
            print("missing")
            exit(1)
        }
        for address in addresses {
            if !writeVolume(id, address, next) {
                print("missing")
                exit(1)
            }
        }
        current = readVolume(id, first) ?? next
    }
    print(String(format: "%.4f", current))
    exit(0)
}

func runningSomewhere(_ id: AudioDeviceID) -> String {
    let scopes = [kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyScopeInput]
    for scope in scopes {
        var address = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyDeviceIsRunningSomewhere,
            mScope: scope,
            mElement: kAudioObjectPropertyElementMain)
        if !AudioObjectHasProperty(id, &address) {
            continue
        }
        var value: UInt32 = 0
        var size = UInt32(MemoryLayout<UInt32>.size)
        if AudioObjectGetPropertyData(id, &address, 0, nil, &size, &value) == 0 {
            return value == 0 ? "no" : "yes"
        }
    }
    return "unknown"
}

func setOutputDevice(_ engine: AVAudioEngine, _ id: AudioDeviceID) -> Bool {
    if engine.outputNode.audioUnit == nil {
        engine.prepare()
    }
    guard let unit = engine.outputNode.audioUnit else {
        return false
    }
    var device = id
    let status = AudioUnitSetProperty(
        unit,
        kAudioOutputUnitProperty_CurrentDevice,
        kAudioUnitScope_Global,
        0,
        &device,
        UInt32(MemoryLayout<AudioDeviceID>.size))
    return status == noErr
}

func failOutput(_ name: String) -> Never {
    let line = "Output device not found: \(name)\n"
    FileHandle.standardError.write(Data(line.utf8))
    exit(1)
}

func runMicInUse() -> Never {
    guard args.count >= 3, let id = matchingDevice(args[2]) else {
        print("missing")
        exit(0)
    }
    print(runningSomewhere(id))
    exit(0)
}

final class Playlist: NSObject {
    let directory: String
    let engine: AVAudioEngine?
    let node: AVAudioPlayerNode?
    var player: AVAudioPlayer?
    var reading: AVAudioFile?
    var wired = false

    init(directory: String, engine: AVAudioEngine?, node: AVAudioPlayerNode?) {
        self.directory = directory
        self.engine = engine
        self.node = node
    }

    func playFile(_ target: String) {
        if let engine = engine, let node = node {
            guard let file = try? AVAudioFile(forReading: URL(fileURLWithPath: target)) else {
                return
            }
            reading = file
            if engine.isRunning {
                node.stop()
                engine.stop()
            }
            if wired {
                engine.disconnectNodeOutput(node)
            }
            engine.connect(node, to: engine.mainMixerNode, format: file.processingFormat)
            wired = true
            do {
                try engine.start()
            } catch {
                return
            }
            node.scheduleFile(file, at: nil, completionHandler: nil)
            node.play()
            return
        }
        if let next = try? AVAudioPlayer(contentsOf: URL(fileURLWithPath: target)) {
            player = next
            player?.play()
        }
    }

    @objc func poll() {
        let files = FileManager.default
        if files.fileExists(atPath: directory + "/quit") {
            exit(0)
        }
        let names = ((try? files.contentsOfDirectory(atPath: directory)) ?? []).sorted()
        for name in names where name.hasSuffix(".play") {
            let marker = directory + "/" + name
            if let audio = try? String(contentsOfFile: marker, encoding: .utf8) {
                let target = audio.trimmingCharacters(in: .whitespacesAndNewlines)
                if !target.isEmpty {
                    playFile(target)
                }
            }
            try? files.removeItem(atPath: marker)
        }
    }
}

func runPlay() -> Never {
    guard args.count >= 3 else {
        fputs("usage: speaker play <folder> [device name]\n", stderr)
        exit(2)
    }
    var routed: AVAudioEngine?
    var node: AVAudioPlayerNode?
    if args.count >= 4 {
        let wanted = args[3...].joined(separator: " ")
        guard let id = matchingDevice(wanted) else {
            failOutput(wanted)
        }
        let engine = AVAudioEngine()
        let player = AVAudioPlayerNode()
        engine.attach(player)
        if !setOutputDevice(engine, id) {
            failOutput(wanted)
        }
        routed = engine
        node = player
    }
    let playlist = Playlist(directory: args[2], engine: routed, node: node)
    Timer.scheduledTimer(timeInterval: 0.2, target: playlist, selector: #selector(Playlist.poll),
                         userInfo: nil, repeats: true)
    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)
    let window = NSWindow(
        contentRect: NSRect(x: 40, y: 40, width: 260, height: 50),
        styleMask: [.titled],
        backing: .buffered,
        defer: false)
    window.title = "Call Coach test speaker"
    window.orderFrontRegardless()
    app.run()
    exit(0)
}

if args.count >= 2 && args[1] == "volume" {
    runVolume()
}
if args.count >= 2 && args[1] == "mic-in-use" {
    runMicInUse()
}
if args.count >= 2 && args[1] == "play" {
    runPlay()
}
fputs("usage: speaker play <folder> [device name] | volume <name> [0-1] | mic-in-use <name>\n", stderr)
exit(2)
