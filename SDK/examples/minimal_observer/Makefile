# Standalone third-party module build; depends ONLY on SDK/include/ew_module_sdk.h.
SDK_INCLUDE ?= ../../include
OUT_DIR ?= build
DYLIB := $(OUT_DIR)/libew_example_observer_arm64e.dylib
CC := xcrun --sdk macosx clang
CFLAGS := -arch arm64e -mmacosx-version-min=14.0 -Wall -Wextra -Werror -O2 -fvisibility=hidden -I$(SDK_INCLUDE)

.PHONY: all clean verify
all: $(DYLIB)

$(DYLIB): observer_module.c $(SDK_INCLUDE)/ew_module_sdk.h
	@mkdir -p "$(@D)"
	$(CC) $(CFLAGS) -dynamiclib "$<" -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier org.extensionworkbench.example.minimal_observer "$@"

verify: $(DYLIB)
	file "$(DYLIB)"
	/usr/bin/codesign --verify --strict --verbose=2 "$(DYLIB)"
	/usr/bin/nm -gU "$(DYLIB)"

clean:
	rm -rf "$(OUT_DIR)"
