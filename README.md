# Pill Dispenser app

Full-screen touchscreen app for the rotating pill dispenser (LC Technology 2027).

## Files
- `app.py` – the app (Tkinter, no extra Python packages)
- `hardware.py` – drives the stepper, servo, sensors and buzzer. Runs the real motors on a Pi, simulates on a PC
- `start.sh` – launcher, restarts the app if it crashes
- `install.sh` – one-time setup (packages, autostart, auto-login, no screen blanking)
- `updater.py` – checks GitHub for new code every minute
- `pi-setup.sh` – one-time: links the Pi's app folder to this GitHub repo
- `enable-hw-pwm.sh` – one-time: servo pulses from the Pi 5's PWM hardware (stops jitter)
- `data/` – created on first run
  - `config.json` – settings + weekly schedule
  - `history.csv` – every dose: taken / missed / extra / error (opens in Excel)
  - `hardware.json` – where the carousel and servo are, saved after every move
  - `app.log` – error log

## Setup on the Pi
```
cd ~/pill-dispenser
bash install.sh
sudo reboot
```

## Auto-updates from GitHub
The app folder on the Pi is a copy of this repo. Push to `main` and the Pi picks it up by itself:
- at boot, and after a crash, `start.sh` pulls the newest code before starting the app
- while running, the app checks GitHub every minute. When there's new code it waits until
  it's idle (home screen, nothing dispensing, no dose due, screen untouched for 30 s),
  shows "Updating…", and restarts into the new code within a few seconds
- Settings > **Updates** shows the version running and has an **Update now** button

`data/` is not in git, so the schedule, history and calibration are never touched.
Don't edit the code on the Pi itself: an update replaces it (a copy of any hand edits is
saved in `data/local-changes-*.patch` first).

### One-time setup on the Pi
Open a terminal on the Pi and run (keeps your schedule and history):
```
git clone https://github.com/Conalmac08/pill-dispenser.git ~/pill-dispenser-git && bash ~/pill-dispenser-git/pi-setup.sh
```
then `sudo reboot`. The old folder is kept as `~/pill-dispenser-old-<date>` until you delete it.

The repo is public, so the Pi needs no password. If it's ever made private, the Pi needs a
read-only deploy key before it can update again.

## Test on a PC (windowed)
```
PILL_WINDOW=480x320 python3 app.py
```
Esc toggles full screen, Ctrl+Q quits.

## How a dose is dispensed
1. The stepper turns the carousel (10T -> 22T idler -> 180T ring = 18:1) the short way round
   until the pill's compartment is over the dispense station.
2. The servo has two states: **closed** (0°, where it sits almost all the time) and
   **open** (90°). Once the carousel has stopped: wait 0.5 s, open, hold 0.5 s, close,
   wait 0.5 s, then the carousel moves on to the next compartment.
3. The carousel never moves unless the servo is closed, and the servo never moves while
   the carousel is turning. The servo signal is switched off while the stepper turns and
   when idle, so it can't jitter.
4. With an IR break-beam in the chute (`BEAM_PIN`), a missed drop is retried twice (open and
   close again), then the app shows "No pill came out of compartment N" and logs an error.

## Wiring (BCM numbers, change at the top of `hardware.py`)
| Part | Pin | Pi physical pin |
|---|---|---|
| A4988 STEP | GPIO20 | 38 |
| A4988 DIR | GPIO21 | 40 |
| A4988 ENABLE | GPIO16 | 36 (or set `ENABLE_PIN = None` and tie EN to GND) |
| A4988 SLEEP + RESET | jumpered together | – |
| A4988 VDD / GND | 3.3V / GND | 1 / 6 |
| A4988 VMOT / GND | 12V rail, 100µF cap across it | – |
| MG90S signal (orange) | GPIO18 | 12 |
| MG90S + / – | servo 5V buck / GND | – |
| IR break-beam receiver (optional) | GPIO17, `BEAM_PIN = 17` | 11 |
| Hall sensor for home (optional) | GPIO27, `HOME_PIN = 27` | 13 |

All grounds must be joined. MS1/MS2/MS3 not connected = full step (`MICROSTEPS = 1`).
For quieter running wire MS2 to 3.3V and set `MICROSTEPS = 4`.

## Steady servo (do this once)
The Pi makes servo pulses in software unless told otherwise, and those go wrong whenever
the Pi is busy: jitter, or the servo suddenly swinging to its ends. Switch on hardware PWM:
```
bash ~/pill-dispenser/enable-hw-pwm.sh
sudo reboot
```
`data/app.log` then says `servo closed at 0 deg (hardware PWM)`. If it says
`software pulses`, hardware PWM isn't on yet.

## First run with motors
1. Set the A4988 current limit low first (about 0.4–0.6 A).
2. Settings > Dispenser > **Calibrate**: nudge the carousel until compartment 1 is over the
   chute, tap **Set as compartment 1**. Use **Go** to check the other compartments line up.
3. **Test drop** opens and closes the servo once where the carousel is.
4. If the carousel turns the wrong way, set `DIR_INVERT = True`. If the servo doesn't quite
   reach 0°/90°, adjust `SERVO_MIN_PULSE` / `SERVO_MAX_PULSE`.
5. **Test all** runs every compartment once (this drops a pill from each!).

Without a home sensor, recalibrate if the carousel is turned by hand. The app asks you to
if the power went off in the middle of a move. With a hall sensor + magnet (`HOME_PIN`),
it finds home by itself at start-up.

To test on a PC without motors nothing needs changing: it simulates automatically.
On the Pi you can force simulation with `SIMULATE = True`.
