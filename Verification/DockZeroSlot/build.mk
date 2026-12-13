DZS_OUT := build/dock-zero-slot
DZS_SRC := Verification/DockZeroSlot
DZS_CC := xcrun --sdk macosx clang -arch arm64e -fblocks -mmacosx-version-min=14.0 -Wall -Wextra -O2
MC_CONTROLS_SRC := /Users/jwyh/Developer/ExtensionWorkbench-managed/Modules/DockSpaceObserver/tests/live/controls.m

.PHONY: all clean
all: $(DZS_OUT)/libew_dock_zero_slot_arm64e.dylib $(DZS_OUT)/mc-controls

$(DZS_OUT)/libew_dock_zero_slot_arm64e.dylib: $(DZS_SRC)/DockZeroSlotModule.c
	@mkdir -p "$(@D)"
	$(DZS_CC) -dynamiclib "$<" -framework Foundation -framework QuartzCore -lobjc -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier org.extensionworkbench.DockZeroSlotModule "$@"

$(DZS_OUT)/mc-controls: $(MC_CONTROLS_SRC)
	@mkdir -p "$(@D)"
	xcrun --sdk macosx clang -mmacosx-version-min=14.0 -Wall -Wextra -O2 -fobjc-arc "$<" -framework AppKit -framework ApplicationServices -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier org.extensionworkbench.DockZeroSlotMCControls "$@"

clean:
	rm -f $(DZS_OUT)/libew_dock_zero_slot_arm64e.dylib $(DZS_OUT)/mc-controls
