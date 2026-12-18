# MacFoundry PDFExcerpt

Select text in Preview and choose **Window → Copy PDF Excerpt**. PDFExcerpt
copies the selection and a citation as a string. It does not modify the PDF.
For example, a selection on the second page, labelled `ii`, can produce:

```markdown
> A short passage

— [Report](<file:///Documents/Report.pdf>), p. 2 (label: ii)
```

The command uses the focused PDF view in the key document window. If that
window has no PDF view, it checks the main document. Panels, sheets and
document-modal windows are excluded. An empty or whitespace-only selection in
the key PDF disables copying instead of copying a background document. Other
selections retain their surrounding spaces. The document must allow copying.
For selections spanning multiple pages, the citation identifies the first
selected page. The title comes from PDF metadata, then the window title or
filename. A host command with the same title or identifier takes precedence.

| Setting | Default | Effect |
| --- | --- | --- |
| `format` | `"markdown"` | `"markdown"` quotes each line and links the title. `"plain"` puts the source URL on its own line. |
| `includePageNumber` | `true` | Include the one-based page index. Add a label only when it differs: page `2` reads `p. 2`, while `ii` reads `p. 2 (label: ii)`. |
| `includeSourcePath` | `true` | Include the window's represented URL or the PDF document URL. Turn off before sharing to omit the file path. |
| `menuTitle` | `"Copy PDF Excerpt"` | Rename the command immediately (1–80 Unicode code points). |

Updates merge into the current configuration. An unknown key, incorrect type
or invalid value rejects the whole patch. `metrics.lastExcerptPage` and
`metrics.lastExcerptLength` report the last successful copy's page and selected
text length in UTF-16 units, excluding formatting. Both start at zero. Status
contains no selected text or source URL. `metrics.menuItemInstalled` indicates
whether the command is present. Disable and unload remove the command even if
another hook prevents unloading; retry teardown once that hook is removed.

This clean-room MPL-2.0 implementation of the PDFReaderPlugin use case
(`name.guoc.excerptor.PDFReaderPlugin`) uses public PDFKit and AppKit APIs,
not upstream code or assets. The ABI v1 module `com.macfoundry.pdf-excerpt`
targets only `com.apple.Preview` and `com.macfoundry.ecosystem.batch2-fixture`
on macOS 14 or later. Preview uses the general pasteboard with the system's
normal Universal Clipboard behavior. Only the fixture uses a local-only,
unique pasteboard; it never writes to the general pasteboard.

Build on macOS with `make -C Modules/PDFExcerpt`. Run
`python3 -m unittest -v Tests/test_batch10_pdf_excerpt.py` for portable
manifest and configuration checks. On Apple silicon the same command also
builds and verifies both signed slices, then runs an offscreen PDFKit host
with an in-memory two-page PDF. The arm64e execution check requires a host
that permits signed arm64e executables. No Preview process is launched.
