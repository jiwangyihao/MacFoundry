DZS_OUT := build/dock-zero-slot
DZS_MOD_SRC := Modules/DockZeroSlot
SDK_INC := SDK/include
SDK_SRC := SDK/src
DZS_CC := xcrun --sdk macosx clang -arch arm64e -fblocks -mmacosx-version-min=14.0 -Wall -Wextra -Werror -O2 -fvisibility=hidden -I$(SDK_INC)
MC_CONTROLS_SRC := Modules/DockSpaceObserver/tests/live/controls.m

.PHONY: all clean
all: $(DZS_OUT)/libew_dock_zero_slot_arm64e.dylib $(DZS_OUT)/mc-controls

$(DZS_OUT)/libew_dock_zero_slot_arm64e.dylib: $(DZS_MOD_SRC)/DockZeroSlotModule.c $(DZS_MOD_SRC)/PinnedAppLifecycle.h $(SDK_SRC)/ew_hooks.c $(SDK_SRC)/ew_crash_guard.c $(SDK_INC)/MacFoundrySDK.h $(SDK_INC)/ew_module_sdk.h $(SDK_INC)/ew_hooks.h
	@mkdir -p "$(@D)"
	$(DZS_CC) -dynamiclib $(DZS_MOD_SRC)/DockZeroSlotModule.c $(SDK_SRC)/ew_hooks.c $(SDK_SRC)/ew_crash_guard.c -framework Foundation -framework CoreFoundation -framework QuartzCore -Wl,-needed_framework,AppKit -lobjc -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier com.macfoundry.dock-zero-slot "$@"
$(DZS_OUT)/mc-controls: $(MC_CONTROLS_SRC)
	@mkdir -p "$(@D)"
	xcrun --sdk macosx clang -mmacosx-version-min=14.0 -Wall -Wextra -O2 -fobjc-arc "$<" -framework AppKit -framework ApplicationServices -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier org.extensionworkbench.DockZeroSlotMCControls "$@"

clean:
	rm -f $(DZS_OUT)/libew_dock_zero_slot_arm64e.dylib $(DZS_OUT)/mc-controls
