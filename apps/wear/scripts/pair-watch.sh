#!/usr/bin/env bash
# Pair the watch app via ADB intent extras so you do not have to type a 32-hex
# pairing code on the watch keyboard. Never prints the code or token to logs.
set -euo pipefail

if [[ $# -lt 2 ]]; then
	echo "Usage: $0 <core-base-url> <one-time-pairing-code> [device-name]" >&2
	exit 2
fi

BASE_URL="$1"
PAIR_CODE="$2"
DEVICE_NAME="${3:-wear-edge-01}"
ADB_BIN="${ADB_BIN:-$(command -v adb || echo "$HOME/Android/Sdk/platform-tools/adb")}"
ADB_ARGS=()
if [[ -n "${ANDROID_SERIAL:-}" ]]; then
	ADB_ARGS=(-s "$ANDROID_SERIAL")
fi

"$ADB_BIN" "${ADB_ARGS[@]}" shell am start \
	-a com.potaeto.wear.ACTION_PAIR \
	--es base_url "$BASE_URL" \
	--es device_name "$DEVICE_NAME" \
	--es code "$PAIR_CODE" \
	--ez auto_pair true >/dev/null

echo "Dispatched pairing intent to watch for $BASE_URL ($DEVICE_NAME)"
