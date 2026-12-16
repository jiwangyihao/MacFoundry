CXX := xcrun clang++
BUILD ?= build
CPPFLAGS += -Isrc
CXXFLAGS += -std=c++17 -O2 -Wall -Wextra -MMD -MP
.PHONY: all test test-live test-cli
all: $(BUILD)/space-observer $(BUILD)/MacFoundry\ Observer.app/Contents/MacOS/space-observer

$(BUILD):
	mkdir -p $@
$(BUILD)/Observer.o: src/Observer.mm | $(BUILD)
	$(CXX) $(CPPFLAGS) $(CXXFLAGS) -fobjc-arc -c $< -o $@
$(BUILD)/SlotPolicy.o: src/SlotPolicy.cpp | $(BUILD)
	$(CXX) $(CPPFLAGS) $(CXXFLAGS) -c $< -o $@
$(BUILD)/policy-test.o: tests/policy.cpp | $(BUILD)
	$(CXX) $(CPPFLAGS) $(CXXFLAGS) -c $< -o $@
$(BUILD)/replay.o: tests/replay.mm | $(BUILD)
	$(CXX) $(CPPFLAGS) $(CXXFLAGS) -fobjc-arc -c $< -o $@
$(BUILD)/accessibility-cli-test.o: tests/accessibility_cli.cpp | $(BUILD)
	$(CXX) $(CPPFLAGS) $(CXXFLAGS) -c $< -o $@
$(BUILD)/space-observer: $(BUILD)/Observer.o $(BUILD)/SlotPolicy.o
	$(CXX) $^ -framework AppKit -framework ApplicationServices -framework CoreGraphics -o $@

$(BUILD)/MacFoundry\ Observer.app/Contents/MacOS/space-observer: $(BUILD)/space-observer Observer-Info.plist
	@mkdir -p "$(BUILD)/MacFoundry Observer.app/Contents/MacOS"
	cp "$(BUILD)/space-observer" "$@"
	cp Observer-Info.plist "$(BUILD)/MacFoundry Observer.app/Contents/Info.plist"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier com.macfoundry.Observer "$(BUILD)/MacFoundry Observer.app"

$(BUILD)/policy-test: $(BUILD)/policy-test.o $(BUILD)/SlotPolicy.o
	$(CXX) $^ -o $@
$(BUILD)/replay: $(BUILD)/replay.o $(BUILD)/SlotPolicy.o
	$(CXX) $^ -framework Foundation -o $@
$(BUILD)/accessibility-cli-test: $(BUILD)/accessibility-cli-test.o
	$(CXX) $^ -o $@
test-cli: $(BUILD)/accessibility-cli-test
	$(BUILD)/accessibility-cli-test
test: $(BUILD)/policy-test $(BUILD)/replay $(BUILD)/accessibility-cli-test
	$(BUILD)/policy-test
	$(BUILD)/replay tests/data
	$(BUILD)/accessibility-cli-test
test-live: $(BUILD)/space-observer
	PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 tests/live/check.py --observer $(abspath $<)

-include $(wildcard $(BUILD)/*.d)
