.DEFAULT_GOAL := all

FRIDA_VENV ?= $(or $(MF_VENV),$(EW_VENV),$(CURDIR)/build/frida-verify-venv)
FRIDA_PYTHON ?= $(FRIDA_VENV)/bin/python
SYNC_SOURCE ?= $(or $(MF_SYNC_SOURCE),$(EW_SYNC_SOURCE))
MANAGED_DIR ?= $(or $(MF_MANAGED_DIR),$(EW_MANAGED_DIR),$(HOME)/Developer/ExtensionWorkbench-managed)

.PHONY: all catalog check-catalog dock-observer check-dock-observer sdk-example sdk-swift-example check-sdk check-sdk-v1-hooks zero-slot-fixture dock-zero-slot window-enhancer manager-app verify-manager-app check-menubar-app check-dock-zero-slot check-zero-slot-alignment check-multi-window-alignment check-edge-alignment check-runtime check-daemon check-policy-and-service check-ewctl check-module-toolchain check-packaging check-oss-hygiene package-release check-daemon-fixture-live check-frida-offline check-offline ewctl-doctor ewctl-install ewctl-enable ewctl-disable ewctl-status ewctl-rollback ewctl-uninstall mac-sync mac-regression-offline mac-regression-fixture-daemon mac-regression-live mac-regression-live-spaces mac-regression-live-launchagent mac-regression-live-soak
all: catalog native preflight dock-observer sdk-example sdk-swift-example zero-slot-fixture dock-zero-slot window-enhancer manager-app

catalog: build/mf-catalog

build/mf-catalog: Sources/Catalog/main.swift
	@mkdir -p $(@D)
	xcrun swiftc -O $< -o $@

check-catalog: catalog
	python3 Tests/test_catalog.py ./build/mf-catalog

dock-observer:
	$(MAKE) -C Modules/DockSpaceObserver BUILD=$(CURDIR)/build/dock-space-observer all

check-dock-observer:
	$(MAKE) -C Modules/DockSpaceObserver BUILD=$(CURDIR)/build/dock-space-observer test

sdk-example:
	$(MAKE) -C SDK/examples/minimal_observer OUT_DIR=$(CURDIR)/build/sdk-examples all

check-sdk:
	python3 -m unittest discover -s Tests -p test_sdk_contract.py -v

zero-slot-fixture:
	$(MAKE) -f Verification/ZeroSlotFixture/build.mk all

dock-zero-slot:
	$(MAKE) -f Verification/DockZeroSlot/build.mk all

check-dock-zero-slot:
	$(FRIDA_PYTHON) -m unittest discover -s Verification/DockZeroSlot -p "test_dock_zero_slot.py" -v

check-zero-slot-alignment:
	python3 Verification/ZeroSlotFixture/verify_alignment.py

check-multi-window-alignment:
	python3 Verification/ZeroSlotFixture/verify_multi_window_alignment.py

check-runtime:
	PYTHONPATH=$(CURDIR)/Runtime python3 -m unittest discover -s Tests -p test_runtime_admission.py -v

check-daemon:
	PYTHONPATH=$(CURDIR)/Runtime python3 -m unittest discover -s Tests -p test_runtime_daemon.py -v

check-policy-and-service:
	PYTHONPATH=$(CURDIR)/Runtime python3 -m unittest discover -s Tests -p test_launchagent_and_policy.py -v

check-ewctl:
	PYTHONPATH=$(CURDIR)/Runtime python3 -m unittest discover -s Tests -p test_ewctl_and_debounce.py -v

check-oss-hygiene:
	python3 -m unittest discover -s Tests -p test_oss_hygiene.py -v

sdk-swift-example:
	$(MAKE) -C SDK/examples/swift_observer

window-enhancer:
	$(MAKE) -C Modules/WindowEnhancer

.PHONY: build-ecosystem-modules
build-ecosystem-modules:
	python3 Scripts/build_ecosystem_modules.py

.PHONY: frida-probes
frida-probes:
	$(MAKE) -f Verification/Frida/build.mk build/frida-verification/DockHealthProbe build/frida-verification/TaskPortProbe

manager-app:
	$(MAKE) -f Apps/MacFoundryApp/Makefile app

.PHONY: manager-app-unsigned
manager-app-unsigned:
	$(MAKE) -f Apps/MacFoundryApp/Makefile unsigned

verify-manager-app:
	$(MAKE) -f Apps/MacFoundryApp/Makefile verify-sign

