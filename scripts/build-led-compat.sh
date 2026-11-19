#!/usr/bin/env bash
# Reproducible build for the v2 + Potaeto Protocol v1 compatibility sketch.
#
# Environment (all optional except the config path):
#   ARDUINO_CLI_CONFIG  path to the build workstation arduino-cli.yaml (required)
#   ARDUINO_CLI         arduino-cli binary (default: ~/.local/bin/arduino-cli)
#   FQBN                default: arduino:mbed_nano:nano33ble
#   SKETCH              default: firmware/table_robot_v2_potaeto
#   WORK                default: /tmp/opencode/fw-build-v2-potaeto
#   OUT                 default: $SKETCH/dist
#
# Prints exactly these four lines last:
#   SIZE=<bytes>
#   SHA256=<64 hex>
#   REPRODUCIBLE=yes|no
#   ARTIFACT=<absolute path to the app image>
#
# Never copies or accepts a with_bootloader image. This script does not touch
# the board; flashing is a separate, explicitly approved operation.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

die() {
  echo "ERROR: $*" >&2
  exit 1
}

ARDUINO_CLI_CONFIG="${ARDUINO_CLI_CONFIG:-}"
SKETCH="${SKETCH:-$ROOT/firmware/table_robot_v2_potaeto}"
FQBN="${FQBN:-arduino:mbed_nano:nano33ble}"
WORK="${WORK:-/tmp/opencode/fw-build-v2-potaeto}"
OUT="${OUT:-$SKETCH/dist}"
SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-1700000000}"
MAX_APP_SIZE=983040

[ -n "$ARDUINO_CLI_CONFIG" ] || die "ARDUINO_CLI_CONFIG is required (path to arduino-cli.yaml)"
[ -f "$ARDUINO_CLI_CONFIG" ] || die "arduino-cli config not found: $ARDUINO_CLI_CONFIG"
[ -d "$SKETCH" ] || die "sketch directory not found: $SKETCH"
case "$SKETCH" in
  *with_bootloader*) die "refusing a with_bootloader path: $SKETCH" ;;
esac
case "$OUT" in
  *with_bootloader*) die "refusing a with_bootloader path: $OUT" ;;
esac

if [ -z "${ARDUINO_CLI:-}" ]; then
  if [ -x "$HOME/.local/bin/arduino-cli" ]; then
    ARDUINO_CLI="$HOME/.local/bin/arduino-cli"
  elif command -v arduino-cli >/dev/null 2>&1; then
    ARDUINO_CLI="$(command -v arduino-cli)"
  else
    die "arduino-cli not found (set ARDUINO_CLI)"
  fi
fi
[ -x "$ARDUINO_CLI" ] || die "arduino-cli is not executable: $ARDUINO_CLI"

ARDUINO_CLI_VERSION="$("$ARDUINO_CLI" version 2>/dev/null | sed -n 's/.*Version:[[:space:]]*\([^[:space:]]*\).*/\1/p' | head -n1 || true)"

LIB_LIST="$("$ARDUINO_CLI" lib list --config-file "$ARDUINO_CLI_CONFIG")"
echo "$LIB_LIST" | grep -Eq '^Arduino_JSON[[:space:]]+0\.2\.2([[:space:]]|$)' \
  || die "Arduino_JSON 0.2.2 is not installed (arduino-cli lib install Arduino_JSON@0.2.2)"

CORE_LIST="$("$ARDUINO_CLI" core list --config-file "$ARDUINO_CLI_CONFIG")"
CORE_VERSION="$(echo "$CORE_LIST" | awk '$1=="arduino:mbed_nano" {print $1" "$2; exit}')"
[ -n "$CORE_VERSION" ] || die "core arduino:mbed_nano is not installed"

DATA_DIR="$("$ARDUINO_CLI" config get directories.data --config-file "$ARDUINO_CLI_CONFIG" 2>/dev/null || true)"
GCC_VERSION="unknown"
if [ -n "$DATA_DIR" ] && [ -d "$DATA_DIR/packages/arduino/tools/arm-none-eabi-gcc" ]; then
  GCC_BIN="$(find "$DATA_DIR/packages/arduino/tools/arm-none-eabi-gcc" -maxdepth 3 -type f -name 'arm-none-eabi-g++' 2>/dev/null | sort | head -n1 || true)"
  if [ -n "$GCC_BIN" ]; then
    GCC_VERSION="$("$GCC_BIN" --version 2>/dev/null | head -n1 || true)"
  fi
fi
[ -n "$GCC_VERSION" ] || GCC_VERSION="unknown"

build_once() {
  local build_path="$1"
  rm -rf "$build_path"
  mkdir -p "$build_path"
  SOURCE_DATE_EPOCH="$SOURCE_DATE_EPOCH" "$ARDUINO_CLI" compile \
    --config-file "$ARDUINO_CLI_CONFIG" \
    --fqbn "$FQBN" \
    --build-path "$build_path" \
    --warnings all --no-color \
    "$SKETCH"
}

echo "Building $SKETCH twice with SOURCE_DATE_EPOCH=$SOURCE_DATE_EPOCH" >&2
build_once "$WORK/a"
build_once "$WORK/b"

BIN_NAME="$(basename "$SKETCH").ino.bin"
ELF_NAME="$(basename "$SKETCH").ino.elf"
BIN_A="$WORK/a/$BIN_NAME"
BIN_B="$WORK/b/$BIN_NAME"
ELF_A="$WORK/a/$ELF_NAME"
[ -f "$BIN_A" ] || die "app image not produced: $BIN_A"
[ -f "$BIN_B" ] || die "second app image not produced: $BIN_B"
[ -f "$ELF_A" ] || die "ELF not produced: $ELF_A"
case "$BIN_A$BIN_B" in
  *with_bootloader*) die "refusing a with_bootloader artifact" ;;
esac

SIZE="$(stat -c %s "$BIN_A")"
SHA_A="$(sha256sum "$BIN_A" | awk '{print $1}')"
SHA_B="$(sha256sum "$BIN_B" | awk '{print $1}')"

REPRODUCIBLE="no"
if [ "$SHA_A" = "$SHA_B" ]; then
  REPRODUCIBLE="yes"
fi

[ "$SIZE" -lt "$MAX_APP_SIZE" ] \
  || die "artifact is $SIZE bytes, limit is $MAX_APP_SIZE"

mkdir -p "$OUT"
cp "$BIN_A" "$OUT/$BIN_NAME"
cp "$ELF_A" "$OUT/$ELF_NAME"

SKETCH_REL="${SKETCH#"$ROOT"/}"
{
  echo "sketch=$SKETCH_REL"
  echo "fqbn=$FQBN"
  echo "core=$CORE_VERSION"
  echo "arduino_cli=$ARDUINO_CLI_VERSION"
  echo "gcc=$GCC_VERSION"
  echo "size=$SIZE"
  echo "sha256=$SHA_A"
  echo "reproducible=$REPRODUCIBLE"
  echo "source_date_epoch=$SOURCE_DATE_EPOCH"
  echo "$LIB_LIST" | awk 'NR>1 && $1!="" {print "library="$1" "$2}'
} > "$OUT/manifest.txt"

echo "SIZE=$SIZE"
echo "SHA256=$SHA_A"
echo "REPRODUCIBLE=$REPRODUCIBLE"
echo "ARTIFACT=$OUT/$BIN_NAME"
