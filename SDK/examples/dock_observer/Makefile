# On macOS, make test builds both fixture apps beside the host before A/B/AB.
# After extracting the source kit, run make -C SDK/examples/dock_observer test.
SDK_INCLUDE ?= ../../include
HOST := build/dock-observer
PLUGIN := build/DockObserver.bundle
KIT := build/dock-observer-source.tar.gz
KIT_FILES := LICENSE SDK/include/ew_module_sdk.h \
	$(addprefix SDK/examples/dock_observer/,Makefile host.c plugin.c observer.h dock.m) \
	$(addprefix Verification/ZeroSlotFixture/,build.mk ZeroSlotFixture.m Info.plist InfoB.plist)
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

.PHONY: all test source-kit clean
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

# Match reading_width's portable archive format without checkout metadata.
define write_kit
import gzip, os, sys, tarfile

with gzip.GzipFile(filename="", fileobj=sys.stdout.buffer, mode="wb", compresslevel=9, mtime=0) as gz:
    with tarfile.open(fileobj=gz, mode="w|", format=tarfile.USTAR_FORMAT) as archive:
        for name in sys.argv[1:]:
            with open(name, "rb") as source:
                member = tarfile.TarInfo(name)
                member.size = os.fstat(source.fileno()).st_size
                archive.addfile(member, source)
endef

source-kit: export WRITE_KIT = $(write_kit)
source-kit:
	@mkdir -p build
	@set -e; tmp=$$(mktemp "$(KIT).XXXXXX"); trap 'rm -f "$$tmp"' EXIT; \
	    (cd ../../.. && python3 -c "$$WRITE_KIT" $(KIT_FILES)) > "$$tmp"; \
	    mv "$$tmp" "$(KIT)"

clean:
	rm -f $(HOST) $(PLUGIN) $(KIT)
