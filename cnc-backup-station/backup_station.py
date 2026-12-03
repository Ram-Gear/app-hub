#!/usr/bin/env python3
"""Ram-Gear CNC backup station: full-screen tkinter app for the Haldzemo 3.5"
SPI touchscreen (480x320 landscape) on a Raspberry Pi 5.

Run:  python3 backup_station.py [--config machines.json] [--windowed]
"""
import argparse
import logging
import math
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
import tkinter as tk

import engines
from engines import DisplayRotator, Progress, human_bytes

# Ram-Gear palette
SLATE = "#2b3d47"
SLATE_DARK = "#1D2B33"
MINT = "#EAF7EA"
TEAL = "#2E7386"
TEAL_SEL = "#245E6E"
TEAL_HI = "#9FD3E1"
MUTED = "#8FB0B9"       # unconfigured tiles
MUTED_TXT = "#E3EEF0"
RED = "#C93B3B"
ERR_AMBER = "#FFB74D"   # error text readable on SLATE_DARK
ERR_RED = "#FF6B6B"
RED_TRACK = "#F0CFCF"
GREEN = "#2E8B57"
GRAY = "#B8C4C8"
TEXT = "#1D2B33"

W, H = 480, 320
FONT = "DejaVu Sans"
CORNER_R = 12           # rounded-corner radius (px) for tiles and Execute

# On-screen keyboard (labwc).  Primary backend: wvkbd-mobintl (signal driven,
# draws keys at a fixed pixel height so it is usable on 480x320).  Fallback:
# Squeekboard over DBus.  Keep text dialogs in the top half of the 480x320
# screen so the ~140px keyboard at the bottom does not cover the Entry fields.
OSK_HIDE_DEBOUNCE_MS = 150
OSK_SAFE_DIALOG_H = 176
OSK_WIDGET_CLASSES = ("Entry", "TEntry", "Text")

WVKBD_BIN = "wvkbd-mobintl"
WVKBD_LANDSCAPE_H = 140      # px, bottom of the 320px screen
# wvkbd only unblocks SIGUSR1/2 (signalfd) after its Wayland setup; a signal
# sent earlier would hit the default action and kill it.  Never signal a
# freshly spawned process before this many seconds have passed.
WVKBD_READY_S = 1.5
# Ram-Gear colours (rrggbb).  Flags are all present in Debian's wvkbd 0.15.
WVKBD_ARGS_FULL = [
    "-L", str(WVKBD_LANDSCAPE_H), "-R", str(CORNER_R),
    "--bg", SLATE_DARK.lstrip("#"),
    "--fg", SLATE.lstrip("#"),
    "--fg-sp", TEAL_SEL.lstrip("#"),
    "--press", TEAL.lstrip("#"),
    "--press-sp", TEAL.lstrip("#"),
    "--text", MINT.lstrip("#"),
    "--text-sp", MINT.lstrip("#"),
]
WVKBD_ARGS_MINIMAL = ["-L", str(WVKBD_LANDSCAPE_H)]
# --wayland-layer / --non-exclusive exist only in newer wvkbd (0.21 / 0.18+).
# Debian Bookworm/Trixie (0.12/0.15) reject them and exit.  Probe -h first.


