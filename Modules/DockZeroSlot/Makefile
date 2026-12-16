SDK_INCLUDE ?= ../../SDK/include
SDK_SRC ?= ../../SDK/src
OUT_DIR ?= ../../build/dock-zero-slot
DYLIB := $(OUT_DIR)/libew_dock_zero_slot_arm64e.dylib
CC := xcrun --sdk macosx clang
CFLAGS := -arch arm64e -fblocks -mmacosx-version-min=14.0 -Wall -Wextra -Werror -O2 -fvisibility=hidden -I$(SDK_INCLUDE)

.PHONY: all clean verify
all: $(DYLIB)

$(DYLIB): DockZeroSlotModule.c PinnedAppLifecycle.h $(SDK_SRC)/ew_hooks.c $(SDK_SRC)/ew_crash_guard.c $(SDK_INCLUDE)/MacFoundrySDK.h $(SDK_INCLUDE)/ew_module_sdk.h $(SDK_INCLUDE)/ew_hooks.h
	@mkdir -p "$(@D)"
	$(CC) $(CFLAGS) -dynamiclib DockZeroSlotModule.c $(SDK_SRC)/ew_hooks.c $(SDK_SRC)/ew_crash_guard.c -framework Foundation -framework CoreFoundation -framework QuartzCore -Wl,-needed_framework,AppKit -lobjc -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier com.macfoundry.dock-zero-slot "$@"

verify: $(DYLIB)
	file "$(DYLIB)"
	/usr/bin/codesign --verify --strict --verbose=2 "$(DYLIB)"
	/usr/bin/otool -L "$(DYLIB)" | grep -F "/AppKit.framework/"
	! (/usr/bin/otool -l "$(DYLIB)" | grep -E '__objc_classlist|__objc_data|__thread_vars')
	/usr/bin/nm -gU "$(DYLIB)" | grep -E '_ew_module_|_ew_dzs_'

clean:
	rm -rf "$(OUT_DIR)"
