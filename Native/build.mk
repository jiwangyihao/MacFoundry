# Included by the root Makefile; the build targets the local Mac architecture.
EW_APP := build/ExtensionWorkbench.app
EW_CONTENTS := $(EW_APP)/Contents
EW_PLUGINS := $(EW_CONTENTS)/PlugIns
EW_MODULES := WindowFloat WindowTitle
EW_APP_EXE := $(EW_CONTENTS)/MacOS/ExtensionWorkbench
EW_SEALS := $(foreach m,$(EW_MODULES),$(EW_PLUGINS)/$(m).bundle/Contents/_CodeSignature/CodeResources)
EW_PINS := $(foreach m,$(EW_MODULES),build/native-generated/Pin$(m).h)
EW_CLANG := xcrun --sdk macosx clang -fobjc-arc -mmacosx-version-min=14.0 -Wall -Wextra -Wno-unused-parameter -O2

.PHONY: native native-demo native-demo-disabled native-smoke native-snapshot
native: $(EW_CONTENTS)/_CodeSignature/CodeResources

# $(1) is a fixed module name; $(2) is its bundle's Contents directory.
define EW_module
$(2)/Info.plist: Native/$(1)-Info.plist
	@mkdir -p "$$(@D)"
	cp "$$<" "$$@"

$(2)/MacOS/$(1): Native/$(1).m Native/ExampleWindowAction.h
	@mkdir -p "$$(@D)"
	$(EW_CLANG) -bundle "$$<" -framework AppKit -framework Foundation -o "$$@"

$(2)/_CodeSignature/CodeResources: $(2)/Info.plist $(2)/MacOS/$(1)
	/usr/bin/codesign --force --sign - --timestamp=none "$(EW_PLUGINS)/$(1).bundle"
endef
$(foreach m,$(EW_MODULES),$(eval $(call EW_module,$(m),$(EW_PLUGINS)/$(m).bundle/Contents)))

build/native-generated/Pin%.h: $(EW_PLUGINS)/%.bundle/Contents/_CodeSignature/CodeResources
	@mkdir -p "$(@D)"
	@hash=$$(/usr/bin/codesign --display --verbose=3 "$(EW_PLUGINS)/$*.bundle" 2>&1 | /usr/bin/awk -F= '/^CDHash=/ {print $$2}'); \
	case "$$hash" in *[![:xdigit:]]*) exit 1;; esac; \
	test "$${#hash}" -eq 40 && printf '#define EW_CDHASH_%s "%s"\n' "$*" "$$hash" > "$@"

$(EW_CONTENTS)/Info.plist: Native/App-Info.plist
	@mkdir -p "$(@D)"
	cp "$<" "$@"

$(EW_APP_EXE): Native/App.m Native/EmbeddedAction.m Native/EmbeddedAction.h Native/ExampleWindowAction.h $(EW_PINS)
	@mkdir -p "$(@D)"
	$(EW_CLANG) -Ibuild/native-generated Native/App.m Native/EmbeddedAction.m -framework AppKit -framework Foundation -framework Security -framework CoreFoundation -o "$@"

$(EW_CONTENTS)/_CodeSignature/CodeResources: $(EW_APP_EXE) $(EW_CONTENTS)/Info.plist $(EW_SEALS)
	/usr/bin/codesign --force --sign - --timestamp=none "$(EW_APP)"

native-demo: native
	/usr/bin/open -n "$(EW_APP)" --args --enable-floating --enable-title

native-demo-disabled: native
	/usr/bin/open -n "$(EW_APP)"

native-smoke: native
	"$(EW_APP_EXE)" --smoke

native-snapshot: native
	"$(EW_APP_EXE)" --smoke --snapshot build/native-window.png
