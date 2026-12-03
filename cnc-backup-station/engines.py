"""Non-GUI logic for the Ram-Gear CNC backup station.

Everything here is importable without a display (and without pyserial), so it
can be unit tested headless. The tkinter UI lives in backup_station.py.
"""
import atexit
import datetime
import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field

log = logging.getLogger("backup_station")

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(APP_DIR, "machines.json")

DEFAULT_SETTINGS = {
    "server_mount": "/mnt/cnc-backups",
    "require_server_mount": True,
    "usb_media_root": "/media",
    "display_output": "SPI-1",
    "launch_transform": "normal",
    "exit_transform": "90",
    "log_file": "backup_log.json",
    "max_log_entries": 20,
}


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
def validate_config(cfg):
    """Return a list of human-readable problems (empty list = OK)."""
    errors = []
    if not isinstance(cfg, dict):
        return ["config root must be an object"]
    if not isinstance(cfg.get("settings"), dict):
        errors.append("missing 'settings' object")
    machines = cfg.get("machines")
    if not isinstance(machines, list) or not machines:
        errors.append("missing 'machines' list")
        return errors
    seen = set()
    for i, m in enumerate(machines):
        tag = "machines[%d]" % i
        if not isinstance(m, dict):
            errors.append(tag + " must be an object")
            continue
        for key in ("id", "name", "transport", "server_subfolder"):
            if not m.get(key):
                errors.append("%s missing '%s'" % (tag, key))
        if m.get("id") in seen:
            errors.append("%s duplicate id %r" % (tag, m.get("id")))
        seen.add(m.get("id"))
        t = m.get("transport")
        if t not in ("usb", "serial"):
            errors.append("%s transport must be 'usb' or 'serial'" % tag)
        if t == "usb":
            for key in ("required_paths", "source_dirs"):
                if not isinstance(m.get(key), list):
                    errors.append("%s '%s' must be a list" % (tag, key))
        if t == "serial" and not m.get("serial_port"):
            errors.append("%s missing 'serial_port'" % tag)
    return errors


