ROOT := $(abspath ../..)
OUT_DIR ?= $(ROOT)/build/real-host-acceptance
CONTROLS := $(ROOT)/Modules/DockSpaceObserver/tests/live/controls.m

.PHONY: all
all: $(OUT_DIR)/OwnedWindow $(OUT_DIR)/SpaceControls

$(OUT_DIR)/OwnedWindow: OwnedWindow.swift
	@mkdir -p "$(@D)"
	xcrun swiftc "$<" -framework AppKit -framework ApplicationServices -framework CoreText -o "$@"

$(OUT_DIR)/SpaceControls: $(CONTROLS)
	@mkdir -p "$(@D)"
	xcrun --sdk macosx clang -DMF_APPEND_SPACE_TEST -mmacosx-version-min=14.0 -Wall -Wextra -O2 -fobjc-arc "$<" -framework AppKit -framework ApplicationServices -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier com.macfoundry.RealHostSpaceControls "$@"
