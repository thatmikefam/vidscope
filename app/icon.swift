// Draws the vidscope icon: Ink tile, Caution Yellow lens with a Paper play mark.
// Usage: swift icon.swift out.png 1024
import AppKit

let args = CommandLine.arguments
let out = args[1]
let size = CGFloat(Double(args.count > 2 ? args[2] : "1024") ?? 1024)
func hex(_ s: String) -> NSColor {
    var v: UInt64 = 0
    Scanner(string: s.replacingOccurrences(of: "#", with: "")).scanHexInt64(&v)
    return NSColor(red: CGFloat((v >> 16) & 0xff) / 255, green: CGFloat((v >> 8) & 0xff) / 255,
                   blue: CGFloat(v & 0xff) / 255, alpha: 1)
}
let ink = hex("#0E0E0E"), paper = hex("#F4F1EA"), yellow = hex("#FFD60A")
let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: Int(size), pixelsHigh: Int(size),
                           bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
                           colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
NSGraphicsContext.saveGraphicsState()
NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
let u = size / 64
// macOS icon grid: 824/1024 tile, centered
let inset = size * 100 / 1024
let tile = NSRect(x: inset, y: inset, width: size - 2 * inset, height: size - 2 * inset)
ink.setFill()
NSBezierPath(roundedRect: tile, xRadius: tile.width * 0.225, yRadius: tile.width * 0.225).fill()
let s = tile.width / 64, ox = tile.minX, oy = tile.minY
func p(_ x: CGFloat, _ y: CGFloat) -> NSPoint { NSPoint(x: ox + x * s, y: oy + (64 - y) * s) }
yellow.setStroke()
let ring = NSBezierPath(ovalIn: NSRect(x: ox + 14 * s, y: oy + (64 - 42) * s, width: 28 * s, height: 28 * s))
ring.lineWidth = 6 * s
ring.stroke()
let handle = NSBezierPath()
handle.move(to: p(38, 38)); handle.line(to: p(52, 52))
handle.lineWidth = 7 * s
handle.lineCapStyle = .round
handle.stroke()
paper.setFill()
let tri = NSBezierPath()
tri.move(to: p(24, 21)); tri.line(to: p(35, 28)); tri.line(to: p(24, 35)); tri.close()
tri.fill()
_ = u
NSGraphicsContext.restoreGraphicsState()
try! rep.representation(using: .png, properties: [:])!.write(to: URL(fileURLWithPath: out))
