# On macOS, make test builds both fixture apps beside the host before A/B/AB.
SDK_INCLUDE ?= ../../include
HOST := build/dock-observer
PLUGIN := build/DockObserver.bundle
FLAGS := -O2 -Wall -Wextra -Werror -fvisibility=hidden -I"$(SDK_INCLUDE)"
HEADERS := observer.h $(SDK_INCLUDE)/ew_module_sdk.h Makefile
OS := $(shell uname -s)
ifeq ($(OS),Darwin)
  AX := dock.m
  LINK := -bundle -fobjc-arc -framework AppKit -framework ApplicationServices
else
  LINK := -shared -fPIC
  DL := -ldl
endif

.PHONY: all test clean
all: $(HOST)

$(PLUGIN): plugin.c $(AX) $(HEADERS)
	@mkdir -p build
	$(CC) $(FLAGS) plugin.c $(AX) $(LINK) -o $@

$(HOST): host.c $(HEADERS) $(PLUGIN)
	$(CC) $(FLAGS) host.c $(DL) -o $@

test: $(HOST)
ifeq ($(OS),Darwin)
	$(MAKE) -C ../../.. -f Verification/ZeroSlotFixture/build.mk \
		ZSF_OUT=SDK/examples/dock_observer/build app app-b
endif
	$(HOST) A
	$(HOST) B
	$(HOST) AB

clean:
	rm -f $(HOST) $(PLUGIN)