check-sdk-v1-hooks:
	python3 -m unittest discover -s Tests -p test_sdk_v1_hooks.py -v

check-menubar-app:
	PYTHONPATH=$(CURDIR)/Runtime python3 -m unittest discover -s Tests -p test_menubar_app.py -v

check-module-toolchain:
	PYTHONPATH=$(CURDIR)/Runtime python3 -m unittest discover -s Tests -p test_module_toolchain.py -v

.PHONY: deploy-runtime
RUNTIME_INSTALL_ROOT ?= $(HOME)/.local/share/MacFoundry/runtime
deploy-runtime:
	python3 Scripts/deploy_runtime.py --install-root "$(RUNTIME_INSTALL_ROOT)"

check-packaging:
	python3 -m unittest discover -s Tests -p test_packaging.py -v

RELEASE_VERSION ?= v$(shell python3 -c 'import plistlib; print(plistlib.load(open("Apps/MacFoundryApp/Resources/Info.plist", "rb"))["CFBundleShortVersionString"])')
RELEASE_OUT ?= $(CURDIR)/build/release
package-release:
	@APP_FLAG=""; if [ -d "$(CURDIR)/build/manager-app/MacFoundry.app" ]; then APP_FLAG="--include-app $(CURDIR)/build/manager-app/MacFoundry.app"; fi; \
	python3 Scripts/package_release.py --version $(RELEASE_VERSION) --output-dir $(RELEASE_OUT) $$APP_FLAG --homebrew-out Packaging/homebrew/macfoundry.rb --json

check-edge-alignment:
	python3 Verification/ZeroSlotFixture/verify_edge_alignment.py

ewctl-doctor:
	./Scripts/ewctl doctor

ewctl-install:
	./Scripts/ewctl install

ewctl-enable:
	./Scripts/ewctl enable

ewctl-disable:
	./Scripts/ewctl disable

ewctl-status:
	./Scripts/ewctl status

ewctl-rollback:
	./Scripts/ewctl rollback

ewctl-uninstall:
	./Scripts/ewctl uninstall

check-daemon-fixture-live:
	$(MAKE) -f Verification/Frida/build.mk build/frida-verification/ExecutableMemoryHost
	EW_RUN_FIXTURE_DAEMON_LIVE=1 PYTHONPATH=$(CURDIR)/Runtime $(FRIDA_PYTHON) -m unittest discover -s Tests -p test_runtime_daemon.py -v

check-frida-offline:
	$(FRIDA_PYTHON) -m unittest discover -s Verification/Frida -p "test_dock_*.py" -v

check-offline:
	python3 Scripts/mac_regression.py --mode offline --skip-sync --managed-dir $(CURDIR) --venv $(FRIDA_VENV)

mac-sync:
	python3 Scripts/mac_regression.py --mode sync --sync-source $(SYNC_SOURCE) --managed-dir $(MANAGED_DIR)

mac-regression-offline:
	python3 Scripts/mac_regression.py --mode offline --sync-source $(SYNC_SOURCE) --managed-dir $(MANAGED_DIR) --venv $(FRIDA_VENV)

mac-regression-fixture-daemon:
	python3 Scripts/mac_regression.py --mode fixture-daemon --sync-source $(SYNC_SOURCE) --managed-dir $(MANAGED_DIR) --venv $(FRIDA_VENV)

mac-regression-live:
	python3 Scripts/mac_regression.py --mode live --owner-opt-in --sync-source $(SYNC_SOURCE) --managed-dir $(MANAGED_DIR) --venv $(FRIDA_VENV)

mac-regression-live-spaces:
	python3 Scripts/mac_regression.py --mode live-desktop-spaces --owner-opt-in --sync-source $(SYNC_SOURCE) --managed-dir $(MANAGED_DIR) --venv $(FRIDA_VENV)

mac-regression-live-launchagent:
	python3 Scripts/mac_regression.py --mode live-launchagent --owner-opt-in --sync-source $(SYNC_SOURCE) --managed-dir $(MANAGED_DIR) --venv $(FRIDA_VENV)

mac-regression-live-soak:
	python3 Scripts/mac_regression.py --mode live-soak --owner-opt-in --sync-source $(SYNC_SOURCE) --managed-dir $(MANAGED_DIR) --venv $(FRIDA_VENV)

include Native/build.mk
include Sources/Preflight/build.mk
