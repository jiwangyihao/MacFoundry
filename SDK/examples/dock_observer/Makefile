# make test runs the local host. On macOS place the selected fixture app(s)
# beside it, then run build/dock-observer A, B or AB. No permission prompt.
SDK_INCLUDE ?= ../../include
HOST := build/dock-observer
PLUGIN := build/DockObserver.bundle
FLAGS := -O2 -Wall -Wextra -Werror -fvisibility=hidden -I"$(SDK_INCLUDE)"
HEADERS := observer.h $(SDK_INCLUDE)/ew_module_sdk.h Makefile
ifeq ($(shell uname -s),Darwin)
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
	$(HOST) A
	$(HOST) B
	$(HOST) AB

clean:
	rm -f $(HOST) $(PLUGIN)
