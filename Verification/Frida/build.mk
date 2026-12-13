# Run from the repository root. These binaries are diagnostics, not a loader.
VF_OUT := build/frida-verification
VF_SRC := Verification/Frida
VF_CC := xcrun --sdk macosx clang -mmacosx-version-min=14.0 -Wall -Wextra -O2

.PHONY: all
all: $(VF_OUT)/NonCooperatingHost $(VF_OUT)/TaskPortProbe

$(VF_OUT)/NonCooperatingHost: $(VF_SRC)/Fixture.c $(VF_SRC)/Fixture.entitlements
	@mkdir -p "$(@D)"
	$(VF_CC) "$<" -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --options runtime --identifier org.extensionworkbench.FridaFixture --entitlements $(VF_SRC)/Fixture.entitlements "$@"

$(VF_OUT)/TaskPortProbe: $(VF_SRC)/TaskPortProbe.m $(VF_SRC)/Debugger.entitlements
	@mkdir -p "$(@D)"
	$(VF_CC) -fobjc-arc "$<" -framework Foundation -framework Security -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --options runtime --identifier org.extensionworkbench.TaskPortProbe --entitlements $(VF_SRC)/Debugger.entitlements "$@"

$(VF_OUT)/ExecutableMemoryHost: $(VF_SRC)/Fixture.c $(VF_SRC)/ExecutableMemory.entitlements
	@mkdir -p "$(@D)"
	$(VF_CC) "$<" -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --options runtime --identifier org.extensionworkbench.ExecutableMemoryFixture --entitlements $(VF_SRC)/ExecutableMemory.entitlements "$@"

$(VF_OUT)/DockHealthProbe: $(VF_SRC)/DockHealthProbe.m
	@mkdir -p "$(@D)"
	$(VF_CC) -fobjc-arc "$<" -framework Foundation -framework ApplicationServices -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier org.extensionworkbench.DockHealthProbe "$@"

$(VF_OUT)/libew_identity_probe_arm64e.dylib: $(VF_SRC)/NativeIdentityModule.c
	@mkdir -p "$(@D)"
	xcrun --sdk macosx clang -arch arm64e -mmacosx-version-min=14.0 -Wall -Wextra -O2 -dynamiclib "$<" -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier org.extensionworkbench.NativeIdentityModule "$@"
