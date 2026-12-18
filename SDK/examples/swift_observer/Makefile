SDK_INCLUDE ?= ../../include
OUT_DIR ?= build
ARCH ?= arm64e
TARGET := $(ARCH)-apple-macos14.0
DYLIB := $(OUT_DIR)/libew_swift_observer_$(ARCH).dylib
MANIFEST := $(OUT_DIR)/SwiftObserverManifest_$(ARCH).o
SWIFTC := xcrun --sdk macosx swiftc
SWIFTFLAGS := -target $(TARGET) -O -emit-library -I $(SDK_INCLUDE) -Xcc -I$(SDK_INCLUDE)

.PHONY: all clean verify
all: $(DYLIB)

$(MANIFEST): SwiftObserverManifest.c $(SDK_INCLUDE)/ew_module_sdk.h
	@mkdir -p "$(@D)"
	xcrun --sdk macosx clang -target $(TARGET) -I$(SDK_INCLUDE) -c "$<" -o "$@"

$(DYLIB): SwiftObserverModule.swift $(MANIFEST) $(SDK_INCLUDE)/MacFoundrySDK.h $(SDK_INCLUDE)/ew_module_sdk.h $(SDK_INCLUDE)/ew_swift_bridge.h $(SDK_INCLUDE)/module.modulemap
	$(SWIFTC) $(SWIFTFLAGS) "$<" "$(MANIFEST)" -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier com.macfoundry.example.swift-observer "$@"

verify: $(DYLIB)
	file "$(DYLIB)"
	/usr/bin/codesign --verify --strict --verbose=2 "$(DYLIB)"
	/usr/bin/nm -gU "$(DYLIB)" | grep _ew_module_

clean:
	rm -rf "$(OUT_DIR)"
