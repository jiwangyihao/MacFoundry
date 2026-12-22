# Reproducible CLI build for MacFoundry.app (macOS 14+, Swift 5.9+, zero Xcode GUI).
# Modern successor to MacForge (MPL-2.0).
# Run from repository root:
#   make -f Apps/MacFoundryApp/Makefile
# Or from Apps/MacFoundryApp/:
#   make

APP_DIR := $(patsubst %/,%,$(dir $(abspath $(lastword $(MAKEFILE_LIST)))))
REPO_ROOT := $(abspath $(APP_DIR)/../..)
BUILD_DIR ?= $(REPO_ROOT)/build/manager-app
APP_BUNDLE := $(BUILD_DIR)/MacFoundry.app
ifneq ($(APP_BUNDLE),$(BUILD_DIR)/MacFoundry.app)
$(error Select the Manager candidate with BUILD_DIR, not a separate APP_BUNDLE)
endif
APP_CONTENTS := $(APP_BUNDLE)/Contents
APP_EXE := $(APP_CONTENTS)/MacOS/MacFoundry
APP_PLIST := $(APP_CONTENTS)/Info.plist
APP_CATALOG := $(APP_CONTENTS)/Resources/EcosystemCatalog.json
UNSIGNED_APP := $(BUILD_DIR)/unsigned/MacFoundry.app
UNSIGNED_CONTENTS := $(UNSIGNED_APP)/Contents
FINDER_SRC := $(REPO_ROOT)/Apps/FinderSync
FINDER_BUNDLE := PlugIns/MacFoundryFinderSync.appex/Contents
FINDER_EXE := $(FINDER_BUNDLE)/MacOS/MacFoundryFinderSync
FINDER_INFO := $(FINDER_BUNDLE)/Info.plist
FINDER_FILES := $(FINDER_EXE) $(FINDER_INFO) Resources/MacFoundry.icns
ICONSET := $(FINDER_SRC)/MacFoundry.iconset
ICONUTIL ?= /usr/bin/iconutil

ARCH ?= $(shell uname -m)
MIN_MACOS ?= 14.0
SWIFTC ?= xcrun --sdk macosx swiftc
export CODESIGN_IDENTITY
export INSTALLED_MANAGER_APP
REFERENCE_ARGS = $(if $(INSTALLED_MANAGER_APP),--installed-app "$$INSTALLED_MANAGER_APP")
SWIFT_FLAGS := -swift-version 5 -target $(ARCH)-apple-macosx$(MIN_MACOS) -O

SOURCES := \
	$(APP_DIR)/Sources/Models.swift \
	$(APP_DIR)/Sources/CatalogModels.swift \
	$(APP_DIR)/Sources/EcosystemCatalogView.swift \
	$(APP_DIR)/Sources/ModuleInstancesView.swift \
	$(APP_DIR)/Sources/EwctlBridge.swift \
	$(APP_DIR)/Sources/WorkbenchStore.swift \
	$(APP_DIR)/Sources/LogTailReader.swift \
	$(APP_DIR)/Sources/EnvironmentView.swift \
	$(APP_DIR)/Sources/ModulesView.swift \
	$(APP_DIR)/Sources/ActivityLogsView.swift \
	$(APP_DIR)/Sources/MainWorkbenchView.swift \
	$(APP_DIR)/Sources/NativeSurfaceCapture.swift \
	$(APP_DIR)/Sources/AppDelegate.swift \
	$(APP_DIR)/Sources/ReadingWidthPreview.swift \
	$(APP_DIR)/Sources/main.swift

.PHONY: all app unsigned _bundle verify-sign check-signing-identity clean FORCE_CATALOG
all: app

app:
	@python3 "$(REPO_ROOT)/Scripts/sign_manager.py" --identity "$$CODESIGN_IDENTITY" --build-dir "$(BUILD_DIR)" $(REFERENCE_ARGS)

# The signer requests the bundle only after resolving the selected identity.
_bundle: $(APP_EXE) $(APP_PLIST) $(APP_CATALOG) $(addprefix $(APP_CONTENTS)/,$(FINDER_FILES))

unsigned: $(UNSIGNED_CONTENTS)/MacOS/MacFoundry $(UNSIGNED_CONTENTS)/Info.plist $(UNSIGNED_CONTENTS)/Resources/EcosystemCatalog.json $(addprefix $(UNSIGNED_CONTENTS)/,$(FINDER_FILES))
	@echo "Unsigned build only: $(UNSIGNED_APP)"

check-signing-identity:
	@python3 "$(REPO_ROOT)/Scripts/sign_manager.py" --identity "$$CODESIGN_IDENTITY" --check

