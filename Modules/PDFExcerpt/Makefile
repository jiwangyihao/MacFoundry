SDK_INCLUDE ?= ../../SDK/include
OUT_DIR ?= .
DYLIB := $(OUT_DIR)/libPDFExcerpt.dylib
FLAGS := -arch arm64 -arch arm64e -mmacosx-version-min=14.0 -fobjc-arc -fblocks \
         -O2 -Wall -Wextra -Werror -fvisibility=hidden -I"$(SDK_INCLUDE)"

.PHONY: all clean
all: $(DYLIB)

$(DYLIB): PDFExcerpt.m Makefile ../NoShadows/CooperativeHooks.h $(SDK_INCLUDE)/ew_module_sdk.h
	@mkdir -p "$(@D)"
	xcrun --sdk macosx clang $(FLAGS) -bundle "$<" -framework AppKit -framework PDFKit -framework CoreGraphics -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier com.macfoundry.pdf-excerpt "$@"

clean:
	rm -f "$(DYLIB)"
