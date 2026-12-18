SDK_INCLUDE ?= ../../SDK/include
OUT_DIR ?= .
PLUGIN := $(OUT_DIR)/libMenufela.dylib
FLAGS := -arch arm64 -arch arm64e -mmacosx-version-min=14.0 -fobjc-arc -fblocks \
         -O2 -Wall -Wextra -Werror -fvisibility=hidden -I"$(SDK_INCLUDE)"

.PHONY: all clean
all: $(PLUGIN)

$(PLUGIN): Menufela.m Makefile ../NoShadows/CooperativeHooks.h ../NoShadows/ScalarOwnership.h $(SDK_INCLUDE)/ew_module_sdk.h
	@mkdir -p "$(@D)"
	xcrun --sdk macosx clang $(FLAGS) -bundle "$<" -framework AppKit -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier com.macfoundry.menufela "$@"

clean:
	rm -f "$(PLUGIN)"
