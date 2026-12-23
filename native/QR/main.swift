import Foundation
import CoreImage
import ImageIO
import UniformTypeIdentifiers

guard CommandLine.arguments.count >= 2 else {
    fputs("Usage: kotonote-qr <text>\n", stderr)
    exit(2)
}

let text = CommandLine.arguments[1]
guard let data = text.data(using: .utf8),
      let filter = CIFilter(name: "CIQRCodeGenerator") else {
    fputs("Failed to create CIQRCodeGenerator\n", stderr)
    exit(1)
}
filter.setValue(data, forKey: "inputMessage")
filter.setValue("M", forKey: "inputCorrectionLevel")

guard let output = filter.outputImage else {
    fputs("CIQRCodeGenerator returned nil outputImage\n", stderr)
    exit(1)
}
let scale: CGFloat = 10.0
let scaled = output.transformed(by: CGAffineTransform(scaleX: scale, y: scale))
let context = CIContext(options: [.useSoftwareRenderer: true])
guard let cgImage = context.createCGImage(scaled, from: scaled.extent) else {
    fputs("CIContext.createCGImage failed\n", stderr)
    exit(1)
}

let pngData = NSMutableData()
guard let dest = CGImageDestinationCreateWithData(pngData, UTType.png.identifier as CFString, 1, nil) else {
    fputs("CGImageDestinationCreateWithData failed\n", stderr)
    exit(1)
}
CGImageDestinationAddImage(dest, cgImage, nil)
guard CGImageDestinationFinalize(dest) else {
    fputs("CGImageDestinationFinalize failed\n", stderr)
    exit(1)
}

print((pngData as Data).base64EncodedString())
