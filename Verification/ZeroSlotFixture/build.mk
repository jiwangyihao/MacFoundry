#!/usr/bin/make -f
# Run from the repository root:
#   make -f Verification/ZeroSlotFixture/build.mk
ZSF_OUT := build/zero-slot-fixture
ZSF_SRC := Verification/ZeroSlotFixture

ZSF_APP := $(ZSF_OUT)/ZeroSlotFixture.app
ZSF_APP_CONTENTS := $(ZSF_APP)/Contents
ZSF_APP_EXE := $(ZSF_APP_CONTENTS)/MacOS/ZeroSlotFixture
ZSF_APP_SEAL := $(ZSF_APP_CONTENTS)/_CodeSignature/CodeResources

ZSF_APP_B := $(ZSF_OUT)/ZeroSlotFixtureB.app
ZSF_APP_B_CONTENTS := $(ZSF_APP_B)/Contents
ZSF_APP_B_EXE := $(ZSF_APP_B_CONTENTS)/MacOS/ZeroSlotFixtureB
ZSF_APP_B_SEAL := $(ZSF_APP_B_CONTENTS)/_CodeSignature/CodeResources

ZSF_INSPECTOR := $(ZSF_OUT)/DockTileInspector
ZSF_CC := xcrun --sdk macosx clang -fobjc-arc -mmacosx-version-min=14.0 -Wall -Wextra -Wno-unused-parameter -O2

.PHONY: all app app-b inspector clean
all: app app-b inspector

app: $(ZSF_APP_SEAL)

app-b: $(ZSF_APP_B_SEAL)

inspector: $(ZSF_INSPECTOR)

$(ZSF_APP_CONTENTS)/Info.plist: $(ZSF_SRC)/Info.plist
	@mkdir -p "$(@D)"
	cp "$<" "$@"

$(ZSF_APP_EXE): $(ZSF_SRC)/ZeroSlotFixture.m
	@mkdir -p "$(@D)"
	$(ZSF_CC) "$<" -framework AppKit -framework Foundation -o "$@"

$(ZSF_APP_SEAL): $(ZSF_APP_EXE) $(ZSF_APP_CONTENTS)/Info.plist
	/usr/bin/codesign --force --sign - --timestamp=none "$(ZSF_APP)"

$(ZSF_APP_B_CONTENTS)/Info.plist: $(ZSF_SRC)/InfoB.plist
	@mkdir -p "$(@D)"
	cp "$<" "$@"

$(ZSF_APP_B_EXE): $(ZSF_APP_EXE)
	@mkdir -p "$(@D)"
	cp "$<" "$@"

$(ZSF_APP_B_SEAL): $(ZSF_APP_B_EXE) $(ZSF_APP_B_CONTENTS)/Info.plist
	/usr/bin/codesign --force --sign - --timestamp=none "$(ZSF_APP_B)"

$(ZSF_INSPECTOR): $(ZSF_SRC)/DockTileInspector.m
	@mkdir -p "$(@D)"
	$(ZSF_CC) "$<" -framework AppKit -framework ApplicationServices -framework Foundation -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier com.extensionworkbench.DockTileInspector "$@"

clean:
	rm -rf "$(ZSF_OUT)"
