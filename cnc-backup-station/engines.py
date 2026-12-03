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
def validate_mount_block(mc, tag):
    """Gentle checks for an optional mount / server_mount_config object."""
    if mc is None:
        return []
    if not isinstance(mc, dict):
        return ["%s 'mount' must be an object" % tag]
    errors = []
    if not mc.get("share"):
        errors.append("%s mount missing 'share'" % tag)
    if not mc.get("mount_point"):
        errors.append("%s mount missing 'mount_point'" % tag)
    t = mc.get("type")
    if t is not None and str(t).lower() not in ("smb", "cifs", "nfs"):
        errors.append("%s mount type must be 'smb', 'cifs', or 'nfs'" % tag)
    return errors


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
        if "mount" in m:
            errors.extend(validate_mount_block(m.get("mount"), tag))
    settings = cfg.get("settings")
    if isinstance(settings, dict) and "server_mount_config" in settings:
        errors.extend(validate_mount_block(settings.get("server_mount_config"), "settings"))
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


def config_for_disk(cfg, config_path):
    """Copy of cfg suitable for writing back to machines.json.

    load_config() resolves a relative log_file to an absolute path; this puts
    it back to a basename when it still lives next to the config file so we
    do not dirty the on-disk settings. Does not mutate cfg.
    """
    out = dict(cfg)
    settings = dict(cfg["settings"])
    lf = settings.get("log_file", "backup_log.json")
    cfg_dir = os.path.dirname(os.path.abspath(config_path))
    if os.path.isabs(lf) and os.path.dirname(lf) == cfg_dir:
        settings["log_file"] = os.path.basename(lf)
    out["settings"] = settings
    out["machines"] = list(cfg["machines"])
    return out


def save_config(path, cfg):
    """Atomically write machines.json (json.dumps(..., indent=2) + newline)."""
    data = config_for_disk(cfg, path)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)
    return data


# --------------------------------------------------------------------------
# Directory-picker helpers (pure, no tkinter)
# --------------------------------------------------------------------------
def tile_text(machine, mounted=None, ismount=os.path.ismount):
    """Label for a machine tile (name + transport, or 'not set up').

    If the machine has a 'mount' entry, a live mount badge is appended:
    '\u25cf Mounted' or '\u25cb Unmounted'. Pass mounted=True/False to
    avoid a filesystem call (the UI caches this from the status poll).
    """
    if machine.get("configured"):
        kind = "USB" if machine.get("transport") == "usb" else "RS-232"
        line = "%s\n%s" % (machine["name"], kind)
    else:
        line = "%s\nnot set up" % machine["name"]
    if machine.get("mount"):
        if mounted is None:
            mounted = is_share_mounted(machine["mount"], ismount=ismount)
        line += "\n%s" % ("\u25cf Mounted" if mounted else "\u25cb Unmounted")
    return line


def picker_start_dir(machine, settings, volumes=None, ismount=os.path.ismount):
    """Starting folder for the in-app directory picker.

    Prefer an existing absolute first source_dirs entry; else a matching
    folder on a USB volume; else a mounted network share's mount_point
    (when the machine has a 'mount' entry and that share is mounted);
    else the first USB volume; else '/'.
    """
    if volumes is None:
        volumes = find_usb_volumes(settings.get("usb_media_root", "/media"))
    dirs = machine.get("source_dirs") or []
    first = dirs[0] if dirs else None
    if first and os.path.isabs(first) and os.path.isdir(first):
        return os.path.normpath(first)
    if volumes and first and not os.path.isabs(first):
        for vol in volumes:
            candidate = os.path.normpath(os.path.join(vol, first))
            if os.path.isdir(candidate):
                return candidate
    mount_cfg = machine.get("mount")
    if mount_cfg and is_share_mounted(mount_cfg, ismount=ismount):
        mp = mount_cfg.get("mount_point")
        if mp:
            if first and not os.path.isabs(first):
                candidate = os.path.normpath(os.path.join(mp, first))
                if os.path.isdir(candidate):
                    return candidate
            return os.path.normpath(mp)
    if volumes:
        return os.path.normpath(volumes[0])
    return "/"


