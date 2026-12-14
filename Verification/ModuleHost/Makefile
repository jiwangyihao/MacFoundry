# Own-process SDK verification host; never installed in production.
ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST)))/../..)
OUT := $(ROOT)/build/module-host
APP := $(OUT)/ModuleHost.app
.PHONY: all ui-probe
all: $(APP)/Contents/_CodeSignature/CodeResources
$(OUT)/FixtureSource.m: $(ROOT)/Verification/ZeroSlotFixture/ZeroSlotFixture.m
	@mkdir -p "$(@D)"
	cp "$<" "$@"
$(APP)/Contents/MacOS/ModuleHost: $(ROOT)/Verification/ModuleHost/CooperatingHost.m $(OUT)/FixtureSource.m $(ROOT)/SDK/include/ew_module_sdk.h
	@mkdir -p "$(@D)"
	xcrun --sdk macosx clang -fobjc-arc -mmacosx-version-min=14.0 -Wno-deprecated-declarations -I"$(OUT)" -O2 "$<" -framework Cocoa -framework Security -lproc -o "$@"
$(APP)/Contents/Info.plist: $(ROOT)/Verification/ModuleHost/Info.plist
	@mkdir -p "$(@D)"
	cp "$<" "$@"
$(APP)/Contents/_CodeSignature/CodeResources: $(APP)/Contents/MacOS/ModuleHost $(APP)/Contents/Info.plist
	codesign --force --sign - --timestamp=none "$(APP)"
	codesign --verify --deep --strict "$(APP)"

ui-probe: $(OUT)/ManagerUIProbe
$(OUT)/ManagerUIProbe: $(ROOT)/Verification/ModuleHost/ManagerUIProbe.swift
	@mkdir -p "$(@D)"
	xcrun --sdk macosx swiftc -swift-version 5 -target $(shell uname -m)-apple-macosx14.0 "$<" -framework AppKit -framework ApplicationServices -o "$@"

