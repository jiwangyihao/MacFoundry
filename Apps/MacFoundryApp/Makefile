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
APP_CONTENTS := $(APP_BUNDLE)/Contents
APP_EXE := $(APP_CONTENTS)/MacOS/MacFoundry
APP_PLIST := $(APP_CONTENTS)/Info.plist
APP_SEAL := $(APP_CONTENTS)/_CodeSignature/CodeResources
APP_CATALOG := $(APP_CONTENTS)/Resources/EcosystemCatalog.json

ARCH ?= $(shell uname -m)
MIN_MACOS ?= 14.0
SWIFTC ?= xcrun --sdk macosx swiftc
SWIFT_FLAGS := -swift-version 5 -target $(ARCH)-apple-macosx$(MIN_MACOS) -O

SOURCES := \
	$(APP_DIR)/Sources/Models.swift \
	$(APP_DIR)/Sources/CatalogModels.swift \
	$(APP_DIR)/Sources/EcosystemCatalogView.swift \
	$(APP_DIR)/Sources/ModuleInstancesView.swift \
	$(APP_DIR)/Sources/EwctlBridge.swift \
	$(APP_DIR)/Sources/WorkbenchStore.swift \
	$(APP_DIR)/Sources/EnvironmentView.swift \
	$(APP_DIR)/Sources/ModulesView.swift \
	$(APP_DIR)/Sources/ActivityLogsView.swift \
	$(APP_DIR)/Sources/MainWorkbenchView.swift \
	$(APP_DIR)/Sources/AppDelegate.swift \
	$(APP_DIR)/Sources/main.swift

.PHONY: all app verify-sign clean
all: app

app: $(APP_SEAL)

$(APP_PLIST): $(APP_DIR)/Resources/Info.plist
	@mkdir -p "$(@D)"
	cp "$<" "$@"

$(APP_CATALOG): $(APP_DIR)/Resources/EcosystemCatalog.json
	@mkdir -p "$(@D)"
	cp "$<" "$@"

$(APP_EXE): $(SOURCES)
	@mkdir -p "$(@D)"
	$(SWIFTC) $(SWIFT_FLAGS) $(SOURCES) -framework SwiftUI -framework AppKit -framework Foundation -o "$@"

$(APP_SEAL): $(APP_EXE) $(APP_PLIST) $(APP_CATALOG)
	/usr/bin/codesign --force --sign - --timestamp=none --identifier com.macfoundry.Manager "$(APP_BUNDLE)"

verify-sign: app
	/usr/bin/codesign --verify --deep --strict "$(APP_BUNDLE)"

clean:
	rm -rf "$(BUILD_DIR)"
