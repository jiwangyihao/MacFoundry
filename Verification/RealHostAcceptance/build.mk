# Run from the candidate repository root; never installs or launches a GUI.
HERE := $(patsubst %/,%,$(dir $(abspath $(lastword $(MAKEFILE_LIST)))))
ROOT := $(abspath $(HERE)/../..)
BUILD_DIR ?= $(ROOT)/build/real-host-baseline
SWIFTC ?= xcrun --sdk macosx swiftc
FLAGS := -swift-version 5 -parse-as-library -module-cache-path $(BUILD_DIR)/module-cache
COMMON := $(HERE)/OwnedLaunchLifecycle.swift $(HERE)/OwnedLifecycleRunner.swift $(HERE)/DocumentBinding.swift $(HERE)/LaunchReadiness.swift $(HERE)/DocumentReadiness.swift $(HERE)/AXDocumentEvents.swift $(HERE)/AppKitOwnedHost.swift $(HERE)/Batch2Baseline.swift
FRAMEWORKS := -framework AppKit -framework ApplicationServices -framework CoreText -framework CryptoKit
DIAGNOSTICS := $(HERE)/window_match.py

.PHONY: baseline check-lifecycle check-identity check-readiness
baseline: $(BUILD_DIR)/Batch2Baseline
$(BUILD_DIR)/Batch2Baseline: $(COMMON) $(DIAGNOSTICS)
	@mkdir -p $(@D)
	$(SWIFTC) $(FLAGS) $(COMMON) $(FRAMEWORKS) -o $@

$(BUILD_DIR)/OwnedLaunchLifecycleTests: $(COMMON) $(ROOT)/Tests/OwnedLaunchLifecycleTests.swift
	@mkdir -p $(@D)
	$(SWIFTC) $(FLAGS) -D B2_LIFECYCLE_TEST $(COMMON) $(ROOT)/Tests/OwnedLaunchLifecycleTests.swift $(FRAMEWORKS) -o $@

check-lifecycle: $(BUILD_DIR)/OwnedLaunchLifecycleTests
	$(BUILD_DIR)/OwnedLaunchLifecycleTests

$(BUILD_DIR)/InitialIdentityObservationTests: $(COMMON) $(ROOT)/Tests/InitialIdentityObservationTests.swift
	@mkdir -p $(@D)
	$(SWIFTC) $(FLAGS) -D B2_LIFECYCLE_TEST $(COMMON) $(ROOT)/Tests/InitialIdentityObservationTests.swift $(FRAMEWORKS) -o $@

check-identity: $(BUILD_DIR)/InitialIdentityObservationTests
	$(BUILD_DIR)/InitialIdentityObservationTests --cases $(BUILD_DIR)/identity-cases

$(BUILD_DIR)/LaunchReadinessTests: $(COMMON) $(ROOT)/Tests/LaunchReadinessTests.swift
	@mkdir -p $(@D)
	$(SWIFTC) $(FLAGS) -D B2_LIFECYCLE_TEST $(COMMON) $(ROOT)/Tests/LaunchReadinessTests.swift $(FRAMEWORKS) -o $@

check-readiness: $(BUILD_DIR)/LaunchReadinessTests
	$(BUILD_DIR)/LaunchReadinessTests

.PHONY: check-document
$(BUILD_DIR)/DocumentBindingTests: $(COMMON) $(ROOT)/Tests/DocumentBindingTests.swift
	@mkdir -p $(@D)
	$(SWIFTC) $(FLAGS) -D B2_LIFECYCLE_TEST $(COMMON) $(ROOT)/Tests/DocumentBindingTests.swift $(FRAMEWORKS) -o $@

check-document: $(BUILD_DIR)/DocumentBindingTests
	$(BUILD_DIR)/DocumentBindingTests $(BUILD_DIR)/document-fixtures

.PHONY: check-document-events
$(BUILD_DIR)/DocumentReadinessTests: $(COMMON) $(ROOT)/Tests/DocumentReadinessTests.swift
	@mkdir -p $(@D)
	$(SWIFTC) $(FLAGS) -D B2_LIFECYCLE_TEST $(COMMON) $(ROOT)/Tests/DocumentReadinessTests.swift $(FRAMEWORKS) -o $@

check-document-events: $(BUILD_DIR)/DocumentReadinessTests
	$(BUILD_DIR)/DocumentReadinessTests