def load_config(path=DEFAULT_CONFIG):
    """Load machines.json, fill setting defaults, resolve log path."""
    with open(path, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    problems = validate_config(cfg)
    if problems:
        raise ValueError("Bad %s: %s" % (path, "; ".join(problems)))
    settings = dict(DEFAULT_SETTINGS)
    settings.update(cfg["settings"])
    lf = settings["log_file"]
    if not os.path.isabs(lf):
        settings["log_file"] = os.path.join(os.path.dirname(os.path.abspath(path)), lf)
    cfg["settings"] = settings
    return cfg


# --------------------------------------------------------------------------
# Results / progress
# --------------------------------------------------------------------------
@dataclass
class Progress:
    phase: str = ""            # "checking", "copying", "waiting", "receiving"
    files_done: int = 0
    files_total: int = 0
    bytes_done: int = 0
    bytes_total: int = 0
    message: str = ""

    @property
    def percent(self):
        """0..100, or None when the total is unknown (serial capture)."""
        if self.bytes_total > 0:
            return min(100.0, 100.0 * self.bytes_done / self.bytes_total)
        if self.files_total > 0:
            return min(100.0, 100.0 * self.files_done / self.files_total)
        return None


@dataclass
class TransferResult:
    ok: bool
    message: str
    files: int = 0
    bytes: int = 0
    dest: str = ""
    cancelled: bool = False
    preflight_failed: bool = False
    transport: str = ""
    done_label: str = ""
    errors: list = field(default_factory=list)


def human_bytes(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024


def timestamp_folder(now=None):
    return (now or datetime.datetime.now()).strftime("%Y-%m-%d_%H%M")


def unique_dir(parent, name):
    """parent/name, or parent/name-2, -3... if it already exists. Created."""
    path = os.path.join(parent, name)
    n = 2
    while os.path.exists(path):
        path = os.path.join(parent, "%s-%d" % (name, n))
        n += 1
    os.makedirs(path)
    return path


# --------------------------------------------------------------------------
# Pre-flight checks
# --------------------------------------------------------------------------
def find_usb_volumes(media_root):
    """Mounted volumes under <media_root>/<user>/<volume> (also <media_root>/<volume>
    when that directory is itself a mountpoint)."""
    vols = []
    try:
        users = sorted(os.listdir(media_root))
    except OSError:
        return vols
    for u in users:
        upath = os.path.join(media_root, u)
        if not os.path.isdir(upath):
            continue
        if os.path.ismount(upath):
            vols.append(upath)
            continue
        try:
            subs = sorted(os.listdir(upath))
        except OSError:
            continue
        for v in subs:
            vpath = os.path.join(upath, v)
            if os.path.isdir(vpath):
                vols.append(vpath)
    return vols


def server_status(settings):
    """(online, reason). Cheap check (no file writes) for the status light."""
    mount = settings["server_mount"]
    try:
        if not os.path.isdir(mount):
            return False, "Server path %s does not exist" % mount
        if settings.get("require_server_mount", True) and not os.path.ismount(mount):
            return False, "Server share is not mounted at %s" % mount
        if not os.access(mount, os.W_OK):
            return False, "Server path %s is not writable" % mount
    except OSError as exc:
        return False, "Server check failed: %s" % exc
    return True, "Server online"


def server_writable(settings):
    """Stronger check used before a run: actually create and remove a temp file."""
    ok, reason = server_status(settings)
    if not ok:
        return False, reason
    try:
        fd, tmp = tempfile.mkstemp(prefix=".bs_probe_", dir=settings["server_mount"])
        os.close(fd)
        os.remove(tmp)
    except OSError as exc:
        return False, "Cannot write to server: %s" % exc
    return True, "Server online"


def check_usb_layout(machine, volume):
    """Missing required paths on a volume (empty list = layout matches)."""
    return [p for p in machine["required_paths"] if not os.path.exists(os.path.join(volume, p))]


def import_serial():
    try:
        import serial  # type: ignore
        return serial
    except ImportError:
        return None


def preflight(machine, settings, serial_module=None):
    """Run ALL checks before any copy/capture.

    Returns (ok, error_message, volume_or_None).
    """
    name = machine["name"]
    if not machine.get("configured", False):
        return False, "%s is not configured yet. Edit machines.json." % name, None
    transport = machine["transport"]
    volume = None
    if transport == "usb":
        if not machine.get("required_paths") or not machine.get("source_dirs"):
            return False, "%s has no required_paths/source_dirs set; refusing to copy." % name, None
        volumes = find_usb_volumes(settings["usb_media_root"])
        if not volumes:
            return False, "No USB stick found under %s." % settings["usb_media_root"], None
        missing_by_vol = {}
        for v in volumes:
            missing = check_usb_layout(machine, v)
            missing += [d for d in machine["source_dirs"]
                        if not os.path.isdir(os.path.join(v, d)) and d not in missing]
            if not missing:
                volume = v
                break
            missing_by_vol[v] = missing
        if volume is None:
            v, missing = next(iter(missing_by_vol.items()))
            return (False,
                    "WRONG MACHINE? USB '%s' has no %s. %s needs: %s" % (
                        os.path.basename(v), ", ".join(missing), name,
                        ", ".join(machine["required_paths"])),
                    None)
    elif transport == "serial":
        port = machine["serial_port"]
        if not os.path.exists(port):
            return False, "Serial port %s not found. Plug in the USB-RS232 adapter." % port, None
        ser_mod = serial_module or import_serial()
        if ser_mod is None:
            return False, "pyserial missing. Run: sudo apt install python3-serial", None
        try:
            s = ser_mod.Serial(port)
            s.close()
        except Exception as exc:  # noqa: BLE001
            return False, "Cannot open %s: %s" % (port, exc), None
    else:
        return False, "Unknown transport %r" % transport, None
    ok, reason = server_writable(settings)
    if not ok:
        return False, reason, None
    return True, "", volume


# --------------------------------------------------------------------------
# USB / file engine
# --------------------------------------------------------------------------
def _list_files(volume, source_dirs):
    out = []  # (abs_src, rel_path, size)
    for d in source_dirs:
        base = os.path.join(volume, d)
        if os.path.isfile(base):
            out.append((base, d, os.path.getsize(base)))
            continue
        for root, _dirs, files in os.walk(base):
            for f in sorted(files):
                p = os.path.join(root, f)
                out.append((p, os.path.relpath(p, volume), os.path.getsize(p)))
    return out


class USBTransferEngine:
    """Copy source_dirs from a USB volume to <server>/<subfolder>/<timestamp>/."""

    def __init__(self, settings, now=None):
        self.settings = settings
        self.now = now

    def run(self, machine, volume, progress_cb=None, cancel_event=None):
        cancel_event = cancel_event or threading.Event()
        progress_cb = progress_cb or (lambda p: None)
        files = _list_files(volume, machine["source_dirs"])
        total_files = len(files)
        total_bytes = sum(s for _, _, s in files)
        if total_files == 0:
            return TransferResult(False, "No files found in %s on the USB stick." %
                                  ", ".join(machine["source_dirs"]), transport="usb")
        parent = os.path.join(self.settings["server_mount"], machine["server_subfolder"])
        os.makedirs(parent, exist_ok=True)
        dest = unique_dir(parent, timestamp_folder(self.now() if callable(self.now) else self.now))
        done_files = done_bytes = 0
        prog = Progress("copying", 0, total_files, 0, total_bytes)
        progress_cb(prog)
        for src, rel, size in files:
            if cancel_event.is_set():
                return TransferResult(False, "Cancelled after %d of %d files." % (done_files, total_files),
                                      done_files, done_bytes, dest, cancelled=True, transport="usb")
            target = os.path.join(dest, rel)
            try:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copyfile(src, target)
            except OSError as exc:
                return TransferResult(False, "Copy failed on %s: %s" % (rel, exc),
                                      done_files, done_bytes, dest, transport="usb")
            done_files += 1
            done_bytes += size
            progress_cb(Progress("copying", done_files, total_files, done_bytes, total_bytes, rel))
        # Verify: same number of files, same sizes.
        problems = []
        dest_count = sum(len(f) for _r, _d, f in os.walk(dest))
        if dest_count != total_files:
            problems.append("file count %d != %d" % (dest_count, total_files))
        for _src, rel, size in files:
            t = os.path.join(dest, rel)
            if not os.path.isfile(t) or os.path.getsize(t) != size:
                problems.append("size mismatch: " + rel)
        if problems:
            return TransferResult(False, "Verify FAILED: " + "; ".join(problems[:3]),
                                  done_files, done_bytes, dest, transport="usb", errors=problems)
        return TransferResult(True, "Copied %d files (%s). Safe to remove USB." % (
                              done_files, human_bytes(done_bytes)),
                              done_files, done_bytes, dest, transport="usb",
                              done_label="Done \u2014 Safe to remove USB")


# --------------------------------------------------------------------------
# RS-232 serial engine
# --------------------------------------------------------------------------
class SerialTransferEngine:
    """Capture an incoming RS-232 program dump to <id>_dump.nc.

    Waits for the first byte indefinitely (until stopped), then ends after
    idle_timeout_sec of silence. Stop keeps whatever was received.
    """

    def __init__(self, settings, serial_module=None, now=None, clock=time.monotonic):
        self.settings = settings
        self.serial_module = serial_module
        self.now = now
        self.clock = clock

    def run(self, machine, progress_cb=None, cancel_event=None):
        cancel_event = cancel_event or threading.Event()
        progress_cb = progress_cb or (lambda p: None)
        ser_mod = self.serial_module or import_serial()
        if ser_mod is None:
            return TransferResult(False, "pyserial missing. Run: sudo apt install python3-serial",
                                  transport="serial")
        idle = float(machine.get("idle_timeout_sec", 5))
        try:
            ser = ser_mod.Serial(
                port=machine["serial_port"],
                baudrate=machine.get("baudrate", 9600),
                bytesize=machine.get("bytesize", 8),
                parity=machine.get("parity", "N"),
                stopbits=machine.get("stopbits", 1),
                xonxoff=machine.get("xonxoff", False),
                rtscts=machine.get("rtscts", False),
                dsrdtr=machine.get("dsrdtr", False),
                timeout=0.2,
            )
        except Exception as exc:  # noqa: BLE001
            return TransferResult(False, "Cannot open %s: %s" % (machine["serial_port"], exc),
                                  transport="serial")
        parent = os.path.join(self.settings["server_mount"], machine["server_subfolder"])
        total = 0
        dest = ""
        out_path = ""
        try:
            os.makedirs(parent, exist_ok=True)
            dest = unique_dir(parent, timestamp_folder(self.now() if callable(self.now) else self.now))
            out_path = os.path.join(dest, "%s_dump.nc" % machine["id"])
            reset = getattr(ser, "reset_input_buffer", None)
            if reset:
                reset()
            progress_cb(Progress("waiting", message="Waiting for data from machine\u2026"))
            last = None
            with open(out_path, "wb") as fh:
                while not cancel_event.is_set():
                    n = getattr(ser, "in_waiting", 0) or 1
                    data = ser.read(n)
                    if data:
                        fh.write(data)
                        total += len(data)
                        last = self.clock()
                        progress_cb(Progress("receiving", 0, 0, total, 0, "%d bytes" % total))
                    elif last is not None and self.clock() - last >= idle:
                        break
                fh.flush()
                os.fsync(fh.fileno())
        except OSError as exc:
            return TransferResult(False, "Serial capture failed: %s" % exc, 0, total, dest,
                                  transport="serial")
        finally:
            try:
                ser.close()
            except Exception:  # noqa: BLE001
                pass
        written = os.path.getsize(out_path) if os.path.exists(out_path) else 0
        if total == 0 or written == 0 or written != total:
            if cancel_event.is_set() and total == 0:
                return TransferResult(False, "Stopped. Nothing was received.", 0, 0, dest,
                                      cancelled=True, transport="serial")
            return TransferResult(False, "No data received (or write mismatch: %d/%d bytes)." %
                                  (written, total), 0, written, dest, transport="serial")
        return TransferResult(True, "Saved %s (%s)." % (os.path.basename(out_path), human_bytes(total)),
                              1, total, dest, transport="serial", done_label="Done \u2014 Dump saved")


# --------------------------------------------------------------------------
# One full job (pre-flight + engine), used by the GUI worker thread
# --------------------------------------------------------------------------
def run_job(machine, settings, progress_cb=None, cancel_event=None, serial_module=None, now=None):
    progress_cb = progress_cb or (lambda p: None)
    progress_cb(Progress("checking", message="Checking\u2026"))
    ok, err, volume = preflight(machine, settings, serial_module)
    if not ok:
        return TransferResult(False, err, preflight_failed=True, transport=machine.get("transport", ""))
    try:
        if machine["transport"] == "usb":
            return USBTransferEngine(settings, now=now).run(machine, volume, progress_cb, cancel_event)
        return SerialTransferEngine(settings, serial_module, now=now).run(machine, progress_cb, cancel_event)
    except Exception as exc:  # noqa: BLE001  never let the worker thread die silently
        log.exception("job crashed")
        return TransferResult(False, "Unexpected error: %s" % exc, transport=machine.get("transport", ""))


# --------------------------------------------------------------------------
# Run history log
# --------------------------------------------------------------------------
def read_log(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def append_log(path, entry, max_entries=20):
    """Append an entry and keep only the newest max_entries (atomic write)."""
    entries = read_log(path)
    entries.append(entry)
    entries = entries[-int(max_entries):]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(entries, fh, indent=2)
    os.replace(tmp, path)
    return entries


def make_log_entry(machine, result, when=None):
    when = when or datetime.datetime.now()
    return {
        "machine_id": machine["id"],
        "machine": machine["name"],
        "time": when.strftime("%Y-%m-%d %H:%M"),
        "transport": machine["transport"],
        "files": result.files,
        "bytes": result.bytes,
        "ok": bool(result.ok),
        "message": result.message,
        "dest": result.dest,
    }


def last_ok_time(entries, machine_id):
    for e in reversed(entries):
        if e.get("machine_id") == machine_id and e.get("ok"):
            return e.get("time")
    return None


# --------------------------------------------------------------------------
# Live Wayland display rotation (no reboot)
# --------------------------------------------------------------------------
class DisplayRotator:
    """Flip the SPI panel orientation with wlr-randr while the app runs.

    launch() applies launch_transform; restore() applies exit_transform exactly
    once. Neither ever raises: a missing wlr-randr just logs a warning.
    """

    def __init__(self, settings, runner=subprocess.run):
        self.output = settings["display_output"]
        self.launch_transform = str(settings["launch_transform"])
        self.exit_transform = str(settings["exit_transform"])
        self.runner = runner
        self._launched = False
        self._restored = False
        self._lock = threading.Lock()

    def _apply(self, transform):
        cmd = ["wlr-randr", "--output", self.output, "--transform", transform]
        try:
            r = self.runner(cmd, capture_output=True, text=True, timeout=10)
            if getattr(r, "returncode", 0) != 0:
                log.warning("wlr-randr failed (%s): %s", r.returncode, getattr(r, "stderr", ""))
                return False
            return True
        except FileNotFoundError:
            log.warning("wlr-randr not installed; display rotation skipped")
        except Exception as exc:  # noqa: BLE001
            log.warning("wlr-randr error: %s", exc)
        return False

    def launch(self):
        with self._lock:
            self._launched = True
            self._restored = False
        return self._apply(self.launch_transform)

    def restore(self):
        with self._lock:
            if self._restored or not self._launched:
                return False
            self._restored = True
        return self._apply(self.exit_transform)

    def register_atexit(self):
        atexit.register(self.restore)
