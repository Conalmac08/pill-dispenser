"""
Hardware layer for the pill dispenser (Raspberry Pi 5).

How one dose works (one pill from one compartment):
  1. The NEMA 17 stepper (through the A4988 and the 10 -> 22 -> 180 gear train,
     18:1) turns the carousel the short way round until that compartment's pod
     sits over the dispense station.
  2. The MG90S servo has two states: CLOSED (0 deg) and OPEN (90 deg). It sits
     CLOSED all the time. Once the carousel has stopped on a compartment:
        wait 0.5 s -> OPEN -> hold 0.5 s -> CLOSED -> wait 0.5 s -> next one
  3. The carousel NEVER moves unless the servo is CLOSED, and the servo never
     moves while the carousel is moving (one lock covers both). The servo
     signal is switched OFF while the stepper runs: the Pi makes servo pulses
     in software, and the stepper loop throws their timing off (= jitter).
  4. Optional IR break-beam sensor in the chute: if no pill is seen, it opens
     and closes again (up to RETRIES times), then reports an error.

app.py calls:
    setup(), dispense(compartment, total, count=1), status(), position(total),
    jog(degrees), goto(compartment, total), set_compartment1_here(),
    test_drop(), alarm_on(), alarm_off(), cleanup()
Everything that moves runs in a background thread, so it's fine for it to block.

The carousel position and servo side are saved in data/hardware.json after
every move, so the app knows where things are after a restart. Without a home
sensor, use Settings > Dispenser > Calibrate if the carousel was moved by hand
or the power went off mid-move.
"""
import json
import os
import threading
import time

# None = automatic: real motors on a Raspberry Pi, simulation anywhere else.
# Set True to force simulation on the Pi (e.g. motors unplugged).
SIMULATE = None

# ---- Wiring (BCM GPIO numbers, NOT physical pin numbers) -------------------
STEP_PIN = 20          # A4988 STEP   (physical pin 38)
DIR_PIN = 21           # A4988 DIR    (physical pin 40)
ENABLE_PIN = 16        # A4988 ENABLE (physical pin 36), active LOW. None if EN is tied to GND
SERVO_PIN = 18         # MG90S signal (physical pin 12)
BEAM_PIN = None        # IR break-beam receiver in the chute, e.g. 17 (pin 11). None = no sensor
HOME_PIN = None        # hall sensor / limit switch for carousel home, e.g. 27 (pin 13). None = no sensor
BUZZER_PIN = None      # active buzzer, e.g. 23. None = no buzzer

# ---- Stepper + gears --------------------------------------------------------
MOTOR_STEPS = 200      # 1.8 deg NEMA 17
MICROSTEPS = 1         # MS1/MS2/MS3 not connected = full step. 1/4 step (MS2 HIGH) = 4 (quieter)
GEAR_RATIO = 180 / 10  # 10T motor gear -> 22T idler -> 180T carousel ring = 18:1
STEPS_PER_REV = round(MOTOR_STEPS * MICROSTEPS * GEAR_RATIO)   # 3600 at full step = 0.1 deg each
DIR_INVERT = False     # flip if the carousel turns the wrong way

MAX_SPEED = 500        # full steps per second at the motor (500 = ~2.5 motor turns/s)
START_SPEED = 120      # full steps per second at the start/end of a move
RAMP_STEPS = 150       # full steps to speed up / slow down over

# ---- Servo (MG90S): two states only ----------------------------------------
SERVO_CLOSED = 0           # state 1, where it sits almost all the time
SERVO_OPEN = 90            # state 2, only for OPEN_TIME at each compartment
WAIT_BEFORE_OPEN = 0.5     # seconds after the carousel stops
OPEN_TIME = 0.5            # seconds it stays open
WAIT_AFTER_CLOSE = 0.5     # seconds after closing before the carousel moves on
SERVO_RANGE = 270          # it's a 270 deg servo
SERVO_MIN_PULSE = 0.0005   # seconds at 0 deg   } standard for 270 deg servos.
SERVO_MAX_PULSE = 0.0025   # seconds at 270 deg } Adjust if 0/90 aren't quite right

# ---- Drop check (only used when BEAM_PIN is set) ----------------------------
DROP_WAIT = 0.7            # seconds to wait for the pill to reach the sensor
RETRIES = 2                # extra open/close goes before giving up

# ---- Homing (only used when HOME_PIN is set) --------------------------------
HOME_ACTIVE_LOW = True     # A3144 hall sensors and most switches pull LOW when triggered
HOME_SPEED = 150           # full steps per second while searching

