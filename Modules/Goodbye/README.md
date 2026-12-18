# MacFoundry Goodbye

An independent **MPL-2.0** remake of the last-window quit behavior described by
[MacEnhance/Goodbye](https://github.com/MacEnhance/Goodbye) (D36, upstream
`com.macenhance.Goodbye`). Upstream describes BSD-like terms; the exact license
is unconfirmed. No upstream source, binaries, artwork or other assets are included.

## Explicit opt-in

Build with `./Scripts/macfoundry build-module Modules/Goodbye`, then import the
package disabled. Review the digest and approve **one specific target** before
enabling it as described in the [SDK guide](../../SDK/README.md). TextEdit,
Preview and the batch 2 test host are separate eligible targets on macOS 14+.
Approving one does not enable the others. There is no global quit policy, process
search or historical blacklist. Leave this module off for apps you want to keep
running without a window.

## Behavior and differences

- `enabledOnLastWindowClose` (default `true`) only takes effect inside an enabled,
  approved host. Pausing it removes the observers and cancels any pending quit.
- Closing the last visible, titled, closable, normal-level document window starts
  a one-shot delay only if no other document window is open on screen or minimized
  in the Dock. Hiding or minimizing a window, starting with no windows, and closing
  only a panel do not trigger a quit. With `ignoreAuxiliaryPanels` (default `true`),
  panels, sheets, child windows and floating overlays do not block a quit. Set it to
  `false` to let other visible or minimized windows keep the app running too.
- `delayMs` is an integer from 0 to 5000 (default 250). Even 0 defers the decision
  until AppKit has had a chance to finish closing the window. A new qualifying
  window, a changed configuration, disable or unload cancels the pending request.
- `respectEditedDocuments` (default `true`) checks the other windows for edits at
  close, then checks remaining windows and the document controller before quitting.
  This lets AppKit finish discarding a document after you choose **Don't Save**.
  Turning the option off skips the extra veto, not AppKit's save or cancel handling.
  The host always decides whether to accept a quit request. A veto is not retried.

Run `python3 -m unittest Tests/test_batch5_goodbye.py -v` for manifest and config
validation. The macOS tests build both slices and use an offscreen AppKit host
that vetoes termination, then check that the image really unmaps. This does not
establish compatibility with a particular TextEdit or Preview version.
