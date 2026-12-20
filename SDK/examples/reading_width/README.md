# Reading Width — standalone source kit

This example builds a command-line host and its own `ReadingWidth.bundle` from source. Only the public ABI v1 header is needed. Keep the extracted directory layout intact; no checkout, MacFoundry framework, Manager or installed plugin is required. The source is licensed under MPL 2.0 (see `LICENSE` at the archive root).

## Build and check offline

Use macOS 14 or later with Xcode Command Line Tools and the macOS SDK. From the directory containing `reading-width-source.tar.gz`:

```sh
mkdir reading-width-kit
tar -xzf reading-width-source.tar.gz -C reading-width-kit
cd reading-width-kit/SDK/examples/reading_width
make test
build/reading-width --check
```

`make test` builds and ad-hoc signs the local bundle and host, verifies their signatures, tests selection and ABI errors, and runs the bundle check. The last command repeats just that check. Neither command needs an open document or queries Accessibility. Do not pass a real document selection to the host for offline testing: that starts an interactive Accessibility session.

Look for `cycle=1` and `cycle=2` with the same host PID within one check. Each cycle verifies the adjacent bundle against the digest built into the host, loads it, checks ABI and lifecycle responses, then unloads it. Expected rejections are normal. Both cycles must end with `result=0 unload=0 shutdown=0` and `dlclose=0 RTLD_NOLOAD=present->NULL`. This does not test window resizing or restoration.

Use `make clean` to remove local outputs, including any generated archive. To create a fresh source archive from this directory, run `make source-kit`; the result is `build/reading-width-source.tar.gz`.
