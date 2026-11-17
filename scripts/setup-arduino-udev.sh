#!/usr/bin/env bash
# scripts/setup-arduino-udev.sh
# Sets up udev permissions and dialout group for Arduino Nano 33 BLE Sense Rev2
set -euo pipefail

echo "=== Arduino Nano 33 BLE Sense Rev2 Permissions Setup ==="

# 1. Add current user to dialout group
if ! id -nG "$USER" | grep -qw "dialout"; then
    echo "Adding $USER to dialout group..."
    sudo usermod -a -G dialout "$USER"
    echo "Added $USER to dialout. Note: group changes take effect on new session."
else
    echo "User $USER is already in dialout group."
fi

# 2. Install udev rule for Arduino Nano 33 BLE (VID 2341, PID 805a/005a)
RULE_PATH="/etc/udev/rules.d/99-potaeto-arduino.rules"
echo "Creating udev rule at $RULE_PATH..."
sudo tee "$RULE_PATH" > /dev/null <<'EOF'
# Arduino Nano 33 BLE Sense Rev2
SUBSYSTEM=="tty", ATTRS{idVendor}=="2341", ATTRS{idProduct}=="805a", MODE="0666", SYMLINK+="potaeto-arduino"
SUBSYSTEM=="tty", ATTRS{idVendor}=="2341", ATTRS{idProduct}=="005a", MODE="0666", SYMLINK+="potaeto-arduino"
EOF

# 3. Reload udev rules and trigger
echo "Reloading udev rules..."
sudo udevadm control --reload-rules
sudo udevadm trigger
sudo chmod 666 /dev/ttyACM* 2>/dev/null || true
sudo chmod 666 /dev/potaeto-arduino* 2>/dev/null || true

echo "=== Done! Arduino will be accessible at /dev/potaeto-arduino and /dev/ttyACM* with 0666 permissions ==="
