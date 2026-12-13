.DEFAULT_GOAL := all

.PHONY: all catalog check-catalog
all: catalog native preflight

catalog: build/mf-catalog

build/mf-catalog: Sources/Catalog/main.swift
	@mkdir -p $(@D)
	xcrun swiftc -O $< -o $@

check-catalog: catalog
	python3 Tests/test_catalog.py ./build/mf-catalog

include Native/build.mk
include Sources/Preflight/build.mk
