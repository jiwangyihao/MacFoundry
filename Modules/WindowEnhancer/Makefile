SDK_INCLUDE ?= ../../SDK/include
SDK_SRC ?= ../../SDK/src
OUT_DIR ?= ../../build/window-enhancer
DYLIB := $(OUT_DIR)/libew_window_enhancer.dylib
CC := xcrun --sdk macosx clang
# Build universal arm64 + arm64e so both arm64 Cocoa apps (e.g. ZeroSlotFixture) and arm64e system apps can load cleanly.
CFLAGS := -arch arm64 -arch arm64e -fblocks -mmacosx-version-min=14.0 -Wall -Wextra -Werror -O2 -fvisibility=hidden -I$(SDK_INCLUDE)

.PHONY: all clean verify
all: $(DYLIB)

$(DYLIB): WindowEnhancerModule.c $(SDK_SRC)/ew_hooks.c $(SDK_SRC)/ew_crash_guard.c $(SDK_INCLUDE)/MacFoundrySDK.h $(SDK_INCLUDE)/ew_module_sdk.h $(SDK_INCLUDE)/ew_hooks.h
	@mkdir -p "$(@D)"
	$(CC) $(CFLAGS) -dynamiclib WindowEnhancerModule.c $(SDK_SRC)/ew_hooks.c $(SDK_SRC)/ew_crash_guard.c -framework Foundation -lobjc -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier com.macfoundry.window-enhancer "$@"

verify: $(DYLIB)
	file "$(DYLIB)"
	/usr/bin/codesign --verify --strict --verbose=2 "$(DYLIB)"
	! (/usr/bin/otool -l "$(DYLIB)" | grep -E '__objc_classlist|__objc_data|__thread_vars')
	/usr/bin/nm -gU "$(DYLIB)" | grep _ew_module_

clean:
	rm -rf "$(OUT_DIR)"
