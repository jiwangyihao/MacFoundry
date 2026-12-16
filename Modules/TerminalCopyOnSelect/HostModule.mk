SDK_INCLUDE ?= ../../SDK/include
OUT_DIR ?= .
COMMON := ../TerminalCopyOnSelect
PLUGIN := $(OUT_DIR)/lib$(MODULE).dylib
FLAGS := -arch arm64 -arch arm64e -mmacosx-version-min=14.0 -O2 -Wall -Wextra -Werror \
         -fblocks -fobjc-arc -fvisibility=hidden -I"$(SDK_INCLUDE)" -I"$(COMMON)"

.PHONY: all clean
all: $(PLUGIN)

# Objective-C MH_BUNDLE images can be unmapped on dlclose. SDK v1 uses a .dylib filename.
$(PLUGIN): $(MODULE).m $(COMMON)/HostModule.h $(COMMON)/HostModule.mk $(SDK_INCLUDE)/ew_module_sdk.h Makefile
	@mkdir -p "$(@D)"
	xcrun --sdk macosx clang $(FLAGS) -bundle "$<" -framework AppKit -framework UniformTypeIdentifiers -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier $(MODULE_ID) "$@"

clean:
	rm -f "$(PLUGIN)"
