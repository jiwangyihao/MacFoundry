#!/bin/sh
# Run with sh test_source_kit.sh; no macOS build tools required.
set -eu
cd "$(dirname "$0")/../../.."
tmp=$(mktemp -d "${TMPDIR:-/tmp}/reading-width.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
example=SDK/examples/reading_width
kit=$example/build/reading-width-source.tar.gz
files="LICENSE SDK/include/ew_module_sdk.h $example/Makefile $example/README.md
$example/host.m $example/plugin.m $example/window.h $example/window.m $example/test.m"
printf '%s\n' $files | sort > "$tmp/expected"

pack() {
    make -C "$1/$example" source-kit
    shasum -a 256 "$1/$kit"
    tar -tzf "$1/$kit" > "$tmp/members"
    sort "$tmp/members" > "$tmp/actual"
    diff -u "$tmp/expected" "$tmp/actual"
}

for year in 2001 2025; do
    tree="$tmp/export $year"
    mkdir -p "$tree/SDK/include" "$tree/$example"
    for file in $files; do
        cp "$file" "$tree/$file"
        touch -t "${year}01010000" "$tree/$file"
    done
    pack "$tree"
done
original="$tmp/export 2001/$kit"
cmp "$original" "$tree/$kit"

mkdir "$tmp/unpacked"
tar -xzf "$original" -C "$tmp/unpacked"
for file in $files; do
    cmp "$file" "$tmp/unpacked/$file"
done
pack "$tmp/unpacked"
cmp "$original" "$tmp/unpacked/$kit"

printf '\n/* changed */\n' >> "$tree/$example/plugin.m"
touch -t 202501010000 "$tree/$example/plugin.m"
pack "$tree"
if cmp -s "$original" "$tree/$kit"; then
    echo 'Source change did not affect archive' >&2
    exit 1
fi
tar -xOzf "$tree/$kit" "$example/plugin.m" > "$tmp/changed.m"
cmp "$tree/$example/plugin.m" "$tmp/changed.m"
