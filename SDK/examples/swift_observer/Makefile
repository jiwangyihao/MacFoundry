SDK_INCLUDE ?= ../../include
OUT_DIR ?= build
DYLIB := $(OUT_DIR)/libew_swift_observer_arm64e.dylib
SWIFTC := xcrun --sdk macosx swiftc
SWIFTFLAGS := -target arm64e-apple-macos14.0 -O -emit-library -I $(SDK_INCLUDE) -Xcc -I$(SDK_INCLUDE)

.PHONY: all clean verify
all: $(DYLIB)

$(DYLIB): SwiftObserverModule.swift $(SDK_INCLUDE)/MacFoundrySDK.h $(SDK_INCLUDE)/ew_module_sdk.h $(SDK_INCLUDE)/ew_swift_bridge.h $(SDK_INCLUDE)/module.modulemap
	@mkdir -p "$(@D)"
	$(SWIFTC) $(SWIFTFLAGS) "$<" -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier com.macfoundry.example.swift-observer "$@"

verify: $(DYLIB)
	file "$(DYLIB)"
	/usr/bin/codesign --verify --strict --verbose=2 "$(DYLIB)"
	/usr/bin/nm -gU "$(DYLIB)" | grep _ew_module_

clean:
	rm -rf "$(OUT_DIR)"