def store_path_for(abs_dir, volumes):
    """Path to store in source_dirs for an absolute directory.

    If abs_dir is inside a mounted USB volume, return the path relative to
    that volume ('.' for the volume root). Otherwise return the absolute path.
    """
    abs_dir = os.path.normpath(os.path.abspath(abs_dir))
    for vol in volumes or []:
        vol_n = os.path.normpath(os.path.abspath(vol))
        try:
            common = os.path.commonpath([abs_dir, vol_n])
        except ValueError:
            continue
        if common == vol_n:
            rel = os.path.relpath(abs_dir, vol_n)
            return "." if rel == os.curdir else rel
    return abs_dir


def picker_target(cwd, highlighted):
    """Directory Add/Save should use: highlighted subfolder (not '..'), else cwd."""
    cwd = os.path.normpath(cwd or "/")
    if highlighted and highlighted not in ("..",):
        return os.path.normpath(os.path.join(cwd, highlighted.rstrip("/")))
    return cwd


def list_picker_entries(cwd, stop_at=None):
    """Listbox rows: '..' (if not at / or stop_at) plus sorted non-hidden subdirectories with a trailing /."""
    cwd = os.path.normpath(cwd or "/")
    names = []
    try:
        for name in sorted(os.listdir(cwd), key=lambda s: s.lower()):
            if name.startswith("."):
                continue
            if os.path.isdir(os.path.join(cwd, name)):
                names.append(name + "/")
    except OSError:
        pass
    at_root = cwd in (os.sep, "/")
    at_stop = bool(stop_at) and cwd == os.path.normpath(stop_at)
    if not at_root and not at_stop:
        return [".."] + names
    return names


def queue_add(queue, entry):
    """Append entry to the staging list if it is not already present. Mutates queue."""
    if entry not in queue:
        queue.append(entry)
    return queue


def apply_source_dirs(machine, entries):
    """Set source_dirs and required_paths to entries and mark the machine configured."""
    stored = list(entries)
    machine["source_dirs"] = stored
    machine["required_paths"] = list(stored)
    machine["configured"] = True
    return machine


def commit_machine_sources(cfg, config_path, machine, entries=None, server_subfolder=None):
    """Apply source dirs and/or destination subfolder, then save machines.json."""
    if entries is not None:
        apply_source_dirs(machine, entries)
    if server_subfolder is not None:
        machine["server_subfolder"] = server_subfolder
    if machine.get("transport") == "serial":
        machine["configured"] = True
    save_config(config_path, cfg)
    return machine


def _is_under(path, root):
    """True if path is root or a descendant of root."""
    path = os.path.normpath(os.path.abspath(path))
    root = os.path.normpath(os.path.abspath(root))
    try:
        common = os.path.commonpath([path, root])
    except ValueError:
        return False
    return common == root


def dest_start_dir(machine, settings, isdir=os.path.isdir):
    """Starting folder for Dest mode, or None if server_mount is not accessible."""
    server = settings.get("server_mount") or ""
    if not server or not isdir(server):
        return None
    server = os.path.normpath(server)
    sub = machine.get("server_subfolder") or ""
    if sub:
        candidate = os.path.normpath(os.path.join(server, sub))
        if _is_under(candidate, server) and isdir(candidate):
            return candidate
    return server


def dest_subfolder_for(chosen, server_mount):
    """Relative server_subfolder for a path under server_mount, or None if outside.

    The server mount root itself is stored as '.'.
    """
    if not chosen or not server_mount:
        return None
    chosen = os.path.normpath(os.path.abspath(chosen))
    server = os.path.normpath(os.path.abspath(server_mount))
    if not _is_under(chosen, server):
        return None
    rel = os.path.relpath(chosen, server)
    return "." if rel in (os.curdir, "") else rel


def dest_create_folder(server_mount, parent, name, makedirs=os.makedirs):
    """Create a new subfolder under server_mount. Returns (ok, message, path_or_None)."""
    name = (name or "").strip().strip("/").replace("\\", "/")
    if not name or name in (".", "..") or "/" in name or os.sep in name:
        return False, "Invalid folder name", None
    if not server_mount:
        return False, "Server not mounted", None
    parent = os.path.normpath(os.path.abspath(parent or server_mount))
    server = os.path.normpath(os.path.abspath(server_mount))
    if not _is_under(parent, server):
        return False, "Not under server mount", None
    path = os.path.join(parent, name)
    if not _is_under(path, server):
        return False, "Not under server mount", None
    try:
        makedirs(path, exist_ok=True)
    except OSError as exc:
        return False, str(exc), None
    return True, "Created", path


