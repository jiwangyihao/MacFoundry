# MacFoundry QTX Auto Play Fullscreen

A paused movie starts when its QuickTime Player window finishes entering full
screen. By default, a playing movie keeps its speed and leaving full screen
does not pause it. To pause only playback started by the module, set
`{"pauseOnExitFullscreen": true}`.

| Setting | Default | Effect |
| --- | --- | --- |
| `playOnEnterFullscreen` | `true` | Request playback on entry. |
| `pauseOnExitFullscreen` | `false` | Pause a playing movie as the window exits. |
| `onlyIfPaused` | `true` | Leave ongoing playback alone, including reverse playback and waiting for data. |
| `onlyPauseIfAutoStarted` | `true` | Limit exit pauses to the same window and player started on entry. Turn off to include manual playback. |

Settings apply to the next transition, not retroactively. Updates merge only
the supplied keys. Unknown keys, non-boolean values and non-object updates
reject the entire change. Disabling forgets active windows without changing
playback; enabling without a new configuration keeps your settings.

Only normal-level titled documents qualify. Panels, sheets, windows with an
attached sheet, document-modal and minimized windows are ignored. The module
skips hidden views and their descendants. It prefers a visible `AVPlayerView`;
only when none exists can a media view with its own numeric `rate` and
no-argument `play` and `pause` methods handle playback. If QuickTime exposes
neither, nothing happens. The module never sends keystrokes, selects menu items
or changes the active window.

On macOS 14 or later, approve QuickTime Player (`com.apple.QuickTimePlayerX`)
in MacFoundry. The only other permitted host is the dedicated Batch 2 fixture.
Status reports play and pause requests (`autoPlayedCount`, `autoPausedCount`)
and the current `trackedAutoStartedWindows` count. Exit, close or release of
the tracked player ends tracking.

Build with `./Scripts/macfoundry build-module Modules/QTXAutoPlayFullscreen`.
Run `python3 -m unittest -v Tests/test_batch11_qtx_auto_play_fullscreen.py`
for the portable contracts. On Apple silicon the test also builds signed
arm64 and arm64e slices and checks playback and unload in an offscreen AppKit
fixture on supported architectures. It never launches QuickTime Player or
switches Spaces.

Independent MPL-2.0 clean-room implementation for MacFoundry ABI v1, based on
the public feature description of [sjaek/QTXAutoPlayFullscreen](https://github.com/sjaek/QTXAutoPlayFullscreen).
No upstream code or assets are included.
