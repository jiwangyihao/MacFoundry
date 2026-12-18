# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

class Macfoundry < Formula
  desc "Modern Apple Silicon macOS plugin framework (MacForge successor), SDK v1, and Dock Zero-Slot"
  homepage "https://github.com/jiwangyihao/MacFoundry"
  url "https://github.com/jiwangyihao/MacFoundry/releases/download/v0.4.0/MacFoundry-v0.4.0-macos-arm64.tar.gz"
  version "0.4.0"
  sha256 "cc5b27b7e4ed959c9d5a6dbf21106ae94ff3b4b3a1f0ee2d02884791cbe91aa3"
  license "MPL-2.0"

  depends_on :macos
  depends_on arch: :arm64
  depends_on "python@3.12"

  def install
    libexec.install %w[Scripts Runtime SDK Tests Modules Sources Verification Native Apps WebExtensions docs LICENSE README.md README.zh-CN.md Makefile VERSION]
    libexec.install "build" if Dir.exist?("build")
    (bin/"macfoundry").write_env_script libexec/"Scripts/macfoundry",
      MF_VENV_PYTHON: Formula["python@3.12"].opt_bin/"python3.12"
    bin.install_symlink "macfoundry" => "ewctl"
  end

  def caveats
    <<~EOS
      MacFoundry runs strictly as an ordinary user (no sudo, no root daemon)
      and keeps macOS Authenticated Root enabled.

      Run preflight diagnostics:
        macfoundry doctor

      Install fail-closed user service (does not attach until explicit opt-in):
        macfoundry install

      Legacy compatibility alias `ewctl` is also linked to `macfoundry`.
    EOS
  end

  test do
    assert_match "new-module", shell_output("#{bin}/macfoundry --help")
    assert_match "doctor", shell_output("#{bin}/ewctl --help")
  end
end