# --------------------------------------------------------------------------
# Network share mounts (SMB/CIFS and NFS)
# --------------------------------------------------------------------------
def infer_mount_type(mount_cfg):
    """'cifs' or 'nfs'. Infers from share when type is omitted."""
    t = str((mount_cfg or {}).get("type") or "").lower()
    if t in ("smb", "cifs"):
        return "cifs"
    if t == "nfs":
        return "nfs"
    share = (mount_cfg or {}).get("share") or ""
    if share.startswith("//") or share.startswith("\\"):
        return "cifs"
    colon = share.find(":")
    slash = share.find("/")
    if colon != -1 and (slash == -1 or colon < slash):
        return "nfs"
    return "cifs"


def is_share_mounted(mount_cfg, ismount=os.path.ismount):
    mp = (mount_cfg or {}).get("mount_point")
    if not mp:
        return False
    try:
        return bool(ismount(mp))
    except OSError:
        return False


def mount_option_string(mount_cfg):
    """Comma-separated -o options for mount(8)."""
    parts = []
    typ = infer_mount_type(mount_cfg)
    if typ == "cifs":
        if mount_cfg.get("credentials"):
            parts.append("credentials=%s" % mount_cfg["credentials"])
        elif mount_cfg.get("guest"):
            parts.append("guest")
        elif mount_cfg.get("username"):
            parts.append("username=%s" % mount_cfg["username"])
            if mount_cfg.get("password") is not None:
                parts.append("password=%s" % mount_cfg["password"])
    extra = (mount_cfg.get("options") or "").strip().strip(",")
    if extra:
        parts.append(extra)
    return ",".join(p for p in parts if p)


def mount_command(mount_cfg):
    """argv for `sudo mount ...`. Raises ValueError if share/mount_point missing."""
    share = (mount_cfg or {}).get("share")
    mp = (mount_cfg or {}).get("mount_point")
    if not share or not mp:
        raise ValueError("mount requires 'share' and 'mount_point'")
    typ = infer_mount_type(mount_cfg)
    cmd = ["sudo", "mount", "-t", typ, share, mp]
    opt = mount_option_string(mount_cfg)
    if opt:
        cmd.extend(["-o", opt])
    return cmd


def mount_share(mount_cfg, runner=subprocess.run, ismount=os.path.ismount, makedirs=os.makedirs):
    """Mount one SMB/NFS share. Returns (ok, message)."""
    if not (mount_cfg or {}).get("share") or not (mount_cfg or {}).get("mount_point"):
        return False, "Missing share or mount_point"
    if is_share_mounted(mount_cfg, ismount=ismount):
        return True, "Already mounted"
    mp = mount_cfg["mount_point"]
    try:
        makedirs(mp, exist_ok=True)
    except OSError:
        try:
            r = runner(["sudo", "mkdir", "-p", mp], capture_output=True, text=True, timeout=15)
            if getattr(r, "returncode", 1) != 0:
                err = (getattr(r, "stderr", "") or getattr(r, "stdout", "") or "Cannot create mount point").strip()
                return False, err
        except Exception as exc:  # noqa: BLE001
            return False, "Cannot create mount point: %s" % exc
    try:
        cmd = mount_command(mount_cfg)
    except ValueError as exc:
        return False, str(exc)
    try:
        r = runner(cmd, capture_output=True, text=True, timeout=30)
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
    if getattr(r, "returncode", 1) == 0:
        return True, "Mounted"
    err = (getattr(r, "stderr", "") or getattr(r, "stdout", "") or "mount failed").strip()
    return False, err