$(APP_PLIST) $(UNSIGNED_CONTENTS)/Info.plist: $(APP_DIR)/Resources/Info.plist
	@mkdir -p "$(@D)"
	cp "$<" "$@"

# Content, not mtime, decides whether an existing bundle resource is current.
# This runs only while assembling a bundle, never from read-only verification.
$(APP_CATALOG) $(UNSIGNED_CONTENTS)/Resources/EcosystemCatalog.json: $(APP_DIR)/Resources/EcosystemCatalog.json FORCE_CATALOG
	@mkdir -p "$(@D)"
	@cmp -s "$<" "$@" || cp "$<" "$@"

FORCE_CATALOG:

# Finder looks for sidebar templates in the containing app's icon, not in the appex.
$(APP_CONTENTS)/Resources/MacFoundry.icns $(UNSIGNED_CONTENTS)/Resources/MacFoundry.icns: $(ICONSET) $(wildcard $(ICONSET)/*.png)
	@mkdir -p "$(@D)"
	$(ICONUTIL) -c icns -o "$@" "$<"

$(APP_CONTENTS)/$(FINDER_INFO) $(UNSIGNED_CONTENTS)/$(FINDER_INFO): $(FINDER_SRC)/Info.plist $(APP_DIR)/Resources/Info.plist
	@mkdir -p "$(@D)"
	@python3 -c 'import pathlib, plistlib, sys; src, host, out = map(pathlib.Path, sys.argv[1:]); info = plistlib.loads(src.read_bytes()); app = plistlib.loads(host.read_bytes()); info.update({k: app[k] for k in ("CFBundleVersion", "CFBundleShortVersionString", "LSMinimumSystemVersion")}); out.write_bytes(plistlib.dumps(info))' $^ "$@"

$(APP_CONTENTS)/$(FINDER_EXE) $(UNSIGNED_CONTENTS)/$(FINDER_EXE): $(FINDER_SRC)/FinderSync.swift
	@mkdir -p "$(@D)"
	$(SWIFTC) $(SWIFT_FLAGS) -application-extension -parse-as-library -framework FinderSync -framework AppKit -Xlinker -e -Xlinker _NSExtensionMain "$<" -o "$@"

# Only the certificate-signing path includes the in-process AX controller.
RW_DIR := $(REPO_ROOT)/SDK/examples/reading_width
CLANG ?= xcrun --sdk macosx clang
RW_HEADER := $(APP_DIR)/Sources/ReadingWidth.h
RW_OBJECTS := $(BUILD_DIR)/ReadingWidth.o $(BUILD_DIR)/window.o $(BUILD_DIR)/plugin.o
$(BUILD_DIR)/ReadingWidth.o: $(APP_DIR)/Sources/ReadingWidth.m $(RW_HEADER)
$(BUILD_DIR)/window.o: $(RW_DIR)/window.m
$(BUILD_DIR)/plugin.o: $(RW_DIR)/plugin.m
$(RW_OBJECTS): $(RW_DIR)/window.h $(REPO_ROOT)/SDK/include/ew_module_sdk.h $(APP_DIR)/Makefile
	@mkdir -p "$(@D)"
	$(CLANG) -target $(ARCH)-apple-macosx$(MIN_MACOS) -O2 -fobjc-arc -Wall -Wextra \
		-DMF_READING_WIDTH -I"$(RW_DIR)" -I"$(REPO_ROOT)/SDK/include" -c "$(filter %.m,$^)" -o "$@"

$(APP_EXE): $(RW_OBJECTS) $(RW_HEADER)
$(APP_EXE): SWIFT_FLAGS += -D MF_READING_WIDTH -import-objc-header "$(RW_HEADER)" $(RW_OBJECTS) -framework ApplicationServices -framework Security

# The arm64 linker otherwise emits an implicit ad-hoc signature.
$(UNSIGNED_CONTENTS)/MacOS/MacFoundry $(UNSIGNED_CONTENTS)/$(FINDER_EXE): SWIFT_FLAGS += -Xlinker -no_adhoc_codesign
$(APP_EXE) $(UNSIGNED_CONTENTS)/MacOS/MacFoundry: $(SOURCES)
	@mkdir -p "$(@D)"
	$(SWIFTC) $(SWIFT_FLAGS) $(SOURCES) -framework SwiftUI -framework AppKit -framework Foundation -o "$@"


verify-sign:
	python3 "$(REPO_ROOT)/Scripts/sign_manager.py" --verify --app "$(APP_BUNDLE)" $(REFERENCE_ARGS) $(if $(INSTALLED_MANAGER_APP),--identity "$$CODESIGN_IDENTITY")

clean:
	rm -rf "$(BUILD_DIR)"