def wvkbd_optional_flags(help_text=None, run=None):
    """Return optional argv this wvkbd build accepts. Never raises.

    Debian's wvkbd 0.12/0.15 defaults to the layer-shell 'top' layer and has
    neither --wayland-layer nor --non-exclusive.  Upstream 0.18+ defaults to
    'overlay' and accepts --non-exclusive; 0.21+ also accepts
    --wayland-layer overlay.  Passing an unknown flag kills the process.
    """
    text = help_text
    if text is None:
        try:
            run = run or subprocess.run
            proc = run(
                [WVKBD_BIN, "-h"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=2,
                check=False,
            )
            raw = getattr(proc, "stdout", None) or b""
            text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        except Exception:  # noqa: BLE001
            return []
    text = text or ""
    extra = []
    if "wayland-layer" in text:
        extra.extend(["--wayland-layer", "overlay"])
    if "non-exclusive" in text:
        extra.append("--non-exclusive")
    return extra


def is_osk_widget(widget):
    """True if widget is a text entry that should show the on-screen keyboard."""
    if widget is None:
        return False
    try:
        cls = widget.winfo_class()
    except Exception:  # noqa: BLE001  mock / already-destroyed widget
        cls = getattr(widget, "winfo_class", lambda: "")()
        if not cls:
            cls = type(widget).__name__
    return cls in OSK_WIDGET_CLASSES


def _squeekboard_set_visible(visible, popen=None):
    """Show or hide Squeekboard via DBus. Never blocks and never raises.

    Tries `busctl --user ... SetVisible b true|false` first, then falls back
    to `dbus-send`. Missing binaries or a missing DBus session are a no-op
    so the app still runs on a desktop without Squeekboard.
    """
    launcher = popen if popen is not None else subprocess.Popen
    flag = "true" if visible else "false"
    busctl_cmd = [
        "busctl", "--user", "call",
        "sm.puri.OSK0", "/sm/puri/OSK0", "sm.puri.OSK0",
        "SetVisible", "b", flag,
    ]
    dbus_cmd = [
        "dbus-send", "--session", "--type=method_call",
        "--dest=sm.puri.OSK0", "/sm/puri/OSK0",
        "sm.puri.OSK0.SetVisible", "boolean:%s" % flag,
    ]
    try:
        launcher(busctl_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return "busctl"
    except FileNotFoundError:
        pass
    except OSError:
        return None
    try:
        launcher(dbus_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return "dbus-send"
    except (FileNotFoundError, OSError):
        return None


def _find_external_wvkbd():
    """PIDs of wvkbd-mobintl processes we did not spawn (scans /proc, no fork)."""
    pids = []
    try:
        names = os.listdir("/proc")
    except OSError:
        return pids
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open("/proc/%s/comm" % name) as fh:
                if fh.read().strip() == WVKBD_BIN:
                    pids.append(int(name))
        except OSError:
            continue
    return pids


class WvkbdController:
    """Drive wvkbd-mobintl: launch visible once, then SIGUSR2 show / SIGUSR1 hide.

    Everything is non-blocking and exception-safe.  All collaborators are
    injectable so it can be unit-tested without a Wayland session.
    """

    def __init__(self, popen=None, which=None, clock=None, find_external=None,
                 kill=None, timer=None, help_probe=None):
        self._popen = popen
        self._which = which or shutil.which
        self._clock = clock or time.monotonic
        self._find_external = find_external or _find_external_wvkbd
        self._kill = kill or os.kill
        self._timer = timer or self._default_timer
        self._help_probe = help_probe
        self._optional = None
        self.proc = None
        self.spawned_at = None
        self.visible = False          # what we believe wvkbd is showing
        self.want_visible = False     # latest request (applied once ready)
        self.args_level = 0           # 0 = full Ram-Gear args, 1 = minimal
        self.failed = False           # wvkbd unusable -> use Squeekboard
        self._timer_pending = False
        self._lock = threading.RLock()

    @staticmethod
    def _default_timer(delay, fn):
        t = threading.Timer(delay, fn)
        t.daemon = True
        t.start()
        return t

    def available(self):
        return (not self.failed) and bool(self._which(WVKBD_BIN))

    def _alive(self):
        return self.proc is not None and self.proc.poll() is None

    def _optional_flags(self):
        if self._optional is None:
            try:
                if self._help_probe is not None:
                    self._optional = wvkbd_optional_flags(help_text=self._help_probe() or "")
                else:
                    self._optional = wvkbd_optional_flags()
            except Exception:  # noqa: BLE001
                self._optional = []
        return self._optional

    def _spawn(self):
        args = list(WVKBD_ARGS_FULL if self.args_level == 0 else WVKBD_ARGS_MINIMAL)
        if self.args_level == 0:
            args.extend(self._optional_flags())
        launcher = self._popen if self._popen is not None else subprocess.Popen
        # Launched visible (no --hidden): the first show needs no signal.
        self.proc = launcher(
            [WVKBD_BIN] + list(args),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True)
        self.spawned_at = self._clock()
        self.visible = True
        try:
            self._timer(WVKBD_READY_S + 0.25, self._verify)
        except Exception:  # noqa: BLE001
            pass

    def _verify(self):
        """Shortly after launch: if wvkbd died, retry once, else fall back."""
        try:
            with self._lock:
                self._check_crash()
                if not self.want_visible or self._alive():
                    return
                if self.failed:
                    global _osk_last_backend
                    if _squeekboard_set_visible(True):
                        _osk_last_backend = "squeekboard"
                    return
                self._spawn()
        except Exception:  # noqa: BLE001
            pass

    def _signal(self, sig):
        """Signal our own process, or an externally started wvkbd."""
        if self._alive():
            self.proc.send_signal(sig)
            return True
        sent = False
        for pid in self._find_external():
            try:
                self._kill(pid, sig)
                sent = True
            except OSError:
                pass
        return sent

    def _check_crash(self):
        """If our wvkbd died right after launch, retry with minimal flags once."""
        if self.proc is None or self.proc.poll() is None:
            return
        quick = (self.spawned_at is not None and
                 self._clock() - self.spawned_at < 5.0)
        self.proc = None
        self.visible = False
        if quick:
            if self.args_level == 0:
                self.args_level = 1      # unknown flag on this wvkbd build?
            else:
                self.failed = True       # still dying: no Wayland / no vkbd
        # A late exit (user killed it) just respawns with the same args.

    def _apply(self):
        """Bring wvkbd to want_visible; defer signals until it is ready."""
        with self._lock:
            self._timer_pending = False
            if self.want_visible == self.visible and self._alive():
                return
            if self._alive():
                age = self._clock() - self.spawned_at
                if age < WVKBD_READY_S:
                    self._schedule(WVKBD_READY_S - age + 0.05)
                    return
            else:
                ext = self._find_external()
                if not ext:
                    if self.want_visible:
                        self._spawn()
                    return
            sig = signal.SIGUSR2 if self.want_visible else signal.SIGUSR1
            if self._signal(sig):
                self.visible = self.want_visible

    def _schedule(self, delay):
        if self._timer_pending:
            return
        self._timer_pending = True
        try:
            self._timer(delay, self._apply)
        except Exception:  # noqa: BLE001
            self._timer_pending = False

    def set_visible(self, visible):
        try:
            with self._lock:
                self.want_visible = bool(visible)
                self._check_crash()
                if self.failed:
                    return False
                if not self._alive():
                    ext = self._find_external()
                    if ext:
                        # Not ours: state unknown, always send the signal.
                        self.visible = not self.want_visible
                    elif self.want_visible:
                        self._spawn()
                        return True
                    else:
                        return True      # hide with nothing running: done
                self._apply()
                return True
        except Exception:  # noqa: BLE001 - never break Tkinter
            return False

    def shutdown(self):
        """App exit: terminate the keyboard we spawned (or hide a foreign one)."""
        try:
            with self._lock:
                self.want_visible = False
                if self._alive():
                    try:
                        self.proc.terminate()
                    except OSError:
                        pass
                    self.proc = None
                    self.visible = False
                else:
                    self._signal(signal.SIGUSR1)
        except Exception:  # noqa: BLE001
            pass


_WVKBD = WvkbdController()
_osk_last_backend = None   # "wvkbd" or "squeekboard": hide goes where show went


def set_osk_visible(visible, popen=None, controller=None, which=None):
    """Show/hide the on-screen keyboard. Never blocks and never raises.

    Primary backend: wvkbd-mobintl (when installed).  Fallback: Squeekboard
    DBus.  Returns the backend used: "wvkbd", "busctl", "dbus-send" or None.
    """
    global _osk_last_backend
    try:
        ctl = controller or _WVKBD
        if which is not None:
            ctl._which = which
        use_wvkbd = ctl.available()
        if not visible and _osk_last_backend == "squeekboard":
            use_wvkbd = False       # it was shown via DBus, hide it the same way
        if use_wvkbd and ctl.set_visible(visible):
            _osk_last_backend = "wvkbd"
            return "wvkbd"
        used = _squeekboard_set_visible(visible, popen=popen)
        if used:
            _osk_last_backend = "squeekboard"
        return used
    except Exception:  # noqa: BLE001
        return None


def shutdown_osk(controller=None):
    """Terminate our wvkbd (if any) and hide Squeekboard.  Never raises."""
    try:
        (controller or _WVKBD).shutdown()
    except Exception:  # noqa: BLE001
        pass


class OSKFocusManager:
    """Show the on-screen keyboard on Entry/TEntry/Text focus; hide it when focus leaves.

    <FocusOut> is debounced so moving from Username to Password does not
    flicker the keyboard closed and open again. hide() cancels any pending
    debounce and is used when a dialog closes or the app exits.

    In kiosk_mode the app normally stays compositor-fullscreen (flicker-free
    on the 3.5" SPI panel). When the keyboard is shown, fullscreen is dropped
    first so labwc's 'top'-layer wvkbd/squeekboard stacks above the app;
    when the keyboard is hidden, fullscreen is restored.
    """

    def __init__(self, root, debounce_ms=OSK_HIDE_DEBOUNCE_MS, set_visible=None,
                 kiosk_mode=False, on_osk_visibility_change=None):
        self.root = root
        self.debounce_ms = debounce_ms
        self._set_visible = set_visible or set_osk_visible
        self.kiosk_mode = bool(kiosk_mode)
        self._on_visibility_change = on_osk_visibility_change
        self._hide_after = None
        for cls in OSK_WIDGET_CLASSES:
            root.bind_class(cls, "<FocusIn>", self._on_focus_in, add="+")
            root.bind_class(cls, "<FocusOut>", self._on_focus_out, add="+")
            root.bind_class(cls, "<Button-1>", self._on_button, add="+")

    def _set_kiosk_fullscreen(self, enabled):
        """Toggle compositor fullscreen. No-op outside kiosk mode. Never raises."""
        if not self.kiosk_mode:
            return
        try:
            self.root.attributes("-fullscreen", bool(enabled))
        except Exception:  # noqa: BLE001
            pass

    def _apply_visible(self, visible):
        # Drop fullscreen *before* the OSK appears so it is not buried
        # under a labwc fullscreen surface. Restore fullscreen *after*
        # the OSK is hidden so the panel returns to a solid kiosk fill.
        if visible:
            self._set_kiosk_fullscreen(False)
        self._set_visible(visible)
        if not visible:
            self._set_kiosk_fullscreen(True)
        if self._on_visibility_change is not None:
            try:
                self._on_visibility_change(visible)
            except Exception:  # noqa: BLE001
                pass

    def show(self, _event=None):
        self.cancel_hide()
        self._apply_visible(True)

    def hide(self, _event=None):
        """Hide immediately (dialog close / app exit)."""
        self.cancel_hide()
        self._apply_visible(False)

    def cancel_hide(self):
        if self._hide_after is not None:
            try:
                self.root.after_cancel(self._hide_after)
            except Exception:  # noqa: BLE001
                pass
            self._hide_after = None

    def _on_focus_in(self, _event=None):
        self.show()

    def _on_button(self, _event=None):
        # Tapping an already-focused Entry still ensures the keyboard is up.
        self.show()

    def _on_focus_out(self, _event=None):
        self.cancel_hide()
        try:
            self._hide_after = self.root.after(self.debounce_ms, self._hide_if_unfocused)
        except Exception:  # noqa: BLE001
            self._hide_after = None
            self._hide_if_unfocused()

    def _hide_if_unfocused(self):
        self._hide_after = None
        try:
            widget = self.root.focus_get()
        except Exception:  # noqa: BLE001
            widget = None
        if not is_osk_widget(widget):
            self._apply_visible(False)


# labwc (wlroots) stacks surfaces in this order (labwc#2926, Consolatis):
#   background < bottom < normal windows < always-on-top
#   < top < fullscreen windows < overlay < lockscreen
# Squeekboard and Debian wvkbd 0.12/0.15 both live on the 'top' layer, which
# sits *under* a compositor-fullscreen XWayland surface. compositor
# fullscreen is still the flicker-free way to fill a 3.5" ILI9486 SPI panel
# (overrideredirect + a <Configure> geometry lock caused a continuous
# ConfigureNotify/repaint loop on that ~11 fps display). OSKFocusManager
# therefore stays fullscreen at rest, drops it *just before* showing the
# keyboard so the 'top' layer is above the app, and restores it after hide.
def apply_kiosk_window(root, windowed=False):
    """Apply startup window mode. Kiosk uses compositor fullscreen (no override-redirect)."""
    try:
        if windowed:
            root.geometry("%dx%d" % (W, H))
            try:
                root.attributes("-fullscreen", False)
            except Exception:  # noqa: BLE001
                pass
            return "windowed"
        root.geometry("%dx%d+0+0" % (W, H))
        try:
            root.attributes("-fullscreen", True)
        except Exception:  # noqa: BLE001
            pass
        return "kiosk"
    except Exception:  # noqa: BLE001
        return None


def draw_rounded_rect(canvas, x1, y1, x2, y2, r, **kwargs):
    """Draw a filled rounded rectangle as a polygon of quarter-circle corners."""
    if x2 < x1:
        x1, x2 = x2, x1
    if y2 < y1:
        y1, y2 = y2, y1
    r = max(0.0, min(float(r), (x2 - x1) / 2.0, (y2 - y1) / 2.0))
    if r <= 0.5:
        return canvas.create_rectangle(x1, y1, x2, y2, **kwargs)
    steps = 8
    pts = []

    def corner(cx, cy, start_deg):
        for i in range(steps + 1):
            a = math.radians(start_deg + 90.0 * i / steps)
            pts.extend((cx + r * math.cos(a), cy + r * math.sin(a)))

    corner(x1 + r, y1 + r, 180)  # top-left
    corner(x2 - r, y1 + r, 270)  # top-right
    corner(x2 - r, y2 - r, 0)    # bottom-right
    corner(x1 + r, y2 - r, 90)   # bottom-left
    kw = dict(kwargs)
    kw.setdefault("outline", kw.get("fill", ""))
    kw.setdefault("width", 0)
    return canvas.create_polygon(pts, **kw)


class RoundButton(tk.Canvas):
    """Touch button drawn as a 12 px rounded rectangle (Ram-Gear style)."""

    def __init__(self, parent, text, command, bg=SLATE, fg="white", font_size=10,
                 width=40, height=40, parent_bg=MINT):
        tk.Canvas.__init__(self, parent, bg=parent_bg, highlightthickness=0, bd=0,
                           width=width, height=height, cursor="hand2")
        self._text, self._fill, self._fg, self._fs = text, bg, fg, font_size
        self._command = command
        self.bind("<Button-1>", lambda e: self._command())
        self.bind("<Configure>", lambda e: self._draw())
        self._draw()

    def set(self, text=None, bg=None):
        if text is not None:
            self._text = text
        if bg is not None:
            self._fill = bg
        self._draw()

    def _draw(self):
        self.delete("all")
        w = max(int(self.winfo_width()), 10)
        h = max(int(self.winfo_height()), 10)
        draw_rounded_rect(self, 1, 1, w - 2, h - 2, CORNER_R, fill=self._fill, outline=self._fill)
        self.create_text(w // 2, h // 2, text=self._text, fill=self._fg,
                         font=(FONT, self._fs, "bold"), width=max(w - 6, 10))


def bind_entry_dialog_keys(entry, on_submit, on_cancel):
    """Bind Return/KP_Enter to submit and Escape to cancel on a dialog field."""
    def submit(_e=None):
        on_submit()
        return "break"

    def cancel(_e=None):
        on_cancel()
        return "break"

    entry.bind("<Return>", submit)
    entry.bind("<KP_Enter>", submit)
    entry.bind("<Escape>", cancel)


def widget_y_in(inner, widget):
    """Y offset of widget (or a descendant) relative to inner."""
    y = 0
    w = widget
    guard = 0
    while w is not None and w is not inner and guard < 20:
        y += int(w.winfo_y())
        w = getattr(w, "master", None)
        guard += 1
    return y


def scroll_widget_into_view(canvas, inner, widget, margin=4):
    """Scroll *canvas* so *widget* (a child of *inner*) is in view."""
    try:
        canvas.update_idletasks()
    except Exception:  # noqa: BLE001
        pass
    inner_h = max(int(inner.winfo_height()), 1)
    view_h = max(int(canvas.winfo_height()), 1)
    y1 = widget_y_in(inner, widget) - margin
    y2 = widget_y_in(inner, widget) + max(int(widget.winfo_height()), 1) + margin
    top = float(canvas.canvasy(0))
    bottom = top + view_h
    if y1 < top:
        canvas.yview_moveto(max(0.0, float(y1) / inner_h))
    elif y2 > bottom:
        canvas.yview_moveto(max(0.0, float(y2 - view_h) / inner_h))


class BackupApp:
    def __init__(self, root, cfg, rotator=None, windowed=False, config_path=None,
                 mounts_path=None):
        self.root = root
        self.cfg = cfg
        self.config_path = config_path or engines.DEFAULT_CONFIG
        self.mounts_path = mounts_path or os.path.join(
            os.path.dirname(os.path.abspath(self.config_path)), "mounts.json")
        self.saved_mounts = engines.load_mounts(self.mounts_path)
        self.net_found = []           # discovered shares from the last scan
        self.net_rows = []            # [("saved"|"found", dict)] parallel to net_list
        self.net_busy = False
        self.net_dialog = {"mode": None, "info": None}
        self.picker_roots_view = False
        self.picker_root_items = []
        self.picker_list_error = None
        self.settings = cfg["settings"]
        self.machines = cfg["machines"]
        self.rotator = rotator
        self.selected = None          # machine dict
        self.state = "idle"           # idle | running | done | failed
        self.progress = Progress()
        self.msg_q = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker = None
        self.status = {"usb": False, "server": False}
        self.log_entries = engines.read_log(self.settings["log_file"])
        self.tile_buttons = {}
        self._closing = False
        self.picker_machine = None
        self.picker_cwd = "/"
        self.picker_queue = []
        self.picker_mode = "source"   # "source" | "dest"
        self.picker_dest = ""         # staged server_subfolder
        self.picker_dest_explicit = False
        self.picker_server_ok = True
        self.mount_status = {}        # machine id (or "server") -> bool
        self.mounting = False

        root.title("RAM-GEAR BACKUP")
        root.configure(bg=MINT)
        self.windowed = windowed
        apply_kiosk_window(root, windowed=windowed)
        root.protocol("WM_DELETE_WINDOW", self.quit_app)
        self._build_header()
        self._build_shares_bar()  # 20px strip under the header; tiles still get leftover space
        self._build_bottom()      # packed before tiles so they never get squeezed out
        self._build_info()
        self._build_tiles()
        self._build_log_view()
        self._build_picker()
        self._build_net()
        self.osk = OSKFocusManager(root, kiosk_mode=not windowed)
        self._start_status_thread()
        self.draw_execute()
        self.update_info()
        root.after(100, self.poll)

    def _hide_osk(self):
        osk = getattr(self, "osk", None)
        if osk is not None:
            try:
                osk.hide()
            except Exception:  # noqa: BLE001
                pass

    # ---- layout -----------------------------------------------------------
    def _build_header(self):
        h = tk.Frame(self.root, bg=SLATE_DARK, height=34)
        h.pack(side="top", fill="x")
        h.pack_propagate(False)
        tk.Label(h, text="RAM-GEAR BACKUP", bg=SLATE_DARK, fg="white",
                 font=(FONT, 11, "bold")).pack(side="left", padx=6)
        tk.Button(h, text="Exit", command=self.quit_app, bg=SLATE, fg="white",
                  activebackground=TEAL, activeforeground="white", bd=0,
                  font=(FONT, 10, "bold"), padx=8).pack(side="right", fill="y", padx=2, pady=2)
        self.net_btn = RoundButton(h, "Net", self.show_net, bg=TEAL, font_size=10,
                                   width=40, height=28, parent_bg=SLATE_DARK)
        self.net_btn.pack(side="right", padx=2, pady=3)
        self.server_lbl = tk.Label(h, text="\u25cf Offline", bg=SLATE_DARK, fg="#E86A6A",
                                   font=(FONT, 10, "bold"))
        self.server_lbl.pack(side="right", padx=6)
        tk.Label(h, text="Server", bg=SLATE_DARK, fg=TEAL_HI, font=(FONT, 8)).pack(side="right")
        self.usb_lbl = tk.Label(h, text="\u25cf None", bg=SLATE_DARK, fg="#E86A6A",
                                font=(FONT, 10, "bold"))
        self.usb_lbl.pack(side="right", padx=6)
        tk.Label(h, text="USB", bg=SLATE_DARK, fg=TEAL_HI, font=(FONT, 8)).pack(side="right")

    def _build_shares_bar(self):
        """Slim always-visible strip: compact share dots on the left, Dest on the right."""
        self.shares_bar = tk.Frame(self.root, bg=SLATE, height=20)
        self.shares_bar.pack(side="top", fill="x")
        self.shares_bar.pack_propagate(False)
        # Pack Dest first (right) so the label is never clipped by share text.
        self.dest_bar_lbl = tk.Label(self.shares_bar, text="Dest: (not set)",
                                     bg=SLATE, fg=MINT, font=(FONT, 8, "bold"),
                                     anchor="e")
        self.dest_bar_lbl.pack(side="right", padx=(6, 8))
        self.shares_left = tk.Frame(self.shares_bar, bg=SLATE)
        self.shares_left.pack(side="left", fill="both", expand=True)
        self._shares_bar_segs = None
        self._refresh_shares_bar()

    def _refresh_dest_label(self):
        """Update the always-visible Dest: … label for the selected machine."""
        lbl = getattr(self, "dest_bar_lbl", None)
        if lbl is None:
            return
        text = engines.format_dest_label(self.selected, self.settings, self.saved_mounts)
        fg = MUTED if text.endswith("(not set)") else MINT
        try:
            lbl.config(text=text, fg=fg)
        except Exception:  # noqa: BLE001  test stubs / destroyed widget
            pass

    def _refresh_shares_bar(self):
        bar = getattr(self, "shares_bar", None)
        if bar is None:
            return
        segs = engines.format_shares_bar(self.saved_mounts, self.mount_status,
                                         ismount=self._share_ismount())
        left = getattr(self, "shares_left", bar)
        if segs != getattr(self, "_shares_bar_segs", None):
            self._shares_bar_segs = list(segs)
            for w in list(left.winfo_children()):
                w.destroy()
            if not segs:
                tk.Label(left, text="No network shares saved", bg=SLATE, fg=MUTED,
                         font=(FONT, 8), anchor="w").pack(side="left", padx=8)
            else:
                for i, (text, mounted) in enumerate(segs):
                    fg = "#6FE39A" if mounted else "#E86A6A"
                    padx = (8, 0) if i == 0 else (12, 0)
                    tk.Label(left, text=text, bg=SLATE, fg=fg, font=(FONT, 8, "bold"),
                             anchor="w").pack(side="left", padx=padx)
        self._refresh_dest_label()

    def _refresh_server_light(self):
        """Re-check Server online/offline now (default share or any mounted share)."""
        try:
            srv, _ = engines.server_status(self.settings,
                                           extra_roots=self._share_points(),
                                           ismount=self._share_ismount())
            self.status["server"] = srv
        except Exception:  # noqa: BLE001
            pass
        try:
            self.update_lights()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._refresh_shares_bar()
        except Exception:  # noqa: BLE001
            pass

    def _build_bottom(self):
        b = tk.Frame(self.root, bg=MINT, height=62)
        b.pack(side="bottom", fill="x", padx=6, pady=(2, 6))
        b.grid_propagate(False)
        b.columnconfigure(0, weight=0)
        b.columnconfigure(1, weight=0)
        b.columnconfigure(2, weight=1)
        b.columnconfigure(3, weight=0)
        b.rowconfigure(0, weight=1)
        self.cancel_btn = tk.Button(b, text="Cancel", command=self.on_cancel, bg=SLATE, fg="white",
                                    activebackground=SLATE_DARK, activeforeground="white", bd=0,
                                    font=(FONT, 11, "bold"), width=7)
        self.cancel_btn.grid(row=0, column=0, sticky="nsew", padx=(0, 3))
        self.mount_canvas = tk.Canvas(b, bg=MINT, highlightthickness=0, bd=0, width=74)
        self.mount_canvas.grid(row=0, column=1, sticky="nsew", padx=2)
        self.mount_canvas.bind("<Button-1>", lambda e: self.on_mount())
        self.mount_canvas.bind("<Configure>", lambda e: self.draw_mount())
        self.exec_canvas = tk.Canvas(b, bg=MINT, highlightthickness=0, bd=0)
        self.exec_canvas.grid(row=0, column=2, sticky="nsew", padx=2)
        self.exec_canvas.bind("<Button-1>", lambda e: self.on_execute())
        self.exec_canvas.bind("<Configure>", lambda e: self.draw_execute())
        tk.Button(b, text="Log", command=self.show_log, bg=SLATE, fg="white",
                  activebackground=SLATE_DARK, activeforeground="white", bd=0,
                  font=(FONT, 11, "bold"), width=7).grid(row=0, column=3, sticky="nsew", padx=(3, 0))
        self.draw_mount()

    def _build_info(self):
        self.info_var = tk.StringVar()
        tk.Label(self.root, textvariable=self.info_var, bg=MINT, fg=TEXT, anchor="w",
                 justify="left", font=(FONT, 9), height=2, wraplength=0).pack(side="bottom", fill="x", padx=8)

    def _build_tiles(self):
        grid = tk.Frame(self.root, bg=MINT)
        grid.pack(side="top", fill="both", expand=True, padx=6, pady=6)
        for c in range(3):
            grid.columnconfigure(c, weight=1, uniform="col")
        for r in range(2):
            grid.rowconfigure(r, weight=1, uniform="row")
        for i, m in enumerate(self.machines[:6]):
            cv = tk.Canvas(grid, bg=MINT, highlightthickness=0, bd=0, cursor="hand2")
            cv.grid(row=i // 3, column=i % 3, sticky="nsew", padx=3, pady=3)
            cv.bind("<Button-1>", lambda e, mm=m: self.select(mm))
            cv.bind("<Configure>", lambda e, mid=m["id"]: self._draw_tile(mid))
            self.tile_buttons[m["id"]] = cv
        self.restyle_tiles()

    def _tile_text(self, m):
        mounted = self.mount_status.get(m["id"]) if m.get("mount") else None
        return engines.tile_text(m, mounted=mounted)

    def restyle_tiles(self):
        for m in self.machines[:6]:
            self._draw_tile(m["id"])

    def _draw_tile(self, mid):
        m = next(x for x in self.machines if x["id"] == mid)
        cv = self.tile_buttons[mid]
        cv.delete("all")
        w = max(int(cv.winfo_width()), 10)
        h = max(int(cv.winfo_height()), 10)
        sel = self.selected is m
        running = self.state == "running"
        if m.get("configured"):
            bg, fg = (TEAL_SEL if sel else TEAL), "white"
        else:
            bg, fg = (TEAL_SEL if sel else MUTED), MUTED_TXT
        if running:
            # Visual disabled state while a job is running (taps already ignored).
            fg = MUTED_TXT if not m.get("configured") else "#D7E6EA"
        inset = 3
        if sel:
            draw_rounded_rect(cv, 0, 0, w - 1, h - 1, CORNER_R + 1,
                              fill=TEAL_HI, outline=TEAL_HI)
            draw_rounded_rect(cv, inset, inset, w - 1 - inset, h - 1 - inset, CORNER_R,
                              fill=bg, outline=bg)
        else:
            draw_rounded_rect(cv, inset, inset, w - 1 - inset, h - 1 - inset, CORNER_R,
                              fill=bg, outline=bg)
        label = self._tile_text(m)
        # 3-line mount badge needs a slightly smaller face to stay inside the tile.
        face = 10 if "\n" in label and label.count("\n") >= 2 else 12
        cv.create_text(w // 2, h // 2, text=label, fill=fg,
                       font=(FONT, face, "bold"), justify="center", width=max(w - 16, 40))

    def _build_log_view(self):
        self.log_frame = tk.Frame(self.root, bg=MINT)
        top = tk.Label(self.log_frame, text="LAST 20 RUNS", bg=SLATE_DARK, fg="white",
                       font=(FONT, 11, "bold"), height=2)
        top.pack(side="top", fill="x")
        bar = tk.Frame(self.log_frame, bg=MINT)
        bar.pack(side="bottom", fill="x", padx=6, pady=6)
        for text, cmd in (("\u25b2", lambda: self.log_list.yview_scroll(-3, "units")),
                          ("\u25bc", lambda: self.log_list.yview_scroll(3, "units")),
                          ("Back", self.hide_log)):
            tk.Button(bar, text=text, command=cmd, bg=SLATE, fg="white", bd=0,
                      activebackground=SLATE_DARK, activeforeground="white",
                      font=(FONT, 13, "bold"), height=2).pack(side="left", expand=True,
                                                              fill="x", padx=3)
        self.log_list = tk.Listbox(self.log_frame, bg="white", fg=TEXT, bd=0, highlightthickness=0,
                                   font=(FONT, 9), activestyle="none", selectbackground=TEAL_HI,
                                   selectforeground=TEXT)
        self.log_list.pack(side="top", fill="both", expand=True, padx=6, pady=4)

    # ---- directory picker -------------------------------------------------
    def _build_picker(self):
        self.picker_frame = tk.Frame(self.root, bg=MINT)
        top = tk.Frame(self.picker_frame, bg=SLATE_DARK, height=40)
        top.pack(side="top", fill="x")
        top.pack_propagate(False)
        tabbar = tk.Frame(top, bg=SLATE_DARK)
        tabbar.pack(side="right", padx=4, pady=4)
        self.tab_source = tk.Button(tabbar, text="Source", command=lambda: self._picker_set_mode("source"),
                                    bd=0, font=(FONT, 8, "bold"), padx=6, pady=2)
        self.tab_source.pack(side="left", padx=1)
        self.tab_dest = tk.Button(tabbar, text="Dest", command=lambda: self._picker_set_mode("dest"),
                                  bd=0, font=(FONT, 8, "bold"), padx=6, pady=2)
        self.tab_dest.pack(side="left", padx=1)
        tk.Button(tabbar, text="Shares", command=self._picker_show_roots, bg=SLATE, fg="white",
                  activebackground=TEAL_SEL, activeforeground="white", bd=0,
                  font=(FONT, 8, "bold"), padx=6, pady=2).pack(side="left", padx=1)
        tk.Button(tabbar, text="Network", command=self.show_net, bg=SLATE, fg="white",
                  activebackground=TEAL_SEL, activeforeground="white", bd=0,
                  font=(FONT, 8, "bold"), padx=6, pady=2).pack(side="left", padx=1)
        self.picker_title = tk.Label(top, text="", bg=SLATE_DARK, fg="white",
                                     font=(FONT, 10, "bold"), anchor="w")
        self.picker_title.pack(side="top", fill="x", padx=8, pady=(2, 0))
        self.picker_path = tk.Label(top, text="", bg=SLATE_DARK, fg=TEAL_HI,
                                    font=(FONT, 8), anchor="w")
        self.picker_path.pack(side="top", fill="x", padx=8)

        bar = tk.Frame(self.picker_frame, bg=MINT)
        bar.pack(side="bottom", fill="x", padx=3, pady=4)
        buttons = (
            ("\u25b2", self._picker_scroll_up, SLATE, None),
            ("\u25bc", self._picker_scroll_down, SLATE, None),
            ("Open", self._picker_open, SLATE, None),
            ("Add Dir", self._picker_add, SLATE, "add"),
            ("Save", self._picker_save, TEAL, None),
            ("Cancel", self._picker_cancel, SLATE, None),
        )
        self.picker_add_btn = None
        for text, cmd, bg, tag in buttons:
            btn = tk.Button(bar, text=text, command=cmd, bg=bg, fg="white", bd=0,
                            activebackground=TEAL_SEL, activeforeground="white",
                            font=(FONT, 9, "bold"), height=2)
            btn.pack(side="left", expand=True, fill="x", padx=2)
            if tag == "add":
                self.picker_add_btn = btn

        qwrap = tk.Frame(self.picker_frame, bg=MINT, height=58)
        qwrap.pack(side="top", fill="x", padx=6, pady=(3, 0))
        qwrap.pack_propagate(False)
        self.pq_label = tk.Label(qwrap, text="Queued source dirs  (\u2715 to remove)",
                                 bg=MINT, fg=TEXT, font=(FONT, 8, "bold"), anchor="w")
        self.pq_label.pack(side="top", fill="x")
        self.pq_canvas = tk.Canvas(qwrap, bg="white", highlightthickness=0, height=42, bd=0)
        self.pq_canvas.pack(side="top", fill="both", expand=True)
        self.pq_inner = tk.Frame(self.pq_canvas, bg="white")
        self.pq_win = self.pq_canvas.create_window((0, 0), window=self.pq_inner, anchor="nw")
        self.pq_inner.bind("<Configure>", self._pq_sync_scroll)
        self.pq_canvas.bind("<Configure>", self._pq_sync_width)
        self.pq_canvas.bind("<Button-4>", lambda e: self.pq_canvas.yview_scroll(-1, "units"))
        self.pq_canvas.bind("<Button-5>", lambda e: self.pq_canvas.yview_scroll(1, "units"))

        self.picker_list = tk.Listbox(self.picker_frame, bg="white", fg=TEXT, bd=0,
                                      highlightthickness=0, font=(FONT, 11),
                                      activestyle="none", selectbackground=TEAL_HI,
                                      selectforeground=TEXT)
        self.picker_list.pack(side="top", fill="both", expand=True, padx=6, pady=4)
        self.picker_list.bind("<Double-Button-1>", lambda e: self._picker_open())
        self.picker_list.bind("<ButtonRelease-1>", self._picker_on_tap)

        self.nf_frame = tk.Frame(self.picker_frame, bg=SLATE_DARK)
        tk.Label(self.nf_frame, text="New folder name", bg=SLATE_DARK, fg="white",
                 font=(FONT, 10, "bold")).pack(side="top", fill="x", padx=8, pady=(8, 2))
        self.nf_var = tk.StringVar()
        self.nf_entry = tk.Entry(self.nf_frame, textvariable=self.nf_var, font=(FONT, 12),
                                 bg="white", fg=TEXT, relief="flat")
        self.nf_entry.pack(side="top", fill="x", padx=8, pady=4, ipady=4)
        bind_entry_dialog_keys(self.nf_entry, self._picker_create_folder, self._hide_new_folder)
        nfbar = tk.Frame(self.nf_frame, bg=SLATE_DARK)
        nfbar.pack(side="top", fill="x", padx=8, pady=(2, 8))
        tk.Button(nfbar, text="Create", command=self._picker_create_folder, bg=TEAL, fg="white",
                  bd=0, font=(FONT, 11, "bold"), height=2).pack(side="left", expand=True, fill="x", padx=(0, 4))
        tk.Button(nfbar, text="Back", command=self._hide_new_folder, bg=SLATE, fg="white",
                  bd=0, font=(FONT, 11, "bold"), height=2).pack(side="left", expand=True, fill="x", padx=(4, 0))

    def _pq_sync_scroll(self, _e=None):
        self.pq_canvas.configure(scrollregion=self.pq_canvas.bbox("all") or (0, 0, 0, 0))

    def _pq_sync_width(self, event):
        self.pq_canvas.itemconfigure(self.pq_win, width=event.width)
        self._pq_sync_scroll()

    def open_picker(self, m, mode=None):
        self.picker_machine = m
        self.picker_queue = list(m.get("source_dirs") or [])
        self.picker_dest = m.get("server_subfolder") or ""
        self.picker_dest_explicit = False
        self._hide_new_folder()
        self.picker_frame.place(x=0, y=0, relwidth=1, relheight=1)
        self.picker_frame.lift()
        if mode is None:
            mode = "source" if m.get("transport") == "usb" else "dest"
        self._picker_set_mode(mode)

    def close_picker(self):
        self._hide_new_folder()
        self.picker_frame.place_forget()
        self.picker_machine = None

    def _picker_set_mode(self, mode):
        m = self.picker_machine
        if not m:
            return
        if mode == "source" and m.get("transport") != "usb":
            # Serial machines have no source folders — stay in Dest.
            mode = "dest"
        self.picker_mode = mode
        self.picker_roots_view = False
        src_bg, dest_bg = (TEAL, SLATE) if mode == "source" else (SLATE, TEAL)
        self.tab_source.config(bg=src_bg, fg="white",
                               activebackground=TEAL_SEL, activeforeground="white",
                               state="normal" if m.get("transport") == "usb" else "disabled")
        self.tab_dest.config(bg=dest_bg, fg="white",
                             activebackground=TEAL_SEL, activeforeground="white")
        if self.picker_add_btn:
            self.picker_add_btn.config(text="Add Dir" if mode == "source" else "Set Dest",
                                       command=self._picker_add if mode == "source" else self._picker_set_dest)
        if mode == "source":
            self.picker_cwd = engines.picker_start_dir(m, self.settings)
            self.picker_server_ok = True
        else:
            cwd = os.path.normpath(self.picker_cwd or "")
            if cwd and os.path.isdir(cwd) and engines.under_any(cwd, self._dest_roots()):
                # Already browsing a valid dest folder (e.g. HTDocs/art via Shares).
                self.picker_cwd = cwd
                self.picker_server_ok = True
            else:
                start = engines.dest_start_dir(m, self.settings, extra_roots=self._share_points())
                self.picker_server_ok = start is not None
                self.picker_cwd = start or (self.settings.get("server_mount") or "/")
        self.picker_dest_explicit = False
        self._pq_set_label()
        self._picker_refresh_list()
        self._refresh_queued()
        self._picker_update_header()

    def _picker_update_header(self, status=None):
        m = self.picker_machine
        name = m["name"] if m else ""
        self.picker_title.config(text=status or name)
        if status is None and self.picker_list_error:
            status = self.picker_list_error
            self.picker_title.config(text=status or name)
        if self.picker_roots_view:
            self.picker_path.config(text="Tap a share to open")
            return
        if self.picker_mode == "dest" and not self.picker_server_ok:
            self.picker_path.config(text="Server not mounted — tap Mount first")
            return
        path = self.picker_cwd or "/"
        if len(path) > 54:
            path = "\u2026" + path[-53:]
        self.picker_path.config(text=path)

    def _picker_refresh_list(self):
        self.picker_list.delete(0, "end")
        self.picker_list_error = None
        if self.picker_roots_view:
            for label, _path in self.picker_root_items:
                self.picker_list.insert("end", label)
            return
        if self.picker_mode == "dest" and not self.picker_server_ok:
            self.picker_list.insert("end", "Server not mounted — tap Mount first")
            return
        stop_at = None
        if self.picker_mode == "dest":
            stop_at = engines.root_for(self.picker_cwd, self._dest_roots())
        if self.picker_cwd:
            rows, err = engines.list_picker_dir(self.picker_cwd, stop_at=stop_at)
            if err:
                self.picker_list_error = err
                self.picker_list.insert("end", err)
            for row in rows:
                self.picker_list.insert("end", row)

    def _pq_set_label(self):
        """Update the queue/destination caption above the queued box."""
        lbl = getattr(self, "pq_label", None)
        if lbl is None:
            return
        if self.picker_mode == "dest":
            text = "Backup destination"
        else:
            text = "Queued source dirs  (\u2715 to remove)"
        try:
            lbl.config(text=text)
        except Exception:  # noqa: BLE001  test stubs / destroyed widget
            pass

    def _refresh_queued(self):
        self._pq_set_label()
        for w in self.pq_inner.winfo_children():
            w.destroy()
        if self.picker_mode == "dest":
            dest = self.picker_dest or self.picker_cwd or "(not set)"
            if len(dest) > 40:
                dest = "\u2026" + dest[-39:]
            row = tk.Frame(self.pq_inner, bg="white")
            row.pack(side="top", fill="x")
            tk.Label(row, text="Dest: %s" % dest, bg="white", fg=TEXT,
                     font=(FONT, 9, "bold"), anchor="w").pack(
                         side="left", fill="x", expand=True, padx=(6, 2), pady=6)
            tk.Button(row, text="New Folder", command=self._show_new_folder, bg=TEAL, fg="white",
                      bd=0, font=(FONT, 8, "bold"), padx=8, pady=4,
                      activebackground=TEAL_SEL, activeforeground="white").pack(
                          side="right", padx=4, pady=4)
        elif not self.picker_queue:
            tk.Label(self.pq_inner, text="None yet \u2014 browse and tap Add Dir",
                     bg="white", fg=MUTED, font=(FONT, 8), anchor="w").pack(
                         side="top", fill="x", padx=6, pady=8)
        else:
            for i, entry in enumerate(self.picker_queue):
                row = tk.Frame(self.pq_inner, bg="white")
                row.pack(side="top", fill="x")
                label = entry if len(entry) <= 48 else "\u2026" + entry[-47:]
                tk.Label(row, text=label, bg="white", fg=TEXT, font=(FONT, 9),
                         anchor="w").pack(side="left", fill="x", expand=True, padx=(6, 2))
                tk.Button(row, text="\u2715", command=lambda n=i: self._picker_remove(n),
                          bg=TEAL, fg="white", bd=0, font=(FONT, 10, "bold"),
                          activebackground=TEAL_SEL, activeforeground="white",
                          padx=8).pack(side="right", pady=1, padx=2)
        self.pq_inner.update_idletasks()
        self._pq_sync_scroll()
        self.pq_canvas.yview_moveto(0)

    def _picker_highlighted(self):
        sel = self.picker_list.curselection()
        if not sel:
            return None
        return self.picker_list.get(sel[0])

    def _picker_scroll_up(self):
        self.picker_list.yview_scroll(-4, "units")

    def _picker_scroll_down(self):
        self.picker_list.yview_scroll(4, "units")

    def _share_ismount(self):
        return getattr(self, "_ismount_fn", None)

    def _share_points(self):
        kw = {}
        ismount = self._share_ismount()
        if ismount is not None:
            kw["ismount"] = ismount
        return [mp for _n, mp in engines.mounted_share_roots(self.cfg, self.saved_mounts, **kw)]

    def _dest_roots(self):
        kw = {}
        ismount = self._share_ismount()
        if ismount is not None:
            kw["ismount"] = ismount
        return engines.dest_allowed_roots(self.settings, self.cfg, self.saved_mounts, **kw)

    def _picker_show_roots(self):
        """Quick-jump list: USB volumes / server share plus every mounted network share."""
        if not self.picker_machine:
            return
        ismount = self._share_ismount()
        kw = {"ismount": ismount} if ismount is not None else {}
        items = engines.picker_roots(self.picker_mode, self.settings, self.cfg,
                                     self.saved_mounts, **kw)
        if not items:
            self._picker_update_header("No shares mounted — tap Network")
            return
        self.picker_root_items = items
        self.picker_roots_view = True
        self._picker_refresh_list()
        self._picker_update_header("Shares")
        # A single mounted share (and no other roots) opens immediately so the
        # 3.5" panel does not require an extra tap. Multiple roots stay listed.
        if len(items) == 1:
            self._picker_enter_path(items[0][1])

    def _picker_enter_path(self, path):
        """Leave the Shares list and browse directories at path."""
        self.picker_cwd = os.path.normpath(path)
        self.picker_dest_explicit = False
        self.picker_roots_view = False
        self.picker_server_ok = True
        self._picker_refresh_list()
        self._picker_update_header()

    def _picker_open_root(self):
        sel = self.picker_list.curselection()
        if not sel or sel[0] >= len(self.picker_root_items):
            return
        self._picker_enter_path(self.picker_root_items[sel[0]][1])

    def _picker_on_tap(self, event=None):
        """Single-tap opens a share in Shares view, or a folder / '..' once inside."""
        if event is not None:
            try:
                index = self.picker_list.nearest(event.y)
                bbox = self.picker_list.bbox(index)
            except Exception:  # noqa: BLE001  tk might raise TclError
                return
            if bbox is None:
                return
            _x, y, _w, h = bbox
            if event.y < y or event.y > y + h:
                return
            try:
                self.picker_list.selection_clear(0, "end")
                self.picker_list.selection_set(index)
                self.picker_list.activate(index)
            except Exception:  # noqa: BLE001
                return
        if self.picker_roots_view:
            self._picker_open_root()
            return
        item = self._picker_highlighted()
        if item == ".." or (item and item.endswith("/")):
            self._picker_open()

    def _picker_open(self):
        if self.picker_roots_view:
            self._picker_open_root()
            return
        if self.picker_mode == "dest" and not self.picker_server_ok:
            return
        item = self._picker_highlighted()
        if item is None or (item != ".." and not item.endswith("/")):
            return
        if item == "..":
            parent = os.path.dirname(self.picker_cwd.rstrip(os.sep)) or "/"
            nxt = parent
            if self.picker_mode == "dest":
                if not engines.under_any(nxt, self._dest_roots()):
                    return
        else:
            nxt = os.path.join(self.picker_cwd, item.rstrip("/"))
        if not os.path.isdir(nxt):
            return
        self.picker_cwd = os.path.normpath(nxt)
        self.picker_dest_explicit = False
        self._picker_refresh_list()
        self._picker_update_header()

    def _picker_add(self):
        if self.picker_roots_view:
            self._picker_update_header("Open a share first")
            return
        target = engines.picker_target(self.picker_cwd, self._picker_highlighted())
        if not os.path.isdir(target):
            self._picker_update_header("Not a folder")
            return
        stored = engines.store_path_for(target, engines.find_usb_volumes(
            self.settings["usb_media_root"]))
        before = len(self.picker_queue)
        engines.queue_add(self.picker_queue, stored)
        self._refresh_queued()
        if len(self.picker_queue) == before:
            self._picker_update_header("Already queued")
        else:
            self._picker_update_header("Added  %s" % stored)

    def _picker_remove(self, index):
        if 0 <= index < len(self.picker_queue):
            self.picker_queue.pop(index)
            self._refresh_queued()
            self._picker_update_header()

    def _picker_set_dest(self):
        if self.picker_roots_view:
            self._picker_update_header("Open a share first")
            return
        if not self.picker_server_ok:
            self._picker_update_header("Server not mounted — tap Mount first")
            return
        target = engines.picker_target(self.picker_cwd, self._picker_highlighted())
        if not os.path.isdir(target):
            self._picker_update_header("Not a folder")
            return
        sub = engines.dest_subfolder_for(target, self.settings.get("server_mount"),
                                         extra_roots=self._share_points())
        if sub is None:
            self._picker_update_header("Must be under the server or a mounted share")
            return
        self.picker_dest = sub
        self.picker_dest_explicit = True
        self._refresh_queued()
        self._picker_update_header("Dest set  %s" % sub)

    def _show_new_folder(self):
        if not self.picker_server_ok:
            self._picker_update_header("Server not mounted — tap Mount first")
            return
        m = self.picker_machine
        default = (m or {}).get("id") or "new-folder"
        self.nf_var.set(default)
        # Sit just under the picker header so Squeekboard at the bottom
        # of the 480x320 screen does not cover the name field.
        self.nf_frame.place(x=16, y=36, relwidth=1, width=-32, height=118)
        self.nf_frame.lift()
        self.nf_entry.focus_set()
        self.nf_entry.select_range(0, "end")

    def _hide_new_folder(self):
        try:
            self.nf_frame.place_forget()
        except Exception:  # noqa: BLE001  may be called before widgets exist
            pass
        self._hide_osk()

    def _picker_create_folder(self):
        name = self.nf_var.get()
        server = self.settings.get("server_mount")
        shares = self._share_points()
        ok, msg, path = engines.dest_create_folder(server, self.picker_cwd, name,
                                                   extra_roots=shares)
        if not ok:
            self._picker_update_header(msg)
            return
        self.picker_cwd = path
        sub = engines.dest_subfolder_for(path, server, extra_roots=shares)
        if sub is not None:
            self.picker_dest = sub
            self.picker_dest_explicit = True
        self._hide_new_folder()
        self._picker_refresh_list()
        self._refresh_queued()
        self._picker_update_header("Created  %s" % (sub or name))

    def _picker_save(self):
        m = self.picker_machine
        if not m:
            return
        usb = m.get("transport") == "usb"
        if usb and not self.picker_queue:
            self._picker_update_header("Add at least one folder")
            return
        if (self.picker_mode == "dest"
                and not self.picker_dest_explicit
                and not self.picker_roots_view
                and self.picker_server_ok
                and self.picker_cwd):
            sub = engines.dest_subfolder_for(
                self.picker_cwd, self.settings.get("server_mount"),
                extra_roots=self._share_points())
            if sub is not None:
                self.picker_dest = sub
        if not self.picker_dest:
            self._picker_update_header("Set a destination folder")
            return
        entries = self.picker_queue if usb else None
        try:
            engines.commit_machine_sources(self.cfg, self.config_path, m, entries,
                                           server_subfolder=self.picker_dest)
        except OSError as exc:
            self._picker_update_header("Save failed: %s" % exc)
            return
        mid = m["id"]
        if mid in self.tile_buttons:
            self._draw_tile(mid)
        self.restyle_tiles()
        self.close_picker()
        self._refresh_server_light()
        self._refresh_dest_label()
        self.restyle_tiles()
        self.update_info()
        self.draw_execute()

    def _picker_cancel(self):
        self.close_picker()
        self.update_info()

    # ---- state / drawing --------------------------------------------------
    def select(self, m):
        if self.state == "running":
            return
        if self.state in ("done", "failed"):
            self.state = "idle"
        self.selected = m
        self.progress = Progress()
        self.restyle_tiles()
        self._refresh_dest_label()
        self.update_info()
        self.draw_execute()
        # USB opens in Source; serial opens in Dest so a destination can still be set.
        self.open_picker(m)

    def update_info(self, override=None):
        if override is not None:
            self.info_var.set(override)
            return
        m = self.selected
        if not m:
            self.info_var.set("Tap a machine tile, then Execute. Make sure the right USB stick is in.")
            return
        last = engines.last_ok_time(self.log_entries, m["id"]) or "never"
        tr = "USB file copy" if m["transport"] == "usb" else "RS-232 serial capture"
        dest = engines.format_dest_label(m, self.settings, self.saved_mounts)
        self.info_var.set("%s  |  %s\n%s  \u00b7  Last: %s" % (
            m["name"], tr, dest, last))

    def draw_execute(self):
        c = self.exec_canvas
        c.delete("all")
        w = max(c.winfo_width(), 10)
        h = max(c.winfo_height(), 10)
        x1, y1, x2, y2 = 1, 1, w - 2, h - 2
        r = CORNER_R
        sub = ""
        if self.state == "running":
            pct = self.progress.percent
            if pct is None:
                fill_w = (x2 - x1) if self.progress.phase == "receiving" else 0
                label = "Receiving" if fill_w else "Waiting for machine\u2026"
                sub = self.progress.message
            else:
                fill_w = int((x2 - x1) * pct / 100.0)
                label = "%d%%" % pct
                p = self.progress
                sub = "%d/%d files  %s" % (p.files_done, p.files_total, human_bytes(p.bytes_done))
            if self.cancel_event.is_set():
                label = "Stopping\u2026"
            draw_rounded_rect(c, x1, y1, x2, y2, r, fill=RED_TRACK, outline=RED_TRACK)
            if fill_w:
                draw_rounded_rect(c, x1, y1, x1 + fill_w, y2, r, fill=RED, outline=RED)
            fg = TEXT if fill_w < (x2 - x1) * 0.5 else "white"
        elif self.state == "done":
            draw_rounded_rect(c, x1, y1, x2, y2, r, fill=GREEN, outline=GREEN)
            label, fg = self.done_label, "white"
        elif self.state == "failed":
            draw_rounded_rect(c, x1, y1, x2, y2, r, fill="#7A1F1F", outline="#7A1F1F")
            label, sub, fg = "FAILED", "see message above", "white"
        elif self.selected:
            draw_rounded_rect(c, x1, y1, x2, y2, r, fill=RED, outline=RED)
            label, fg = "EXECUTE", "white"
        else:
            draw_rounded_rect(c, x1, y1, x2, y2, r, fill=GRAY, outline=GRAY)
            label, fg = "EXECUTE", "white"
        if sub:
            c.create_text(w // 2, h // 2 - 9, text=label, fill=fg, font=(FONT, 14, "bold"))
            c.create_text(w // 2, h // 2 + 12, text=sub, fill=fg, font=(FONT, 9))
        else:
            c.create_text(w // 2, h // 2, text=label, fill=fg, font=(FONT, 14 if len(label) < 20 else 11, "bold"),
                          width=w - 8)

    # ---- actions ----------------------------------------------------------
    done_label = ""

    def on_execute(self):
        if self.state != "idle" or not self.selected:
            return
        m = self.selected
        self.state = "running"
        self.cancel_event.clear()
        self.progress = Progress("checking", message="Checking\u2026")
        self.restyle_tiles()
        self.cancel_btn.config(text="Stop" if m["transport"] == "serial" else "Cancel")
        self.update_info("%s: checking USB / server\u2026" % m["name"])
        self.draw_execute()
        self.worker = threading.Thread(target=self._work, args=(m,), daemon=True)
        self.worker.start()

    def _work(self, m):
        res = engines.run_job(m, self.settings, lambda p: self.msg_q.put(("progress", p)),
                              self.cancel_event)
        self.msg_q.put(("done", (m, res)))

    def on_cancel(self):
        if self.state == "running":
            self.cancel_event.set()
            self.draw_execute()
            return
        self.state = "idle"
        self.selected = None
        self.progress = Progress()
        self.cancel_btn.config(text="Cancel")
        self.restyle_tiles()
        self.update_info()
        self.draw_execute()

    def poll(self):
        if self._closing:
            return
        try:
            while True:
                kind, payload = self.msg_q.get_nowait()
                if kind == "progress":
                    self.progress = payload
                    if self.state == "running":
                        self.draw_execute()
                elif kind == "done":
                    self.finish(*payload)
                elif kind == "status":
                    mounts = payload.pop("mounts", None)
                    self.status = payload
                    self.update_lights()
                    if mounts is not None and mounts != self.mount_status:
                        self.mount_status = mounts
                        self.restyle_tiles()
                        self.draw_mount()
                        self._refresh_shares_bar()
                elif kind == "mounted":
                    self._finish_mount(payload)
                elif kind == "net_scan":
                    self._finish_net_scan(*payload)
                elif kind == "net_mounted":
                    self._finish_net_mount(*payload)
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def finish(self, m, res):
        self.cancel_btn.config(text="Cancel")
        if not res.preflight_failed:
            entry = engines.make_log_entry(m, res)
            try:
                self.log_entries = engines.append_log(self.settings["log_file"], entry,
                                                      self.settings["max_log_entries"])
            except OSError as exc:
                logging.warning("could not write log: %s", exc)
        if res.ok:
            self.state, self.done_label = "done", res.done_label
        else:
            self.state = "failed"
        self.restyle_tiles()
        self.update_info("%s: %s" % (m["name"], res.message))
        self.draw_execute()

    # ---- log view ---------------------------------------------------------
    def show_log(self):
        self.log_entries = engines.read_log(self.settings["log_file"])
        self.log_list.delete(0, "end")
        shown = list(reversed(self.log_entries))[: int(self.settings["max_log_entries"])]
        if not shown:
            self.log_list.insert("end", "No runs yet.")
        for e in shown:
            self.log_list.insert("end", "%s   %s   %s" % (
                "OK    " if e.get("ok") else "FAILED", e.get("time", "?"), e.get("machine", "?")))
            self.log_list.insert("end", "      %d files, %s" % (e.get("files", 0),
                                                                 human_bytes(e.get("bytes", 0))))
        self.log_frame.place(x=0, y=0, relwidth=1, relheight=1)
        self.log_frame.lift()

    def hide_log(self):
        self.log_frame.place_forget()
        self.update_info()

    # ---- browse network ---------------------------------------------------
    def _build_net(self):
        f = self.net_frame = tk.Frame(self.root, bg=MINT)
        top = tk.Frame(f, bg=SLATE_DARK, height=36)
        top.pack(side="top", fill="x")
        top.pack_propagate(False)
        tk.Label(top, text="BROWSE NETWORK", bg=SLATE_DARK, fg="white",
                 font=(FONT, 11, "bold")).pack(side="left", padx=8)
        RoundButton(top, "Back", self.hide_net, bg=SLATE, font_size=10, width=58, height=28,
                    parent_bg=SLATE_DARK).pack(side="right", padx=4, pady=4)
        self.net_status = tk.Label(top, text="", bg=SLATE_DARK, fg=TEAL_HI, font=(FONT, 8),
                                   anchor="e")
        self.net_status.pack(side="right", fill="x", expand=True, padx=4)
        # cred_frame covers this header while the login dialog is open, so mount
        # failures are also shown on a wrapped dismissible banner below it.
        self.net_top = top
        self.net_err = tk.Frame(f, bg=SLATE_DARK)
        self.net_err_label = tk.Label(
            self.net_err, text="", bg=SLATE_DARK, fg=ERR_AMBER,
            font=(FONT, 9, "bold"), wraplength=420, justify="left", anchor="w")
        self.net_err_label.pack(side="left", fill="both", expand=True, padx=8, pady=4)
        tk.Button(self.net_err, text="\u2715", command=self._hide_net_error_banner,
                  bg=SLATE, fg="white", bd=0, font=(FONT, 11, "bold"),
                  padx=8).pack(side="right", fill="y", padx=4, pady=4)

        bar = tk.Frame(f, bg=MINT, height=52)
        bar.pack(side="bottom", fill="x", padx=3, pady=4)
        bar.pack_propagate(False)
        for text, cmd, fill, size in (
                ("\u25b2", lambda: self.net_list.yview_scroll(-4, "units"), SLATE, 12),
                ("\u25bc", lambda: self.net_list.yview_scroll(4, "units"), SLATE, 12),
                ("Scan", self._net_scan, TEAL, 10),
                ("Mount", self._net_mount, TEAL, 10),
                ("Manual", self._net_manual, SLATE, 9),
                ("Remove", self._net_remove, SLATE, 9)):
            RoundButton(bar, text, cmd, bg=fill, font_size=size, width=30, height=40).pack(
                side="left", expand=True, fill="both", padx=2)

        self.net_list = tk.Listbox(f, bg="white", fg=TEXT, bd=0, highlightthickness=0,
                                   font=(FONT, 10), activestyle="none",
                                   selectbackground=TEAL_HI, selectforeground=TEXT)
        self.net_list.pack(side="top", fill="both", expand=True, padx=6, pady=4)
        self.net_list.bind("<Double-Button-1>", lambda e: self._net_mount())
        self._build_net_dialog()

    def _build_net_dialog(self):
        d = self.cred_frame = tk.Frame(self.net_frame, bg=SLATE_DARK)
        # Pinned above the keyboard. Scroll arrows live in this top header so
        # they stay tappable when wvkbd (-L 140) covers y>=180, even if dropping
        # fullscreen reveals a title bar that eats a few more pixels.
        # cred_frame covers header net_status, so validation errors stay here.
        head = tk.Frame(d, bg=SLATE_DARK, height=44)
        head.pack(side="top", fill="x")
        head.pack_propagate(False)
        self.cred_down_btn = RoundButton(
            head, "\u25bc", lambda: self.cred_canvas.yview_scroll(3, "units"),
            bg=SLATE, font_size=14, width=48, height=40,
            parent_bg=SLATE_DARK)
        self.cred_down_btn.pack(side="right", padx=(2, 4), pady=2)
        self.cred_up_btn = RoundButton(
            head, "\u25b2", lambda: self.cred_canvas.yview_scroll(-3, "units"),
            bg=SLATE, font_size=14, width=48, height=40,
            parent_bg=SLATE_DARK)
        self.cred_up_btn.pack(side="right", padx=(2, 2), pady=2)
        self.cred_err = tk.Label(
            head, text="", bg=SLATE_DARK, fg=ERR_RED, font=(FONT, 8, "bold"),
            wraplength=360, justify="left", anchor="w")
        self.cred_err.pack(side="left", fill="both", expand=True, padx=8, pady=2)

        body = tk.Frame(d, bg=SLATE_DARK)
        body.pack(side="top", fill="both", expand=True)

        rail = tk.Frame(body, bg=SLATE_DARK, width=32)
        rail.pack(side="right", fill="y")
        rail.pack_propagate(False)

        self.cred_canvas = tk.Canvas(body, bg=SLATE_DARK, highlightthickness=0, bd=0)
        self.cred_canvas.pack(side="left", fill="both", expand=True)
        try:
            self.cred_scroll = tk.Scrollbar(
                rail, orient="vertical", width=26, command=self.cred_canvas.yview,
                bg=SLATE, troughcolor=SLATE_DARK, activebackground=TEAL,
                highlightthickness=0, bd=0)
        except tk.TclError:
            self.cred_scroll = tk.Scrollbar(
                rail, orient="vertical", width=26, command=self.cred_canvas.yview)
        self.cred_scroll.pack(side="top", fill="y", expand=True, padx=5, pady=2)
        self.cred_canvas.configure(yscrollcommand=self.cred_scroll.set)

        inner = self.cred_inner = tk.Frame(self.cred_canvas, bg=SLATE_DARK)
        self.cred_win = self.cred_canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", self._cred_sync_scroll)
        self.cred_canvas.bind("<Configure>", self._cred_sync_width)
        # Drag/wheel on canvas + labels only — never on Entry/Checkbutton/RoundButton
        # so Mount/Back taps are not swallowed by the scroll bindings.
        self._cred_bind_pointer_scroll(self.cred_canvas, drag=True)
        self._cred_bind_pointer_scroll(inner, drag=True)
        bind_entry_dialog_keys(inner, self._net_dialog_ok, self._net_dialog_close)

        self.cred_title = tk.Label(inner, text="", bg=SLATE_DARK, fg="white",
                                   font=(FONT, 10, "bold"), anchor="w")
        self.cred_title.grid(row=0, column=0, columnspan=2, sticky="ew", padx=8, pady=(4, 2))
        self._cred_bind_pointer_scroll(self.cred_title, drag=True)
        inner.columnconfigure(1, weight=1)
        self.cred_share_var = tk.StringVar()
        self.cred_name_var = tk.StringVar()
        self.cred_user_var = tk.StringVar()
        self.cred_pass_var = tk.StringVar()
        self.cred_rows = {}

        def row(r, label, var, show=None):
            lab = tk.Label(inner, text=label, bg=SLATE_DARK, fg=TEAL_HI, font=(FONT, 9))
            ent = tk.Entry(inner, textvariable=var, font=(FONT, 11), bg="white", fg=TEXT,
                           relief="flat", show=show)
            lab.grid(row=r, column=0, sticky="w", padx=(8, 4), pady=2)
            ent.grid(row=r, column=1, sticky="ew", padx=(0, 8), pady=2, ipady=2)
            bind_entry_dialog_keys(ent, self._net_dialog_ok, self._net_dialog_close)
            ent.bind("<FocusIn>", lambda e, w=ent: self._cred_scroll_into_view(w))
            self._cred_bind_pointer_scroll(lab, drag=True)
            self._cred_bind_pointer_scroll(ent, drag=False)
            try:
                var.trace_add("write", lambda *_a: self._cred_clear_error())
            except Exception:  # noqa: BLE001
                pass
            self.cred_rows[label] = (lab, ent, r)
            return ent

        self.cred_share_entry = row(1, "Share", self.cred_share_var)
        self.cred_name_entry = row(2, "Share name", self.cred_name_var)
        self.cred_user_entry = row(3, "Username", self.cred_user_var)
        self.cred_pass_entry = row(4, "Password", self.cred_pass_var, show="*")
        btns = tk.Frame(inner, bg=SLATE_DARK)
        btns.grid(row=5, column=0, columnspan=2, sticky="ew", padx=8, pady=(4, 4))
        self.cred_mount_btn = RoundButton(
            btns, "Mount", self._net_dialog_ok, bg=TEAL, font_size=11, width=100,
            height=36, parent_bg=SLATE_DARK)
        self.cred_mount_btn.pack(side="left", expand=True, fill="x", padx=(0, 4))
        self.cred_back_btn = RoundButton(
            btns, "Back", self._net_dialog_close, bg=SLATE, font_size=11, width=100,
            height=36, parent_bg=SLATE_DARK)
        self.cred_back_btn.pack(side="left", expand=True, fill="x", padx=(4, 0))

    def _cred_sync_scroll(self, _e=None):
        self.cred_canvas.configure(scrollregion=self.cred_canvas.bbox("all") or (0, 0, 0, 0))

    def _cred_sync_width(self, event):
        self.cred_canvas.itemconfigure(self.cred_win, width=event.width)
        self._cred_sync_scroll()

    def _cred_scroll_into_view(self, widget):
        try:
            scroll_widget_into_view(self.cred_canvas, self.cred_inner, widget)
        except Exception:  # noqa: BLE001
            pass

    def _cred_wheel(self, event):
        if getattr(event, "num", None) == 4 or getattr(event, "delta", 0) > 0:
            self.cred_canvas.yview_scroll(-2, "units")
        else:
            self.cred_canvas.yview_scroll(2, "units")
        return "break"

    def _cred_drag_start(self, event):
        self._cred_drag = (event.y_root, self.cred_canvas.canvasy(0))

    def _cred_drag_move(self, event):
        start = getattr(self, "_cred_drag", None)
        if not start:
            return
        start_root, start_top = start
        dy = event.y_root - start_root
        inner_h = max(int(self.cred_inner.winfo_height()), 1)
        self.cred_canvas.yview_moveto(max(0.0, float(start_top - dy) / inner_h))

    def _cred_bind_pointer_scroll(self, widget, drag=False):
        widget.bind("<Button-4>", self._cred_wheel)
        widget.bind("<Button-5>", self._cred_wheel)
        widget.bind("<MouseWheel>", self._cred_wheel)
        if drag:
            widget.bind("<ButtonPress-1>", self._cred_drag_start)
            widget.bind("<B1-Motion>", self._cred_drag_move)

    def _cred_clear_error(self, *_a):
        err = getattr(self, "cred_err", None)
        if err is None:
            return
        try:
            if err.cget("text"):
                err.config(text="")
        except tk.TclError:
            pass

    def _net_show_dialog_error(self, text):
        """Surface a validation error inside cred_frame (covers header net_status)."""
        shown = text or ""
        if getattr(self, "cred_err", None) is not None:
            try:
                self.cred_err.config(text=shown)
            except tk.TclError:
                pass
        self._net_set_status(shown, error=True)

    def _show_net_error_banner(self, text):
        self.net_err_label.config(text=text or "")
        try:
            if not self.net_err.winfo_ismapped():
                self.net_err.pack(side="top", fill="x", after=self.net_top)
        except tk.TclError:
            try:
                self.net_err.pack(side="top", fill="x")
            except tk.TclError:
                pass

    def _hide_net_error_banner(self):
        try:
            self.net_err.pack_forget()
        except tk.TclError:
            pass

    def _cred_show_row(self, label, visible):
        lab, ent, r = self.cred_rows[label]
        if visible:
            lab.grid(row=r, column=0, sticky="w", padx=(8, 4), pady=2)
            ent.grid(row=r, column=1, sticky="ew", padx=(0, 8), pady=2, ipady=2)
        else:
            lab.grid_remove()
            ent.grid_remove()
        try:
            self._cred_sync_scroll()
        except Exception:  # noqa: BLE001
            pass

    def _net_open_dialog(self, mode, info=None):
        """mode: "found" (share picked from scan), "host" (host only: ask share name),
        "manual" (type any //ip/share or ip:/path)."""
        self.net_dialog = {"mode": mode, "info": info}
        for v in (self.cred_share_var, self.cred_name_var, self.cred_user_var, self.cred_pass_var):
            v.set("")
        self._cred_show_row("Share", mode == "manual")
        self._cred_show_row("Share name", mode == "host")
        self._cred_clear_error()
        if mode == "manual":
            self.cred_title.config(text="Mount any share: //ip/share or ip:/path")
        else:
            self.cred_title.config(text="Mount  %s" % (info or {}).get("share", ""))
        # Compact overlay at the very top so fields and scroll arrows stay
        # above wvkbd (and any title bar that appears when fullscreen drops).
        self.cred_frame.place(x=0, y=2, relwidth=1, height=OSK_SAFE_DIALOG_H)
        self.cred_frame.lift()
        try:
            self.cred_canvas.yview_moveto(0)
            self._cred_sync_scroll()
        except Exception:  # noqa: BLE001
            pass
        first = self.cred_share_entry if mode == "manual" else (
            self.cred_name_entry if mode == "host" else self.cred_user_entry)
        first.focus_set()
        try:
            self.cred_frame.after(0, lambda w=first: self._cred_scroll_into_view(w))
        except Exception:  # noqa: BLE001
            pass

    def _net_dialog_close(self):
        self.cred_frame.place_forget()
        self._hide_osk()

    def _net_dialog_ok(self, _e=None):
        mode, info = self.net_dialog["mode"], self.net_dialog["info"]
        if mode == "manual":
            info = engines.parse_manual_share(self.cred_share_var.get())
            if info is None:
                self._net_show_dialog_error("Enter //ip/share or ip:/path")
                return
            if info.get("needs_auth"):
                self._net_show_dialog_error("Add the share: //ip/ShareName")
                return
        guest = False  # always authenticate with the entered username/password
        user = self.cred_user_var.get().strip()
        if info.get("type") == "smb" and not user:
            self._net_show_dialog_error("Enter a username")
            return
        try:
            entry = engines.make_mount_entry(
                info, share_name=self.cred_name_var.get(), username=user,
                password=self.cred_pass_var.get(), guest=guest)
        except (ValueError, OSError) as exc:
            self._net_show_dialog_error(str(exc))
            return
        self._cred_clear_error()
        self._net_dialog_close()
        self._net_start_mount(entry, is_new=True)

    def show_net(self):
        self.net_frame.place(x=0, y=0, relwidth=1, relheight=1)
        self.net_frame.lift()
        self._net_dialog_close()
        self._net_refresh_list()
        self._net_set_status("%d saved" % len(self.saved_mounts))

    def hide_net(self):
        self._net_dialog_close()
        self.net_frame.place_forget()
        if self.picker_machine is not None and self.picker_roots_view:
            self._picker_show_roots()
        self.update_info()

    def _net_set_status(self, text, error=False):
        shown = text if len(text) <= 58 else text[:57] + "\u2026"
        self.net_status.config(text=shown, fg=(ERR_AMBER if error else TEAL_HI))

    def _net_refresh_list(self):
        self.net_rows = []
        self.net_list.delete(0, "end")
        saved_shares = set()
        for e in self.saved_mounts:
            saved_shares.add(e.get("share"))
            mounted = engines.is_share_mounted(e)
            self.net_rows.append(("saved", e))
            self.net_list.insert("end", "%s  %s" % ("\u25cf Mounted" if mounted else "\u25cb Saved",
                                                    e.get("name") or e.get("share")))
        for info in self.net_found:
            if info.get("share") in saved_shares:
                continue
            if info.get("type") == "nfs":
                label = "[NFS] %s" % info["share"]
            elif info.get("needs_auth"):
                label = "[SMB Host] %s (login)" % info["share"]
            else:
                label = "[SMB] %s" % info["share"]
            self.net_rows.append(("found", info))
            self.net_list.insert("end", label)
        if not self.net_rows:
            self.net_list.insert("end", "Nothing saved yet \u2014 tap Scan or Manual")

    def _net_selected(self):
        sel = self.net_list.curselection()
        if not sel or sel[0] >= len(self.net_rows):
            return None
        return self.net_rows[sel[0]]

    def _net_scan(self):
        if self.net_busy:
            return
        self.net_busy = True
        self._net_set_status("Scanning\u2026")
        threading.Thread(target=self._net_scan_work, daemon=True).start()

    def _net_scan_work(self):
        try:
            shares, err = engines.scan_network_shares()
        except Exception as exc:  # noqa: BLE001
            shares, err = [], "Scan failed: %s" % exc
        self.msg_q.put(("net_scan", (shares, err)))

    def _finish_net_scan(self, shares, err):
        self.net_busy = False
        self.net_found = shares
        self._net_refresh_list()
        if err:
            self._net_set_status(err)
        elif shares:
            self._net_set_status("Found %d share(s)" % len(shares))
        else:
            self._net_set_status("No shares found")

    def _net_mount(self):
        if self.net_busy:
            return
        row = self._net_selected()
        if row is None:
            self._net_set_status("Select a share first")
            return
        kind, item = row
        if kind == "saved":
            self._net_start_mount(item, is_new=False)
        elif item.get("type") == "nfs":
            try:
                entry = engines.make_mount_entry(item)
            except (ValueError, OSError) as exc:
                self._net_set_status(str(exc))
                return
            self._net_start_mount(entry, is_new=True)
        else:
            self._net_open_dialog("host" if item.get("needs_auth") else "found", item)

    def _net_manual(self):
        if not self.net_busy:
            self._net_open_dialog("manual")

    def _net_start_mount(self, entry, is_new):
        self.net_busy = True
        self._hide_net_error_banner()
        self._net_set_status("Mounting\u2026")
        threading.Thread(target=self._net_mount_work, args=(entry, is_new), daemon=True).start()

    def _net_mount_work(self, entry, is_new):
        try:
            ok, msg = engines.mount_share(entry)
        except Exception as exc:  # noqa: BLE001
            ok, msg = False, str(exc)
        self.msg_q.put(("net_mounted", (entry, ok, msg, is_new)))

    def _finish_net_mount(self, entry, ok, msg, is_new):
        self.net_busy = False
        name = entry.get("name") or entry.get("share")
        if ok and is_new:
            self.saved_mounts = engines.add_mount(self.saved_mounts, entry)
            try:
                engines.save_mounts(self.mounts_path, self.saved_mounts)
            except OSError as exc:
                msg = "Mounted, but could not save: %s" % exc
        self.mount_status[engines.mount_entry_id(entry)] = bool(ok)
        self._net_refresh_list()
        if ok:
            self._hide_net_error_banner()
            self._net_set_status("Mounted: %s" % name)
            # If a machine's folder picker is already open, jump straight into
            # the new share so its subdirectories appear without tapping Back
            # then Shares. A Network open from the top-level Net button
            # (picker_machine is None) stays on the Network screen.
            self._picker_open_mounted_share(entry)
        else:
            detail = (msg or "mount failed").strip()
            shown = detail if detail.lower().startswith("mount failed") else (
                "Mount failed: %s" % detail)
            self._net_set_status(shown, error=True)
            self._show_net_error_banner(shown)
        self.restyle_tiles()
        self.draw_mount()
        self._refresh_server_light()

    def _picker_open_mounted_share(self, entry):
        """Close Browse Network and browse entry's mount point when the picker is open."""
        if getattr(self, "picker_machine", None) is None:
            return
        mp = (entry or {}).get("mount_point")
        if not mp:
            return
        self._net_dialog_close()
        try:
            self.net_frame.place_forget()
        except Exception:  # noqa: BLE001  widget may be a test stub
            pass
        self._picker_enter_path(mp)
        try:
            self.update_info()
        except Exception:  # noqa: BLE001
            pass

    def _net_remove(self):
        row = self._net_selected()
        if row is None or row[0] != "saved":
            self._net_set_status("Select a saved mount to remove")
            return
        entry = row[1]
        self.saved_mounts, removed = engines.remove_mount(self.saved_mounts,
                                                          engines.mount_entry_id(entry))
        try:
            engines.save_mounts(self.mounts_path, self.saved_mounts)
        except OSError as exc:
            self._net_set_status("Could not save: %s" % exc)
            return
        engines.remove_credentials_file(removed)
        self.mount_status.pop(engines.mount_entry_id(entry), None)
        self._net_refresh_list()
        self._net_set_status("Removed %s" % (entry.get("name") or entry.get("share")))
        self.draw_mount()
        self._refresh_server_light()

    # ---- status lights ----------------------------------------------------
    def _poll_mount_status(self):
        mounts = {}
        for mid, _name, mc in engines.iter_mount_targets(self.cfg, list(self.saved_mounts)):
            mounts[mid] = engines.is_share_mounted(mc)
        return mounts

    def _all_shares_mounted(self):
        targets = list(engines.iter_mount_targets(self.cfg, self.saved_mounts))
        if not targets:
            return False
        for mid, _name, mc in targets:
            if mid in self.mount_status:
                if not self.mount_status[mid]:
                    return False
            elif not engines.is_share_mounted(mc):
                return False
        return True

    def _start_status_thread(self):
        def loop():
            while not self._closing:
                try:
                    usb = bool(engines.find_usb_volumes(self.settings["usb_media_root"]))
                    srv, _ = engines.server_status(self.settings,
                                                   extra_roots=self._share_points(),
                                                   ismount=self._share_ismount())
                    mounts = self._poll_mount_status()
                    self.msg_q.put(("status", {"usb": usb, "server": srv, "mounts": mounts}))
                except Exception:  # noqa: BLE001
                    pass
                for _ in range(30):
                    if self._closing:
                        return
                    threading.Event().wait(0.1)
        threading.Thread(target=loop, daemon=True).start()

    def update_lights(self):
        ok_c, bad_c = "#6FE39A", "#E86A6A"
        self.usb_lbl.config(text="\u25cf Ready" if self.status["usb"] else "\u25cf None",
                            fg=ok_c if self.status["usb"] else bad_c)
        self.server_lbl.config(text="\u25cf Online" if self.status["server"] else "\u25cf Offline",
                               fg=ok_c if self.status["server"] else bad_c)

    def draw_mount(self):
        c = self.mount_canvas
        c.delete("all")
        w = max(c.winfo_width(), 10)
        h = max(c.winfo_height(), 10)
        x1, y1, x2, y2 = 1, 1, w - 2, h - 2
        if self.mounting:
            fill, label, face = TEAL_SEL, "Mounting\u2026", 9
        elif self._all_shares_mounted():
            fill, label, face = GREEN, "Mount \u25cf", 10
        else:
            fill, label, face = SLATE, "Mount", 11
        draw_rounded_rect(c, x1, y1, x2, y2, CORNER_R, fill=fill, outline=fill)
        c.create_text(w // 2, h // 2, text=label, fill="white",
                      font=(FONT, face, "bold"), width=w - 6)

    def on_mount(self):
        if self.mounting or self.state == "running":
            return
        if not list(engines.iter_mount_targets(self.cfg, self.saved_mounts)):
            self.update_info("No mounts configured \u2014 tap Net to add one")
            self.draw_mount()
            return
        self.mounting = True
        self.draw_mount()
        self.update_info("Mounting shares\u2026")
        threading.Thread(target=self._mount_work, daemon=True).start()

    def _mount_work(self):
        try:
            results = engines.mount_all_shares(self.cfg, extra_mounts=list(self.saved_mounts))
        except Exception as exc:  # noqa: BLE001
            results = [{"id": "?", "name": "Mount", "mount_point": "",
                        "mounted": False, "ok": False, "message": str(exc)}]
        self.msg_q.put(("mounted", results))

    def _finish_mount(self, results):
        self.mounting = False
        self.mount_status = {r["id"]: bool(r.get("ok")) for r in results}
        try:
            srv, _ = engines.server_status(self.settings,
                                           extra_roots=self._share_points(),
                                           ismount=self._share_ismount())
            self.status["server"] = srv
        except Exception:  # noqa: BLE001
            pass
        self.update_info(engines.mount_summary(results))
        self.update_lights()
        self._refresh_shares_bar()
        self.restyle_tiles()
        self.draw_mount()
        # If the dest picker is open, retry starting at server_mount now that it may be up.
        if self.picker_machine is not None and self.picker_mode == "dest":
            self._picker_set_mode("dest")

    # ---- shutdown ---------------------------------------------------------
    def quit_app(self, *_a):
        if self._closing:
            return
        self._closing = True
        self.cancel_event.set()
        self._hide_osk()
        shutdown_osk()
        if self.rotator:
            self.rotator.restore()
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def main(argv=None):
    ap = argparse.ArgumentParser(description="Ram-Gear CNC backup station")
    ap.add_argument("--config", default=engines.DEFAULT_CONFIG)
    ap.add_argument("--windowed", action="store_true", help="don't go full-screen (dev)")
    ap.add_argument("--no-rotate", action="store_true", help="skip wlr-randr display rotation")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = engines.load_config(args.config)
    rotator = None
    if not args.no_rotate:
        rotator = DisplayRotator(cfg["settings"])
        rotator.register_atexit()
        rotator.launch()
    root = tk.Tk()
    app = BackupApp(root, cfg, rotator, windowed=args.windowed, config_path=args.config)

    def on_signal(_sig, _frm):
        # Restore the display straight away, then stop the Tk loop.
        if rotator:
            rotator.restore()
        root.after(0, app.quit_app)
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    try:
        root.mainloop()
    finally:
        if rotator:
            rotator.restore()
    return 0


if __name__ == "__main__":
    sys.exit(main())
