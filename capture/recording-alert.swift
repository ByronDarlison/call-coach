// Run directly with a local time, e.g. CCRecordingAlert 10:44. Closing stdin also closes the window.
import AppKit
import Foundation

final class RecordingPanel: NSPanel {
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
}

final class AlertContentView: NSView {
    private let cornerRadius: CGFloat = 14
    private let borderWidth: CGFloat = 2

    override func draw(_ dirtyRect: NSRect) {
        NSColor.windowBackgroundColor.setFill()
        NSBezierPath(roundedRect: bounds, xRadius: cornerRadius, yRadius: cornerRadius).fill()

        let inset = borderWidth / 2
        let border = NSBezierPath(roundedRect: bounds.insetBy(dx: inset, dy: inset),
                                  xRadius: cornerRadius - inset, yRadius: cornerRadius - inset)
        NSColor.systemRed.setStroke()
        border.lineWidth = borderWidth
        border.stroke()
    }

    override func viewDidChangeEffectiveAppearance() {
        super.viewDidChangeEffectiveAppearance()
        needsDisplay = true
    }
}

final class AlertController: NSObject {
    @objc func hide(_ sender: Any?) {
        NSApp.terminate(nil)
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let controller = AlertController()
let clock = CommandLine.arguments.dropFirst().first ?? DateFormatter.localizedString(from: Date(), dateStyle: .none, timeStyle: .short)
let title = "Call Coach is not recording"
let message = "It stopped at \(clock) and is still trying to restart. Your call is not affected. Nothing said now is being saved."
let width: CGFloat = 350
let panel = RecordingPanel(contentRect: NSRect(x: 0, y: 0, width: width, height: 160),
                           styleMask: [.borderless, .nonactivatingPanel],
                           backing: .buffered, defer: false)
panel.title = title
panel.titleVisibility = .hidden
panel.titlebarAppearsTransparent = true
// Draw the background and border from the same rounded shape, independent of native titlebar radii.
panel.isOpaque = false
panel.backgroundColor = .clear
panel.hasShadow = true
panel.isMovableByWindowBackground = true
panel.isFloatingPanel = true
panel.hidesOnDeactivate = false
panel.becomesKeyOnlyIfNeeded = true
panel.level = .screenSaver
panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
panel.sharingType = .none
panel.isReleasedWhenClosed = false

let padding: CGFloat = 20
let iconSize: CGFloat = 22
let iconSpacing: CGFloat = 12
let textWidth = width - 2 * padding - iconSize - iconSpacing

let icon = NSImageView()
icon.image = NSImage(systemSymbolName: "exclamationmark.triangle.fill", accessibilityDescription: "Warning")?
    .withSymbolConfiguration(.init(pointSize: iconSize, weight: .regular))
icon.contentTintColor = .systemRed
icon.imageScaling = .scaleProportionallyDown
icon.setAccessibilityElement(true)
icon.setAccessibilityLabel("Warning")

let heading = NSTextField(wrappingLabelWithString: title)
heading.font = .systemFont(ofSize: 16, weight: .semibold)
heading.textColor = NSColor(name: nil) { appearance in
    // System red on a light window background is too light for small text.
    appearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
        ? .systemRed : NSColor(srgbRed: 0.68, green: 0.07, blue: 0.10, alpha: 1)
}
heading.preferredMaxLayoutWidth = textWidth
let body = NSTextField(wrappingLabelWithString: message)
body.font = .systemFont(ofSize: 14)
body.textColor = .labelColor
body.preferredMaxLayoutWidth = textWidth
let button = NSButton(title: "Hide", target: controller, action: #selector(AlertController.hide(_:)))
button.bezelStyle = .rounded

let content = AlertContentView()
for view in [icon, heading, body, button] as [NSView] {
    view.translatesAutoresizingMaskIntoConstraints = false
    content.addSubview(view)
}
NSLayoutConstraint.activate([
    content.widthAnchor.constraint(equalToConstant: width),
    icon.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: padding),
    icon.topAnchor.constraint(equalTo: content.topAnchor, constant: padding),
    icon.widthAnchor.constraint(equalToConstant: iconSize),
    icon.heightAnchor.constraint(equalToConstant: iconSize),
    heading.leadingAnchor.constraint(equalTo: icon.trailingAnchor, constant: iconSpacing),
    heading.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -padding),
    heading.topAnchor.constraint(equalTo: icon.topAnchor),
    body.leadingAnchor.constraint(equalTo: heading.leadingAnchor),
    body.trailingAnchor.constraint(equalTo: heading.trailingAnchor),
    body.topAnchor.constraint(equalTo: heading.bottomAnchor, constant: 8),
    button.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -padding),
    button.topAnchor.constraint(equalTo: body.bottomAnchor, constant: 12),
    button.bottomAnchor.constraint(equalTo: content.bottomAnchor, constant: -16),
])
// Fit the window to the wrapped text and button before positioning it on screen.
let height = ceil(content.fittingSize.height)
panel.contentView = content
panel.setContentSize(NSSize(width: width, height: height))

if let screen = NSScreen.main {
    let frame = screen.visibleFrame
    panel.setFrameTopLeftPoint(NSPoint(x: frame.maxX - panel.frame.width - 16, y: frame.maxY - 16))
}

// The parent holds stdin open for as long as the interruption lasts. Also allow a direct
// invocation from Terminal (Ctrl-D closes the window) for a manual check.
DispatchQueue.global().async {
    while !FileHandle.standardInput.availableData.isEmpty {}
    DispatchQueue.main.async { NSApp.terminate(nil) }
}
panel.orderFrontRegardless()
app.run()
