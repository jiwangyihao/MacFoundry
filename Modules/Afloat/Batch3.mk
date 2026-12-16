SDK_INCLUDE ?= ../../SDK/include
OUT_DIR ?= .
COMMON := ../Afloat
IMAGE := $(OUT_DIR)/lib$(MODULE).dylib
FLAGS := -arch arm64 -arch arm64e -mmacosx-version-min=14.0 -O2 -Wall -Wextra -Werror \
         -fblocks -fobjc-arc -fvisibility=hidden -I"$(SDK_INCLUDE)" -I$(COMMON) -I../NoShadows

.PHONY: all clean
all: $(IMAGE)

$(IMAGE): $(MODULE).m $(wildcard $(COMMON)/*.h) $(COMMON)/Batch3.mk ../NoShadows/CooperativeHooks.h $(SDK_INCLUDE)/ew_module_sdk.h Makefile
	@mkdir -p "$(@D)"
	xcrun --sdk macosx clang $(FLAGS) -bundle "$<" -framework AppKit -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier $(MODULE_ID) "$@"

clean:
	rm -f "$(IMAGE)"
