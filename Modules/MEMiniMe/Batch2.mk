SDK_INCLUDE ?= ../../SDK/include
OUT_DIR ?= .
COMMON := ../MEMiniMe
CC := xcrun --sdk macosx clang
DYLIB := $(OUT_DIR)/lib$(MODULE).dylib
FLAGS := -arch arm64 -arch arm64e -mmacosx-version-min=14.0 -fobjc-arc -fblocks -O2 -Wall -Wextra -Werror -fvisibility=hidden -I"$(SDK_INCLUDE)"

.PHONY: all clean
all: $(DYLIB)
$(DYLIB): $(MODULE).m Makefile $(COMMON)/Batch2.mk $(COMMON)/Batch2Module.h $(COMMON)/BooleanSetters.h ../NoShadows/CooperativeHooks.h ../NoShadows/ScalarOwnership.h $(SDK_INCLUDE)/ew_module_sdk.h
	@mkdir -p "$(@D)"
	$(CC) $(FLAGS) -bundle "$<" -framework AppKit -framework QuartzCore -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier $(MODULE_ID) "$@"
clean:
	rm -f "$(DYLIB)"