# ---- Servo signal source ----------------------------------------------------
# Software pulses (gpiozero) get thrown off whenever the Pi is busy, which makes the
# servo jitter or swing to its ends. The Pi 5 can make the pulses in hardware on
# GPIO18 instead, rock steady. Turn that on once with:  bash enable-hw-pwm.sh
# The app uses hardware PWM automatically when it's there, software otherwise.
USE_HARDWARE_PWM = True
RP1_PWM0 = "1f00098000.pwm"   # the Pi 5's PWM block that GPIO18 belongs to
HW_PWM_CHANNEL = {12: 0, 13: 1, 18: 2, 19: 3}
PWM_ROOT = "/sys/class/pwm"

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "hardware.json")


class DispenseError(Exception):
    pass


_lock = threading.RLock()
_state = {"pos": 0, "home_offset": 0, "moving": False}
_servo_open = False
_sim = True
_error = None
_needs_calibration = False
_beam_count = 0
_step = _dir = _enable = _servo = _buzzer = _beam = _home = None
_servo_kind = "none"


class _HardwareServo:
    """Servo pulses from the Pi 5's PWM hardware via /sys/class/pwm.
    Same .angle / .detach() / .close() as gpiozero's AngularServo."""

    def __init__(self, pin):
        chip = None
        for name in sorted(os.listdir(PWM_ROOT)) if os.path.isdir(PWM_ROOT) else []:
            if RP1_PWM0 in os.path.realpath(f"{PWM_ROOT}/{name}/device"):
                chip = f"{PWM_ROOT}/{name}"
        if chip is None or pin not in HW_PWM_CHANNEL:
            raise RuntimeError("hardware PWM not enabled (run enable-hw-pwm.sh)")
        self.ch = HW_PWM_CHANNEL[pin]
        self.chip = chip
        self.dir = f"{chip}/pwm{self.ch}"
        if not os.path.isdir(self.dir):
            self._w(f"{chip}/export", self.ch)
        for _ in range(50):                    # the files take a moment to appear/get permissions
            if os.access(f"{self.dir}/duty_cycle", os.W_OK):
                break
            time.sleep(0.05)
        os.system(f"pinctrl set {pin} a3 >/dev/null 2>&1")   # make sure the pin is on PWM
        self._w("enable", 0)
        self._w("duty_cycle", 0)
        self._w("period", 20_000_000)          # 50 Hz
        self._w("enable", 1)                   # duty 0 = pin held LOW, servo idle
        self._angle = None

    def _w(self, f, v):
        path = f if f.startswith("/") else f"{self.dir}/{f}"
        with open(path, "w") as fh:
            fh.write(str(int(v)))

    @property
    def angle(self):
        return self._angle

    @angle.setter
    def angle(self, a):
        a = max(0, min(SERVO_RANGE, a))
        pulse = SERVO_MIN_PULSE + (SERVO_MAX_PULSE - SERVO_MIN_PULSE) * a / SERVO_RANGE
        self._w("duty_cycle", round(pulse * 1e9))
        self._angle = a

    def detach(self):
        self._w("duty_cycle", 0)               # no pulses, pin stays driven LOW (not floating)
        self._angle = None

    def close(self):
        try:
            self.detach()
            self._w("enable", 0)
            self._w(f"{self.chip}/unexport", self.ch)
        except OSError:
            pass


# ------------------------------------------------------------------ helpers
def _on_pi():
    try:
        with open("/proc/device-tree/model") as f:
            return "Raspberry Pi" in f.read()
    except OSError:
        return False


def _load_state():
    global _needs_calibration
    try:
        with open(STATE_FILE) as f:
            saved = json.load(f)
        for k in _state:
            if k in saved:
                _state[k] = type(_state[k])(saved[k])
    except (OSError, ValueError, TypeError):
        _needs_calibration = True      # first run: nobody has said where compartment 1 is
    if _state["moving"]:
        _needs_calibration = True      # power went off mid-move
    _state["pos"] %= STEPS_PER_REV


def _save_state():
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(_state, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE_FILE)        # atomic: a power cut can't leave a half-written file


def _wait_until(t):
    """Accurate short delays: sleep most of it, busy-wait the last bit."""
    while True:
        left = t - time.perf_counter()
        if left <= 0:
            return
        if left > 0.002:
            time.sleep(left - 0.0015)


def _target_steps(compartment, total):
    return round((compartment - 1) * STEPS_PER_REV / total) % STEPS_PER_REV


def _short_delta(target):
    delta = (target - _state["pos"]) % STEPS_PER_REV
    if delta > STEPS_PER_REV // 2:
        delta -= STEPS_PER_REV
    return delta


