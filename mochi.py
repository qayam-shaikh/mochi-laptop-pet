#!/usr/bin/env python3
"""Mochi - a small laptop pet for the bottom-right corner of the screen.

Reacts to the laptop: CPU heat, battery, charger, the touchpad guard, music, idle time,
long terminal commands (via a ~/.bashrc hook) and the Legion keyboard lighting.
Control it with the `pet` command.
"""

import json
import math
import os
import random
import re
import shlex
import subprocess
import threading
import time
import warnings

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402
import cairo  # noqa: E402

warnings.filterwarnings("ignore", category=DeprecationWarning)

W, H = 270, 215                      # window; Mochi sits bottom-right, speech bubble above-left
CX, GROUND = W - 72, H - 14          # Mochi's centre x and the floor line
BODY_W, BODY_H = 94, 82
FPS_IDLE, FPS_ACTIVE, FPS_ASLEEP = 14, 24, 8

HOME = os.path.expanduser("~")
RUNTIME = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "laptop-pet")
EVENTS = os.path.join(RUNTIME, "events")
STATE_FILE = os.path.join(RUNTIME, "state")
CONF_DIR = os.path.join(HOME, ".config", "laptop-pet")
POS_FILE = os.path.join(CONF_DIR, "position.json")
KEYBOARD_SETTINGS = os.environ.get("LEGION_KEYBOARD_CONFIG", os.path.join(HOME, ".config/legion-keyboard-control/settings.json"))
TOUCHPAD_LOG = os.path.join(HOME, ".local/state/touchpad-guard/events.log")

IDLE_SLEEP_S = 300
BREAK_AFTER_S = 2 * 3600
LONG_COMMAND_S = 10
# Finishing these is not an achievement: editors, pagers, shells, monitors, REPLs.
INTERACTIVE = {
    "vim", "vi", "nvim", "nano", "emacs", "less", "more", "man", "ssh", "top", "htop", "btop", "watch", "claude",
    "python", "python3", "ipython", "node", "bash", "sh", "zsh", "tmux", "screen", "su", "sudo -i", "mc", "ranger",
    "tail", "journalctl", "sqlite3", "psql", "mysql", "irb", "ghci", "git log", "code", "nvtop", "yt-dlp",
}

# v2 look: pixel-art mini laptop in gunmetal, neon face and RGB underglow
P, F = 4, 2                                   # body pixel and face pixel size (px)
CHASSIS, CHASSIS_LIGHT = (0.15, 0.17, 0.23), (0.25, 0.28, 0.37)
OUTLINE, FEET, KEYCAP = (0.03, 0.04, 0.07), (0.09, 0.10, 0.14), (0.27, 0.30, 0.40)
SCREEN = (0.02, 0.035, 0.07)
BUBBLE_BG, BUBBLE_TEXT = (0.055, 0.065, 0.10), (0.90, 0.93, 0.98)
INK = (0.16, 0.20, 0.27)


def lerp(a, b, t):
    return a + (b - a) * t


def mix(c1, c2, t):
    return tuple(lerp(a, b, t) for a, b in zip(c1, c2))


def ease(p):
    return 0.5 - 0.5 * math.cos(math.pi * max(0.0, min(1.0, p)))


def read(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def rrect(cr, x, y, w, h, r):
    r = min(r, w / 2, h / 2)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def fmt_secs(s):
    s = int(s)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s"
    return f"{s // 3600}h {(s % 3600) // 60:02d}m"


# --------------------------------------------------------------------------- sensors

class Sensors:
    """Cheap reads of the laptop's state. Everything is optional."""

    def __init__(self):
        self.battery = None
        self.mains = []
        for d in sorted(os.listdir("/sys/class/power_supply")):
            path = os.path.join("/sys/class/power_supply", d)
            kind = read(os.path.join(path, "type"))
            if kind == "Battery" and self.battery is None:
                self.battery = path
            elif kind == "Mains":
                self.mains.append(path)
        self.cpu_temp_file = None
        for h in sorted(os.listdir("/sys/class/hwmon")):
            if read(f"/sys/class/hwmon/{h}/name") == "k10temp" or read(f"/sys/class/hwmon/{h}/name") == "coretemp":
                self.cpu_temp_file = f"/sys/class/hwmon/{h}/temp1_input"
                break
        # GPUs: AMD iGPU (sysfs, cheap) and NVIDIA dGPU (asked only while it is already awake)
        self.amd_dev = self.amd_temp_file = self.nv_dev = None
        for d in sorted(os.listdir("/sys/class/drm")):
            dev = f"/sys/class/drm/{d}/device"
            if d.startswith("card") and "-" not in d and os.path.exists(f"{dev}/gpu_busy_percent"):
                self.amd_dev = dev
                break
        for h in sorted(os.listdir("/sys/class/hwmon")):
            if read(f"/sys/class/hwmon/{h}/name") == "amdgpu":
                self.amd_temp_file = f"/sys/class/hwmon/{h}/temp1_input"
                break
        for d in sorted(os.listdir("/sys/bus/pci/devices")):
            dev = f"/sys/bus/pci/devices/{d}"
            if read(f"{dev}/vendor") == "0x10de" and read(f"{dev}/class").startswith("0x03"):
                self.nv_dev = dev
                break
        self._nv = {"temp": None, "util": 0.0}
        self._nv_next = 0.0
        self._nv_busy = False
        self._last_stat = None
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)

    def power(self):
        if not self.battery:
            return None
        pct = int(read(os.path.join(self.battery, "capacity"), "0") or 0)
        status = read(os.path.join(self.battery, "status"))
        on_ac = any(read(os.path.join(m, "online")) == "1" for m in self.mains) or status == "Charging"
        # Charge limit: from a `battery 80|90|100` switch if installed, else Lenovo Long_Life = 80 %.
        limit = read("/var/lib/battery-mode/limit")
        if not limit.isdigit():
            limit = "80" if "[Long_Life]" in read(os.path.join(self.battery, "charge_types")) else "100"
        return {"pct": pct, "status": status, "ac": on_ac, "limit": int(limit)}

    def cpu_temp(self):
        v = read(self.cpu_temp_file) if self.cpu_temp_file else ""
        return int(v) / 1000 if v.isdigit() else None

    def cpu_load(self):
        fields = read("/proc/stat").split("\n", 1)[0].split()[1:]
        vals = [int(x) for x in fields]
        idle, total = vals[3] + vals[4], sum(vals)
        last, self._last_stat = self._last_stat, (idle, total)
        if not last or total == last[1]:
            return 0.0
        return 100.0 * (1 - (idle - last[0]) / (total - last[1]))

    def gpu(self):
        """Both GPUs. Never wakes the RTX: nvidia-smi is only run while its runtime status is 'active',
        at most every 8 s, in a background thread so the pet never stutters."""
        amd_busy = read(f"{self.amd_dev}/gpu_busy_percent") if self.amd_dev else ""
        amd_t = read(self.amd_temp_file) if self.amd_temp_file else ""
        awake = bool(self.nv_dev) and read(f"{self.nv_dev}/power/runtime_status") == "active"
        if awake and not self._nv_busy and time.time() >= self._nv_next:
            self._nv_next = time.time() + 8
            self._nv_busy = True
            threading.Thread(target=self._query_nv, daemon=True).start()
        if not awake:
            self._nv = {"temp": None, "util": 0.0}
        return {"amd_busy": float(amd_busy) if amd_busy.isdigit() else None,
                "amd_temp": int(amd_t) / 1000 if amd_t.isdigit() else None,
                "nv_present": bool(self.nv_dev), "nv_awake": awake,
                "nv_temp": self._nv["temp"], "nv_util": self._nv["util"]}

    def _query_nv(self):
        try:
            out = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu,temperature.gpu", "--format=csv,noheader,nounits"],
                                 capture_output=True, text=True, timeout=3).stdout.strip()
            u, tmp = [x.strip() for x in out.split(",")[:2]]
            self._nv = {"temp": float(tmp), "util": float(u)}
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        finally:
            self._nv_busy = False

    def ram(self):
        info = {}
        for line in read("/proc/meminfo").splitlines():
            k, v = line.split(":", 1)
            info[k] = int(v.split()[0])
        total, avail = info.get("MemTotal", 1), info.get("MemAvailable", 0)
        return (total - avail) / 1048576, total / 1048576

    def idle_seconds(self):
        try:
            r = self.bus.call_sync("org.gnome.Mutter.IdleMonitor", "/org/gnome/Mutter/IdleMonitor/Core", "org.gnome.Mutter.IdleMonitor",
                                   "GetIdletime", None, GLib.VariantType("(t)"), Gio.DBusCallFlags.NONE, 500, None)
            return r.unpack()[0] / 1000
        except GLib.Error:
            return 0

    def music_playing(self):
        try:
            names = self.bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "ListNames",
                                       None, GLib.VariantType("(as)"), Gio.DBusCallFlags.NONE, 500, None).unpack()[0]
            for n in names:
                if not n.startswith("org.mpris.MediaPlayer2."):
                    continue
                r = self.bus.call_sync(n, "/org/mpris/MediaPlayer2", "org.freedesktop.DBus.Properties", "Get",
                                       GLib.Variant("(ss)", ("org.mpris.MediaPlayer2.Player", "PlaybackStatus")),
                                       GLib.VariantType("(v)"), Gio.DBusCallFlags.NONE, 300, None)
                if r.unpack()[0] == "Playing":
                    return True
        except GLib.Error:
            pass
        return False


