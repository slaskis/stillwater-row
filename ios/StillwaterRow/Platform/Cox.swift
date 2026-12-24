import AVFoundation

/// Recorded cox lines: clips rendered ahead of time with Kokoro (see ios/tools/voice/generate.py),
/// bundled in the Voice folder with a manifest that maps each line to its file.
struct VoiceBank {
    let name: String
    private let folder: URL
    private let clips: [String: String]

    init?(bundle: Bundle = .main) {
        struct Manifest: Decodable {
            let voice: String
            let clips: [String: String]
        }
        guard let folder = bundle.url(forResource: "Voice", withExtension: nil),
              let data = try? Data(contentsOf: folder.appendingPathComponent("manifest.json")),
              let manifest = try? JSONDecoder().decode(Manifest.self, from: data), !manifest.clips.isEmpty else { return nil }
        self.folder = folder
        name = manifest.voice
        clips = manifest.clips
    }

    /// The files that say this line: one for the whole line if it was recorded that way, otherwise one
    /// for each piece. Nil if any part of it has no clip.
    func files(for text: String) -> [URL]? {
        if let whole = clips[VoiceLines.key(text)] { return [folder.appendingPathComponent(whole)] }
        let pieces = VoiceLines.pieces(text)
        guard !pieces.isEmpty else { return nil }
        var out: [URL] = []
        for piece in pieces {
            guard let file = clips[VoiceLines.key(piece)] else { return nil }
            out.append(folder.appendingPathComponent(file))
        }
        return out
    }

    func buffers(for text: String) -> [AVAudioPCMBuffer]? {
        guard let files = files(for: text) else { return nil }
        var out: [AVAudioPCMBuffer] = []
        for url in files {
            guard let file = try? AVAudioFile(forReading: url), file.length > 0,
                  file.processingFormat.sampleRate == VoiceLines.sampleRate, file.processingFormat.channelCount == 1,
                  let buffer = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: AVAudioFrameCount(file.length)),
                  (try? file.read(into: buffer)) != nil, buffer.frameLength > 0 else { return nil }
            out.append(buffer)
        }
        return out
    }
}

/// The voice in your ear. Speaks from recorded clips where it has them and falls back to the best English
/// system voice for anything else. Other apps' audio and the game's music dip only while it is speaking.
@MainActor
final class Cox: NSObject {
    var enabled = true
    /// Plays the recorded clips. Without it everything goes to the system voice.
    weak var sound: SoundEngine?

    private let bank = VoiceBank()
    private let synth = AVSpeechSynthesizer()
    private let rivalSynth = AVSpeechSynthesizer()
    private var voice: AVSpeechSynthesisVoice?
    private var rivalVoice: AVSpeechSynthesisVoice?
    /// When each channel's clips finish (0 = cox, 1 = rival), on the system uptime clock.
    private var clipsEnd: [TimeInterval] = [0, 0]
    private var releaseToken = 0

    override init() {
        super.init()
        voice = Self.bestVoice()
        rivalVoice = Self.bestVoice(excluding: voice)
        synth.delegate = self
        rivalSynth.delegate = self
    }

    var voiceDescription: String {
        if let bank { return "\(bank.name), a recorded voice" }
        guard let voice else { return "System voice" }
        switch voice.quality {
        case .premium: return "\(voice.name) (Premium)"
        case .enhanced: return "\(voice.name) (Enhanced)"
        default: return voice.name
        }
    }

    var hasGoodVoice: Bool { bank != nil || voice.map { $0.quality == .premium || $0.quality == .enhanced } ?? false }

    func reloadVoice() {
        voice = Self.bestVoice()
        rivalVoice = Self.bestVoice(excluding: voice)
    }

    private var now: TimeInterval { ProcessInfo.processInfo.systemUptime }

    private func clipsPlaying(_ channel: Int) -> Bool { now < clipsEnd[channel] }

    private func activateAudio() {
        let session = AVAudioSession.sharedInstance()
        if SoundEngine.isRunning {
            // SoundEngine owns the active session. Only add ducking; keep the mode and never reactivate/deactivate.
            try? session.setCategory(.playback, mode: .default, options: [.mixWithOthers, .duckOthers])
        } else {
            try? session.setCategory(.playback, mode: .voicePrompt, options: [.mixWithOthers, .duckOthers])
            try? session.setActive(true)
        }
    }