# ------------------------------------------------------------------ setup
def setup():
    """Called once when the app starts. Never raises: problems show up in status()."""
    global _sim, _error, _step, _dir, _enable, _servo, _buzzer, _beam, _home, _servo_kind
    _load_state()
    _sim = SIMULATE if SIMULATE is not None else not _on_pi()
    if _sim:
        print("[hardware] simulation mode - no motors driven", flush=True)
        return
    try:
        from gpiozero import AngularServo, Buzzer, DigitalInputDevice, DigitalOutputDevice
        _step = DigitalOutputDevice(STEP_PIN)
        _dir = DigitalOutputDevice(DIR_PIN)
        if ENABLE_PIN is not None:
            # active_high=False: on() pulls EN low = driver on
            _enable = DigitalOutputDevice(ENABLE_PIN, active_high=False, initial_value=False)
        _servo = None
        if USE_HARDWARE_PWM:
            try:
                _servo = _HardwareServo(SERVO_PIN)
                _servo_kind = "hardware PWM"
            except Exception as e:   # noqa: BLE001
                print(f"[hardware] servo: {e}; using software pulses", flush=True)
        if _servo is None:
            _servo = AngularServo(SERVO_PIN, initial_angle=None, min_angle=0, max_angle=SERVO_RANGE,
                                  min_pulse_width=SERVO_MIN_PULSE, max_pulse_width=SERVO_MAX_PULSE)
            _servo_kind = "software pulses"
        if BEAM_PIN is not None:
            # receiver output is open-collector: LOW when the beam is broken
            _beam = DigitalInputDevice(BEAM_PIN, pull_up=True, bounce_time=0.005)
            _beam.when_activated = _count_beam
        if HOME_PIN is not None:
            _home = DigitalInputDevice(HOME_PIN, pull_up=HOME_ACTIVE_LOW)
        if BUZZER_PIN is not None:
            _buzzer = Buzzer(BUZZER_PIN)
        _servo_close()             # make sure it starts CLOSED
        time.sleep(0.5)
        _servo.detach()
        if _home is not None:
            home()
        print(f"[hardware] ready: carousel {STEPS_PER_REV} steps/rev, "
              f"servo closed at {SERVO_CLOSED} deg ({_servo_kind})", flush=True)
    except Exception as e:   # noqa: BLE001  (show any GPIO problem in the app instead of crashing)
        _error = f"{e.__class__.__name__}: {e}"
        print(f"[hardware] setup failed: {_error}", flush=True)


def status():
    return {
        "simulate": _sim,
        "error": _error,
        "needs_calibration": _needs_calibration and _home is None,
        "has_beam": BEAM_PIN is not None,
        "has_home": HOME_PIN is not None,
        "servo": _servo_kind,
    }


def _check_ready():
    if _error:
        raise DispenseError(f"Motors not ready ({_error})")


def _count_beam():
    global _beam_count
    _beam_count += 1


# ------------------------------------------------------------------ stepper
def _move_steps(delta, speed=None):
    """Move the carousel by delta (micro)steps with a speed ramp. + = forward."""
    if delta == 0:
        return
    if _servo_open:
        raise DispenseError("Servo is open, carousel won't move")
    _servo_off()   # no servo signal at all while the stepper runs (stops jitter)
    n = abs(delta)
    _state["moving"] = True
    _save_state()
    if _sim:
        time.sleep(min(4.0, n / (MAX_SPEED * MICROSTEPS) + 0.2))
    else:
        top = (speed or MAX_SPEED) * MICROSTEPS
        start = min(START_SPEED * MICROSTEPS, top)
        ramp = max(1, RAMP_STEPS * MICROSTEPS)
        _dir.value = (delta > 0) != DIR_INVERT
        if _enable:
            _enable.on()
        time.sleep(0.002)                      # A4988 needs a moment after DIR/EN change
        t = time.perf_counter()
        for i in range(n):
            edge = min(i, n - 1 - i)           # distance from the nearest end of the move
            v = start + (top - start) * min(1.0, edge / ramp)
            _step.on()
            _wait_until(time.perf_counter() + 0.000005)
            _step.off()
            t += 1.0 / v
            _wait_until(t)
    _state["pos"] = (_state["pos"] + delta) % STEPS_PER_REV
    _state["moving"] = False
    _save_state()


def _release():
    if _enable:
        _enable.off()                          # cut holding current so the driver stays cool


