#!/usr/bin/env python3
"""
Pill Dispenser - main touchscreen app (LC Technology 2027)

Runs full screen on the Raspberry Pi. Everything is stored in ./data/
    data/config.json   settings + the weekly pill schedule
    data/history.csv   every dose: taken / missed / extra / error
    data/alarm.wav     alarm sound (made on first run)
    data/app.log       output captured by start.sh

Test on a normal PC in a window:   PILL_WINDOW=480x320 python3 app.py
Keyboard shortcuts:   Esc = toggle full screen,   Ctrl+Q = quit
"""

import csv
import fcntl
import json
import math
import os
import struct
import subprocess
import sys
import threading
import time
import uuid
import wave
import tkinter as tk
import tkinter.font as tkfont
from datetime import date, datetime, timedelta

import hardware
import updater

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
HISTORY_FILE = os.path.join(DATA_DIR, "history.csv")
SOUND_FILE = os.path.join(DATA_DIR, "alarm.wav")
LOCK_FILE = os.path.join(DATA_DIR, ".app.lock")
RESTART_FILE = os.path.join(DATA_DIR, ".restart.json")   # carries state over an update restart

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY_SHORT = dict(zip(DAYS, ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]))
DAY_FULL = dict(zip(DAYS, ["Monday", "Tuesday", "Wednesday", "Thursday",
                           "Friday", "Saturday", "Sunday"]))

UPDATE_QUIET_SECONDS = 30   # auto-update only after the screen has been left alone this long
PROCESSING_SECONDS = 3      # minimum time the "Processing..." popup stays up
BEEP_EVERY_SECONDS = 4      # alarm sound repeat interval
MAX_NAME_LEN = 24

THEMES = {
    "light": {
        "bg": "#E9EFEC", "surface": "#FFFFFF", "surface2": "#D5E0DB",
        "text": "#13201B", "muted": "#566861", "accent": "#0E6B57",
        "on_accent": "#FFFFFF", "alert": "#B3261E", "warn": "#9A5B00",
        "ok": "#1F7A43", "border": "#C3D0CA", "scrim": "#9FB0A8",
    },
    "dark": {
        "bg": "#0E1714", "surface": "#18241F", "surface2": "#26352F",
        "text": "#E6EFEA", "muted": "#94A89F", "accent": "#3DBA98",
        "on_accent": "#04130E", "alert": "#FF6B5B", "warn": "#F0A830",
        "ok": "#56D08A", "border": "#2E3F38", "scrim": "#050A08",
    },
}

# Pixel sizes for a 480x320 screen - scaled up automatically on bigger screens
FONT_SIZES = {
    "clock": (34, "bold"), "xl": (24, "bold"), "lg": (18, "bold"),
    "md": (15, "normal"), "mdb": (15, "bold"), "sm": (12, "normal"),
}

BTN_KINDS = {
    "primary": ("accent", "on_accent"),
    "secondary": ("surface2", "text"),
    "alert": ("alert", "on_accent"),
    "ghost": ("surface", "text"),
    "danger_text": ("surface", "alert"),
}

DEFAULT_SETTINGS = {
    "theme": "light",
    "large_text": False,
    "sound": True,
    "snooze_minutes": 5,
    "missed_after_minutes": 30,
    "compartments": 8,
    "hide_cursor": False,
}

SAMPLE_PILLS = [
    ("Vitamin D", 1, ["09:00"]),
    ("Blood pressure", 2, ["09:00", "20:00"]),
    ("Pain relief", 3, ["14:00"]),
]


# ----------------------------------------------------------------- helpers
def new_id():
    return uuid.uuid4().hex[:8]


def today_key(d=None):
    return DAYS[(d or date.today()).weekday()]


def valid_time(t):
    try:
        datetime.strptime(t, "%H:%M")
        return len(t) == 5
    except (TypeError, ValueError):
        return False


def slot_datetime(day_date, t):
    return datetime.combine(day_date, datetime.strptime(t, "%H:%M").time())


def pills_text(pills):
    return ", ".join(f"{p['name']} (#{p['compartment']})" for p in pills)


def short(text, n):
    return text if len(text) <= n else text[:n - 1] + "…"


