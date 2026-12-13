.DEFAULT_GOAL := all

FRIDA_VENV ?= /Users/jwyh/Developer/ExtensionWorkbench/build/frida-verify-venv
FRIDA_PYTHON ?= $(FRIDA_VENV)/bin/python
SYNC_SOURCE ?= wawa-dev:/root/dev/projects/ExtensionWorkbench
MANAGED_DIR ?= /Users/jwyh/Developer/ExtensionWorkbench-managed

.PHONY: all catalog check-catalog dock-observer check-dock-observer check-runtime check-frida-offline check-offline mac-sync mac-regression-offline mac-regression-live
all: catalog native preflight dock-observer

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

check-runtime:
	PYTHONPATH=$(CURDIR)/Runtime python3 -m unittest discover -s Tests -p test_runtime_admission.py -v

check-frida-offline:
	$(FRIDA_PYTHON) -m unittest discover -s Verification/Frida -p "test_dock_*.py" -v

check-offline:
	python3 Scripts/mac_regression.py --mode offline --skip-sync --managed-dir $(CURDIR) --venv $(FRIDA_VENV)

mac-sync:
	python3 Scripts/mac_regression.py --mode sync --sync-source $(SYNC_SOURCE) --managed-dir $(MANAGED_DIR)

mac-regression-offline:
	python3 Scripts/mac_regression.py --mode offline --sync-source $(SYNC_SOURCE) --managed-dir $(MANAGED_DIR) --venv $(FRIDA_VENV)

mac-regression-live:
	python3 Scripts/mac_regression.py --mode live --owner-opt-in --sync-source $(SYNC_SOURCE) --managed-dir $(MANAGED_DIR) --venv $(FRIDA_VENV)

include Native/build.mk
include Sources/Preflight/build.mk