def iter_mount_targets(cfg):
    """Yield (id, name, mount_cfg) for the server share and each machine.mount."""
    settings = (cfg or {}).get("settings") or {}
    smc = settings.get("server_mount_config")
    if smc:
        yield ("server", "Server", smc)
    for m in (cfg or {}).get("machines") or []:
        if m.get("mount"):
            yield (m.get("id"), m.get("name") or m.get("id"), m["mount"])


def mount_all_shares(cfg, runner=subprocess.run, ismount=os.path.ismount, makedirs=os.makedirs):
    """Mount every configured share. Returns a list of per-target result dicts."""
    results = []
    for mid, name, mc in iter_mount_targets(cfg):
        ok, msg = mount_share(mc, runner=runner, ismount=ismount, makedirs=makedirs)
        results.append({
            "id": mid,
            "name": name,
            "mount_point": mc.get("mount_point"),
            "mounted": bool(ok),
            "ok": ok,
            "message": msg,
        })
    return results


def mount_summary(results):
    """One- or two-line status string for the info bar."""
    if not results:
        return "No mounts configured in machines.json"
    ok_names = [r["name"] for r in results if r.get("ok")]
    bad = ["%s: %s" % (r["name"], r.get("message") or "failed") for r in results if not r.get("ok")]
    parts = []
    if ok_names:
        parts.append("Mounted: " + ", ".join(ok_names))
    if bad:
        parts.append("Failed: " + "; ".join(bad))
    return " | ".join(parts)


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
    """Missing required paths on a volume (empty list = layout matches).

    Absolute required_paths are ignored here; they are checked on their own
    in preflight and do not participate in USB-volume matching.
    """
    return [p for p in machine["required_paths"]
            if not os.path.isabs(p) and not os.path.exists(os.path.join(volume, p))]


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
        req = list(machine["required_paths"])
        src = list(machine["source_dirs"])
        abs_req = [p for p in req if os.path.isabs(p)]
        rel_req = [p for p in req if not os.path.isabs(p)]
        abs_src = [p for p in src if os.path.isabs(p)]
        rel_src = [p for p in src if not os.path.isabs(p)]
        missing_abs = [p for p in abs_req if not os.path.exists(p)]
        missing_abs += [d for d in abs_src if not os.path.isdir(d) and d not in missing_abs]
        if missing_abs:
            return False, "%s path not found: %s" % (name, ", ".join(missing_abs)), None
        volume = None
        if rel_req or rel_src:
            volumes = find_usb_volumes(settings["usb_media_root"])
            if not volumes:
                return False, "No USB stick found under %s." % settings["usb_media_root"], None
            missing_by_vol = {}
            for v in volumes:
                missing = check_usb_layout(machine, v)
                missing += [d for d in rel_src
                            if not os.path.isdir(os.path.join(v, d)) and d not in missing]
                if not missing:
                    volume = v
                    break
                missing_by_vol[v] = missing
            if volume is None:
                v, missing = next(iter(missing_by_vol.items()))
                needed = rel_req or rel_src
                return (False,
                        "WRONG MACHINE? USB '%s' has no %s. %s needs: %s" % (
                            os.path.basename(v), ", ".join(missing), name,
                            ", ".join(needed)),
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
def _source_base(volume, source_dir):
    """Absolute path of a source_dirs entry (USB-relative or already absolute)."""
    if os.path.isabs(source_dir):
        return source_dir
    if volume is None:
        raise ValueError("relative source_dir %r needs a USB volume" % source_dir)
    return os.path.join(volume, source_dir)


def _dest_rel(src_abs, source_dir, volume):
    """Destination path relative to the timestamped backup folder."""
    if os.path.isabs(source_dir):
        parent = os.path.dirname(os.path.normpath(source_dir))
        return os.path.relpath(src_abs, parent)
    return os.path.relpath(src_abs, volume)


def _list_files(volume, source_dirs):
    out = []  # (abs_src, rel_path, size)
    for d in source_dirs:
        base = _source_base(volume, d)
        if os.path.isfile(base):
            rel = os.path.basename(base) if os.path.isabs(d) else d
            out.append((base, rel, os.path.getsize(base)))
            continue
        for root, _dirs, files in os.walk(base):
            for f in sorted(files):
                p = os.path.join(root, f)
                out.append((p, _dest_rel(p, d, volume), os.path.getsize(p)))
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