    /// Plays a line from clips if every part of it was recorded.
    private func playClips(_ text: String, channel: Int) -> Bool {
        guard let sound, let buffers = bank?.buffers(for: text) else {
            #if DEBUG
            if bank != nil { print("Cox: no clip for \"\(text)\", using the system voice") }
            #endif
            return false
        }
        // Start the engine before touching the session, so the ducking below is added to a running session.
        guard let seconds = sound.speak(buffers, channel: channel) else { return false }
        activateAudio()
        sound.setDucked(true)
        clipsEnd[channel] = now + seconds
        releaseAudio(after: seconds)
        return true
    }

    private func stop(channel: Int) {
        (channel == 0 ? synth : rivalSynth).stopSpeaking(at: .immediate)
        sound?.stopSpeech(channel: channel)
        clipsEnd[channel] = 0
    }

    /// A regatta rival shouting across the water, in a different voice from the cox.
    func rivalSay(_ text: String) {
        guard enabled, !text.isEmpty, !rivalSynth.isSpeaking, !clipsPlaying(1) else { return }
        if playClips(text, channel: 1) { return }
        activateAudio()
        let u = AVSpeechUtterance(string: VoiceLines.plain(text))
        u.voice = rivalVoice ?? voice
        if rivalVoice == nil || rivalVoice?.identifier == voice?.identifier { u.pitchMultiplier = 1.3 }
        u.rate = AVSpeechUtteranceDefaultSpeechRate * 1.05
        rivalSynth.speak(u)
    }

    func stopAll() {
        stop(channel: 0)
        stop(channel: 1)
        releaseAudio(after: 0)
    }

    func say(_ text: String, interrupt: Bool = false) {
        guard enabled, !text.isEmpty else { return }
        if synth.isSpeaking || clipsPlaying(0) {
            guard interrupt else { return }
            stop(channel: 0)
        }
        if playClips(text, channel: 0) { return }
        activateAudio()
        let u = AVSpeechUtterance(string: VoiceLines.plain(text))
        u.voice = voice
        synth.speak(u)
    }

    static func pick(_ lines: [String]) -> String { lines.randomElement() ?? "" }

    static func bestVoice(excluding other: AVSpeechSynthesisVoice? = nil) -> AVSpeechSynthesisVoice? {
        let voices = AVSpeechSynthesisVoice.speechVoices().filter { $0.language.hasPrefix("en") && $0.identifier != other?.identifier }
        func score(_ v: AVSpeechSynthesisVoice) -> Int {
            var s = 0
            switch v.quality {
            case .premium: s += 6
            case .enhanced: s += 4
            default: break
            }
            if v.language == "en-GB" { s += 1 }
            if v.voiceTraits.contains(.isNoveltyVoice) { s -= 10 }
            return s
        }
        if other != nil { return voices.max { score($0) < score($1) } }
        return voices.max { score($0) < score($1) } ?? AVSpeechSynthesisVoice(language: "en-GB")
    }

    /// Lets other audio and the music come back up once nobody is speaking.
    private func releaseAudio(after seconds: TimeInterval = 0) {
        releaseToken += 1
        let token = releaseToken
        Task { @MainActor in
            try? await Task.sleep(for: .milliseconds(Int(seconds * 1000) + 400))
            guard token == self.releaseToken else { return }    // something newer is speaking, or will release
            guard !self.synth.isSpeaking, !self.rivalSynth.isSpeaking, !self.clipsPlaying(0), !self.clipsPlaying(1) else {
                self.releaseAudio(after: 0.5)
                return
            }
            self.sound?.setDucked(false)
            let session = AVAudioSession.sharedInstance()
            if SoundEngine.isRunning {
                // Engine still needs the session: drop ducking but stay active.
                try? session.setCategory(.playback, mode: .default, options: [.mixWithOthers])
            } else {
                try? session.setActive(false, options: .notifyOthersOnDeactivation)
            }
        }
    }
}

extension Cox: AVSpeechSynthesizerDelegate {
    nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) {
        Task { @MainActor in self.releaseAudio() }
    }

    nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
        Task { @MainActor in self.releaseAudio() }
    }
}
