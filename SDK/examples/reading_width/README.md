# Reading Width — standalone source kit

This example builds a command-line host and its own `ReadingWidth.bundle` from source. Only the public ABI v1 header is needed. Keep the extracted directory layout intact; no checkout, MacFoundry framework, Manager or installed plugin is required. The source is licensed under MPL 2.0 (see `LICENSE` at the archive root).

## Build and check offline

Use macOS 14 or later with Xcode Command Line Tools and the macOS SDK. From the directory containing `reading-width-source.tar.gz`:

```sh
mkdir reading-width-kit &&
tar -xzf reading-width-source.tar.gz -C reading-width-kit &&
cd reading-width-kit/SDK/examples/reading_width &&
make test
```

`make test` builds and ad-hoc signs the local bundle and host, verifies their signatures, and runs the selection and ABI tests below. The `Rejecting ...` cases are intentional; a successful run ends with `Invalid selections and plugin paths rejected`. No open document or Accessibility (AX) access is needed.

## Check both document selections offline

Stay in the example directory. **Keep `--check-selection`**: omitting it with valid arguments starts an interactive AX session. These checks do not load the bundle, look up a process or open a document. PID `12` is a sample value; the files need not exist.

```sh
build/reading-width --check-selection TextEdit 12 "$PWD/notes.txt" 760
build/reading-width --check-selection Preview 12 "$PWD/book.pdf" 900
```

Each command prints `Valid selection` and exits `0`. The four arguments are the exact app name, a positive decimal PID (up to `2147483647`), a quoted absolute file path and an integer width in points (`480`–`4096` inclusive). Use digits only for both numbers. The extension is checked case-insensitively after resolving symlinks.

To see a rejection, try either mismatch separately:

```sh
build/reading-width --check-selection TextEdit 12 "$PWD/book.pdf" 760
build/reading-width --check-selection Preview 12 "$PWD/notes.txt" 900
```

Both print usage to stderr and exit `2`. Pair TextEdit with `.txt` and Preview with `.pdf`. If the pair is correct, check for a relative path, a bundle ID instead of the app name, PID `0`, or a width such as `479`, `4097` or `760pt`.

## Read the ABI v1 self-check

Repeat just the bundle check, without any document arguments:

```sh
build/reading-width --check
```

Look for `cycle=1` and `cycle=2` with the **same host PID** in one invocation. Each cycle loads the bundle into the command-line host, not into either document app. Read each cycle in order:

1. `before-init` and `after-rejections` show `sdkAbiVersion` 1, `modulePid` equal to the host PID, and `initialized` and `enabled` false. Negative codes are deliberate when they match `expected`, e.g. `wrong-abi=-4 expected=-4` and `missing-capability=-7 expected=-7`.
2. The probe echoes `challenge` `reading-width`. At `after-invalid-input`, `initialized` is true but `enabled` remains false. No target is active: `app` is empty and `pid`, `originalWidth` and `width` are zero.
3. `after-unload` returns to the initial state. `enable-after-unload=-6 expected=-6` confirms that initialization is required again. Each cycle must finish with `result=0 unload=0 shutdown=0` and `dlclose=0 RTLD_NOLOAD=present->NULL`: the module reset and the image is no longer loaded.

Require both cycles and exit `0`. A failed cycle stops the check with exit `1`; look for the first mismatch or missing phase. For `Missing or modified ReadingWidth.bundle`, rebuild the host and bundle together with `make clean` then `make test` (save any generated archive first). The host checks the adjacent regular file against its built-in SHA-256 digest before loading; there is no `--plugin` override.

## What offline success does not prove

Neither check tests window matching, resizing or restoration. A live session needs the actual system app's PID and exactly one standard, resizable window whose `AXDocument` resolves to the selected file. A matching title is insufficient. Minimized, full-screen, tab-group or sheet windows are rejected. The guard and plugin must observe the same app launch and frame before resizing.

The host passes the resolved path to the guard. Live selection requires a regular file and an absolute AX path or local file URL without credentials, port, query or fragment. Before each width change, including recovery, the writer checks the system app, PID, launch time, document path and file identity (device and inode). A different document with the same title does not qualify. Replacing the file, including via an atomic save, can prevent restoration. AX checks and writes are separate calls, not an atomic operation.

During a session, enter a width and Return to adjust it. Empty Return, EOF or Ctrl-C requests restoration of the **original width only**, not a reset of position or height. `session=0 disable=0` indicates normal session and disable success. If the host exits without acknowledging a clean disable (including a crash), a surviving guard attempts restoration using its retained window reference. `guard ... restored=1` reports success; `restored=0` reports failure.

Restoration is best effort. The example never selects a replacement window. Closing the window, changing documents, losing both processes or having the app constrain the requested size can prevent recovery. `frame not confirmed` does not mean nothing changed: inspect the original window and adjust it manually if necessary.

## Clean up or recreate the source kit

Use `make clean` to remove local outputs, including any generated archive. To create a fresh source archive from this directory, run `make source-kit`; the result is `build/reading-width-source.tar.gz`.
