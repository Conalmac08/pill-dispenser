"""
Hardware layer for the pill dispenser (Raspberry Pi 5).

How one dose works (one pill from one compartment):
  1. The NEMA 17 stepper (through the A4988 and the 10 -> 22 -> 180 gear train,
     18:1) turns the carousel the short way round until that compartment's pod
     sits over the dispense station.
  2. The MG90S servo's flat blade is now in the slot under that pod's metering
     disc. The servo turns 180 deg (0 -> 180, next time 180 -> 0). One pocket
     passes over the drop hole and its pill falls down the chute, while the
     other pocket refills under the pile.
  3. The blade ends lined up with the carousel's direction of travel again, so
     the carousel can move on. The carousel NEVER moves unless the servo is
     parked at 0 or 180 deg.
  4. Optional IR break-beam sensor in the chute: if no pill is seen, the servo
     wiggles back and forward to clear a jam, then reports an error.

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
HOLD_AFTER_MOVE = 0.15 # seconds the motor holds before the servo turns

# ---- Servo (MG90S) ----------------------------------------------------------
SERVO_MIN_PULSE = 0.0005   # seconds at 0 deg   } adjust if the servo doesn't
SERVO_MAX_PULSE = 0.0024   # seconds at 180 deg } quite reach 0 or 180
SERVO_SIDES = (0, 180)     # the two parked angles (blade lined up with travel)
SERVO_TURN_TIME = 0.9      # seconds for a 180 deg turn (slow = gentle on pills)
SERVO_SETTLE = 0.25        # seconds to hold at the end before cutting the signal

# ---- Drop check (only used when BEAM_PIN is set) ----------------------------
DROP_WAIT = 0.7            # seconds to wait for the pill to reach the sensor
RETRIES = 2                # jam-clearing wiggles before giving up
WIGGLE_DEGREES = 60        # how far the servo backs off on a retry

# ---- Homing (only used when HOME_PIN is set) --------------------------------
HOME_ACTIVE_LOW = True     # A3144 hall sensors and most switches pull LOW when triggered
HOME_SPEED = 150           # full steps per second while searching

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "hardware.json")


class DispenseError(Exception):
    pass


_lock = threading.RLock()
_state = {"pos": 0, "servo_angle": SERVO_SIDES[0], "home_offset": 0, "moving": False}
_sim = True
_error = None
_needs_calibration = False
_beam_count = 0
_step = _dir = _enable = _servo = _buzzer = _beam = _home = None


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
    if _state["servo_angle"] not in SERVO_SIDES:
        _state["servo_angle"] = SERVO_SIDES[0]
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
    global _sim, _error, _step, _dir, _enable, _servo, _buzzer, _beam, _home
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
        _servo = AngularServo(SERVO_PIN, initial_angle=None, min_angle=0, max_angle=180,
                              min_pulse_width=SERVO_MIN_PULSE, max_pulse_width=SERVO_MAX_PULSE)
        if BEAM_PIN is not None:
            # receiver output is open-collector: LOW when the beam is broken
            _beam = DigitalInputDevice(BEAM_PIN, pull_up=True, bounce_time=0.005)
            _beam.when_activated = _count_beam
        if HOME_PIN is not None:
            _home = DigitalInputDevice(HOME_PIN, pull_up=HOME_ACTIVE_LOW)
        if BUZZER_PIN is not None:
            _buzzer = Buzzer(BUZZER_PIN)
        # park the servo where we last left it so the blade is lined up
        _servo.angle = _state["servo_angle"]
        time.sleep(0.5)
        _servo.detach()
        if _home is not None:
            home()
        print(f"[hardware] ready: carousel {STEPS_PER_REV} steps/rev, "
              f"servo at {_state['servo_angle']} deg", flush=True)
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
    if _state["servo_angle"] not in SERVO_SIDES:
        raise DispenseError("Servo blade isn't parked, carousel won't move")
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
def _servo_sweep(a, b, duration):
    if _sim:
        time.sleep(duration)
        return
    n = max(1, int(abs(b - a) / 3))            # ~3 deg per update
    for i in range(1, n + 1):
        _servo.angle = a + (b - a) * i / n
        time.sleep(duration / n)


def _turn_servo(check, label):
    """Flip the blade to the other side, dropping one pill. Returns when parked."""
    global _beam_count
    a = _state["servo_angle"]
    b = SERVO_SIDES[1] if a == SERVO_SIDES[0] else SERVO_SIDES[0]
    _beam_count = 0
    try:
        _servo_sweep(a, b, SERVO_TURN_TIME)
        _state["servo_angle"] = b
        _save_state()
        if not (check and _beam is not None and not _sim):
            time.sleep(SERVO_SETTLE)
            return
        deadline = time.monotonic() + DROP_WAIT
        while _beam_count == 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        tries = 0
        while _beam_count == 0 and tries < RETRIES:
            tries += 1
            back = b + (WIGGLE_DEGREES if b == SERVO_SIDES[0] else -WIGGLE_DEGREES)
            _servo_sweep(b, back, SERVO_TURN_TIME / 3)
            _servo_sweep(back, b, SERVO_TURN_TIME / 3)
            deadline = time.monotonic() + DROP_WAIT
            while _beam_count == 0 and time.monotonic() < deadline:
                time.sleep(0.02)
        time.sleep(SERVO_SETTLE)
        if _beam_count == 0:
            raise DispenseError(f"No pill came out of {label}. It may be empty or jammed.")
    finally:
        if not _sim:
            _servo.angle = _state["servo_angle"]   # always finish parked at a side
            time.sleep(0.15)
            _servo.detach()                        # no signal = no jitter while idle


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
            time.sleep(HOLD_AFTER_MOVE)
            for _ in range(max(1, int(count))):
                _turn_servo(True, label)
        finally:
            _release()


def goto(compartment, total=8):
    _check_ready()
    with _lock:
        try:
            _move_steps(_short_delta(_target_steps(compartment, total)))
        finally:
            _release()


def jog(degrees):
    """Nudge the carousel by a number of carousel degrees (+ forward, - back)."""
    _check_ready()
    with _lock:
        try:
            _move_steps(round(degrees * STEPS_PER_REV / 360), START_SPEED * 2)
        finally:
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
    """Flip the servo once where the carousel is now (drops a pill if one is there)."""
    _check_ready()
    with _lock:
        _turn_servo(False, "the test")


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
