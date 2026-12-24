import Foundation

/// How cox lines map onto recorded clips. The clip generator (ios/tools/voice/generate.py) mirrors these rules.
///
/// A line is looked up whole first. Failing that it is cut into pieces, after each sentence and at every "|"
/// (a join inside a sentence, as in "Target,|2 oh 5."), and each piece is looked up on its own.
enum VoiceLines {
    /// Recorded clips are 24 kHz mono, as Kokoro makes them.
    static let sampleRate = 24_000.0

    /// The lookup key for a line or a piece of one: lower case, single spaces, no trailing punctuation.
    static func key(_ text: String) -> String {
        var s = text.replacingOccurrences(of: "|", with: " ").lowercased()
            .split(whereSeparator: { $0 == " " || $0 == "\n" }).joined(separator: " ")
        while let last = s.last, ".!?,:".contains(last) { s.removeLast() }
        return s
    }

    static func pieces(_ text: String) -> [String] {
        var out: [String] = []
        for part in text.split(separator: "|") {
            var current = ""
            let chars = Array(part)
            for (i, c) in chars.enumerated() {
                current.append(c)
                let endOfSentence = ".!?".contains(c) && (i + 1 == chars.count || chars[i + 1] == " ")
                if endOfSentence {
                    out.append(current)
                    current = ""
                }
            }
            out.append(current)
        }
        return out.map { $0.trimmingCharacters(in: .whitespaces) }.filter { !key($0).isEmpty }
    }

    /// The text for the system voice, when a line has no clips.
    static func plain(_ text: String) -> String { text.replacingOccurrences(of: "|", with: " ") }

    /// Gaps are called the way a cox would: exact up close, to the nearest five further out.
    static func spokenGap(_ metres: Double) -> Int {
        let n = Int(abs(metres).rounded())
        return n <= 30 ? n : min(300, Int((Double(n) / 5).rounded()) * 5)
    }
}
