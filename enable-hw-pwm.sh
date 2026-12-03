#!/bin/bash
# One-time: let the Pi 5 make the servo pulses in hardware on GPIO18 (no jitter).
#     bash ~/pill-dispenser/enable-hw-pwm.sh     then reboot
set -e
CFG=/boot/firmware/config.txt
[ -f "$CFG" ] || CFG=/boot/config.txt
if grep -qE '^dtoverlay=pwm(-2chan)?([,: ]|$)' "$CFG"; then
    echo "Hardware PWM is already turned on in $CFG"
else
    echo "dtoverlay=pwm-2chan" | sudo tee -a "$CFG" >/dev/null
    echo "Added dtoverlay=pwm-2chan to $CFG"
fi
echo "Now reboot:   sudo reboot"
echo "After the reboot, data/app.log should say: servo closed at 0 deg (hardware PWM)"
