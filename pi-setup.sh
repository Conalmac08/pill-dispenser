#!/bin/bash
# One-time: turn ~/pill-dispenser into a GitHub-linked folder that updates itself.
# Run on the Pi (see README, "Auto-updates from GitHub"):
#     git clone https://github.com/Conalmac08/pill-dispenser.git ~/pill-dispenser-git && bash ~/pill-dispenser-git/pi-setup.sh
# Your schedule, history and calibration (data/) are carried over.
set -e
NEW="$(cd "$(dirname "$0")" && pwd)"
TARGET="$HOME/pill-dispenser"

echo "== Checking GitHub can be reached"
git -C "$NEW" fetch --quiet origin main
echo "   OK"

if [ "$NEW" != "$TARGET" ]; then
    echo "== Stopping the app if it's running"
    pkill -f "pill-dispenser.*/start.sh" || true
    pkill -f "python3 -u app.py" || true
    sleep 2

    if [ -d "$TARGET" ]; then
        OLD_DATA="$TARGET/data"
        [ -d "$OLD_DATA" ] || OLD_DATA="$(find "$TARGET" -maxdepth 3 -type d -name data -path '*pill-dispenser*' | head -n 1)"
        if [ -n "$OLD_DATA" ]; then
            echo "== Copying your schedule and history from $OLD_DATA"
            mkdir -p "$NEW/data"
            cp -a "$OLD_DATA/." "$NEW/data/"
        fi
        BACKUP="$HOME/pill-dispenser-old-$(date +%Y%m%d-%H%M%S)"
        echo "== Keeping the old folder as $BACKUP (delete it once everything works)"
        mv "$TARGET" "$BACKUP"
    fi
    mv "$NEW" "$TARGET"
fi

echo "== Running the normal install (packages, autostart)"
bash "$TARGET/install.sh"

echo
echo "All set. From now on the Pi pulls new code from GitHub by itself."
echo "Reboot now:   sudo reboot"