def keyboard_state():
    """(name, rgb 0..1, brightness) of the Legion keyboard lighting, or None."""
    try:
        with open(KEYBOARD_SETTINGS) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    if d.get("lighting_off"):
        grey = (0.22, 0.24, 0.30)
        return ("RGB Off", (0.35, 0.38, 0.45), d.get("keyboard_brightness", "Full"), [grey] * 4)
    zones = None
    name = None
    anim = d.get("active_animation")
    if anim:
        for a in d.get("zone_animations", []):
            if a.get("name") == anim and a.get("frames"):
                zones, name = a["frames"][0]["zones"], anim
    if zones is None:
        p = d.get("current_profile") or {}
        zones = [z.get("rgb", [0, 0, 0]) for z in p.get("rgb_zones", [])]
        name = p.get("name") or "Custom"
    best = max(zones or [[200, 200, 220]], key=lambda c: (max(c) - min(c)) * 2 + max(c))
    if max(best) < 40:
        best = [200, 200, 220]
    four = [tuple(v / 255 for v in z) for z in (list(zones or []) + [best] * 4)[:4]]
    return (name, tuple(v / 255 for v in best), d.get("keyboard_brightness", "Full"), four)


# --------------------------------------------------------------------------- reactions

# name: (seconds, face, motion)
REACTIONS = {
    "wave":      (2.6, "happy", "wave"),
    "cheer":     (3.2, "cheer", "jump"),
    "celebrate": (3.6, "cheer", "jump"),
    "sad":       (3.2, "sad", "slump"),
    "shrug":     (2.4, "flat", "shrug"),
    "worried":   (3.2, "worried", "shake"),
    "plug":      (2.6, "surprised", "hop"),
    "giggle":    (1.8, "love", "wiggle"),
    "stretch":   (3.4, "yawn", "stretch"),
    "yawn":      (2.6, "yawn", "none"),
    "look":      (2.2, "surprised", "hop"),
}


class Particle:
    __slots__ = ("x", "y", "vx", "vy", "life", "age", "kind", "color", "rot", "vr")

    def __init__(self, x, y, vx, vy, life, kind, color=(1, 1, 1)):
        self.x, self.y, self.vx, self.vy, self.life, self.kind, self.color = x, y, vx, vy, life, kind, color
        self.age, self.rot, self.vr = 0.0, random.uniform(0, 6.28), random.uniform(-6, 6)


# --------------------------------------------------------------------------- the pet

