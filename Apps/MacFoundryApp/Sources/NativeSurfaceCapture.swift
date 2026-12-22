import AppKit
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers

@MainActor
enum NativeSurfaceCapture {
    private enum Failure: LocalizedError {
        case unauthorized, missingDisplay, missingWindow, invalidSize, encoding

        var errorDescription: String? {
            switch self {
            case .unauthorized: return "Screen recording is not already authorized."
            case .missingDisplay: return "The main display is not available for capture."
            case .missingWindow: return "The requested MacFoundry window is not available for capture."
            case .invalidSize: return "The capture surface has no usable pixel dimensions."
            case .encoding: return "ImageIO could not encode the screenshot as PNG."
            }
        }
    }

    static func capture(display: Bool, window: NSWindow?, to url: URL) async throws -> [String: Any] {
        // Do not enumerate shareable content without an existing screen recording grant.
        guard CGPreflightScreenCaptureAccess() else { throw Failure.unauthorized }
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        let filter: SCContentFilter
        var metadata: [String: Any] = ["source": "ScreenCaptureKit.SCScreenshotManager"]
        if display {
            let id = CGMainDisplayID()
            guard let screen = content.displays.first(where: { $0.displayID == id }) else {
                throw Failure.missingDisplay
            }
            filter = SCContentFilter(display: screen, excludingWindows: [])
            metadata["display_id"] = id
        } else {
            let pid = ProcessInfo.processInfo.processIdentifier
            guard let window, window.isVisible,
                  let id = CGWindowID(exactly: window.windowNumber),
                  let target = content.windows.first(where: {
                      $0.windowID == id && $0.owningApplication?.processID == pid
                  }) else { throw Failure.missingWindow }
            filter = SCContentFilter(desktopIndependentWindow: target)
            metadata["window_id"] = id
            metadata["owner_pid"] = pid
        }

        let configuration = SCStreamConfiguration()
        let scale = CGFloat(filter.pointPixelScale)
        configuration.width = Int((filter.contentRect.width * scale).rounded())
        configuration.height = Int((filter.contentRect.height * scale).rounded())
        guard configuration.width > 0, configuration.height > 0 else { throw Failure.invalidSize }
        configuration.showsCursor = false
        configuration.ignoreShadowsSingleWindow = !display
        let image = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: configuration)
        let capturedAt = Date()

        guard let png = CFDataCreateMutable(nil, 0),
              let destination = CGImageDestinationCreateWithData(png, UTType.png.identifier as CFString, 1, nil) else {
            throw Failure.encoding
        }
        CGImageDestinationAddImage(destination, image, nil)
        guard CGImageDestinationFinalize(destination) else { throw Failure.encoding }
        try (png as Data).write(to: url, options: .withoutOverwriting)
        metadata["captured_at"] = capturedAt.ISO8601Format(.init(includingFractionalSeconds: true))
        metadata["width"] = image.width
        metadata["height"] = image.height
        return metadata
    }
}
