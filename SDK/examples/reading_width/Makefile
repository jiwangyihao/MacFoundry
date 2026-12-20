# In this directory on macOS:
#   make test                               # offline, no AX access
#   build/reading-width TextEdit "$pid" /absolute/path/notes.txt 760
#   build/reading-width Preview "$pid" /absolute/path/book.pdf 900
# Use the PID of the open document's app. Type a width and Return to adjust;
# empty Return, EOF or Ctrl-C restores the original width. No installation.
SDK_INCLUDE ?= ../../include
OUT_DIR ?= build
HOST := $(OUT_DIR)/reading-width
BUNDLE := $(OUT_DIR)/ReadingWidth.bundle
TEST := $(OUT_DIR)/test-reading-width
KIT := $(OUT_DIR)/reading-width-source.tar.gz
KIT_FILES := Makefile README.md host.m plugin.m window.h window.m test.m
HEADERS := window.h $(SDK_INCLUDE)/ew_module_sdk.h
CC := xcrun --sdk macosx clang
FLAGS := -mmacosx-version-min=14.0 -O2 -fobjc-arc -fvisibility=hidden -Wall -Wextra -Werror \
         -I"$(SDK_INCLUDE)" -framework AppKit -framework ApplicationServices

.PHONY: all test source-kit clean
all: $(HOST)

# MH_BUNDLE keeps the Objective-C image unloadable. No ObjC class definitions.
$(BUNDLE): plugin.m window.m $(HEADERS) Makefile
	@mkdir -p "$(@D)"
	$(CC) $(FLAGS) -bundle plugin.m window.m -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier org.macfoundry.example.reading-width.plugin "$@"

$(HOST): host.m window.m $(HEADERS) $(BUNDLE) Makefile
	$(CC) $(FLAGS) -DRW_SHA256=\"$$('/usr/bin/shasum' -a 256 "$(BUNDLE)" | cut -d' ' -f1)\" host.m window.m -o "$@"
	/usr/bin/codesign --force --sign - --timestamp=none --identifier org.macfoundry.example.reading-width "$@"

$(TEST): test.m plugin.m window.m $(HEADERS) Makefile
	@mkdir -p "$(@D)"
	$(CC) $(FLAGS) test.m plugin.m window.m -o "$@"

test: $(HOST) $(TEST)
	/usr/bin/codesign --verify --strict "$(BUNDLE)"
	/usr/bin/codesign --verify --strict "$(HOST)"
	"$(TEST)"
	"$(HOST)" --check
	"$(HOST)" --check-selection TextEdit 12 "$(CURDIR)/notes.txt" 760
	"$(HOST)" --check-selection Preview 12 "$(CURDIR)/book.pdf" 900
	@for args in 'TextEdit 12 notes.pdf 760' 'Preview 12 book.txt 900' \
	    'Preview 0 example.pdf 780' 'Other 12 notes.txt 780' \
	    'TextEdit 12 notes.txt 479' 'Preview 12 example.pdf 4097'; do \
	    echo "Rejecting $$args"; set -- $$args; \
	    "$(HOST)" --check-selection "$$1" "$$2" "$(CURDIR)/$$3" "$$4"; \
	    test $$? -eq 2 || exit 1; done
	@for args in '' 'TextEdit 12 notes.txt 780' '--plugin custom.bundle'; do \
	    "$(HOST)" $$args >/dev/null 2>&1; test $$? -eq 2 || exit 1; done
	@echo 'Invalid selections and plugin paths rejected'

# Keep the writer in the standalone Makefile. Use the same format on BSD and GNU
# systems, without inheriting filesystem metadata or a gzip filename and clock.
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
	@mkdir -p "$(OUT_DIR)"
	@set -e; tmp=$$(mktemp "$(KIT).XXXXXX"); trap 'rm -f "$$tmp"' EXIT; \
	    (cd ../../.. && python3 -c "$$WRITE_KIT" LICENSE SDK/include/ew_module_sdk.h \
	        $(addprefix SDK/examples/reading_width/,$(KIT_FILES))) > "$$tmp"; \
	    mv "$$tmp" "$(KIT)"

clean:
	rm -f "$(BUNDLE)" "$(HOST)" "$(TEST)" "$(KIT)"