def fmt_duration(td):
    h, m = divmod(int(td.total_seconds() // 60), 60)
    if h and m:
        return f"{h} h {m} min"
    return f"{h} h" if h else f"{max(m, 1)} min"


def default_config():
    return {
        "settings": dict(DEFAULT_SETTINGS),
        "schedule": {d: [{"id": new_id(), "name": n, "compartment": c, "times": list(t)}
                         for n, c, t in SAMPLE_PILLS] for d in DAYS},
    }


def make_alarm_sound():
    """Writes a short three-beep chime so no sound files need downloading."""
    if os.path.exists(SOUND_FILE):
        return
    rate, data = 22050, bytearray()
    for freq, dur in [(880, .16), (0, .06), (880, .16), (0, .06), (1175, .32), (0, .25)]:
        n = int(rate * dur)
        for i in range(n):
            v = 0
            if freq:
                env = min(1.0, i / 300, (n - i) / 300)   # fade in/out, no clicks
                v = int(14000 * env * math.sin(2 * math.pi * freq * i / rate))
            data += struct.pack("<h", v)
    with wave.open(SOUND_FILE, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(data))


def single_instance_lock():
    """Stops two copies running if autostart fires twice."""
    os.makedirs(DATA_DIR, exist_ok=True)
    fh = open(LOCK_FILE, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("Pill Dispenser is already running.", file=sys.stderr)
        sys.exit(0)
    return fh


# ------------------------------------------------------------------- store
class Store:
    """Loads and saves everything in data/. Saves are atomic (write a temp
    file, then rename) so pulling the power can't corrupt config.json."""

    def __init__(self):
        os.makedirs(DATA_DIR, exist_ok=True)
        self.first_run = not os.path.exists(CONFIG_FILE)
        self.config = self._load()
        self.save()

    @property
    def settings(self):
        return self.config["settings"]

    @property
    def schedule(self):
        return self.config["schedule"]

    def _load(self):
        cfg = default_config()
        if self.first_run:
            return cfg
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                loaded = json.load(f)
            for k, v in loaded.get("settings", {}).items():
                if k in DEFAULT_SETTINGS and type(v) is type(DEFAULT_SETTINGS[k]):
                    cfg["settings"][k] = v
            sched = loaded.get("schedule", {})
            for d in DAYS:
                if isinstance(sched.get(d), list):
                    cfg["schedule"][d] = [p for p in map(self._clean, sched[d]) if p]
        except (OSError, ValueError, TypeError, AttributeError) as e:
            print(f"config.json unreadable ({e}); saved as .broken, using defaults",
                  file=sys.stderr)
            try:
                os.replace(CONFIG_FILE, CONFIG_FILE + ".broken")
            except OSError:
                pass
        return cfg

    @staticmethod
    def _clean(p):
        if not isinstance(p, dict):
            return None
        try:
            comp = max(1, int(p.get("compartment", 1)))
        except (TypeError, ValueError):
            comp = 1
        return {
            "id": str(p.get("id") or new_id()),
            "name": str(p.get("name", "")).strip()[:MAX_NAME_LEN] or "Unnamed",
            "compartment": comp,
            "times": sorted({t for t in p.get("times", []) if valid_time(t)}),
        }

    def save(self):
        tmp = CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.config, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, CONFIG_FILE)

    def slots(self, day):
        """[(time, [pills]), ...] sorted by time - every alarm for that day."""
        out = {}
        for p in self.schedule[day]:
            for t in p["times"]:
                out.setdefault(t, []).append(p)
        return sorted(out.items())

    def log(self, day, slot, status, pills):
        new_file = not os.path.exists(HISTORY_FILE)
        now = datetime.now()
        with open(HISTORY_FILE, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(["date", "logged_at", "day", "slot", "status", "pills"])
            w.writerow([now.date().isoformat(), now.strftime("%H:%M:%S"),
                        day, slot, status, pills_text(pills)])
            f.flush()
            os.fsync(f.fileno())

    def history(self):
        if not os.path.exists(HISTORY_FILE):
            return []
        try:
            with open(HISTORY_FILE, newline="", encoding="utf-8") as f:
                return list(csv.DictReader(f))
        except OSError:
            return []

    def statuses_for(self, day_date):
        """Latest status of each of that day's slots, e.g. {"09:00": "taken"}."""
        iso, key, out = day_date.isoformat(), today_key(day_date), {}
        for r in self.history():
            if r.get("date") == iso and r.get("day") == key and r.get("status") in ("taken", "missed"):
                out[r["slot"]] = r["status"]
        return out


# --------------------------------------------------------------------- app
class App:
    def __init__(self, root):
        self.root = root
        self.store = Store()
        self.exit_code = 0
        self.overlays = []
        self.screen = ("home", {})
        self.refs = {}             # home-screen widgets that tick() updates
        self.alarm = None          # {"day", "time", "snooze_until"} while a dose is due
        self.missed_notice = None  # time of the last missed dose, shown on home
        self.busy = False          # True while dispensing
        self.ringing = False
        self.flash = False
        self.last_beep = -1e9
        self.today = date.today()
        self.status = self.store.statuses_for(self.today)
        self.updater = updater.Checker()
        self.update_requested = False          # "Update now" was tapped
        self.next_update_check = time.monotonic() + 15
        self.last_touch = time.monotonic()
        self.load_restart_state()

        if self.store.first_run:   # don't log the sample doses as "missed" on first boot
            now = datetime.now()
            for t, _ in self.store.slots(today_key()):
                if slot_datetime(self.today, t) <= now:
                    self.status[t] = "skip"

        root.title("Pill Dispenser")
        size = os.environ.get("PILL_WINDOW")
        if size:
            self.W, self.H = map(int, size.lower().split("x"))
            root.geometry(f"{self.W}x{self.H}")
        else:
            self.W, self.H = root.winfo_screenwidth(), root.winfo_screenheight()
            root.attributes("-fullscreen", True)
            root.after(500, lambda: root.attributes("-fullscreen", True))
        root.bind("<Escape>", lambda e: root.attributes("-fullscreen",
                                                        not root.attributes("-fullscreen")))
        root.bind("<Control-q>", lambda e: self.quit(0))
        root.bind_all("<ButtonPress>", self.touched, add="+")
        root.bind_all("<KeyPress>", self.touched, add="+")
        root.protocol("WM_DELETE_WINDOW", lambda: self.quit(0))
        self.k = max(1.0, min(self.W / 480, self.H / 320, 3.0))

        family = "DejaVu Sans" if "DejaVu Sans" in tkfont.families() else "Helvetica"
        self.fonts = {n: tkfont.Font(family=family, size=-s, weight=w)
                      for n, (s, w) in FONT_SIZES.items()}
        self.apply_settings()

        make_alarm_sound()
        hardware.setup()

        self.container = tk.Frame(root)
        self.container.pack(fill="both", expand=True)
        self.show("home")
        self.tick()
        root.after(1500, self.check_hardware)

    # ------------------------------------------------------ look and feel
    def s(self, n):
        return max(1, int(n * self.k))

    def apply_settings(self):
        st = self.store.settings
        self.c = THEMES.get(st["theme"], THEMES["light"])
        scale = self.k * (1.2 if st["large_text"] else 1.0)
        for name, (size, _) in FONT_SIZES.items():
            self.fonts[name].configure(size=-int(size * scale))
        self.root.configure(bg=self.c["bg"], cursor="none" if st["hide_cursor"] else "")

    def frame(self, parent, bg="bg", **kw):
        return tk.Frame(parent, bg=self.c[bg], **kw)

    def label(self, parent, text="", font="md", fg="text", bg="bg", **kw):
        return tk.Label(parent, text=text, font=self.fonts[font],
                        fg=self.c[fg], bg=self.c[bg], **kw)

    def button(self, parent, text, command, kind="secondary", font="mdb", px=12, py=7, **kw):
        b = tk.Button(parent, text=text, command=command, font=self.fonts[font],
                      relief="flat", bd=0, highlightthickness=0,
                      padx=self.s(px), pady=self.s(py), **kw)
        self.style_button(b, kind)
        return b

    def style_button(self, b, kind):
        bg, fg = (self.c[k] for k in BTN_KINDS[kind])
        b.configure(bg=bg, fg=fg, activebackground=bg, activeforeground=fg,
                    disabledforeground=self.c["border"])

    def clickable(self, widget, command):
        widget.bind("<Button-1>", lambda e: command())
        for child in widget.winfo_children():
            self.clickable(child, command)

    def tile(self, parent, row, col, title, sub, command=None, kind="surface", title_font="xl"):
        bgk, fgk, subk = {"surface": ("surface", "text", "muted"),
                          "accent": ("accent", "on_accent", "on_accent"),
                          "plain": ("bg", "muted", "muted")}[kind]
        f = tk.Frame(parent, bg=self.c[bgk])
        f.grid(row=row, column=col, sticky="nsew", padx=self.s(3), pady=self.s(3))
        inner = tk.Frame(f, bg=self.c[bgk])          # keeps title + sub centred together
        inner.place(relx=0.5, rely=0.5, anchor="center")
        a = tk.Label(inner, text=title, font=self.fonts[title_font], bg=self.c[bgk], fg=self.c[fgk])
        a.pack()
        b = tk.Label(inner, text=sub, font=self.fonts["sm"], bg=self.c[bgk], fg=self.c[subk],
                     wraplength=int(self.W / 4.6), justify="center")
        b.pack()
        if command:
            self.clickable(f, command)
        return [f, inner, a, b]

    def grid4x2(self, parent):
        g = self.frame(parent)
        for col in range(4):
            g.columnconfigure(col, weight=1, uniform="col")
        for row in range(2):
            g.rowconfigure(row, weight=1, uniform="row")
        return g

    # ----------------------------------------------------------- screens
    def show(self, name, **kw):
        self.screen = (name, kw)
        self.refs = {}
        for w in self.container.winfo_children():
            w.destroy()
        self.container.configure(bg=self.c["bg"])
        getattr(self, "screen_" + name)(**kw)

    def refresh(self):
        name, kw = self.screen
        self.show(name, **kw)

    def header(self, title, back, right=None):
        bar = self.frame(self.container)
        bar.pack(fill="x", padx=self.s(6), pady=(self.s(6), self.s(4)))
        self.button(bar, "◀ Back", back).pack(side="left")
        self.label(bar, title, "lg").pack(side="left", padx=self.s(8))
        if right:
            right(bar)
        body = self.frame(self.container)
        body.pack(fill="both", expand=True, padx=self.s(6), pady=(0, self.s(6)))
        return body

    def pager(self, parent, page, pages, go):
        if pages <= 1:
            return
        row = self.frame(parent)
        row.pack(side="bottom", fill="x", pady=(self.s(4), 0))
        prev = self.button(row, "▲ Prev", lambda: go(page - 1), font="md", py=4)
        nxt = self.button(row, "Next ▼", lambda: go(page + 1), font="md", py=4)
        prev.pack(side="left")
        nxt.pack(side="right")
        self.label(row, f"Page {page + 1} of {pages}", "sm", "muted").pack(side="left", expand=True)
        if page == 0:
            prev.configure(state="disabled")
        if page >= pages - 1:
            nxt.configure(state="disabled")

    @staticmethod
    def paginate(items, page, per):
        pages = max(1, math.ceil(len(items) / per))
        page = min(max(page, 0), pages - 1)
        return items[page * per:(page + 1) * per], page, pages

    # --- home
    def screen_home(self):
        light = self.store.settings["theme"] == "light"
        top = self.frame(self.container)
        top.pack(fill="x", padx=self.s(8), pady=(self.s(4), 0))
        box = self.frame(top)
        box.pack(side="left")
        self.refs["clock"] = self.label(box, "", "clock")
        self.refs["clock"].pack(anchor="w")
        self.refs["date"] = self.label(box, "", "sm", "muted")
        self.refs["date"].pack(anchor="w")
        self.button(top, "Settings", lambda: self.show("settings")).pack(side="right")
        self.button(top, "Pills", lambda: self.show("pills")).pack(side="right", padx=self.s(4))
        self.button(top, "☾" if light else "☀", self.toggle_theme, font="lg", px=10, py=3).pack(side="right")

        kind, title, sub = self.banner_info(datetime.now())
        bgk = {"alarm": "alert", "missed": "warn"}.get(kind, "surface")
        fgk, subk = ("on_accent", "on_accent") if kind in ("alarm", "missed") else ("text", "muted")
        banner = tk.Frame(self.container, bg=self.c[bgk], padx=self.s(8), pady=self.s(4))
        banner.pack(fill="x", padx=self.s(8), pady=self.s(5))
        if kind == "alarm":
            self.refs["snooze"] = self.button(banner, "", self.snooze, "secondary", font="sm", px=8, py=3)
            self.refs["snooze"].pack(side="right")
        texts = tk.Frame(banner, bg=self.c[bgk])
        texts.pack(side="left", fill="x", expand=True)
        wrap = int(self.W * (0.68 if kind == "alarm" else 0.9))
        t1 = tk.Label(texts, text=title, font=self.fonts["mdb"], bg=self.c[bgk], fg=self.c[fgk],
                      anchor="w", justify="left", wraplength=wrap)
        t2 = tk.Label(texts, text=sub, font=self.fonts["sm"], bg=self.c[bgk], fg=self.c[subk],
                      anchor="w", justify="left", wraplength=wrap)
        t1.pack(fill="x")
        t2.pack(fill="x")
        self.refs.update(banner_kind=kind, banner_title=t1, banner_sub=t2)
        if kind == "missed":
            self.clickable(banner, self.dismiss_missed)

        grid = self.grid4x2(self.container)
        grid.pack(fill="both", expand=True, padx=self.s(5), pady=(0, self.s(5)))
        today = today_key()
        for i, d in enumerate(DAYS):
            w = self.tile(grid, i // 4, i % 4, DAY_SHORT[d], self.day_summary(d),
                          lambda d=d: self.on_day(d), "accent" if d == today else "surface")
            if d == today:
                self.refs["today_tile"] = w

        slots = self.store.slots(today)
        done = sum(1 for t, _ in slots if self.status.get(t) == "taken")
        self.tile(grid, 1, 3, f"{done}/{len(slots)}" if slots else "–",
                  "taken today" if slots else "no pills today",
                  lambda: self.show("history", back="home"), "plain")
        self.update_home(datetime.now())

    def day_summary(self, day):
        slots = self.store.slots(day)
        if not slots:
            return "No pills"
        if len(slots) > 4:
            return f"{len(slots)} doses"
        marks = {"taken": " ✓", "missed": " ✗"} if day == today_key() else {}
        parts = [t + marks.get(self.status.get(t), "") for t, _ in slots]
        return "\n".join("  ".join(parts[i:i + 2]) for i in range(0, len(parts), 2))

    def banner_info(self, now):
        if self.alarm:
            day, t = self.alarm["day"], self.alarm["time"]
            names = ", ".join(p["name"] for p in dict(self.store.slots(day)).get(t, []))
            return "alarm", f"Time for your {t} pills", f"Tap {DAY_SHORT[day]} below to get them. {names}"
        if self.missed_notice:
            return ("missed", f"The {self.missed_notice} pills were missed",
                    "Tap today's day to get them now, or tap here to hide this.")
        nxt = self.next_dose(now)
        if not nxt:
            return "info", "No pills set up yet", "Tap Pills to add them."
        when, day, t, pills = nxt
        names = ", ".join(p["name"] for p in pills)
        if when.date() == now.date():
            return "info", f"Next: {t}, in {fmt_duration(when - now)}", names
        word = "tomorrow" if when.date() == now.date() + timedelta(days=1) else DAY_FULL[day]
        return "info", f"Next: {word} at {t}", names

    def next_dose(self, now):
        for offset in range(8):
            d = now.date() + timedelta(days=offset)
            for t, pills in self.store.slots(today_key(d)):
                when = slot_datetime(d, t)
                if when > now and (offset or t not in self.status):
                    return when, today_key(d), t, pills
        return None

    def update_home(self, now):
        r = self.refs
        if "clock" not in r:
            return
        kind, title, sub = self.banner_info(now)
        if kind != r["banner_kind"]:
            self.refresh()
            return
        r["clock"].configure(text=now.strftime("%H:%M"))
        r["date"].configure(text=now.strftime("%A %-d %B"))
        r["banner_title"].configure(text=title)
        r["banner_sub"].configure(text=sub)
        if "snooze" in r and self.alarm:
            until = self.alarm["snooze_until"]
            r["snooze"].configure(text=f"Snoozed\nto {until:%H:%M}" if until and now < until
                                  else f"Snooze\n{self.store.settings['snooze_minutes']} min")
        if self.alarm and "today_tile" in r:
            self.flash = not self.flash
            for w in r["today_tile"]:
                w.configure(bg=self.c["alert" if self.flash else "accent"])

    def toggle_theme(self):
        self.set_setting("theme", "dark" if self.store.settings["theme"] == "light" else "light")

    def dismiss_missed(self):
        self.missed_notice = None
        self.refresh()

    def snooze(self):
        if self.alarm:
            self.alarm["snooze_until"] = datetime.now() + timedelta(
                minutes=self.store.settings["snooze_minutes"])
            self.update_ringing(datetime.now())
            self.update_home(datetime.now())

    # --- pills overview
    def screen_pills(self):
        body = self.header("Pills", lambda: self.show("home"))
        self.label(body, "Pick a day to set its pills and times.", "sm", "muted").pack(anchor="w")
        grid = self.grid4x2(body)
        grid.pack(fill="both", expand=True, pady=(self.s(3), 0))
        for i, d in enumerate(DAYS):
            n_pills, n_times = len(self.store.schedule[d]), len(self.store.slots(d))
            sub = (f"{n_pills} pill{'s' * (n_pills != 1)}\n{n_times} time{'s' * (n_times != 1)}"
                   if n_pills else "Empty")
            self.tile(grid, i // 4, i % 4, DAY_SHORT[d], sub, lambda d=d: self.show("day", day=d))
        self.tile(grid, 1, 3, "", "Same every day?\nSet up one day, then tap Copy.",
                  kind="plain", title_font="sm")

    # --- one day's pills
    def screen_day(self, day, page=0):
        def right(bar):
            self.button(bar, "+ Add", lambda: self.show("pill_edit", day=day), "primary").pack(side="right")
            self.button(bar, "Copy", lambda: self.copy_dialog(day)).pack(side="right", padx=self.s(4))

        body = self.header(DAY_FULL[day], lambda: self.show("pills"), right)
        pills = sorted(self.store.schedule[day],
                       key=lambda p: (p["times"][0] if p["times"] else "99:99", p["name"].lower()))
        shown, page, pages = self.paginate(pills, page, 3)
        self.pager(body, page, pages, lambda p: self.show("day", day=day, page=p))
        lst = self.frame(body)
        lst.pack(fill="both", expand=True)
        if not pills:
            self.label(lst, f"No pills on {DAY_FULL[day]} yet.\nTap + Add to add one.",
                       "md", "muted", justify="center").pack(expand=True)
        for p in shown:
            row = self.frame(lst, "surface", padx=self.s(8), pady=self.s(4))
            row.pack(fill="x", pady=self.s(2))
            self.button(row, "Delete", lambda p=p: self.delete_pill(day, p), "danger_text",
                        font="sm", px=6).pack(side="right")
            self.button(row, "Edit", lambda p=p: self.show("pill_edit", day=day, pill_id=p["id"]),
                        font="sm").pack(side="right", padx=self.s(4))
            info = self.frame(row, "surface")
            info.pack(side="left", fill="x", expand=True)
            self.label(info, p["name"], "mdb", bg="surface", anchor="w").pack(fill="x")
            times = ", ".join(p["times"]) or "no times set"
            self.label(info, f"Compartment {p['compartment']}   {times}", "sm", "muted", "surface",
                       anchor="w").pack(fill="x")
            self.clickable(info, lambda p=p: self.show("pill_edit", day=day, pill_id=p["id"]))

    def delete_pill(self, day, pill):
        def do():
            self.store.schedule[day] = [p for p in self.store.schedule[day] if p["id"] != pill["id"]]
            self.store.save()
            self.refresh()
            self.toast("Deleted")
        self.ask(f"Delete {pill['name']}?", f"It will be removed from {DAY_FULL[day]} only.",
                 [("Cancel", "secondary", None), ("Delete", "alert", do)])

    def copy_dialog(self, src):
        chosen, btns = set(), {}
        ov, card = self.overlay()
        self.label(card, f"Copy {DAY_FULL[src]} to…", "lg", bg="surface").pack()
        self.label(card, "Pills on the days you pick will be replaced.", "sm", "muted",
                   "surface").pack(pady=(0, self.s(6)))
        row = self.frame(card, "surface")
        row.pack()

        def restyle():
            for d, b in btns.items():
                self.style_button(b, "primary" if d in chosen else "secondary")

        def toggle(d):
            chosen.symmetric_difference_update({d})
            restyle()

        def all_days():
            chosen.update(btns)
            restyle()

        def do_copy():
            if not chosen:
                self.toast("Pick at least one day")
                return
            for d in chosen:
                self.store.schedule[d] = [dict(p, id=new_id(), times=list(p["times"]))
                                          for p in self.store.schedule[src]]
            self.store.save()
            self.close_overlay(ov)
            self.toast("Copied to " + ", ".join(DAY_SHORT[d] for d in DAYS if d in chosen))

        for d in DAYS:
            if d != src:
                btns[d] = self.button(row, DAY_SHORT[d], lambda d=d: toggle(d), font="md", px=7, py=5)
                btns[d].pack(side="left", padx=self.s(2))
        actions = self.frame(card, "surface")
        actions.pack(pady=(self.s(8), 0))
        self.button(actions, "All days", all_days).pack(side="left")
        self.button(actions, "Cancel", lambda: self.close_overlay(ov), "ghost").pack(side="left", padx=self.s(4))
        self.button(actions, "Copy", do_copy, "primary").pack(side="left")

    # --- add / edit one pill
    def screen_pill_edit(self, day, pill_id=None, draft=None):
        if draft is None:
            pill = next((p for p in self.store.schedule[day] if p["id"] == pill_id), None)
            if pill:
                draft = {"name": pill["name"], "compartment": pill["compartment"],
                         "times": list(pill["times"])}
            else:
                pill_id, draft = None, {"name": "", "compartment": 1, "times": []}
            self.screen = ("pill_edit", {"day": day, "pill_id": pill_id, "draft": draft})

        body = self.header(("Edit pill" if pill_id else "New pill") + f", {DAY_SHORT[day]}",
                           lambda: self.show("day", day=day),
                           lambda bar: self.button(bar, "Save", lambda: self.save_pill(day, pill_id, draft),
                                                   "primary").pack(side="right"))
        form = self.frame(body)
        form.pack(fill="both", expand=True)
        form.columnconfigure(1, weight=1)
        for r, text in enumerate(["Name", "Compartment", "Times"]):
            self.label(form, text, "sm", "muted", anchor="w").grid(
                row=r, column=0, sticky="nw", padx=(0, self.s(6)), pady=self.s(8))

        name_row = self.frame(form)
        name_row.grid(row=0, column=1, sticky="ew", pady=self.s(3))
        var = tk.StringVar(value=draft["name"])
        var.trace_add("write", lambda *_: draft.__setitem__("name", var.get()[:MAX_NAME_LEN]))
        entry = tk.Entry(name_row, textvariable=var, font=self.fonts["md"], bg=self.c["surface"],
                         fg=self.c["text"], insertbackground=self.c["text"], relief="flat",
                         highlightthickness=1, highlightbackground=self.c["border"],
                         highlightcolor=self.c["accent"])
        entry.pack(side="left", fill="x", expand=True, ipady=self.s(4))
        self.button(name_row, "Keyboard", lambda: self.keyboard(var), font="sm", px=8,
                    py=5).pack(side="left", padx=(self.s(4), 0))

        comp_row = self.frame(form)
        comp_row.grid(row=1, column=1, sticky="w", pady=self.s(3))
        for i in range(1, self.store.settings["compartments"] + 1):
            self.button(comp_row, str(i),
                        lambda i=i: (draft.__setitem__("compartment", i), self.refresh()),
                        "primary" if draft["compartment"] == i else "secondary",
                        px=8, py=4).grid(row=(i - 1) // 8, column=(i - 1) % 8, padx=1, pady=1)

        times_row = self.frame(form)
        times_row.grid(row=2, column=1, sticky="w", pady=self.s(3))
        times = sorted(draft["times"])
        for j, t in enumerate(times):
            self.button(times_row, f"{t}  ✕", lambda t=t: (draft["times"].remove(t), self.refresh()),
                        font="md", px=7, py=4).grid(row=j // 3, column=j % 3, padx=1, pady=1)
        j = len(times)
        self.button(times_row, "+ Add time",
                    lambda: self.pick_time(lambda t: self.add_time(draft, t),
                                           times[-1] if times else "09:00"),
                    "primary", font="md", px=7, py=4).grid(row=j // 3, column=j % 3, padx=1, pady=1)
        if times:
            self.label(body, "Tap a time to remove it.", "sm", "muted").pack(anchor="w")

    def add_time(self, draft, t):
        if t in draft["times"]:
            self.toast(f"{t} is already added")
        else:
            draft["times"].append(t)
            self.refresh()

    def save_pill(self, day, pill_id, draft, force=False):
        name = draft["name"].strip()
        if not name:
            return self.ask("Name needed", "Type the pill's name first.", [("OK", "primary", None)])
        if not draft["times"]:
            return self.ask("Time needed", "Add at least one time to take it.", [("OK", "primary", None)])
        comp = draft["compartment"]
        clash = next((p for p in self.store.schedule[day] if p["compartment"] == comp
                      and p["id"] != pill_id and p["name"].lower() != name.lower()), None)
        if clash and not force:
            return self.ask(f"Compartment {comp} is in use",
                            f"{clash['name']} is already in compartment {comp} on {DAY_FULL[day]}.",
                            [("Change it", "secondary", None),
                             ("Save anyway", "primary", lambda: self.save_pill(day, pill_id, draft, True))])
        data = {"name": name[:MAX_NAME_LEN], "compartment": comp, "times": sorted(set(draft["times"]))}
        pill = next((p for p in self.store.schedule[day] if p["id"] == pill_id), None)
        if pill:
            pill.update(data)
        else:
            self.store.schedule[day].append({"id": new_id(), **data})
        self.store.save()
        self.show("day", day=day)
        self.toast("Saved")

    # --- settings
    def screen_settings(self, page=0):
        body = self.header("Settings", lambda: self.show("home"))
        rows = [
            ("Theme", lambda f: self.choice(f, "theme", [("Light", "light"), ("Dark", "dark")])),
            ("Text size", lambda f: self.choice(f, "large_text", [("Normal", False), ("Large", True)])),
            ("Alarm sound", lambda f: (
                self.choice(f, "sound", [("Off", False), ("On", True)]),
                self.button(f, "Test", self.play_sound, font="md", px=8, py=4).pack(side="left", padx=self.s(6)))),
            ("Snooze for", lambda f: self.stepper(f, "snooze_minutes", 1, 30, 1, "min")),
            ("Missed after", lambda f: self.stepper(f, "missed_after_minutes", 10, 180, 10, "min")),
            ("Compartments", lambda f: self.stepper(f, "compartments", 1, 16, 1, "")),
            ("Dispenser", lambda f: (
                self.button(f, "Calibrate", lambda: self.show("calibrate"), font="md",
                            px=8, py=4).pack(side="left", padx=self.s(2)),
                self.button(f, "Test all", self.test_dispenser, font="md",
                            px=8, py=4).pack(side="left", padx=self.s(2)))),
            ("Mouse pointer", lambda f: self.choice(f, "hide_cursor", [("Show", False), ("Hide", True)])),
            ("History", lambda f: self.button(f, "View history", lambda: self.show("history"),
                                              font="md", px=8, py=4).pack(side="left")),
            ("Updates", lambda f: (
                self.label(f, updater.version(), "sm", "muted", bg="surface").pack(side="left", padx=self.s(4)),
                self.button(f, "Update now", self.update_now, font="md",
                            px=8, py=4).pack(side="left"))),
            ("Exit app", lambda f: self.button(f, "Exit to desktop", self.confirm_exit, "alert",
                                               font="md", px=8, py=4).pack(side="left")),
        ]
        shown, page, pages = self.paginate(rows, page, 4)
        self.pager(body, page, pages, lambda p: self.show("settings", page=p))
        lst = self.frame(body)
        lst.pack(fill="both", expand=True)
        for title, build in shown:
            row = self.frame(lst, "surface", padx=self.s(8), pady=self.s(4))
            row.pack(fill="x", pady=self.s(2))
            self.label(row, title, "mdb", bg="surface").pack(side="left")
            ctrl = self.frame(row, "surface")
            ctrl.pack(side="right")
            build(ctrl)

    def choice(self, parent, key, options):
        for text, value in options:
            self.button(parent, text, lambda v=value: self.set_setting(key, v),
                        "primary" if self.store.settings[key] == value else "secondary",
                        font="md", px=10, py=4).pack(side="left", padx=self.s(2))

    def stepper(self, parent, key, lo, hi, step, unit):
        v = self.store.settings[key]
        self.button(parent, "−", lambda: self.set_setting(key, max(lo, v - step)),
                    font="lg", px=12, py=0).pack(side="left")
        self.label(parent, f"{v} {unit}".strip(), "mdb", bg="surface", width=7).pack(side="left")
        self.button(parent, "+", lambda: self.set_setting(key, min(hi, v + step)),
                    font="lg", px=12, py=0).pack(side="left")

    def set_setting(self, key, value):
        if key == "compartments":
            used = max((p["compartment"] for d in DAYS for p in self.store.schedule[d]), default=0)
            if value < used:
                self.toast(f"Compartment {used} is still in use")
                return
        self.store.settings[key] = value
        self.store.save()
        self.apply_settings()
        self.refresh()

    def confirm_exit(self):
        self.ask("Exit to desktop?", "Alarms won't go off until the app is started again.",
                 [("Cancel", "secondary", None), ("Exit", "alert", lambda: self.quit(0))])

    def check_hardware(self):
        st = hardware.status()
        if st["error"]:
            self.ask("Motor problem", f"The motors couldn't start:\n{st['error']}\n"
                     "Check the wiring, then restart the app.", [("OK", "primary", None)])
        elif st["needs_calibration"] and not self.busy:
            self.ask("Check the carousel", "The app doesn't know where the carousel is. "
                     "Line compartment 1 up over the chute before dispensing.",
                     [("Later", "secondary", None),
                      ("Calibrate", "primary", lambda: self.show("calibrate"))])

    # --- carousel calibration
    def screen_calibrate(self, comp=1):
        body = self.header("Calibrate carousel", lambda: self.show("settings", page=1))
        n = self.store.settings["compartments"]
        st = hardware.status()
        note = "Simulation: no motors connected. " if st["simulate"] else ""
        self.label(body, note + "Turn the carousel until compartment 1 is over the chute, "
                   "then tap Set.", "md", "muted", wraplength=self.W - self.s(24),
                   justify="left").pack(anchor="w")
        pos = self.label(body, "", "mdb")
        pos.pack(pady=self.s(4))

        def show_pos():
            c, off = hardware.position(n)
            pos.configure(text=f"Over the chute: compartment {c}" +
                          (f"  ({off:+.1f}°)" if off else ""))
        show_pos()

        jogs = self.frame(body)
        jogs.pack(pady=self.s(2))
        for text, deg in (("◀◀ 5°", -5), ("◀ 0.5°", -0.5), ("0.5° ▶", 0.5), ("5° ▶▶", 5)):
            self.button(jogs, text, lambda d=deg: self.hw_async(lambda: hardware.jog(d), show_pos),
                        font="md", px=10, py=9).pack(side="left", padx=self.s(3))

        row = self.frame(body)
        row.pack(pady=self.s(6))
        self.button(row, "Set as compartment 1", lambda: (
            hardware.set_compartment1_here(), show_pos(), self.toast("Compartment 1 set")),
            "primary", font="md", px=10, py=9).pack(side="left", padx=self.s(3))
        self.button(row, "Test drop", lambda: self.hw_async(hardware.test_drop),
                    font="md", px=10, py=9).pack(side="left", padx=self.s(3))

        go = self.frame(body)
        go.pack()
        self.button(go, "−", lambda: self.show("calibrate", comp=(comp - 2) % n + 1),
                    font="lg", px=12, py=0).pack(side="left")
        self.label(go, f"Compartment {comp}", "mdb", width=13).pack(side="left")
        self.button(go, "+", lambda: self.show("calibrate", comp=comp % n + 1),
                    font="lg", px=12, py=0).pack(side="left")
        self.button(go, "Go", lambda: self.hw_async(lambda: hardware.goto(comp, n), show_pos),
                    font="md", px=12, py=4).pack(side="left", padx=self.s(6))

    def hw_async(self, action, then=None):
        """Run a short motor move in a thread so the screen doesn't freeze."""
        if getattr(self, "hw_moving", False):
            return
        self.hw_moving = True
        result = {}

        def worker():
            try:
                action()
            except Exception as e:   # noqa: BLE001
                result["error"] = str(e)

        th = threading.Thread(target=worker, daemon=True)
        th.start()

        def poll():
            if th.is_alive():
                self.root.after(50, poll)
                return
            self.hw_moving = False
            if "error" in result:
                self.ask("Dispenser problem", result["error"], [("OK", "primary", None)])
            elif then and self.screen[0] == "calibrate":
                then()
        poll()

    def test_dispenser(self):
        n = self.store.settings["compartments"]
        steps = [(f"Compartment {i}", lambda i=i: hardware.dispense(i, n)) for i in range(1, n + 1)]
        self.run_processing(steps, lambda err: self.ask(
            "Test failed" if err else "Test finished",
            err or f"All {n} compartments were run once.", [("OK", "primary", None)]))

    # --- history
    def screen_history(self, page=0, back="settings"):
        body = self.header("History", lambda: self.show(back))
        rows = self.store.history()
        since = (date.today() - timedelta(days=6)).isoformat()
        latest = {}
        for r in rows:   # latest status per dose, so "missed then taken" counts once
            if r.get("date", "") >= since and r.get("status") in ("taken", "missed"):
                latest[(r["date"], r["day"], r["slot"])] = r["status"]
        taken, total = sum(v == "taken" for v in latest.values()), len(latest)
        self.label(body, f"Last 7 days: {taken} of {total} doses taken ({round(100 * taken / total)}%)"
                   if total else "Nothing logged yet.", "mdb").pack(anchor="w", pady=(0, self.s(3)))

        shown, page, pages = self.paginate(rows[::-1], page, 5)
        self.pager(body, page, pages, lambda p: self.show("history", page=p, back=back))
        lst = self.frame(body)
        lst.pack(fill="both", expand=True)
        colors = {"taken": "ok", "missed": "alert", "extra": "accent", "error": "warn"}
        for r in shown:
            row = self.frame(lst, "surface", padx=self.s(8), pady=self.s(3))
            row.pack(fill="x", pady=self.s(2))
            try:
                d = datetime.strptime(r["date"], "%Y-%m-%d").strftime("%a %-d %b")
            except (KeyError, ValueError):
                d = r.get("date", "?")
            st = r.get("status", "")
            st_text = st.capitalize() + (f" ({DAY_SHORT.get(r.get('day'), '?')})" if st == "extra" else "")
            self.label(row, f"{d}  {r.get('slot', '')}", "mdb", bg="surface").pack(side="left")
            self.label(row, st_text, "mdb", colors.get(st, "muted"), "surface").pack(side="right")
            self.label(row, short(r.get("pills", ""), 30), "sm", "muted", "surface", anchor="w").pack(
                side="left", fill="x", expand=True, padx=self.s(8))

    # ---------------------------------------------------------- overlays
    def overlay(self, full=False):
        ov = tk.Frame(self.root, bg=self.c["surface" if full else "scrim"])
        ov.place(x=0, y=0, relwidth=1, relheight=1)
        ov.lift()
        card = tk.Frame(ov, bg=self.c["surface"], padx=self.s(12), pady=self.s(8),
                        highlightthickness=0 if full else 2, highlightbackground=self.c["border"])
        if full:
            card.pack(fill="both", expand=True)
        else:
            card.place(relx=0.5, rely=0.5, anchor="center")
        self.overlays.append(ov)
        return ov, card

    def close_overlay(self, ov):
        if ov in self.overlays:
            self.overlays.remove(ov)
        try:
            ov.destroy()
        except tk.TclError:
            pass

    def close_all_overlays(self):
        for ov in list(self.overlays):
            if not getattr(ov, "protected", False):   # never close "Processing…"
                self.close_overlay(ov)

    def ask(self, title, message, buttons):
        """Popup with buttons: [(text, kind, callback or None), ...]"""
        ov, card = self.overlay()
        wrap = int(self.W * 0.8)
        self.label(card, title, "lg", bg="surface", wraplength=wrap, justify="center").pack(pady=(0, self.s(4)))
        if message:
            self.label(card, message, "md", "muted", "surface", wraplength=wrap,
                       justify="center").pack(pady=(0, self.s(8)))
        row = self.frame(card, "surface")
        row.pack()
        for text, kind, cb in buttons:
            self.button(row, text, lambda cb=cb: self._answer(ov, cb), kind).pack(side="left", padx=self.s(4))
        return ov

    def _answer(self, ov, cb):
        self.close_overlay(ov)
        if cb:
            cb()

    def toast(self, text):
        t = tk.Label(self.root, text=text, font=self.fonts["mdb"], bg=self.c["text"], fg=self.c["bg"],
                     padx=self.s(12), pady=self.s(5))
        t.place(relx=0.5, rely=0.96, anchor="s")
        t.lift()
        self.root.after(2200, t.destroy)

    def pick_time(self, on_done, start="09:00"):
        val = {"h": int(start[:2]), "m": int(start[3:]) // 5 * 5}
        ov, card = self.overlay()
        self.label(card, "Choose a time", "lg", bg="surface").pack()
        row = self.frame(card, "surface")
        row.pack(pady=self.s(2))
        disp = {}

        def show_val():
            disp["h"].configure(text=f"{val['h']:02d}")
            disp["m"].configure(text=f"{val['m']:02d}")

        def change(key, delta, mod):
            val[key] = (val[key] + delta) % mod
            show_val()

        for column, (key, step, mod) in [(0, ("h", 1, 24)), (2, ("m", 5, 60))]:
            f = self.frame(row, "surface")
            f.grid(row=0, column=column, padx=self.s(6))
            self.button(f, "▲", lambda k=key, s=step, m=mod: change(k, s, m), font="lg", px=20, py=1).pack(fill="x")
            disp[key] = self.label(f, "", "xl", bg="surface")
            disp[key].pack()
            self.button(f, "▼", lambda k=key, s=step, m=mod: change(k, -s, m), font="lg", px=20, py=1).pack(fill="x")
        self.label(row, ":", "xl", bg="surface").grid(row=0, column=1)
        show_val()

        presets = self.frame(card, "surface")
        presets.pack(pady=self.s(4))
        for p in ["08:00", "09:00", "13:00", "18:00", "21:00"]:
            self.button(presets, p, lambda p=p: (val.update(h=int(p[:2]), m=int(p[3:])), show_val()),
                        font="sm", px=5, py=3).pack(side="left", padx=1)
        actions = self.frame(card, "surface")
        actions.pack()
        self.button(actions, "Cancel", lambda: self.close_overlay(ov), "ghost").pack(side="left", padx=self.s(4))
        self.button(actions, "Add time", lambda: (self.close_overlay(ov), on_done(f"{val['h']:02d}:{val['m']:02d}")),
                    "primary").pack(side="left")

    def keyboard(self, var):
        """Full-screen on-screen keyboard for typing pill names."""
        ov, card = self.overlay(full=True)
        caps = {"on": not var.get()}
        top = self.frame(card, "surface")
        top.pack(fill="x")
        shown = self.label(top, "", "lg", bg="surface", anchor="w")
        shown.pack(side="left", fill="x", expand=True)
        self.button(top, "Done", lambda: self.close_overlay(ov), "primary").pack(side="right")
        keys = self.frame(card, "surface")
        keys.pack(fill="both", expand=True, pady=(self.s(4), 0))
        letters = []

        def update():
            shown.configure(text=var.get() + "|")
            for b, ch in letters:
                b.configure(text=ch.upper() if caps["on"] else ch)

        def press(ch):
            if len(var.get()) < MAX_NAME_LEN:
                var.set(var.get() + (ch.upper() if caps["on"] else ch))
                if ch.isalpha():
                    caps["on"] = False
            update()

        def backspace():
            var.set(var.get()[:-1])
            caps["on"] = caps["on"] or not var.get()
            update()

        def shift():
            caps["on"] = not caps["on"]
            update()

        def key(text, cmd, r, c, span=1):
            b = tk.Button(keys, text=text, command=cmd, font=self.fonts["mdb"], relief="flat", bd=0,
                          highlightthickness=0, padx=0, pady=0)
            self.style_button(b, "secondary")
            b.grid(row=r, column=c, columnspan=span, sticky="nsew", padx=1, pady=1)
            return b

        for r, row in enumerate(["1234567890", "qwertyuiop", "asdfghjkl-", "zxcvbnm.()"]):
            for c, ch in enumerate(row):
                b = key(ch, lambda ch=ch: press(ch), r, c)
                if ch.isalpha():
                    letters.append((b, ch))
        key("Shift", shift, 4, 0, 2)
        key("Space", lambda: press(" ") if var.get() and not var.get().endswith(" ") else None, 4, 2, 6)
        key("Delete", backspace, 4, 8, 2)
        for c in range(10):
            keys.columnconfigure(c, weight=1, uniform="k")
        for r in range(5):
            keys.rowconfigure(r, weight=1, uniform="r")
        update()

    # --------------------------------------------------------- dispensing
    def on_day(self, day):
        if self.busy:
            return
        today = today_key()
        if day != today:
            self.ask(f"Today is {DAY_FULL[today]}", f"Do you want {DAY_FULL[day]}'s pills instead?",
                     [("No", "secondary", None), (f"Yes, {DAY_SHORT[day]}", "primary",
                                                  lambda: self.choose_slot(day))])
        elif self.alarm and self.alarm["day"] == day:
            self.dispense(day, self.alarm["time"])
        else:
            self.choose_slot(day)

    def choose_slot(self, day):
        slots = self.store.slots(day)
        if not slots:
            self.ask(f"No pills set for {DAY_FULL[day]}", "Add them on the Pills screen.",
                     [("OK", "primary", None)])
            return
        is_today = day == today_key()
        ov, card = self.overlay()
        self.label(card, f"{DAY_FULL[day]}: which dose?", "lg", bg="surface").pack()
        if is_today:
            self.label(card, "No dose is due right now.", "sm", "muted", "surface").pack()
        for t, pills in slots[:6]:
            state = self.status.get(t) if is_today else None
            text = f"{t}   " + short(", ".join(p["name"] for p in pills), 28)
            text += {"taken": "   ✓ taken", "missed": "   missed"}.get(state, "")
            self.button(card, text, lambda t=t: self._pick_slot(ov, day, t), font="md",
                        anchor="w", py=5).pack(fill="x", pady=self.s(2))
        self.button(card, "Cancel", lambda: self.close_overlay(ov), "ghost").pack(pady=(self.s(4), 0))

    def _pick_slot(self, ov, day, t):
        self.close_overlay(ov)
        if day == today_key() and self.status.get(t) == "taken":
            self.ask("Already taken today", f"The {t} pills were already given today. Give them again?",
                     [("Cancel", "secondary", None), ("Give again", "alert", lambda: self.dispense(day, t))])
        else:
            self.dispense(day, t)

    def dispense(self, day, t):
        pills = dict(self.store.slots(day)).get(t, [])
        if not pills:
            return
        n = self.store.settings["compartments"]
        steps = [(f"{p['name']} from compartment {p['compartment']}",
                  lambda c=p["compartment"]: hardware.dispense(c, n)) for p in pills]
        self.run_processing(steps, lambda err: self.finish_dispense(day, t, pills, err))

    def run_processing(self, steps, on_done):
        """Shows "Processing…" while hardware runs in a thread (min 3 s)."""
        self.busy = True
        ov, card = self.overlay()
        ov.protected = True
        self.label(card, "Processing…", "xl", bg="surface").pack()
        step_lbl = self.label(card, "", "md", "muted", "surface", width=30)
        step_lbl.pack(pady=self.s(6))
        dots = self.label(card, "", "lg", "accent", "surface", width=8)
        dots.pack()
        state = {"error": None, "current": ""}

        def worker():
            try:
                for text, action in steps:
                    state["current"] = text
                    action()
            except hardware.DispenseError as e:
                state["error"] = str(e)
            except Exception as e:
                state["error"] = f"{e.__class__.__name__}: {e}"

        th = threading.Thread(target=worker, daemon=True)
        th.start()
        started = time.monotonic()

        def poll(n=0):
            if ov.winfo_exists():
                step_lbl.configure(text=state["current"])
                dots.configure(text="● " * (n % 4 + 1))
            if th.is_alive() or time.monotonic() - started < PROCESSING_SECONDS:
                self.root.after(250, poll, n + 1)
                return
            self.close_overlay(ov)
            self.busy = False
            self.last_touch = time.monotonic()
            on_done(state["error"])

        poll()

    def finish_dispense(self, day, t, pills, error):
        if error:
            self.store.log(day, t, "error", pills)
            self.ask("Dispenser problem", f"{error}\nCheck the dispenser, then try again.",
                     [("OK", "primary", None)])
            return
        is_today = day == today_key()
        self.store.log(day, t, "taken" if is_today else "extra", pills)
        if is_today:
            self.status[t] = "taken"
            if self.missed_notice == t:
                self.missed_notice = None
            if self.alarm and self.alarm["time"] == t:
                self.alarm = None
                self.update_ringing(datetime.now())
        if self.screen[0] == "home":
            self.refresh()
        ov = self.ask("Pills ready ✓", "Take them from the tray with a glass of water.",
                      [("Done", "primary", None)])
        self.root.after(8000, lambda: self.close_overlay(ov))

    # ------------------------------------------------------ alarm engine
    def tick(self):
        try:
            now = datetime.now()
            if now.date() != self.today:          # midnight: start a fresh day
                self.today = now.date()
                self.status = self.store.statuses_for(self.today)
                self.missed_notice = None
                self.alarm = None
                if self.screen[0] == "home":
                    self.refresh()
            self.check_schedule(now)
            self.update_ringing(now)
            if self.screen[0] == "home":
                self.update_home(now)
            self.check_updates()
        except Exception as e:                    # one bad tick must never stop the clock
            print(f"tick error: {e!r}", file=sys.stderr, flush=True)
        self.root.after(1000, self.tick)

    def check_schedule(self, now):
        day = today_key(now.date())
        window = timedelta(minutes=self.store.settings["missed_after_minutes"])
        due = None
        for t, pills in self.store.slots(day):
            if t in self.status:
                continue
            start = slot_datetime(now.date(), t)
            if now >= start + window:
                self.status[t] = "missed"
                self.store.log(day, t, "missed", pills)
                self.missed_notice = t
                if self.screen[0] == "home":
                    self.refresh()
            elif now >= start and due is None:
                due = t
        if due is None:
            self.alarm = None
        elif not self.alarm or self.alarm["time"] != due:
            self.alarm = {"day": day, "time": due, "snooze_until": None}
            self.last_beep = -1e9
            if not self.busy:                     # jump to the home screen
                self.close_all_overlays()
                if self.screen[0] != "home":
                    self.show("home")

    def update_ringing(self, now):
        until = self.alarm["snooze_until"] if self.alarm else None
        ring = bool(self.alarm) and not self.busy and not (until and now < until)
        if ring != self.ringing:
            self.ringing = ring
            (hardware.alarm_on if ring else hardware.alarm_off)()
        if ring and self.store.settings["sound"] and time.monotonic() - self.last_beep >= BEEP_EVERY_SECONDS:
            self.last_beep = time.monotonic()
            self.play_sound()

    def play_sound(self):
        try:
            subprocess.Popen(["aplay", "-q", SOUND_FILE],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            self.root.bell()

    # ------------------------------------------------------ auto-update
    def touched(self, _event=None):
        self.last_touch = time.monotonic()

    def idle_for_update(self):
        """Only restart for an update when nobody is using it and nothing is happening."""
        return (not self.busy and not getattr(self, "hw_moving", False)
                and self.alarm is None and self.screen[0] == "home"
                and not any(getattr(ov, "protected", False) for ov in self.overlays)
                and time.monotonic() - self.last_touch >= UPDATE_QUIET_SECONDS)

    def check_updates(self):
        if not updater.enabled():
            return
        u = self.updater
        now = time.monotonic()
        if not u.checking and now >= self.next_update_check:
            self.next_update_check = now + updater.CHECK_EVERY_SECONDS
            u.check_now()
        if u.checking:
            return
        if self.update_requested:
            self.update_requested = False
            if u.error:
                self.ask("Couldn't check for updates", f"{u.error}\nCheck the Wi-Fi and try again.",
                         [("OK", "primary", None)])
            elif u.available:
                self.restart_for_update()
            else:
                self.toast("Already up to date")
        elif u.available and self.idle_for_update():
            self.restart_for_update()

    def update_now(self):
        if not updater.enabled():
            self.toast("This copy isn't linked to GitHub")
        elif self.busy or getattr(self, "hw_moving", False):
            self.toast("Wait until the dispenser has finished")
        else:
            self.updater.check_now()
            self.update_requested = True
            self.next_update_check = time.monotonic() + updater.CHECK_EVERY_SECONDS
            self.toast("Checking for updates…")

    def restart_for_update(self):
        if self.busy or getattr(self, "hw_moving", False) or getattr(self, "restarting", False):
            return
        self.restarting = True
        print("update found on GitHub, restarting to install it", flush=True)
        ov, card = self.overlay()
        ov.protected = True
        self.label(card, "Updating…", "xl", bg="surface").pack()
        self.label(card, "The app will be back in a few seconds.", "md", "muted", "surface").pack(pady=self.s(6))
        self.save_restart_state()
        self.root.after(600, lambda: self.quit(updater.UPDATE_EXIT_CODE))

    def save_restart_state(self):
        try:
            with open(RESTART_FILE, "w") as f:
                json.dump({"date": self.today.isoformat(), "missed_notice": self.missed_notice}, f)
        except OSError:
            pass

    def load_restart_state(self):
        try:
            with open(RESTART_FILE) as f:
                st = json.load(f)
            os.remove(RESTART_FILE)
            if st.get("date") == self.today.isoformat():
                self.missed_notice = st.get("missed_notice")
        except (OSError, ValueError):
            pass

    def quit(self, code=0):
        self.exit_code = code
        try:
            hardware.alarm_off()
            hardware.cleanup()
        finally:
            self.root.destroy()


def main():
    lock = single_instance_lock()   # noqa: F841  (kept open for the app's lifetime)
    root = tk.Tk()
    app = App(root)
    root.mainloop()
    sys.exit(app.exit_code)


if __name__ == "__main__":
    main()
