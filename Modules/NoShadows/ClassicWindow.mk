# Build-time sharing only: each signed dylib owns its lifecycle and cooperative hook nodes.
SDK_INCLUDE ?= ../../SDK/include
OUT_DIR ?= .
COMMON := ../NoShadows
DYLIB := $(OUT_DIR)/lib$(MODULE).dylib
CC := xcrun --sdk macosx clang
FLAGS := -arch arm64 -arch arm64e -mmacosx-version-min=14.0 -O2 -Wall -Wextra -Werror \
         -fblocks -fvisibility=hidden -I"$(SDK_INCLUDE)" -I"$(COMMON)"

.PHONY: all clean
all: $(DYLIB)

$(DYLIB): $(MODULE).m $(COMMON)/ClassicWindow.h $(COMMON)/CooperativeHooks.h $(COMMON)/ScalarOwnership.h $(COMMON)/ProxyOwnership.h $(COMMON)/ClassicWindow.mk $(SDK_INCLUDE)/ew_module_sdk.h Makefile
	@mkdir -p "$(@D)"
	$(CC) $(FLAGS) -fobjc-arc -bundle "$<" -framework AppKit -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier $(MODULE_ID) "$@"

clean:
	rm -f "$(DYLIB)"
