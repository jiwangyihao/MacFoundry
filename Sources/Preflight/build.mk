EW_PREFLIGHT_SRC := Sources/Preflight/main.m Sources/Preflight/PolicyState.m
EW_PREFLIGHT_HEADERS := Sources/Preflight/PolicyState.h

.PHONY: preflight check-preflight
preflight: build/ew-preflight

build/ew-preflight: $(EW_PREFLIGHT_SRC) $(EW_PREFLIGHT_HEADERS)
	@mkdir -p "$(@D)"
	$(EW_CLANG) $(EW_PREFLIGHT_SRC) -framework AppKit -framework ApplicationServices -framework Security -o "$@"

build/preflight-policy-test: Tests/preflight_policy.m Sources/Preflight/PolicyState.m $(EW_PREFLIGHT_HEADERS)
	@mkdir -p "$(@D)"
	$(EW_CLANG) -ISources/Preflight Tests/preflight_policy.m Sources/Preflight/PolicyState.m -framework Foundation -o "$@"

check-preflight: preflight build/preflight-policy-test
	./build/preflight-policy-test
	python3 Tests/test_preflight.py ./build/ew-preflight
