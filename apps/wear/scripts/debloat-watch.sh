#!/usr/bin/env bash
# Reversible user-layer bloat & power-drain control for low-RAM Wear OS 2 watches.
# Leaves System UI, Play Services, Bluetooth, Wi-Fi, DefaultWatchFace fallback,
# Clock, Settings, and all vendor Sensor/Vibrator HALs intact. Never uses pm uninstall.
set -euo pipefail

MODE="${1:---status}"
ADB_BIN="${ADB_BIN:-$(command -v adb || echo "$HOME/Android/Sdk/platform-tools/adb")}"
ADB_ARGS=()
if [[ -n "${ANDROID_SERIAL:-}" ]]; then
	ADB_ARGS=(-s "$ANDROID_SERIAL")
fi

adb_cmd() {
	"$ADB_BIN" "${ADB_ARGS[@]}" "$@"
}

# OEM-specific packages vary by watch model (watchfaces, battery savers, retail
# demos). Supply them at runtime instead of committing device identifiers:
#   POTAETO_WEAR_OEM_PACKAGES="pkg.one pkg.two"
OEM_BLOAT_PACKAGES=()
if [[ -n "${POTAETO_WEAR_OEM_PACKAGES:-}" ]]; then
	read -r -a OEM_BLOAT_PACKAGES <<<"$POTAETO_WEAR_OEM_PACKAGES"
fi

# Strictly non-essential user-layer bloat observed consuming RAM/wakeups on idle Wear OS 2
SAFE_BLOAT_PACKAGES=(
	"com.google.android.apps.fitness"
	"com.google.android.apps.translate"
	"com.google.android.googlequicksearchbox"
	"com.google.android.wearable.assistant"
	"com.google.android.clockwork.gestures.tutorial"
	"${OEM_BLOAT_PACKAGES[@]}"
)

# Extra aggressive power-drain packages for dedicated wearable-node / ultra-low-power mode:
# - com.android.vending: stops background Play Store downloads & dexopt CPU churn
# - com.spotify.music: stops background media churn on a capture-only node
# - com.google.android.googlequicksearchbox: Assistant/search surface, no role on a capture device
# - com.google.android.clockworkicons / clockwork.flashlight: toy vendor apps
# - com.android.providers.userdictionary: typing aid for a watch with no keyboard use
ULTRA_LOW_POWER_PACKAGES=(
	"com.android.vending"
	"com.spotify.music"
	"com.google.android.googlequicksearchbox"
	"com.google.android.clockworkicons"
	"com.google.android.clockwork.flashlight"
	"com.android.providers.userdictionary"
	"${OEM_BLOAT_PACKAGES[@]}"
)

case "$MODE" in
	--apply)
		echo "Disabling optional user-layer bloat packages for user 0 (reversible via --restore)..."
		for pkg in "${SAFE_BLOAT_PACKAGES[@]}"; do
			[[ -n "$pkg" ]] || continue
			adb_cmd shell pm disable-user --user 0 "$pkg" 2>&1 || true
		done
		;;
	--ultra-low-power)
		echo "Applying reversible ultra-low-power profile (safe bloat + Play Store + OEM packages + wake/scan tweaks)..."
		for pkg in "${SAFE_BLOAT_PACKAGES[@]}" "${ULTRA_LOW_POWER_PACKAGES[@]}"; do
			[[ -n "$pkg" ]] || continue
			adb_cmd shell pm disable-user --user 0 "$pkg" 2>&1 || true
		done
		adb_cmd shell "
			settings put secure wake_gesture_enabled 0
			settings put secure double_tap_to_wake 0
			settings put secure doze_enabled 0
			settings put system screen_off_timeout 10000
			settings put global wifi_wakeup_enabled 0
			settings put global ble_scan_always_enabled 0
			settings put global window_animation_scale 0
			settings put global transition_animation_scale 0
			settings put global animator_duration_scale 0
			svc nfc disable 2>/dev/null || true
		"
		echo "Done. Display is now button-wake only (10s timeout; double-tap & wrist-tilt OFF)."
		echo "Note: Wi-Fi & Bluetooth were left ON so ADB remains reachable;"
		echo "turn off Bluetooth ('adb shell svc bluetooth disable') and Wi-Fi when collecting offline for max standby."
		;;
	--restore)
		echo "Restoring optional packages and default UI/gesture settings..."
		for pkg in "${SAFE_BLOAT_PACKAGES[@]}" "${ULTRA_LOW_POWER_PACKAGES[@]}"; do
			[[ -n "$pkg" ]] || continue
			adb_cmd shell pm enable "$pkg" 2>&1 || true
		done
		adb_cmd shell "
			settings put secure wake_gesture_enabled 1
			settings put secure double_tap_to_wake 1
			settings put secure doze_enabled 1
			settings put system screen_off_timeout 30000
			settings put global wifi_wakeup_enabled 1
			settings put global ble_scan_always_enabled 1
			settings put global window_animation_scale 0.5
			settings put global transition_animation_scale 0.5
			settings put global animator_duration_scale 0.5
			svc nfc enable 2>/dev/null || true
		"
		;;
	--status)
		adb_cmd shell "
			echo '=== DISABLED PACKAGES ==='
			pm list packages -d
			echo '=== POWER SETTINGS ==='
			echo \"wake_gesture_enabled=\$(settings get secure wake_gesture_enabled)\"
			echo \"double_tap_to_wake=\$(settings get secure double_tap_to_wake)\"
			echo \"screen_off_timeout=\$(settings get system screen_off_timeout)\"
			echo \"doze_enabled=\$(settings get secure doze_enabled)\"
			echo \"wifi_wakeup_enabled=\$(settings get global wifi_wakeup_enabled)\"
			echo \"ble_scan_always_enabled=\$(settings get global ble_scan_always_enabled)\"
		"
		;;
	*)
		echo "Usage: $0 [--apply|--ultra-low-power|--restore|--status]" >&2
		exit 2
		;;
esac