def home():
    """Turn forward slowly until the home sensor triggers (needs HOME_PIN)."""
    global _needs_calibration
    if _home is None or _sim:
        return
    with _lock:
        if _home.is_active:                    # already on the magnet: back off first
            _move_steps(-round(STEPS_PER_REV / 36), HOME_SPEED)
        _dir.value = not DIR_INVERT
        if _enable:
            _enable.on()
        time.sleep(0.002)
        for _ in range(int(STEPS_PER_REV * 1.1)):
            if _home.is_active:
                break
            _step.on()
            _wait_until(time.perf_counter() + 0.000005)
            _step.off()
            time.sleep(1.0 / (HOME_SPEED * MICROSTEPS))
        else:
            _release()
            raise DispenseError("Home sensor not found - check the magnet and sensor")
        _state["pos"] = (-_state["home_offset"]) % STEPS_PER_REV
        _state["moving"] = False
        _needs_calibration = False
        _save_state()
        _release()


# ------------------------------------------------------------------ servo
def _servo_off():
    """Stop the servo signal. With no pulses it holds still where it is (closed)."""
    if not _sim and _servo is not None:
        _servo.detach()


def _servo_close():
    global _servo_open
    if not _sim:
        _servo.angle = SERVO_CLOSED
    _servo_open = False


def _servo_open_close():
    """CLOSED -> OPEN for OPEN_TIME -> CLOSED. Only ever called with the carousel stopped."""
    global _servo_open
    try:
        _servo_open = True
        if not _sim:
            _servo.angle = SERVO_OPEN
        time.sleep(OPEN_TIME)
    finally:
        _servo_close()                         # always end CLOSED, even after an error


def _drop_one(check, label):
    """One pill: wait, open, close, wait. Servo is CLOSED when this returns."""
    global _beam_count
    _beam_count = 0
    use_beam = check and _beam is not None and not _sim
    for attempt in range(1 + (RETRIES if use_beam else 0)):
        time.sleep(WAIT_BEFORE_OPEN)
        _servo_open_close()
        time.sleep(WAIT_AFTER_CLOSE)
        if not use_beam or _beam_count > 0:
            return
    raise DispenseError(f"No pill came out of {label}. It may be empty or jammed.")


def _servo_idle():
    """Back to CLOSED and stop the signal, so it can't twitch while idle."""
    if not _sim and _servo is not None:
        _servo_close()
        time.sleep(0.2)
        _servo_off()


# ------------------------------------------------------------------ public
def dispense(compartment, total=8, count=1):
    """Rotate to a compartment and drop `count` pills from it."""
    _check_ready()
    with _lock:
        label = f"compartment {compartment}"
        if _sim:
            print(f"[hardware] (simulated) {label}: rotate, drop {count}", flush=True)
        try:
            _move_steps(_short_delta(_target_steps(compartment, total)))
            for _ in range(max(1, int(count))):
                _drop_one(True, label)
        finally:
            _servo_idle()
            _release()


def goto(compartment, total=8):
    _check_ready()
    with _lock:
        try:
            _move_steps(_short_delta(_target_steps(compartment, total)))
        finally:
            _servo_idle()
            _release()


def jog(degrees):
    """Nudge the carousel by a number of carousel degrees (+ forward, - back)."""
    _check_ready()
    with _lock:
        try:
            _move_steps(round(degrees * STEPS_PER_REV / 360), START_SPEED * 2)
        finally:
            _servo_idle()
            _release()


def set_compartment1_here():
    """Calibration: the compartment over the chute right now is compartment 1."""
    global _needs_calibration
    with _lock:
        _state["home_offset"] = (_state["home_offset"] + _state["pos"]) % STEPS_PER_REV
        _state["pos"] = 0
        _state["moving"] = False
        _needs_calibration = False
        _save_state()


def test_drop():
    """Open and close the servo once where the carousel is now (drops a pill if one is there)."""
    _check_ready()
    with _lock:
        try:
            _drop_one(False, "the test")
        finally:
            _servo_idle()


def position(total=8):
    """(nearest compartment, degrees off it) for the calibration screen."""
    per = STEPS_PER_REV / total
    idx = round(_state["pos"] / per)
    off = (_state["pos"] - idx * per) * 360 / STEPS_PER_REV
    return idx % total + 1, round(off, 1)


def alarm_on():
    if _buzzer:
        _buzzer.beep(on_time=0.3, off_time=0.7)


def alarm_off():
    if _buzzer:
        _buzzer.off()


def cleanup():
    _release()
    for dev in (_step, _dir, _enable, _servo, _buzzer, _beam, _home):
        if dev:
            try:
                dev.close()
            except Exception:   # noqa: BLE001
                pass
