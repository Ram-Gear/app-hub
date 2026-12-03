#!/usr/bin/env python3
"""Ram-Gear CNC backup station: full-screen tkinter app for the Haldzemo 3.5"
SPI touchscreen (480x320 landscape) on a Raspberry Pi 5.

Run:  python3 backup_station.py [--config machines.json] [--windowed]
"""
import argparse
import logging
import queue
import signal
import sys
import threading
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
RED_TRACK = "#F0CFCF"
GREEN = "#2E8B57"
GRAY = "#B8C4C8"
TEXT = "#1D2B33"

W, H = 480, 320
FONT = "DejaVu Sans"


class BackupApp:
    def __init__(self, root, cfg, rotator=None, windowed=False):
        self.root = root
        self.cfg = cfg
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

        root.title("RAM-GEAR BACKUP")
        root.configure(bg=MINT)
        if windowed:
            root.geometry("%dx%d" % (W, H))
        else:
            root.geometry("%dx%d+0+0" % (W, H))
            root.attributes("-fullscreen", True)
        root.protocol("WM_DELETE_WINDOW", self.quit_app)
        self._build_header()
        self._build_bottom()      # packed before tiles so they never get squeezed out
        self._build_info()
        self._build_tiles()
        self._build_log_view()
        self._start_status_thread()
        self.draw_execute()
        self.update_info()
        root.after(100, self.poll)

    # ---- layout -----------------------------------------------------------
    def _build_header(self):
        h = tk.Frame(self.root, bg=SLATE_DARK, height=34)
        h.pack(side="top", fill="x")
        h.pack_propagate(False)
        tk.Label(h, text="RAM-GEAR BACKUP", bg=SLATE_DARK, fg="white",
                 font=(FONT, 12, "bold")).pack(side="left", padx=8)
        tk.Button(h, text="Exit", command=self.quit_app, bg=SLATE, fg="white",
                  activebackground=TEAL, activeforeground="white", bd=0,
                  font=(FONT, 10, "bold"), padx=10).pack(side="right", fill="y", padx=2, pady=2)
        self.server_lbl = tk.Label(h, text="\u25cf Offline", bg=SLATE_DARK, fg="#E86A6A",
                                   font=(FONT, 10, "bold"))
        self.server_lbl.pack(side="right", padx=6)
        tk.Label(h, text="Server", bg=SLATE_DARK, fg=TEAL_HI, font=(FONT, 8)).pack(side="right")
        self.usb_lbl = tk.Label(h, text="\u25cf None", bg=SLATE_DARK, fg="#E86A6A",
                                font=(FONT, 10, "bold"))
        self.usb_lbl.pack(side="right", padx=6)
        tk.Label(h, text="USB", bg=SLATE_DARK, fg=TEAL_HI, font=(FONT, 8)).pack(side="right")

    def _build_bottom(self):
        b = tk.Frame(self.root, bg=MINT, height=62)
        b.pack(side="bottom", fill="x", padx=6, pady=(2, 6))
        b.grid_propagate(False)
        b.columnconfigure(1, weight=1)
        b.rowconfigure(0, weight=1)
        self.cancel_btn = tk.Button(b, text="Cancel", command=self.on_cancel, bg=SLATE, fg="white",
                                    activebackground=SLATE_DARK, activeforeground="white", bd=0,
                                    font=(FONT, 12, "bold"), width=7)
        self.cancel_btn.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        self.exec_canvas = tk.Canvas(b, bg=MINT, highlightthickness=0, bd=0)
        self.exec_canvas.grid(row=0, column=1, sticky="nsew", padx=2)
        self.exec_canvas.bind("<Button-1>", lambda e: self.on_execute())
        self.exec_canvas.bind("<Configure>", lambda e: self.draw_execute())
        tk.Button(b, text="Log", command=self.show_log, bg=SLATE, fg="white",
                  activebackground=SLATE_DARK, activeforeground="white", bd=0,
                  font=(FONT, 12, "bold"), width=7).grid(row=0, column=2, sticky="nsew", padx=(4, 0))

    def _build_info(self):
        self.info_var = tk.StringVar()
        tk.Label(self.root, textvariable=self.info_var, bg=MINT, fg=TEXT, anchor="w",
                 justify="left", font=(FONT, 9), height=2).pack(side="bottom", fill="x", padx=8)

    def _build_tiles(self):
        grid = tk.Frame(self.root, bg=MINT)
        grid.pack(side="top", fill="both", expand=True, padx=6, pady=6)
        for c in range(3):
            grid.columnconfigure(c, weight=1, uniform="col")
        for r in range(2):
            grid.rowconfigure(r, weight=1, uniform="row")
        for i, m in enumerate(self.machines[:6]):
            btn = tk.Button(grid, text=self._tile_text(m), command=lambda mm=m: self.select(mm),
                            bd=0, relief="flat", wraplength=130, font=(FONT, 12, "bold"),
                            highlightthickness=3, highlightbackground=MINT, highlightcolor=MINT)
            btn.grid(row=i // 3, column=i % 3, sticky="nsew", padx=3, pady=3)
            self.tile_buttons[m["id"]] = btn
        self.restyle_tiles()

    def _tile_text(self, m):
        if m.get("configured"):
            return "%s\n%s" % (m["name"], "USB" if m["transport"] == "usb" else "RS-232")
        return "%s\nnot set up" % m["name"]

    def restyle_tiles(self):
        for m in self.machines[:6]:
            btn = self.tile_buttons[m["id"]]
            sel = self.selected is m
            if m.get("configured"):
                bg, fg = (TEAL_SEL if sel else TEAL), "white"
            else:
                bg, fg = (TEAL_SEL if sel else MUTED), MUTED_TXT
            btn.config(bg=bg, fg=fg, activebackground=TEAL_SEL, activeforeground="white",
                       highlightbackground=TEAL_HI if sel else MINT,
                       state="disabled" if self.state == "running" else "normal")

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

    # ---- state / drawing --------------------------------------------------
    def select(self, m):
        if self.state == "running":
            return
        if self.state in ("done", "failed"):
            self.state = "idle"
        self.selected = m
        self.progress = Progress()
        self.restyle_tiles()
        self.update_info()
        self.draw_execute()

    def update_info(self, override=None):
        if override is not None:
            self.info_var.set(override)
            return
        m = self.selected
        if not m:
            self.info_var.set("Tap a machine tile, then Execute.\nMake sure the right USB stick is in.")
            return
        last = engines.last_ok_time(self.log_entries, m["id"]) or "never"
        tr = "USB file copy" if m["transport"] == "usb" else "RS-232 serial capture"
        self.info_var.set("%s  |  %s\nLast backup: %s" % (m["name"], tr, last))

    def draw_execute(self):
        c = self.exec_canvas
        c.delete("all")
        w = max(c.winfo_width(), 10)
        h = max(c.winfo_height(), 10)
        sub = ""
        if self.state == "running":
            pct = self.progress.percent
            if pct is None:
                fill_w = w if self.progress.phase == "receiving" else 0
                label = "Receiving" if fill_w else "Waiting for machine\u2026"
                sub = self.progress.message
            else:
                fill_w = int(w * pct / 100.0)
                label = "%d%%" % pct
                p = self.progress
                sub = "%d/%d files  %s" % (p.files_done, p.files_total, human_bytes(p.bytes_done))
            if self.cancel_event.is_set():
                label = "Stopping\u2026"
            c.create_rectangle(0, 0, w, h, fill=RED_TRACK, outline="")
            if fill_w:
                c.create_rectangle(0, 0, fill_w, h, fill=RED, outline="")
            fg = TEXT if fill_w < w * 0.5 else "white"
        elif self.state == "done":
            c.create_rectangle(0, 0, w, h, fill=GREEN, outline="")
            label, fg = self.done_label, "white"
        elif self.state == "failed":
            c.create_rectangle(0, 0, w, h, fill="#7A1F1F", outline="")
            label, sub, fg = "FAILED", "see message above", "white"
        elif self.selected:
            c.create_rectangle(0, 0, w, h, fill=RED, outline="")
            label, fg = "EXECUTE", "white"
        else:
            c.create_rectangle(0, 0, w, h, fill=GRAY, outline="")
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
                    self.status = payload
                    self.update_lights()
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

    # ---- status lights ----------------------------------------------------
    def _start_status_thread(self):
        def loop():
            while not self._closing:
                try:
                    usb = bool(engines.find_usb_volumes(self.settings["usb_media_root"]))
                    srv, _ = engines.server_status(self.settings)
                    self.msg_q.put(("status", {"usb": usb, "server": srv}))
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

    # ---- shutdown ---------------------------------------------------------
    def quit_app(self, *_a):
        if self._closing:
            return
        self._closing = True
        self.cancel_event.set()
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
    app = BackupApp(root, cfg, rotator, windowed=args.windowed)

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