class Mochi(Gtk.Window):
    def __init__(self):
        super().__init__(type=Gtk.WindowType.POPUP)
        self.set_app_paintable(True)
        self.set_visual(self.get_screen().get_rgba_visual())
        self.set_default_size(W, H)
        self.set_size_request(W, H)
        self.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK | Gdk.EventMask.POINTER_MOTION_MASK)
        self.connect("draw", self.on_draw)
        self.connect("button-press-event", self.on_press)
        self.connect("button-release-event", self.on_release)
        self.connect("motion-notify-event", self.on_motion)

        self.sensors = Sensors()
        self.t0 = time.monotonic()
        self.now = 0.0
        self.mood = "normal"
        self.reaction = None            # (name, start, duration)
        self.queue = []                 # pending (name, text)
        self.bubble = None              # (text, until)
        self.particles = []
        self.next_blink = 2.0
        self.blink_until = 0.0
        self.look = (0.0, 0.0)
        self.heat = 0.0                 # 0..1, smooth
        self.flags = {"music": False, "tired": 0, "warm": False}
        self.drag = None
        self.hidden_until = 0
        self.user_hidden = False
        self.fullscreen_hidden = False

        self.last_power = None
        self.celebrated_80 = False
        self.last_kb = None
        self.kb_mtime = 0
        self.kb_color = (0.6, 0.9, 1.0)
        self.kb_zones = [self.kb_color] * 4
        self.tp_size = os.path.getsize(TOUCHPAD_LOG) if os.path.exists(TOUCHPAD_LOG) else 0
        self.active_since = time.time()
        self.last_break_nag = time.time()
        self.night_nag_day = None
        self.cpu_high = 0
        self.gpu_high = 0
        self.gpu = {}
        self.gpu_was_awake = None
        self.temp = None
        self.load = 0.0
        self.idle = 0.0

        os.makedirs(RUNTIME, exist_ok=True)
        os.makedirs(CONF_DIR, exist_ok=True)
        open(EVENTS, "a").close()
        self.ev_pos = os.path.getsize(EVENTS)

        self.place()
        self.update_input_shape()
        self.show_all()
        self.poll_keyboard(initial=True)

        hour = time.localtime().tm_hour
        hello = ("Good morning!" if 5 <= hour < 12 else "Good afternoon!" if 12 <= hour < 17
                 else "Good evening!" if 17 <= hour < 22 else "Hi, night owl!")
        self.react("wave", f"{hello} I'm Mochi.")
        self.poll_sensors()
        self.poll_slow()

        self.frame_timer = None
        self.set_fps(FPS_IDLE)
        GLib.timeout_add(2000, self.poll_sensors)
        GLib.timeout_add(4000, self.poll_slow)
        GLib.timeout_add(400, self.poll_events)

    # ---------------------------------------------------------------- window placement

    def monitor_area(self):
        display = Gdk.Display.get_default()
        mon = display.get_primary_monitor() or display.get_monitor(0)
        return mon.get_workarea()

    def place(self):
        a = self.monitor_area()
        x, y = a.x + a.width - W - 6, a.y + a.height - H - 4
        try:
            with open(POS_FILE) as f:
                p = json.load(f)
            x = max(a.x, min(a.x + a.width - W, int(p["x"])))
            y = max(a.y, min(a.y + a.height - H, int(p["y"])))
        except (OSError, ValueError, KeyError, TypeError):
            pass
        self.move(x, y)

    def update_input_shape(self):
        """Only Mochi and the bubble take clicks; the rest of the window lets them through."""
        rects = [cairo.RectangleInt(CX - 62, GROUND - 128, 124, 132)]
        if self.bubble:
            bx, by, bw, bh = self.bubble_rect(self.bubble[0])
            rects.append(cairo.RectangleInt(int(bx), int(by), int(bw), int(bh)))
        self.input_shape_combine_region(cairo.Region(rects))

    def set_fps(self, fps):
        if getattr(self, "fps", None) == fps and self.frame_timer:
            return
        if self.frame_timer:
            GLib.source_remove(self.frame_timer)
        self.fps = fps
        self.frame_timer = GLib.timeout_add(int(1000 / fps), self.tick)

    # ---------------------------------------------------------------- reactions & speech

    def react(self, name, text=None):
        if self.reaction and self.reaction[0] == name:
            if text:
                self.say(text)
            return
        if self.reaction:
            self.queue.append((name, text))
            return
        dur = REACTIONS[name][0]
        self.reaction = (name, self.now, dur)
        if text:
            self.say(text, dur + 1.5)
        if name in ("cheer", "celebrate"):
            self.burst_confetti(26 if name == "celebrate" else 18)
        elif name == "giggle":
            for _ in range(4):
                self.particles.append(Particle(CX + random.uniform(-25, 25), GROUND - 95, random.uniform(-14, 14), random.uniform(-40, -25), 1.4, "heart", (1, 0.4, 0.55)))
        elif name == "look":
            for _ in range(7):
                a = random.uniform(0, 6.28)
                self.particles.append(Particle(CX, GROUND - 112, math.cos(a) * 30, math.sin(a) * 30 - 10, 0.9, "star", self.kb_color))
        elif name == "plug":
            self.particles.append(Particle(CX + 44, GROUND - 110, 0, -12, 1.6, "bolt", (1, 0.85, 0.2)))

    def say(self, text, seconds=4.5):
        self.bubble = (text, self.now + seconds)
        self.update_input_shape()

    def burst_confetti(self, n):
        colours = [(1, 0.35, 0.55), (0.3, 0.8, 1), (1, 0.8, 0.2), (0.55, 0.95, 0.5), (0.75, 0.5, 1)]
        for _ in range(n):
            self.particles.append(Particle(CX + random.uniform(-10, 10), GROUND - 100, random.uniform(-70, 70), random.uniform(-150, -70), random.uniform(1.4, 2.2), "confetti", random.choice(colours)))

    # ---------------------------------------------------------------- polling

    def poll_sensors(self):
        self.temp = self.sensors.cpu_temp()
        self.load = self.sensors.cpu_load()
        self.cpu_high = self.cpu_high + 1 if self.load > 75 else 0
        g = self.gpu = self.sensors.gpu()
        busy = max(g["nv_util"] if g["nv_awake"] else 0, g["amd_busy"] or 0)
        self.gpu_high = self.gpu_high + 1 if busy > 75 else 0
        if g["nv_present"] and self.gpu_was_awake is not None and g["nv_awake"] != self.gpu_was_awake:
            self.say("RTX woke up!" if g["nv_awake"] else "RTX is asleep, saving battery")
        self.gpu_was_awake = g["nv_awake"]
        p = self.sensors.power()
        if p:
            last = self.last_power
            if last and p["ac"] and not last["ac"]:
                self.react("plug", f"Yum, power! {p['pct']}%" + (f" (I'll stop at {p['limit']}%)" if p["limit"] < 100 else ""))
            if last and not p["ac"] and last["ac"]:
                self.say(f"On battery · {p['pct']}%")
            goal = p["limit"] - 1 if p["limit"] < 100 else 100
            if p["ac"] and p["pct"] >= goal and last and last["pct"] < goal and not self.celebrated_80:
                self.celebrated_80 = True
                self.react("celebrate", f"Charged to {p['limit']}%, the healthy full!" if p["limit"] < 100 else "Fully charged!")
            if not p["ac"]:
                self.celebrated_80 = False
                for level in (10, 20):
                    if p["pct"] <= level and last and last["pct"] > level:
                        self.react("worried", f"Battery {p['pct']}%... I'm getting sleepy. Charger?")
                        break
            self.last_power = p
        self.check_fullscreen()
        self.write_state()
        return True

    def poll_slow(self):
        self.idle = self.sensors.idle_seconds()
        self.flags["music"] = self.idle < IDLE_SLEEP_S and self.sensors.music_playing()
        now = time.time()
        if self.idle >= IDLE_SLEEP_S:
            self.active_since = now
        elif now - self.active_since >= BREAK_AFTER_S and now - self.last_break_nag >= BREAK_AFTER_S:
            self.last_break_nag = now
            self.react("stretch", f"{fmt_secs(now - self.active_since)} non-stop! Stretch break?")
        hour = time.localtime().tm_hour
        today = time.strftime("%Y-%m-%d")
        if 1 <= hour < 5 and self.idle < 60 and self.night_nag_day != today:
            self.night_nag_day = today
            self.react("yawn", f"It's {time.strftime('%H:%M')}... sleep soon?")
        self.poll_keyboard()
        self.poll_touchpad()
        return True

    def poll_keyboard(self, initial=False):
        try:
            m = os.path.getmtime(KEYBOARD_SETTINGS)
        except OSError:
            return
        if m == self.kb_mtime:
            return
        self.kb_mtime = m
        kb = keyboard_state()
        if not kb:
            return
        old, self.last_kb = self.last_kb, kb
        self.kb_color = kb[1]
        self.kb_zones = kb[3]
        if initial or not old:
            return
        if kb[0] != old[0]:
            self.react("look", "Lights off. Cosy." if kb[0] == "RGB Off" else f"Ooh, {kb[0]}!")
        elif kb[2] != old[2]:
            self.say({"Dim": "Dim lights", "Medium": "Medium lights", "Full": "Bright lights!"}.get(kb[2], kb[2]), 2.5)

    def poll_touchpad(self):
        try:
            size = os.path.getsize(TOUCHPAD_LOG)
        except OSError:
            return
        if size < self.tp_size:
            self.tp_size = 0
        if size == self.tp_size:
            return
        with open(TOUCHPAD_LOG) as f:
            f.seek(self.tp_size)
            new = f.read()
        self.tp_size = size
        if re.search(r"\bRESET\s+ok reason=(storm|glitch|frozen|mouse)", new):
            self.react("worried", "Touchpad hiccup... fixed it!")

    def poll_events(self):
        try:
            size = os.path.getsize(EVENTS)
        except OSError:
            open(EVENTS, "a").close()
            size = 0
        if size < self.ev_pos:
            self.ev_pos = 0
        if size > self.ev_pos:
            with open(EVENTS) as f:
                f.seek(self.ev_pos)
                lines = f.read().splitlines()
            self.ev_pos = size
            for line in lines:
                self.handle_event(line)
        if self.user_hidden and self.hidden_until and time.time() >= self.hidden_until:
            self.set_hidden(False)
        return True

    def handle_event(self, line):
        parts = line.split(" ", 3)
        if not parts:
            return
        if parts[0] == "done" and len(parts) >= 3:
            try:
                code, secs = int(parts[1]), int(parts[2])
            except ValueError:
                return
            cmd = parts[3] if len(parts) > 3 else ""
            words = cmd.split()
            first = os.path.basename(words[0]) if words else ""
            if secs < LONG_COMMAND_S or first in INTERACTIVE or " ".join(words[:2]) in INTERACTIVE:
                return
            short = cmd if len(cmd) <= 28 else cmd[:26] + "…"
            if code == 0:
                self.react("cheer", f"Done! {short} ({fmt_secs(secs)})")
            elif code in (130, 143):
                self.react("shrug", f"Stopped: {short}")
            else:
                self.react("sad", f"Failed (exit {code}): {short}")
        elif parts[0] == "ctl" and len(parts) >= 2:
            rest = line.split(" ", 2)[2] if len(line.split(" ", 2)) > 2 else ""
            cmd = parts[1]
            if cmd == "hide":
                secs = int(rest) if rest.strip().isdigit() else 0
                self.set_hidden(True, secs)
            elif cmd == "show":
                self.set_hidden(False)
            elif cmd == "say":
                self.say(rest or "Hi!")
            elif cmd == "react" and rest.strip() in REACTIONS:
                self.react(rest.strip())
            elif cmd == "status":
                self.say(self.status_line(), 6)
            elif cmd == "demo":
                self.demo()

    def demo(self):
        steps = [
            ("wave", "Hi! Here's what I can do."),
            ("cheer", "Done! cargo build (1m 12s)"),
            ("sad", "Failed (exit 1): npm run build"),
            ("plug", "Yum, power! 42%"),
            ("celebrate", "Charged to 80%, the healthy full!"),
            ("worried", "Touchpad hiccup... fixed it!"),
            ("look", "Ooh, Galaxy Swirl!"),
            ("stretch", "2h non-stop! Stretch break?"),
            ("giggle", "Hehe, that tickles."),
        ]
        for i, (name, text) in enumerate(steps):
            GLib.timeout_add(int(i * 4200), lambda n=name, t=text: (self.react(n, t), False)[1])
        GLib.timeout_add(int(len(steps) * 4200), lambda: (self.demo_mood("hot", "So hot! CPU 92°C"), False)[1])
        GLib.timeout_add(int(len(steps) * 4200 + 5000), lambda: (self.demo_mood("music", "Music time!"), False)[1])
        GLib.timeout_add(int(len(steps) * 4200 + 10000), lambda: (self.demo_mood("tired", "Battery 9%..."), False)[1])
        GLib.timeout_add(int(len(steps) * 4200 + 15000), lambda: (self.demo_mood("sleep", "Zzz"), False)[1])
        GLib.timeout_add(int(len(steps) * 4200 + 20000), lambda: (self.demo_mood(None, "That's me!"), False)[1])

    def demo_mood(self, mood, text):
        self.forced_mood = mood
        self.say(text, 4.5)

    def status_line(self):
        bits = []
        if self.temp is not None:
            bits.append(f"CPU {self.temp:.0f}°C · {self.load:.0f}%")
        g = self.gpu
        if g:
            if g["amd_busy"] is not None:
                bits.append(f"Radeon {g['amd_busy']:.0f}%" + (f" · {g['amd_temp']:.0f}°C" if g["amd_temp"] is not None else ""))
            if g["nv_present"]:
                if not g["nv_awake"]:
                    bits.append("RTX asleep")
                elif g["nv_temp"] is not None:
                    bits.append(f"RTX {g['nv_util']:.0f}% · {g['nv_temp']:.0f}°C")
                else:
                    bits.append("RTX awake")
        p = self.last_power
        if p:
            bits.append(f"Battery {p['pct']}% {'charging' if p['status'] == 'Charging' else 'on charger' if p['ac'] else 'on battery'}")
        used, total = self.sensors.ram()
        bits.append(f"RAM {used:.1f}/{total:.1f} GB")
        if self.last_kb:
            bits.append(f"Lights: {self.last_kb[0]}")
        return "\n".join(bits)

    def set_hidden(self, hidden, secs=0):
        self.user_hidden = hidden
        self.hidden_until = time.time() + secs if hidden and secs else 0
        self.apply_visibility()

    def check_fullscreen(self):
        """Hide while a fullscreen app (game, video) is focused."""
        full = False
        try:
            screen = self.get_screen()
            win = screen.get_active_window()
            if win is not None:
                r = win.get_frame_extents()
                mon = screen.get_display().get_monitor_at_window(win).get_geometry()
                full = r.width >= mon.width and r.height >= mon.height and r.x <= mon.x and r.y <= mon.y
                if full:
                    # Covers the monitor: only hide for a real fullscreen app, not the desktop-icons window.
                    gi.require_version("GdkX11", "3.0")
                    from gi.repository import GdkX11  # noqa: F401
                    out = subprocess.run(["xprop", "-id", str(win.get_xid()), "_NET_WM_STATE", "_NET_WM_WINDOW_TYPE"],
                                         capture_output=True, text=True, timeout=1).stdout
                    full = "_NET_WM_STATE_FULLSCREEN" in out and "_NET_WM_WINDOW_TYPE_DESKTOP" not in out
        except Exception:  # noqa: BLE001 - best effort, never crash the pet
            full = False
        if full != self.fullscreen_hidden:
            self.fullscreen_hidden = full
            self.apply_visibility()

    def apply_visibility(self):
        if self.user_hidden or self.fullscreen_hidden:
            self.hide()
        else:
            self.show_all()
            self.place()

    def write_state(self):
        try:
            with open(STATE_FILE + ".tmp", "w") as f:
                json.dump({"mood": self.current_mood(), "visible": self.get_visible(), "temp": self.temp, "gpu_temp": self.hottest_gpu(), "pid": os.getpid()}, f)
            os.replace(STATE_FILE + ".tmp", STATE_FILE)
        except OSError:
            pass

    # ---------------------------------------------------------------- mood

    def hottest_gpu(self):
        g = self.gpu
        temps = [x for x in (g.get("amd_temp"), g.get("nv_temp")) if x is not None] if g else []
        return max(temps) if temps else None

    def current_mood(self):
        forced = getattr(self, "forced_mood", None)
        if forced:
            return forced
        p = self.last_power
        if self.idle >= IDLE_SLEEP_S:
            return "sleep"
        if p and not p["ac"] and p["pct"] <= 20:
            return "tired"
        hot = max(x for x in (self.temp, self.hottest_gpu(), 0) if x is not None)
        if hot >= 90:
            return "hot"
        if self.flags["music"]:
            return "music"
        if self.cpu_high >= 2 or self.gpu_high >= 2:
            return "focus"
        if hot >= 80:
            return "warm"
        if 1 <= time.localtime().tm_hour < 5:
            return "sleepy"
        return "normal"

    # ---------------------------------------------------------------- input

    def on_press(self, _w, ev):
        if ev.button == 1:
            self.drag = (ev.x_root, ev.y_root, *self.get_position(), False)
        elif ev.button == 3:
            self.menu(ev)
        return True

    def on_motion(self, _w, ev):
        if self.drag:
            sx, sy, wx, wy, moved = self.drag
            dx, dy = ev.x_root - sx, ev.y_root - sy
            if moved or abs(dx) + abs(dy) > 6:
                self.drag = (sx, sy, wx, wy, True)
                self.move(int(wx + dx), int(wy + dy))
        return True

    def on_release(self, _w, ev):
        if ev.button == 1 and self.drag:
            moved = self.drag[4]
            self.drag = None
            if moved:
                x, y = self.get_position()
                with open(POS_FILE, "w") as f:
                    json.dump({"x": x, "y": y}, f)
            else:
                self.react("giggle", self.status_line())
        return True

    def menu(self, ev):
        m = Gtk.Menu()
        for label, fn in [
            ("Status", lambda *_: self.say(self.status_line(), 6)),
            ("Show me a trick", lambda *_: self.demo()),
            ("Hide for 1 hour", lambda *_: self.set_hidden(True, 3600)),
            ("Back to the corner", lambda *_: (os.path.exists(POS_FILE) and os.unlink(POS_FILE), self.place())),
            ("Quit until next login", lambda *_: Gtk.main_quit()),
        ]:
            item = Gtk.MenuItem(label=label)
            item.connect("activate", fn)
            m.append(item)
        m.show_all()
        m.popup_at_pointer(ev)
        self._menu = m

    # ---------------------------------------------------------------- animation

    def tick(self):
        dt = 1.0 / self.fps
        self.now = time.monotonic() - self.t0
        mood = self.current_mood()
        busy = bool(self.reaction or self.particles or mood == "music")
        self.set_fps(FPS_ACTIVE if busy else FPS_ASLEEP if mood == "sleep" else FPS_IDLE)

        target_heat = 1.0 if mood == "hot" else 0.45 if mood == "warm" else 0.0
        self.heat += (target_heat - self.heat) * min(1, dt * 1.5)

        if self.reaction and self.now - self.reaction[1] >= self.reaction[2]:
            self.reaction = None
            if self.queue:
                self.react(*self.queue.pop(0))
        if self.bubble and self.now >= self.bubble[1]:
            self.bubble = None
            self.update_input_shape()

        if self.now >= self.next_blink:
            self.blink_until = self.now + 0.13
            self.next_blink = self.now + random.uniform(2.5, 6.0)

        # eyes follow the pointer
        try:
            _s, px, py = Gdk.Display.get_default().get_default_seat().get_pointer().get_position()
            wx, wy = self.get_position()
            vx, vy = px - (wx + CX), py - (wy + GROUND - 50)
            d = math.hypot(vx, vy) or 1
            k = min(1.0, d / 300)
            tx, ty = vx / d * 3.5 * k, vy / d * 2.8 * k
            self.look = (lerp(self.look[0], tx, 0.25), lerp(self.look[1], ty, 0.25))
        except Exception:  # noqa: BLE001
            pass

        # ambient particles
        if mood == "sleep" and random.random() < dt * 0.6:
            self.particles.append(Particle(CX + 30, GROUND - 92, random.uniform(6, 14), -16, 2.6, "z", INK))
        if mood in ("hot", "warm") and random.random() < dt * (1.6 if mood == "hot" else 0.5):
            side = random.choice((-1, 1))
            self.particles.append(Particle(CX + side * 36, GROUND - 74, side * 6, 10, 1.2, "drop", (0.45, 0.75, 1)))
        if mood == "music" and random.random() < dt * 0.9:
            self.particles.append(Particle(CX + random.choice((-50, 50)), GROUND - 70, random.uniform(-8, 8), -22, 2.0, "note", self.kb_color))

        alive = []
        for p in self.particles:
            p.age += dt
            if p.age >= p.life:
                continue
            p.x += p.vx * dt
            p.y += p.vy * dt
            p.rot += p.vr * dt
            if p.kind == "confetti":
                p.vy += 260 * dt
                p.vx *= 0.985
            elif p.kind == "drop":
                p.vy += 120 * dt
            alive.append(p)
        self.particles = alive[-80:]
        self.queue_draw()
        return True

    def motion(self, mood):
        """(dy, squash, tilt, arm_left, arm_right) for this frame. Arm angle 0 = resting."""
        t = self.now
        breathe = math.sin(t * 2.2) * 0.018
        dy, squash, tilt, al, ar = 0.0, breathe, 0.0, 0.0, 0.0
        if mood == "music":
            b = abs(math.sin(t * math.pi * 2.1))
            dy, squash, tilt = -b * 6, 0.03 * (1 - b), math.sin(t * math.pi * 2.1) * 0.06
            al = ar = 0.6 * b
        elif mood == "sleep":
            squash = math.sin(t * 1.1) * 0.03 + 0.03
        elif mood == "hot":
            ar = 1.9 + math.sin(t * 14) * 0.35          # fanning
            tilt = math.sin(t * 1.3) * 0.03
        elif mood == "focus":
            dy = -abs(math.sin(t * 8)) * 1.5
        if not self.reaction:
            return dy, squash, tilt, al, ar
        name, start, dur = self.reaction
        p = (t - start) / dur
        kind = REACTIONS[name][2]
        if kind == "jump":
            ph = (p * 3) % 1
            h = math.sin(ph * math.pi)
            dy = -h * 26
            squash = -0.08 * h + (0.10 if ph < 0.12 or ph > 0.9 else 0)
            al = ar = 2.6 + math.sin(t * 16) * 0.25
        elif kind == "hop":
            h = math.sin(min(1, p * 2.2) * math.pi) if p < 0.46 else 0
            dy, squash = -h * 18, -0.06 * h
            al = ar = 1.2 * h + 0.3
        elif kind == "wave":
            ar = 2.5 + math.sin(t * 12) * 0.45
            tilt = 0.05
        elif kind == "slump":
            dy, squash, tilt = 4, 0.07, -0.05
            al = ar = -0.25
        elif kind == "shrug":
            al = ar = 1.4 * ease(min(1, p * 4)) * (1 if p < 0.8 else ease((1 - p) * 5))
            dy = -2
        elif kind == "shake":
            tilt = math.sin(t * 30) * 0.06 * (1 - p)
            al = ar = 0.9
        elif kind == "wiggle":
            tilt = math.sin(t * 22) * 0.12 * (1 - p)
            dy = -abs(math.sin(t * 11)) * 5
            al = ar = 0.8
        elif kind == "stretch":
            s = ease(min(1, p * 2)) if p < 0.75 else ease((1 - p) * 4)
            al = ar = 2.9 * s
            squash = -0.10 * s
            dy = -4 * s
        return dy, squash, tilt, al, ar

    # ---------------------------------------------------------------- drawing (pixel art)
    #
    # Mochi v2: a tiny pixel-art laptop creature. Head = a gunmetal screen whose face is drawn in
    # glowing neon pixels (the keyboard's colour); body = a keyboard deck with a 4-zone RGB
    # underglow copying the real keyboard's zones. Body pixels are P px, face pixels are F px.

    def face_colour(self):
        c = self.kb_color
        if max(c) - min(c) < 0.12:          # lights off / grey: soft cyan so the face stays readable
            c = (0.55, 0.85, 1.0)
        c = mix(c, (1, 1, 1), 0.22)
        return mix(c, (1.0, 0.42, 0.25), self.heat)

    @staticmethod
    def pattern(cr, rows, x, y, unit, colour, alpha=1.0, glow=False):
        """Fill the '#' cells of a small text sprite at (x, y) with square pixels of `unit` px."""
        cells = [(c, r) for r, row in enumerate(rows) for c, ch in enumerate(row) if ch == "#"]
        if glow:
            for c, r in cells:
                cr.rectangle(x + c * unit - 1.5, y + r * unit - 1.5, unit + 3, unit + 3)
            cr.set_source_rgba(*colour, 0.22 * alpha)
            cr.fill()
        for c, r in cells:
            cr.rectangle(x + c * unit, y + r * unit, unit, unit)
        cr.set_source_rgba(*colour, alpha)
        cr.fill()

    def centred(self, cr, rows, cx, cy, unit, colour, alpha=1.0, glow=False):
        w, h = max(len(r) for r in rows), len(rows)
        self.pattern(cr, rows, round(cx - w * unit / 2), round(cy - h * unit / 2), unit, colour, alpha, glow)

    def on_draw(self, _w, cr):
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        cr.set_antialias(cairo.ANTIALIAS_NONE)
        mood = self.current_mood()
        face = REACTIONS[self.reaction[0]][1] if self.reaction else {
            "sleep": "sleep", "tired": "tired", "hot": "hot", "music": "music", "focus": "focus",
            "warm": "normal", "sleepy": "sleepy"}.get(mood, "normal")
        dy, _squash, tilt, al, ar = self.motion(mood)
        # pixel-snap the motion: whole 2 px steps, tilt becomes a sideways jiggle
        ox = CX + 2 * round(tilt * 14)
        oy = GROUND + 2 * round(dy / 2)
        self.draw_shadow(cr, dy)
        self.draw_antenna(cr, ox, oy)
        self.draw_arm(cr, ox, oy, -1, al)
        self.draw_arm(cr, ox, oy, 1, ar)
        self.draw_body(cr, ox, oy)
        self.draw_head(cr, ox, oy, mood)
        self.draw_face(cr, ox, oy, face, mood)
        if mood == "music":
            self.draw_headphones(cr, ox, oy)
        if mood == "tired" and not self.reaction:
            self.draw_battery_icon(cr, ox + 44, oy - 112, (self.last_power or {}).get("pct", 15))
        self.draw_particles(cr)
        if self.bubble:
            cr.set_antialias(cairo.ANTIALIAS_DEFAULT)
            self.draw_bubble(cr, self.bubble[0], self.bubble[1])
        return True

    def draw_shadow(self, cr, dy):
        k = max(0.5, 1 + dy / 50)
        for w, a in ((22, 0.10), (18, 0.14), (13, 0.18)):
            cr.rectangle(CX - w * P * k / 2, GROUND + 1, w * P * k, 3)
            cr.set_source_rgba(0, 0, 0, a * k)
            cr.fill()

    def block(self, cr, ox, oy, x, y, w, h, colour, alpha=1.0, outline=None):
        """Rectangle in body-pixel units relative to Mochi's feet; optional 2 px outline."""
        X, Y = ox + x * P, oy + y * P
        if outline:
            cr.rectangle(X - 2, Y - 2, w * P + 4, h * P + 4)
            cr.set_source_rgb(*outline)
            cr.fill()
        cr.rectangle(X, Y, w * P, h * P)
        cr.set_source_rgba(*colour, alpha)
        cr.fill()

    def chassis(self, light=False):
        base = CHASSIS_LIGHT if light else CHASSIS
        return mix(base, (0.50, 0.16, 0.18), self.heat * 0.7)

    def draw_antenna(self, cr, ox, oy):
        tip_dx = round(math.sin(self.now * 2.4) * 1.2 + (math.sin(self.now * 20) if self.reaction else 0))
        self.block(cr, ox, oy, -0.5, -25, 1, 3, OUTLINE)
        pulse = 0.55 + 0.45 * math.sin(self.now * 3.0)
        X, Y = ox + (tip_dx - 1) * P, oy - 28 * P
        cr.rectangle(X - 4, Y - 4, 2 * P + 8, 2 * P + 8)
        cr.set_source_rgba(*self.kb_color, 0.25 * pulse)
        cr.fill()
        self.block(cr, ox, oy, tip_dx - 1, -28, 2, 2, mix(self.kb_color, (1, 1, 1), 0.3), outline=OUTLINE)

    def draw_arm(self, cr, ox, oy, side, angle):
        """Three pixel poses instead of rotation: down, out, up (angle thresholds)."""
        body, light = self.chassis(), self.chassis(True)
        if angle < 0.6:
            x, y, w, h, hand = (8 if side > 0 else -10), -8, 2, 5, (0, 4)
        elif angle < 2.2:
            x, y, w, h, hand = (8 if side > 0 else -13), -9, 5, 2, ((4, 0) if side > 0 else (0, 0))
        else:
            x, y, w, h, hand = (9 if side > 0 else -11), -15, 2, 7, (0, 0)
        self.block(cr, ox, oy, x, y, w, h, body, outline=OUTLINE)
        self.block(cr, ox, oy, x + hand[0], y + hand[1], 1 if w > 2 else 2, 1 if h > 2 else 2, light)

    def draw_body(self, cr, ox, oy):
        # feet
        for x in (-6, 3):
            self.block(cr, ox, oy, x, -2, 3, 2, FEET, outline=OUTLINE)
        # keyboard deck
        self.block(cr, ox, oy, -8, -8, 16, 6, self.chassis(), outline=OUTLINE)
        self.block(cr, ox, oy, -8, -8, 16, 1, self.chassis(True))
        # keys: two rows of little caps, faintly lit by their zone colour
        zones = self.kb_zones
        for row in range(2):
            for k in range(7):
                zx = min(3, k * 4 // 7)
                X, Y = ox - 7 * P + k * 2 * P + 1, oy - 6.5 * P + row * 1.5 * P
                cr.rectangle(X, Y, 2 * P - 2, P)
                cr.set_source_rgb(*mix(KEYCAP, zones[zx], 0.28))
                cr.fill()
        # 4-zone RGB underglow, copying the real keyboard
        for i, c in enumerate(zones):
            X = ox + (-8 + i * 4) * P
            cr.rectangle(X, oy - 3 * P, 4 * P, P)
            cr.set_source_rgb(*c)
            cr.fill()
            cr.rectangle(X - 2, oy - 2 * P + 1, 4 * P + 4, 4)
            cr.set_source_rgba(*c, 0.28)
            cr.fill()
        # hinge
        self.block(cr, ox, oy, -6, -9, 12, 1, OUTLINE)

    def draw_head(self, cr, ox, oy, mood):
        self.block(cr, ox, oy, -9, -22, 18, 13, self.chassis(), outline=OUTLINE)
        self.block(cr, ox, oy, -9, -22, 18, 1, self.chassis(True))
        # screen
        sx, sy, sw, sh = ox - 7 * P, oy - 20 * P, 14 * P, 9 * P
        cr.rectangle(sx, sy, sw, sh)
        cr.set_source_rgb(*SCREEN)
        cr.fill()
        fc = self.face_colour()
        dim = 0.45 if mood == "sleep" else 1.0
        cr.rectangle(sx, sy, sw, sh)
        cr.set_source_rgba(*fc, 0.07 * dim)
        cr.fill()
        for y in range(int(sy) + 1, int(sy + sh), 4):          # scanlines
            cr.rectangle(sx, y, sw, 1)
        cr.set_source_rgba(0, 0, 0, 0.35)
        cr.fill()
        cr.rectangle(sx + 2, sy + 2, 6, 2)                       # glass glint
        cr.set_source_rgba(1, 1, 1, 0.18)
        cr.fill()
        # power LED, bottom-right of the bezel
        led = 0.5 + 0.5 * math.sin(self.now * (1.2 if mood == "sleep" else 3))
        cr.rectangle(ox + 7 * P, oy - 10 * P - 2, 4, 2)
        cr.set_source_rgba(*self.kb_color, 0.4 + 0.6 * led)
        cr.fill()

    # face sprites (F px cells), centred on each eye / the mouth
    EYES = {
        "open": ["###", "###", "###", "###"],
        "blink": ["###"],
        "happy": [".###.", "#...#"],
        "closed": ["#...#", ".###."],
        "sleepy": ["#####", ".###."],
        "big": [".###.", "#...#", "#...#", "#...#", ".###."],
        "small": ["##", "##"],
        "gt": ["#..", ".#.", "..#", ".#.", "#.."],
        "lt": ["..#", ".#.", "#..", ".#.", "..#"],
        "heart": [".#.#.", "#####", "#####", ".###.", "..#.."],
    }
    MOUTHS = {
        "smile": ["#...#", ".###."],
        "cheer": ["#####", "#...#", ".###."],
        "frown": [".###.", "#...#"],
        "o": [".#.", "#.#", ".#."],
        "flat": ["####"],
        "wavy": ["#.#.#", ".#.#."],
        "yawn": [".##.", "#..#", "#..#", ".##."],
        "pant": [".###.", "#####"],
        "tiny": ["##"],
    }

    def draw_face(self, cr, ox, oy, face, mood):
        fc = self.face_colour()
        alpha = 0.55 if mood == "sleep" else 1.0
        cx, ey, my = ox, oy - 17.5 * P, oy - 13 * P
        lx, ly = round(self.look[0] / 2) * F, round(self.look[1] / 2) * F
        blinking = self.now < self.blink_until
        eye = {
            "happy": "happy", "cheer": "happy", "music": "happy", "love": "heart", "sleep": "closed", "yawn": "closed",
            "surprised": "big", "sleepy": "sleepy", "tired": "sleepy", "hot": None, "sad": "small", "worried": "small",
        }.get(face, "open")
        for side in (-1, 1):
            ex = cx + side * 6 * F
            if face == "hot":
                self.centred(cr, self.EYES["gt" if side < 0 else "lt"], ex, ey, F, fc, alpha, glow=True)
                continue
            name = "blink" if blinking and eye in ("open", "small", "big") else eye
            colour = (1.0, 0.38, 0.55) if name == "heart" else fc
            dx, dy = (lx, ly) if name in ("open", "small", "big") else (0, 0)
            self.centred(cr, self.EYES[name], ex + dx, ey + dy, F, colour, alpha, glow=True)
            if face in ("sad", "worried"):        # brows: inner end raised
                brow = ["..##", "##.."] if side < 0 else ["##..", "..##"]
                self.centred(cr, brow, ex, ey - 5 * F, F, fc, alpha)
            elif face == "focus":
                self.centred(cr, ["####"], ex, ey - 4 * F, F, fc, alpha)
        mouth = {
            "happy": "smile", "music": "smile", "normal": "smile", "cheer": "cheer", "love": "cheer", "sad": "frown",
            "surprised": "o", "flat": "flat", "focus": "flat", "tired": "flat", "worried": "wavy", "yawn": "yawn",
            "hot": "pant", "sleep": "tiny", "sleepy": "tiny",
        }.get(face, "smile")
        self.centred(cr, self.MOUTHS[mouth], cx, my, F, fc, alpha, glow=True)
        if mouth in ("cheer", "pant"):
            self.centred(cr, ["##"], cx, my + F, F, (1.0, 0.42, 0.55), alpha)
        if face in ("happy", "cheer", "love", "music") or self.heat > 0.3:
            for side in (-1, 1):
                self.centred(cr, ["##"], cx + side * 11 * F, my - F, F, (1.0, 0.45, 0.6), 0.75 * alpha)
        if face == "sad":
            p = (self.now * 0.9) % 1.0
            self.centred(cr, [".#.", "###"], cx + 6 * F + 4, ey + 6 + p * 14, 2, (0.45, 0.75, 1), 1 - p)
        # idle terminal cursor
        if face == "normal" and int(self.now * 1.6) % 2 == 0:
            cr.rectangle(ox + 5 * P, oy - 12 * P, 2 * F, F)
            cr.set_source_rgba(*fc, 0.7)
            cr.fill()

    def draw_headphones(self, cr, ox, oy):
        band = self.chassis(True)
        self.block(cr, ox, oy, -10, -24, 20, 1, band, outline=OUTLINE)
        for side in (-1, 1):
            x = -11 if side < 0 else 10
            self.block(cr, ox, oy, x, -24, 1, 6, band, outline=OUTLINE)
            self.block(cr, ox, oy, (-12 if side < 0 else 9), -19, 3, 5, self.kb_color, outline=OUTLINE)

    def draw_battery_icon(self, cr, x, y, pct):
        cr.rectangle(x - 2, y - 2, 30, 16)
        cr.set_source_rgb(*OUTLINE)
        cr.fill()
        cr.rectangle(x, y, 26, 12)
        cr.set_source_rgb(*SCREEN)
        cr.fill()
        cr.rectangle(x + 28, y + 4, 3, 4)
        cr.set_source_rgb(*OUTLINE)
        cr.fill()
        on = 0.5 + 0.5 * math.sin(self.now * 4)
        cr.rectangle(x + 2, y + 2, max(4, 2 * round(11 * pct / 100)), 8)
        cr.set_source_rgba(1, 0.25 if pct <= 10 else 0.62, 0.15, 0.5 + 0.5 * on)
        cr.fill()

    SPRITES = {
        "heart": [".#.#.", "#####", "#####", ".###.", "..#.."],
        "z": ["####", "..#.", ".#..", "####"],
        "drop": [".#.", "###", ".#."],
        "note": ["..##", "..#.", "..#.", "###.", "##.."],
        "star": ["..#..", "..#..", "#####", "..#..", "..#.."],
        "bolt": ["..##", ".##.", "####", ".##.", "##.."],
    }

    def draw_particles(self, cr):
        for p in self.particles:
            a = max(0.0, 1 - p.age / p.life)
            x, y = 2 * round(p.x / 2), 2 * round(p.y / 2)
            if p.kind == "confetti":
                cr.rectangle(x, y, 4, 4)
                cr.set_source_rgba(*p.color, a)
                cr.fill()
                continue
            unit = 3 if p.kind == "z" and p.age > p.life / 2 else 2
            colour = self.face_colour() if p.kind == "z" else p.color
            self.centred(cr, self.SPRITES.get(p.kind, ["#"]), x, y, unit, colour, a, glow=p.kind in ("star", "note", "bolt"))

    # ---------------------------------------------------------------- speech bubble (terminal style)

    def wrap(self, cr, text, width):
        lines = []
        for para in text.split("\n"):
            line = ""
            for word in para.split():
                trial = f"{line} {word}".strip()
                if cr.text_extents(trial).x_advance > width and line:
                    lines.append(line)
                    line = word
                else:
                    line = trial
            lines.append(line)
        return lines

    def bubble_rect(self, text):
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1)
        cr = cairo.Context(surf)
        self.bubble_font(cr)
        lines = self.wrap(cr, text, 196)
        w = max(cr.text_extents(line).x_advance for line in lines) + 26
        h = len(lines) * 17 + 16
        x = max(4, min(W - w - 4, CX - w + 34))
        y = max(4, GROUND - 124 - h)
        return x, y, w, h

    @staticmethod
    def bubble_font(cr):
        cr.select_font_face("Ubuntu Mono", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(14)

    def draw_bubble(self, cr, text, until):
        fade = min(1.0, (until - self.now) / 0.4)
        x, y, w, h = (round(v) for v in self.bubble_rect(text))
        accent = self.face_colour()
        cr.push_group()
        cr.set_antialias(cairo.ANTIALIAS_NONE)
        # pixel-cornered panel: outline, body, notched corners
        cr.rectangle(x + 2, y, w - 4, h)
        cr.rectangle(x, y + 2, w, h - 4)
        cr.set_source_rgb(*accent)
        cr.fill()
        cr.rectangle(x + 2, y + 2, w - 4, h - 4)
        cr.set_source_rgba(*BUBBLE_BG, 0.96)
        cr.fill()
        # stepped pixel tail towards Mochi's head
        tx = min(x + w - 20, CX - 14)
        for i, wd in enumerate((10, 6, 2)):
            cr.rectangle(tx + (10 - wd) / 2 - 1, y + h - 2 + i * 3, wd + 2, 3)
            cr.set_source_rgb(*accent)
            cr.fill()
            if wd > 2:
                cr.rectangle(tx + (10 - wd) / 2 + 1, y + h - 2 + i * 3, wd - 2, 3)
                cr.set_source_rgba(*BUBBLE_BG, 0.96)
                cr.fill()
        cr.set_antialias(cairo.ANTIALIAS_DEFAULT)
        self.bubble_font(cr)
        for i, line in enumerate(self.wrap(cr, text, 196)):
            cr.move_to(x + 13, y + 21 + i * 17)
            cr.set_source_rgb(*BUBBLE_TEXT)
            cr.show_text(line)
        cr.pop_group_to_source()
        cr.paint_with_alpha(max(0.0, fade))


def main():
    GLib.set_prgname("mochi")
    pet = Mochi()
    for sig in (2, 15):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, Gtk.main_quit)
    Gtk.main()
    try:
        os.unlink(STATE_FILE)
    except OSError:
        pass
    del pet


if __name__ == "__main__":
    main()
