CXX := xcrun clang++
BUILD ?= build
CPPFLAGS += -Isrc
CXXFLAGS += -std=c++17 -O2 -Wall -Wextra -MMD -MP
.PHONY: all test test-live
all: $(BUILD)/space-observer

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
$(BUILD)/space-observer: $(BUILD)/Observer.o $(BUILD)/SlotPolicy.o
	$(CXX) $^ -framework AppKit -framework ApplicationServices -framework CoreGraphics -o $@
$(BUILD)/policy-test: $(BUILD)/policy-test.o $(BUILD)/SlotPolicy.o
	$(CXX) $^ -o $@
$(BUILD)/replay: $(BUILD)/replay.o $(BUILD)/SlotPolicy.o
	$(CXX) $^ -framework Foundation -o $@
test: $(BUILD)/policy-test $(BUILD)/replay
	$(BUILD)/policy-test
	$(BUILD)/replay tests/data
test-live: $(BUILD)/space-observer
	PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 tests/live/check.py --observer $(abspath $<)

-include $(wildcard $(BUILD)/*.d)
