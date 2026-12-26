#!/usr/bin/env bash
# Read-only hardware & OS reconnaissance for a Wear OS 2 device over ADB.
# Writes output outside tracked git files by default and omits serial/MAC props.
set -euo pipefail

ADB_BIN="${ADB_BIN:-$(command -v adb || echo "$HOME/Android/Sdk/platform-tools/adb")}"
OUT_DIR="${OUT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd -P)/data/wearables}"
mkdir -p "$OUT_DIR"
OUT_FILE="$OUT_DIR/device-inventory-latest.txt"

ADB_ARGS=()
if [[ -n "${ANDROID_SERIAL:-}" ]]; then
	ADB_ARGS=(-s "$ANDROID_SERIAL")
fi

{
	echo "=== adb devices -l ==="
	"$ADB_BIN" "${ADB_ARGS[@]}" devices -l
	echo ""
	echo "=== getprop (redacted) ==="
	for k in ro.product.manufacturer ro.product.model ro.product.device ro.product.name \
		ro.product.cpu.abi ro.product.cpu.abilist ro.build.fingerprint \
		ro.build.version.release ro.build.version.sdk ro.build.version.incremental \
		ro.build.version.security_patch ro.bootloader ro.hardware ro.boot.slot_suffix; do
		echo "$k=$("$ADB_BIN" "${ADB_ARGS[@]}" shell getprop "$k")"
	done
	echo ""
	echo "=== memory & /data storage ==="
	"$ADB_BIN" "${ADB_ARGS[@]}" shell head -n 10 /proc/meminfo
	"$ADB_BIN" "${ADB_ARGS[@]}" shell df -h /data
	echo ""
	echo "=== dumpsys battery ==="
	"$ADB_BIN" "${ADB_ARGS[@]}" shell dumpsys battery
	echo ""
	echo "=== pm list features ==="
	"$ADB_BIN" "${ADB_ARGS[@]}" shell pm list features
	echo ""
	echo "=== dumpsys sensorservice ==="
	"$ADB_BIN" "${ADB_ARGS[@]}" shell dumpsys sensorservice
} >"$OUT_FILE"

echo "Saved read-only watch inventory to $OUT_FILE"
