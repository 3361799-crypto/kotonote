import Foundation

func isKanji(_ scalar: UnicodeScalar) -> Bool {
    let v = scalar.value
    return (0x4E00...0x9FFF).contains(v)
        || (0x3400...0x4DBF).contains(v)
        || v == 0x3005 // 々
        || v == 0x30F6 // ヶ
}

func isKana(_ scalar: UnicodeScalar) -> Bool {
    let v = scalar.value
    return (0x3040...0x309F).contains(v)
        || (0x30A0...0x30FF).contains(v)
        || v == 0x30FC
}

func katakanaToHiragana(_ s: String) -> String {
    let m = NSMutableString(string: s)
    CFStringTransform(m, nil, kCFStringTransformHiraganaKatakana, true)
    return m as String
}

/// Align surface (e.g. "追いかける" or "追い越す") with its hiragana reading ("おいかける" / "おいこす")
/// so only kanji runs get `[kana]` brackets: "追[お]いかける", "追[お]い越[こ]す".
func alignKanjiAndReading(surface: String, reading: String) -> String {
    let sChars = Array(surface)
    let rChars = Array(reading)
    if sChars.isEmpty || rChars.isEmpty { return surface }
    if !surface.unicodeScalars.contains(where: isKanji) { return surface }

    // 1. Strip matching leading kana
    var sStart = 0
    var rStart = 0
    while sStart < sChars.count && rStart < rChars.count {
        let ch = sChars[sStart]
        if let sc = ch.unicodeScalars.first, isKana(sc) {
            let h = katakanaToHiragana(String(ch))
            if h.count == 1, h.first == rChars[rStart] {
                sStart += 1
                rStart += 1
                continue
            }
        }
        break
    }

    // 2. Strip matching trailing kana (okurigana)
    var sEnd = sChars.count
    var rEnd = rChars.count
    while sEnd > sStart && rEnd > rStart {
        let ch = sChars[sEnd - 1]
        if let sc = ch.unicodeScalars.first, isKana(sc) {
            let h = katakanaToHiragana(String(ch))
            if h.count == 1, h.first == rChars[rEnd - 1] {
                sEnd -= 1
                rEnd -= 1
                continue
            }
        }
        break
    }

    let prefix = String(sChars[0..<sStart])
    let suffix = String(sChars[sEnd..<sChars.count])
    let midSurf = Array(sChars[sStart..<sEnd])
    let midRead = Array(rChars[rStart..<rEnd])

    if midSurf.isEmpty || midRead.isEmpty {
        return surface
    }

    // 3. Split internal kana bridge once if present (e.g., 追い越 -> 追 + い + 越)
    if let kanaIdx = midSurf.firstIndex(where: { ch in
        ch.unicodeScalars.first.map(isKana) ?? false
    }) {
        var kanaEnd = kanaIdx
        while kanaEnd < midSurf.count, (midSurf[kanaEnd].unicodeScalars.first.map(isKana) ?? false) {
            kanaEnd += 1
        }
        let anchor = Array(katakanaToHiragana(String(midSurf[kanaIdx..<kanaEnd])))
        if !anchor.isEmpty && kanaIdx > 0 && kanaEnd < midSurf.count {
            // Find anchor inside midRead (leaving at least 1 char before and after)
            if midRead.count >= anchor.count + 2 {
                for pos in 1...(midRead.count - anchor.count - 1) {
                    if Array(midRead[pos..<(pos + anchor.count)]) == anchor {
                        let left = alignKanjiAndReading(
                            surface: String(midSurf[0..<kanaIdx]),
                            reading: String(midRead[0..<pos])
                        )
                        let midKana = String(midSurf[kanaIdx..<kanaEnd])
                        let right = alignKanjiAndReading(
                            surface: String(midSurf[kanaEnd..<midSurf.count]),
                            reading: String(midRead[(pos + anchor.count)..<midRead.count])
                        )
                        return prefix + left + midKana + right + suffix
                    }
                }
            }
        }
    }

    let coreSurf = String(midSurf)
    let coreRead = String(midRead)
    if coreSurf == coreRead {
        return surface
    }
    return "\(prefix){\(coreSurf)|\(coreRead)}\(suffix)"
}

func annotateJapaneseSpan(_ text: String) -> String {
    guard text.unicodeScalars.contains(where: isKanji) else { return text }
    let cf = text as CFString
    let range = CFRangeMake(0, CFStringGetLength(cf))
    let locale = Locale(identifier: "ja_JP") as CFLocale
    guard let tok = CFStringTokenizerCreate(kCFAllocatorDefault, cf, range, kCFStringTokenizerUnitWord, locale) else {
        return text
    }

    var out = ""
    var pos = 0
    let ns = text as NSString

    while CFStringTokenizerAdvanceToNextToken(tok) != [] {
        let r = CFStringTokenizerGetCurrentTokenRange(tok)
        if r.location > pos {
            out += ns.substring(with: NSRange(location: pos, length: r.location - pos))
        }
        let surface = ns.substring(with: NSRange(location: r.location, length: r.length))
        if surface.unicodeScalars.contains(where: isKanji),
           let latin = CFStringTokenizerCopyCurrentTokenAttribute(tok, kCFStringTokenizerAttributeLatinTranscription) as? String {
            let m = NSMutableString(string: latin)
            CFStringTransform(m, nil, kCFStringTransformLatinHiragana, false)
            let kana = (m as String)
                .replacingOccurrences(of: " ", with: "")
                .replacingOccurrences(of: "'", with: "")
            if !kana.isEmpty {
                out += alignKanjiAndReading(surface: surface, reading: kana)
            } else {
                out += surface
            }
        } else {
            out += surface
        }
        pos = r.location + r.length
    }
    if pos < ns.length {
        out += ns.substring(from: pos)
    }
    return out
}

// Persistent JSON-lines server mode for sub-millisecond repeated annotation
if CommandLine.arguments.contains("--server") {
    setbuf(stdout, nil)
    while let line = readLine(strippingNewline: true) {
        if line.isEmpty { continue }
        var text = line
        if let data = line.data(using: .utf8),
           let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let t = obj["text"] as? String {
            text = t
        }
        let ruby = annotateJapaneseSpan(text)
        let resp: [String: Any] = ["ok": true, "ruby": ruby]
        if let outData = try? JSONSerialization.data(withJSONObject: resp),
           let outStr = String(data: outData, encoding: .utf8) {
            print(outStr)
        } else {
            print("{\"ok\":false,\"ruby\":\"\"}")
        }
    }
    exit(0)
}

guard CommandLine.arguments.count >= 2 else {
    fputs("Usage: kotonote-furigana <japanese-text> | --server\n", stderr)
    exit(2)
}

print(annotateJapaneseSpan(CommandLine.arguments[1]))
