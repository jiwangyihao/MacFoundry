# MacFoundry MEMiniMe

With `compact` set to `true` (the default), existing and newly presented AppKit
windows use `NSWindowToolbarStyleUnifiedCompact`. The module changes only the
window’s `toolbarStyle`. It keeps the host’s `NSToolbar`, items, metadata and
layout configuration intact. AppKit handles the resulting layout. Custom-drawn
title bars and toolbars are not supported.

If the host requests another style on the main thread, the toolbar stays compact
and the request is remembered. Setting `{"compact": false}`, disabling the module
or unloading it restores the latest requested style, or the original style if
there was no later request.

## Hosts and exclusions

Only TextEdit (`com.apple.TextEdit`), Preview (`com.apple.Preview`) and the
`com.macfoundry.ecosystem.batch2-fixture` host are eligible on macOS 14 or later.
Eligibility is not verification: execution in stock TextEdit and Preview remains
unverified. The host must load the SDK v1 module and service its main queue.

Other bundles are excluded by the explicit target list. To opt out in an eligible
host, set `compact` to `false` there. These controls replace the upstream blacklist
semantics, not its preference format. The module neither reads nor changes any
`MEMiniMeBlacklist` defaults.

Build with `./Scripts/macfoundry build-module Modules/MEMiniMe`. Use
`install-module`, `approve` for the intended target and digest, then `toggle-module`.

## Origin and license

This is an independent MPL-2.0 implementation based on the public
[MacEnhance/MEMiniMe README](https://github.com/MacEnhance/MEMiniMe/blob/master/readme.md).
The original project is [BSD-2-Clause](https://github.com/MacEnhance/MEMiniMe/blob/master/LICENSE).
No upstream code, binaries, artwork or other assets were copied.
