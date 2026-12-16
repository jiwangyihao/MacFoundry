// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
import Foundation

func canonical(_ url: URL) -> URL { url.standardizedFileURL.resolvingSymlinksInPath() }

struct B2DocumentBinding {
    let output: URL
    let document: URL
    init(root: URL, group: String, target: String) {
        output = root.appendingPathComponent(group).appendingPathComponent(target)
        document = canonical(output.appendingPathComponent(root.lastPathComponent + (target == "com.apple.Preview" ? ".pdf" : ".txt")))
    }
}
enum B2DocumentComparison {
    case unobserved
    case other
    case owned(URL)
}
func compareOwnedDocument(_ value: Any?, document: URL) -> B2DocumentComparison {
    var url: URL?
    if let text = value as? String { url = text.hasPrefix("file:") ? URL(string: text) : URL(fileURLWithPath: text) }
    else { url = value as? URL }
    guard let url else { return .unobserved }
    let actual = canonical(url)
    return actual == document ? .owned(actual) : .other
}

struct B2DocumentMatchCounts {
    let totalWindowCount: Int
    private(set) var readable = 0
    private(set) var unobserved = 0
    private(set) var matches = 0
    mutating func observe(_ comparison: B2DocumentComparison) -> URL? {
        switch comparison {
        case .unobserved: unobserved += 1; return nil
        case .other: readable += 1; return nil
        case .owned(let actual): readable += 1; matches += 1; return actual
        }
    }
    func facts(document: URL) -> [String: Any] {
        let state: String
        if totalWindowCount == 0 { state = "NO_WINDOWS" }
        else if readable == 0 { state = "NO_READABLE_DOCUMENTS" }
        else if matches == 0 { state = "NO_MATCH" }
        else if matches == 1 { state = "UNIQUE_MATCH" }
        else { state = "NONUNIQUE_MATCH" }
        return ["totalWindowCount": totalWindowCount, "readableDocumentAttributeCount": readable,
                "unobservedDocumentAttributeCount": unobserved, "exactMatchCount": matches,
                "nonMatchingDocumentCount": readable - matches, "documentComparisonState": state,
                "bindingCanonicalAtRead": canonical(document) == document]
    }
}
