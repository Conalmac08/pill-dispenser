#!/bin/bash
# One-time setup. From the project folder run:   bash install.sh
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"

echo "== Installing packages"
sudo apt-get update
sudo apt-get install -y git python3-tk python3-gpiozero python3-lgpio alsa-utils fonts-dejavu-core

chmod +x "$DIR/start.sh" "$DIR/app.py"

echo "== Adding the app to desktop autostart"
mkdir -p "$HOME/.config/autostart"
cat > "$HOME/.config/autostart/pill-dispenser.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=Pill Dispenser
Exec="$DIR/start.sh"
Terminal=false
X-GNOME-Autostart-enabled=true
DESKTOP

echo "== Boot straight to the desktop (auto-login) and stop the screen going blank"
sudo raspi-config nonint do_boot_behaviour B4
sudo raspi-config nonint do_blanking 1

echo "Done. Reboot to test:   sudo reboot"
