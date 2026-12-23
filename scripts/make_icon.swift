import Cocoa

func renderIcon(size: Int, outPath: String) {
    let s = CGFloat(size)
    let rep = NSBitmapImageRep(
        bitmapDataPlanes: nil,
        pixelsWide: size,
        pixelsHigh: size,
        bitsPerSample: 8,
        samplesPerPixel: 4,
        hasAlpha: true,
        isPlanar: false,
        colorSpaceName: .deviceRGB,
        bytesPerRow: 0,
        bitsPerPixel: 0
    )!
    rep.size = NSSize(width: s, height: s)

    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)

    // Rounded squircle background in calm Japanese Matcha/Pine green
    let inset = s * 0.08
    let rect = NSRect(x: inset, y: inset, width: s - inset * 2, height: s - inset * 2)
    let path = NSBezierPath(roundedRect: rect, xRadius: s * 0.22, yRadius: s * 0.22)

    let grad = NSGradient(
        starting: NSColor(calibratedRed: 0.14, green: 0.34, blue: 0.28, alpha: 1.0),
        ending: NSColor(calibratedRed: 0.22, green: 0.48, blue: 0.40, alpha: 1.0)
    )!
    grad.draw(in: path, angle: 65)

    // Subtle warm paper inner border
    NSColor(calibratedRed: 0.96, green: 0.94, blue: 0.89, alpha: 0.28).setStroke()
    path.lineWidth = max(1.0, s * 0.015)
    path.stroke()

    // Small warm accent dot (live recording spark)
    let dotSize = s * 0.11
    let dotRect = NSRect(x: s * 0.69, y: s * 0.69, width: dotSize, height: dotSize)
    NSColor(calibratedRed: 0.92, green: 0.42, blue: 0.36, alpha: 0.95).setFill()
    NSBezierPath(ovalIn: dotRect).fill()

    // Crisp kanji "言" in warm washi white
    let font = NSFont(name: "HiraginoSans-W6", size: s * 0.46) ?? NSFont.boldSystemFont(ofSize: s * 0.46)
    let attrs: [NSAttributedString.Key: Any] = [
        .font: font,
        .foregroundColor: NSColor(calibratedRed: 0.98, green: 0.97, blue: 0.94, alpha: 1.0),
    ]
    let str = NSAttributedString(string: "言", attributes: attrs)
    let strSize = str.size()
    let drawPt = NSPoint(x: (s - strSize.width) / 2.0, y: (s - strSize.height) / 2.0 - s * 0.02)
    str.draw(at: drawPt)

    NSGraphicsContext.restoreGraphicsState()

    let png = rep.representation(using: .png, properties: [:])!
    try! png.write(to: URL(fileURLWithPath: outPath))
}

let outPng = CommandLine.arguments[1]
renderIcon(size: 1024, outPath: outPng)
print("Generated 1024x1024 PNG at \(outPng)")
