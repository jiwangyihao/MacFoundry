#if MF_READING_WIDTH
import Foundation

enum ReadingWidthPreview {
    static func run() -> Int32 {
        MFReadingWidth("Preview")
    }
}
#endif
