"""Non-GUI logic for the Ram-Gear CNC backup station.

Everything here is importable without a display (and without pyserial), so it
can be unit tested headless. The tkinter UI lives in backup_station.py.
"""
import atexit
import datetime
import errno
import ipaddress
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field

log = logging.getLogger("backup_station")

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(APP_DIR, "machines.json")
DEFAULT_MOUNTS = os.path.join(APP_DIR, "mounts.json")
DEFAULT_CREDS_DIR = os.path.join(os.path.expanduser("~"), ".cnc-backup-creds")
NET_MOUNT_BASE = "/mnt/cnc-net"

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


def list_picker_dir(cwd, stop_at=None):
    """Listbox rows and an optional error: (rows, error_or_None).

    rows are '..' (if not at / or stop_at) plus sorted non-hidden
    subdirectories with a trailing /. A permission or I/O error is
    returned as a message instead of being swallowed as an empty list.
    """
    cwd = os.path.normpath(cwd or "/")
    names = []
    err = None
    try:
        for name in sorted(os.listdir(cwd), key=lambda s: s.lower()):
            if name.startswith("."):
                continue
            if os.path.isdir(os.path.join(cwd, name)):
                names.append(name + "/")
    except OSError as exc:
        err = listdir_error_message(cwd, exc)
    at_root = cwd in (os.sep, "/")
    at_stop = bool(stop_at) and cwd == os.path.normpath(stop_at)
    if not at_root and not at_stop:
        return [".."] + names, err
    return names, err


def listdir_error_message(cwd, exc):
    """Human-readable reason os.listdir failed on cwd."""
    en = getattr(exc, "errno", None)
    if isinstance(exc, PermissionError) or en == errno.EACCES:
        return "Permission denied listing %s" % cwd
    return "Cannot list %s: %s" % (cwd, exc)


def list_picker_entries(cwd, stop_at=None):
    """Listbox rows: '..' (if not at / or stop_at) plus sorted non-hidden subdirectories with a trailing /."""
    rows, _err = list_picker_dir(cwd, stop_at=stop_at)
    return rows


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


def under_any(path, roots):
    """True if path is inside (or equal to) any of roots."""
    return any(_is_under(path, r) for r in roots or [])


def root_for(path, roots):
    """Deepest root in roots that contains path, or None."""
    best = None
    for r in roots or []:
        if _is_under(path, r):
            rn = os.path.normpath(os.path.abspath(r))
            if best is None or len(rn) > len(best):
                best = rn
    return best


def dest_start_dir(machine, settings, isdir=os.path.isdir, extra_roots=None):
    """Starting folder for Dest mode, or None if neither server_mount nor a
    mounted network share holding the saved destination is accessible.

    server_subfolder may be relative to server_mount or an absolute path inside
    a mounted network share (os.path.join(server_mount, "/abs") == "/abs").
    """
    server = settings.get("server_mount") or ""
    roots = [server] if server else []
    roots += list(extra_roots or [])
    sub = machine.get("server_subfolder") or ""
    if sub and roots:
        base = server or roots[0]
        candidate = os.path.normpath(os.path.join(base, sub))
        if under_any(candidate, roots) and isdir(candidate):
            return candidate
    if server and isdir(server):
        return os.path.normpath(server)
    return None


def dest_subfolder_for(chosen, server_mount, extra_roots=None):
    """server_subfolder value for a chosen destination folder.

    Under server_mount: the relative path ('.' for the share root itself).
    Under one of extra_roots (a mounted network share): the absolute path, which
    os.path.join(server_mount, abs) resolves to unchanged. Otherwise None.
    """
    if not chosen:
        return None
    chosen = os.path.normpath(os.path.abspath(chosen))
    if server_mount:
        server = os.path.normpath(os.path.abspath(server_mount))
        if _is_under(chosen, server):
            rel = os.path.relpath(chosen, server)
            return "." if rel in (os.curdir, "") else rel
    if under_any(chosen, extra_roots):
        return chosen
    return None


def dest_create_folder(server_mount, parent, name, makedirs=os.makedirs, extra_roots=None):
    """Create a new subfolder under server_mount (or a mounted share root).

    Returns (ok, message, path_or_None).
    """
    name = (name or "").strip().strip("/").replace("\\", "/")
    if not name or name in (".", "..") or "/" in name or os.sep in name:
        return False, "Invalid folder name", None
    roots = ([server_mount] if server_mount else []) + list(extra_roots or [])
    if not roots:
        return False, "Server not mounted", None
    parent = os.path.normpath(os.path.abspath(parent or roots[0]))
    if not under_any(parent, roots):
        return False, "Not under server mount", None
    path = os.path.join(parent, name)
    if not under_any(path, roots):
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


def _unescape_proc_path(value):
    """Decode /proc/mounts and mountinfo octal escapes (space, tab, newline, backslash)."""
    return (value.replace("\\040", " ")
            .replace("\\011", "\t")
            .replace("\\012", "\n")
            .replace("\\134", "\\"))


def _proc_mount_points(text):
    """Parse /proc/self/mountinfo or /proc/mounts into a set of mount-point paths."""
    points = set()
    if not text:
        return points
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        raw = None
        if parts[0].isdigit() and len(parts) >= 5 and " - " in line:
            raw = parts[4]
        elif len(parts) >= 2 and not parts[0].isdigit():
            raw = parts[1]
        if not raw:
            continue
        mp = _unescape_proc_path(raw)
        points.add(mp)
        points.add(os.path.normpath(mp))
    return points


def _read_proc_mounts():
    for proc_path in ("/proc/self/mountinfo", "/proc/mounts"):
        try:
            with open(proc_path, "r", encoding="utf-8", errors="replace") as fh:
                return fh.read()
        except OSError:
            continue
    return ""


def _mount_point_candidates(mp):
    """Normalized variants of a configured mount_point (trailing slash, symlink)."""
    cands = []
    for c in (mp, os.path.normpath(mp), mp.rstrip("/") or "/"):
        if c and c not in cands:
            cands.append(c)
    try:
        real = os.path.realpath(mp)
    except OSError:
        real = None
    if real and real not in cands:
        cands.append(real)
    return cands


def is_share_mounted(mount_cfg, ismount=os.path.ismount, proc_mounts=None):
    """True if mount_cfg's mount_point is currently a mount.

    Tries os.path.ismount (or an injected checker) on the raw path, a
    normalized path, and the real path (so a trailing slash or a symlink
    mount point still counts). When that fails and either proc_mounts is
    supplied or the real os.path.ismount is in use, also checks
    /proc/self/mountinfo or /proc/mounts — useful for bind/autofs/CIFS
    quirks where ismount() is false but the kernel still lists the mount.
    Injected ismount doubles used by tests skip the /proc fallback unless
    proc_mounts is passed explicitly.
    """
    mp = (mount_cfg or {}).get("mount_point")
    if not mp:
        return False
    candidates = _mount_point_candidates(mp)
    for c in candidates:
        try:
            if ismount(c):
                return True
        except OSError:
            continue
    text = proc_mounts
    if text is None:
        if ismount is not os.path.ismount:
            return False
        text = _read_proc_mounts()
    points = _proc_mount_points(text)
    for c in candidates:
        if c in points or os.path.normpath(c) in points:
            return True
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


def mount_entry_id(entry):
    return entry.get("id") or ("net-" + slugify(entry.get("mount_point") or entry.get("share") or ""))


def iter_mount_targets(cfg, extra_mounts=None):
    """Yield (id, name, mount_cfg) for the server share, each machine.mount, and
    each saved entry from mounts.json (extra_mounts). Duplicate mount points are
    only yielded once."""
    seen = set()
    settings = (cfg or {}).get("settings") or {}
    smc = settings.get("server_mount_config")
    if smc:
        seen.add(smc.get("mount_point"))
        yield ("server", "Server", smc)
    for m in (cfg or {}).get("machines") or []:
        if m.get("mount"):
            seen.add(m["mount"].get("mount_point"))
            yield (m.get("id"), m.get("name") or m.get("id"), m["mount"])
    for e in extra_mounts or []:
        if not isinstance(e, dict) or not e.get("share") or not e.get("mount_point"):
            continue
        if e["mount_point"] in seen:
            continue
        seen.add(e["mount_point"])
        yield (mount_entry_id(e), e.get("name") or e["share"], e)


def mount_all_shares(cfg, extra_mounts=None, runner=subprocess.run, ismount=os.path.ismount,
                     makedirs=os.makedirs):
    """Mount every configured share (machines.json + saved mounts.json entries).

    Returns a list of per-target result dicts.
    """
    results = []
    for mid, name, mc in iter_mount_targets(cfg, extra_mounts):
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
# mounts.json persistence, credentials files, picker roots
# --------------------------------------------------------------------------
def slugify(text):
    s = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return s or "share"


def load_mounts(path=DEFAULT_MOUNTS):
    """Saved network mounts from mounts.json ([] if missing or unreadable)."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    if isinstance(data, dict):
        data = data.get("mounts", [])
    if not isinstance(data, list):
        return []
    return [e for e in data if isinstance(e, dict) and e.get("share") and e.get("mount_point")]


def save_mounts(path, mounts):
    """Atomically write mounts.json (temp file + replace, indent=2)."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(list(mounts), indent=2) + "\n")
    os.replace(tmp, path)
    return list(mounts)


def add_mount(mounts, entry):
    """Return mounts with entry added (replacing an entry with the same mount_point)."""
    out = [e for e in mounts if e.get("mount_point") != entry.get("mount_point")]
    out.append(entry)
    return out


def remove_mount(mounts, mount_id):
    """Return (remaining_mounts, removed_entry_or_None) for the given id."""
    keep, removed = [], None
    for e in mounts:
        if removed is None and mount_entry_id(e) == mount_id:
            removed = e
        else:
            keep.append(e)
    return keep, removed


def write_smb_credentials(slug, username, password, creds_dir=DEFAULT_CREDS_DIR):
    """Write username=/password= to <creds_dir>/<slug>.cred with mode 0600.

    mounts.json stores only the returned path, never the password.
    """
    for val in (username, password):
        if val is not None and ("\n" in str(val) or "\r" in str(val)):
            raise ValueError("credentials must not contain line breaks")
    slug = slugify(slug)
    os.makedirs(creds_dir, mode=0o700, exist_ok=True)
    path = os.path.join(creds_dir, slug + ".cred")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("username=%s\npassword=%s\n" % (username or "", password or ""))
    os.chmod(path, 0o600)
    return path


def remove_credentials_file(entry, creds_dir=DEFAULT_CREDS_DIR):
    """Delete an entry's .cred file, but only if it lives in creds_dir."""
    cred = (entry or {}).get("credentials")
    if not cred or not cred.endswith(".cred"):
        return False
    if os.path.dirname(os.path.abspath(cred)) != os.path.abspath(creds_dir):
        return False
    try:
        os.remove(cred)
        return True
    except OSError:
        return False


def parse_manual_share(text):
    """Parse '//host/share', '//host', or 'host:/path' typed by hand.

    Returns {"type","host","share","name"[, "needs_auth"]} or None if unparseable.
    """
    s = (text or "").strip().replace("\\", "/")
    if not s:
        return None
    if s.startswith("//"):
        parts = s[2:].split("/", 1)
        host = parts[0].strip()
        if not host:
            return None
        name = parts[1].strip("/") if len(parts) > 1 else ""
        if name:
            return {"type": "smb", "host": host, "share": "//%s/%s" % (host, name),
                    "name": "%s/%s" % (host, name)}
        return {"type": "smb", "host": host, "share": "//%s" % host, "name": "//%s" % host,
                "needs_auth": True}
    m = re.match(r"^([^:/\s]+):(/\S*)$", s)
    if m:
        host, path = m.group(1), m.group(2)
        return {"type": "nfs", "host": host, "share": "%s:%s" % (host, path),
                "name": "%s:%s" % (host, path)}
    return None


def make_mount_entry(info, share_name=None, username=None, password=None, guest=False,
                     creds_dir=DEFAULT_CREDS_DIR, mount_base=NET_MOUNT_BASE, options=None,
                     writer=write_smb_credentials, uid=None, gid=None):
    """Build a mounts.json entry from a discovered/manual share.

    Mount point is <mount_base>/<slug>. SMB logins are written to a 0600 .cred
    file; the entry only keeps the path ("credentials") or "guest": true.
    Host-only SMB infos ("needs_auth") need share_name.
    """
    share = info["share"]
    typ = "nfs" if info.get("type") == "nfs" else "smb"
    if typ == "smb" and (info.get("needs_auth") or share.rstrip("/").count("/") < 3):
        name = (share_name or "").strip().strip("/")
        if not name:
            raise ValueError("Share name required")
        share = "%s/%s" % (share.rstrip("/"), name)
    slug = slugify(share)
    entry = {
        "id": "net-" + slug,
        "name": share[2:] if share.startswith("//") else share,
        "type": typ,
        "share": share,
        "mount_point": os.path.join(mount_base, slug),
    }
    if typ == "smb":
        if username and not guest:
            entry["credentials"] = writer(slug, username, password or "", creds_dir)
        else:
            entry["guest"] = True
        if options is None:
            uid = os.getuid() if uid is None else uid
            gid = os.getgid() if gid is None else gid
            options = "uid=%d,gid=%d" % (uid, gid)
    if options:
        entry["options"] = options
    return entry


def mounted_share_roots(cfg, extra_mounts=None, ismount=os.path.ismount):
    """[(name, mount_point)] for every configured share that is mounted right now."""
    out, seen = [], set()
    for _mid, name, mc in iter_mount_targets(cfg, extra_mounts):
        mp = mc.get("mount_point")
        if mp and mp not in seen and is_share_mounted(mc, ismount=ismount):
            seen.add(mp)
            out.append((name, os.path.normpath(mp)))
    return out


def picker_roots(mode, settings, cfg, extra_mounts=None, volumes=None, ismount=os.path.ismount,
                 isdir=os.path.isdir):
    """Quick-jump roots for the picker's Shares button: [(label, path)].

    Source: USB volumes + mounted network shares.
    Dest:   the server share + mounted network shares.
    """
    roots, seen = [], set()

    def add(label, path):
        n = os.path.normpath(path)
        if n not in seen:
            seen.add(n)
            roots.append((label, n))

    if mode == "dest":
        server = settings.get("server_mount")
        if server and isdir(server):
            add("Server  " + server, server)
    else:
        if volumes is None:
            volumes = find_usb_volumes(settings.get("usb_media_root", "/media"))
        for v in volumes:
            add("USB  " + os.path.basename(v), v)
    for name, mp in mounted_share_roots(cfg, extra_mounts, ismount=ismount):
        add("\u25cf %s  %s" % (name, mp), mp)
    return roots


def dest_allowed_roots(settings, cfg, extra_mounts=None, ismount=os.path.ismount):
    """Roots the Dest picker may browse: server_mount + mounted network shares."""
    roots = []
    server = settings.get("server_mount")
    if server:
        roots.append(os.path.normpath(server))
    for _name, mp in mounted_share_roots(cfg, extra_mounts, ismount=ismount):
        if mp not in roots:
            roots.append(mp)
    return roots


def share_bar_label(entry):
    """Compact host/share (or NFS host:path) for the main-screen shares bar."""
    share = (entry or {}).get("share") or ""
    name = (entry or {}).get("name") or ""
    if share.startswith("//"):
        return share[2:].strip("/") or name or share
    return name or share


def format_shares_bar(saved_mounts, mount_status=None, ismount=None, include_path=False):
    """Segments for the main-screen shares status bar: [(text, mounted), ...].

    Empty saved_mounts returns []. Labels stay compact by default so a Dest
    label can sit on the right of the 480px bar, e.g.
    '\u25cf 192.168.1.9/HTDocs'. Pass include_path=True to append the mount path.
    """
    mounts = [e for e in (saved_mounts or []) if isinstance(e, dict)]
    out = []
    for entry in mounts:
        mid = mount_entry_id(entry)
        if mount_status is not None and mid in mount_status:
            mounted = bool(mount_status[mid])
        else:
            kw = {}
            if ismount is not None:
                kw["ismount"] = ismount
            mounted = is_share_mounted(entry, **kw)
        label = share_bar_label(entry)
        if not label:
            continue
        dot = "\u25cf" if mounted else "\u25cb"
        text = "%s %s" % (dot, label)
        mp = entry.get("mount_point")
        if include_path and mp:
            text = "%s (%s)" % (text, os.path.normpath(mp))
        out.append((text, mounted))
    return out


def share_leaf_name(entry):
    """Short share name for Dest labels, e.g. 'HTDocs' from '//host/HTDocs'."""
    share = (entry or {}).get("share") or ""
    name = (entry or {}).get("name") or ""
    if share.startswith("//"):
        parts = [p for p in share.strip("/").replace("\\", "/").split("/") if p]
        if len(parts) >= 2:
            return parts[-1]
        if parts:
            return parts[-1]
    if ":" in share and not share.startswith("//"):
        leaf = share.split(":", 1)[1].rstrip("/").replace("\\", "/").split("/")[-1]
        if leaf:
            return leaf
    if name:
        return name.replace("\\", "/").rstrip("/").split("/")[-1] or name
    return share


def format_dest_label(machine, settings, saved_mounts=None):
    """Always-visible Dest: … string for the main-screen shares bar.

    Under a saved network share: 'Dest: HTDocs/art' (share leaf + relative path)
    or 'Dest: HTDocs' at the share root. Under server_mount: 'Dest: Mazak-01'
    or 'Dest: /' if the subfolder is '.'. Missing machine or empty
    server_subfolder: 'Dest: (not set)'.
    """
    if not machine:
        return "Dest: (not set)"
    sub = machine.get("server_subfolder")
    if sub is None or str(sub).strip() == "":
        return "Dest: (not set)"
    settings = settings or {}
    server = settings.get("server_mount") or ""
    dest = os.path.normpath(os.path.join(server, sub) if server else os.path.normpath(sub))
    for entry in saved_mounts or []:
        if not isinstance(entry, dict):
            continue
        mp = entry.get("mount_point")
        if not mp:
            continue
        mp = os.path.normpath(mp)
        if _is_under(dest, mp):
            rel = os.path.relpath(dest, mp)
            label = share_leaf_name(entry)
            if rel in (os.curdir, ""):
                return "Dest: %s" % (label or os.path.basename(mp) or dest)
            return "Dest: %s/%s" % (label or os.path.basename(mp), rel.replace(os.sep, "/"))
    if server:
        server_n = os.path.normpath(server)
        if _is_under(dest, server_n):
            rel = os.path.relpath(dest, server_n)
            if rel in (os.curdir, ""):
                return "Dest: /"
            return "Dest: %s" % rel.replace(os.sep, "/")
    if not os.path.isabs(str(sub)):
        if str(sub).strip() in (".", os.curdir):
            return "Dest: /"
        return "Dest: %s" % str(sub).replace("\\", "/").strip("/")
    return "Dest: %s" % dest


def format_dest_brief(machine, settings, extra_mounts=None):
    """Short dest string for the info bar, or '' if no server_subfolder is set.

    Paths under a saved network share are shown as host/share/relative,
    e.g. '192.168.1.9/HTDocs/Backups'.
    """
    sub = (machine or {}).get("server_subfolder") or ""
    if not sub:
        return ""
    dest = os.path.normpath(dest_path(machine, settings))
    for entry in extra_mounts or []:
        if not isinstance(entry, dict):
            continue
        mp = entry.get("mount_point")
        if not mp:
            continue
        mp = os.path.normpath(mp)
        if _is_under(dest, mp):
            rel = os.path.relpath(dest, mp)
            label = share_bar_label(entry)
            if not label:
                return dest
            if rel in (os.curdir, ""):
                return label
            return "%s/%s" % (label, rel.replace(os.sep, "/"))
    return dest


def format_full_dest_label(machine, settings, saved_mounts=None):
    """Full Dest: … label including host/share for the main-screen dest bar.

    Under a saved network share: 'Dest: 192.168.1.9/HTDocs/art' or
    'Dest: 192.168.1.9/HTDocs' at the share root. Under server_mount:
    'Dest: Mazak-01'. Missing machine or empty server_subfolder:
    'Dest: (not set)'. Leaves format_dest_label unchanged (share leaf only).
    """
    if not machine:
        return "Dest: (not set)"
    sub = machine.get("server_subfolder")
    if sub is None or str(sub).strip() == "":
        return "Dest: (not set)"
    settings = settings or {}
    server = settings.get("server_mount") or ""
    dest = os.path.normpath(os.path.join(server, sub) if server else os.path.normpath(sub))
    for entry in saved_mounts or []:
        if not isinstance(entry, dict):
            continue
        mp = entry.get("mount_point")
        if not mp:
            continue
        mp = os.path.normpath(mp)
        if _is_under(dest, mp):
            rel = os.path.relpath(dest, mp)
            label = share_bar_label(entry)
            if not label:
                label = share_leaf_name(entry) or os.path.basename(mp) or dest
            if rel in (os.curdir, ""):
                return "Dest: %s" % label
            return "Dest: %s/%s" % (label, rel.replace(os.sep, "/"))
    return format_dest_label(machine, settings, saved_mounts)


# --------------------------------------------------------------------------
# LAN discovery (nmap / smbclient / showmount) - all runners injectable
# --------------------------------------------------------------------------
DEFAULT_SUBNET = "192.168.1.0/24"
_SKIP_IFACE = ("lo", "docker", "br-", "veth", "virbr", "tun", "tailscale", "zt")


def _run_text(runner, cmd, timeout=30):
    r = runner(cmd, capture_output=True, text=True, timeout=timeout)
    return getattr(r, "returncode", 0), (getattr(r, "stdout", "") or ""), (getattr(r, "stderr", "") or "")


def _clamp_subnet(iface):
    """/24 around the host if the LAN is bigger than /24 (keeps nmap fast)."""
    net = iface.network
    if net.prefixlen < 24:
        net = ipaddress.ip_network("%s/24" % iface.ip, strict=False)
    return str(net)


def detect_local_subnet(runner=subprocess.run):
    """Active LAN IPv4 CIDR from `ip -4 route` / `ip -4 addr` (fallback 192.168.1.0/24)."""
    try:
        _rc, out, _err = _run_text(runner, ["ip", "-4", "route"], timeout=5)
        for line in out.splitlines():
            m = re.match(r"^(\d+\.\d+\.\d+\.\d+/\d+)\s+dev\s+(\S+)(.*)$", line.strip())
            if not m or m.group(2).startswith(_SKIP_IFACE):
                continue
            net = ipaddress.ip_network(m.group(1), strict=False)
            if net.is_loopback or net.is_link_local:
                continue
            src = re.search(r"\bsrc\s+(\d+\.\d+\.\d+\.\d+)", m.group(3))
            if src:
                return _clamp_subnet(ipaddress.ip_interface("%s/%d" % (src.group(1), net.prefixlen)))
            return str(net if net.prefixlen >= 24 else ipaddress.ip_network(
                "%s/24" % net.network_address, strict=False))
    except Exception as exc:  # noqa: BLE001
        log.warning("ip route failed: %s", exc)
    try:
        _rc, out, _err = _run_text(runner, ["ip", "-4", "addr"], timeout=5)
        iface = None
        for line in out.splitlines():
            m = re.match(r"^\d+:\s+(\S+?)[:@]", line)
            if m:
                iface = m.group(1)
                continue
            m = re.match(r"^\s+inet\s+(\d+\.\d+\.\d+\.\d+/\d+)", line)
            if m and iface and not iface.startswith(_SKIP_IFACE):
                ifc = ipaddress.ip_interface(m.group(1))
                if ifc.ip.is_loopback or ifc.ip.is_link_local:
                    continue
                return _clamp_subnet(ifc)
    except Exception as exc:  # noqa: BLE001
        log.warning("ip addr failed: %s", exc)
    return DEFAULT_SUBNET


def parse_nmap_grepable(output):
    """Hosts with 445/open (SMB) and 2049/open (NFS) from `nmap -oG -` output.

    Returns {"smb": [hosts], "nfs": [hosts]} (input order, no duplicates).
    """
    smb, nfs = [], []
    for line in (output or "").splitlines():
        m = re.match(r"^Host:\s+(\S+)\s", line)
        if not m or "Ports:" not in line:
            continue
        host = m.group(1)
        ports = line.split("Ports:", 1)[1].split("\t")[0]
        for item in ports.split(","):
            item = item.strip()
            if item.startswith("445/open/") and host not in smb:
                smb.append(host)
            elif item.startswith("2049/open/") and host not in nfs:
                nfs.append(host)
    return {"smb": smb, "nfs": nfs}


def parse_smbclient_shares(host, output):
    """Disk shares from `smbclient -L //<host> -N` (skips $ admin/IPC shares)."""
    shares = []
    for line in (output or "").splitlines():
        m = re.match(r"^\s+(.+?)\s+Disk(?:\s|$)", line)
        if not m:
            continue
        name = m.group(1).strip()
        if not name or name.endswith("$"):
            continue
        shares.append({"type": "smb", "host": host, "share": "//%s/%s" % (host, name),
                       "name": "%s/%s" % (host, name)})
    return shares


def parse_showmount_exports(host, output):
    """NFS exports from `showmount -e <host>`."""
    exports = []
    for line in (output or "").splitlines():
        line = line.strip()
        if not line.startswith("/"):
            continue
        path = line.split()[0]
        exports.append({"type": "nfs", "host": host, "share": "%s:%s" % (host, path),
                        "name": "%s:%s" % (host, path)})
    return exports


def scan_network_shares(subnet=None, runner=subprocess.run):
    """Scan the LAN for SMB/NFS shares. Returns (shares, error_or_None).

    nmap finds hosts with 445/2049 open; SMB hosts are listed with
    `smbclient -L //host -N` (anonymous). A host whose anonymous listing fails or
    is empty is still returned as {"share": "//host", "needs_auth": True} so it can
    be mounted after entering credentials and a share name. NFS hosts use
    `showmount -e`.
    """
    subnet = subnet or detect_local_subnet(runner)
    try:
        rc, out, err = _run_text(runner, ["nmap", "-p", "445,2049", "--open", "-oG", "-", subnet],
                                 timeout=180)
    except FileNotFoundError:
        return [], "nmap not installed. Run: sudo apt install nmap"
    except Exception as exc:  # noqa: BLE001
        return [], "Scan failed: %s" % exc
    if rc != 0 and not out:
        return [], "Scan failed: %s" % (err.strip() or "nmap error")
    hosts = parse_nmap_grepable(out)
    results = []
    for host in hosts["smb"]:
        shares = []
        try:
            _rc, sout, serr = _run_text(runner, ["smbclient", "-L", "//%s" % host, "-N"], timeout=20)
            shares = parse_smbclient_shares(host, sout + "\n" + serr)
        except Exception:  # noqa: BLE001  smbclient missing / timeout -> host entry below
            shares = []
        if shares:
            results.extend(shares)
        else:
            results.append({"type": "smb", "host": host, "share": "//%s" % host,
                            "name": "//%s" % host, "needs_auth": True})
    for host in hosts["nfs"]:
        try:
            _rc, nout, _nerr = _run_text(runner, ["showmount", "-e", host], timeout=20)
            results.extend(parse_showmount_exports(host, nout))
        except Exception:  # noqa: BLE001
            pass
    return results, None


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


def server_status(settings, extra_roots=None, ismount=None):
    """(online, reason). Cheap check (no file writes) for the status light.

    Existing calls with only settings are unchanged: the default server_mount
    is checked first. If that is offline and extra_roots is provided, a
    mounted, writable network share in extra_roots still counts as online.
    """
    mount = settings["server_mount"]
    try:
        if not os.path.isdir(mount):
            reason = "Server path %s does not exist" % mount
        elif settings.get("require_server_mount", True) and not os.path.ismount(mount):
            reason = "Server share is not mounted at %s" % mount
        elif not os.access(mount, os.W_OK):
            reason = "Server path %s is not writable" % mount
        else:
            return True, "Server online"
    except OSError as exc:
        reason = "Server check failed: %s" % exc

    for root in extra_roots or []:
        try:
            if not root or not os.path.isdir(root):
                continue
            if ismount is not None:
                mounted = ismount(root)
            else:
                mounted = is_share_mounted({"mount_point": root})
            if mounted and os.access(root, os.W_OK):
                return True, "Share online: %s" % root
        except OSError:
            continue
    return False, reason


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


def dest_path(machine, settings):
    """Backup destination parent: os.path.join(server_mount, server_subfolder).

    An absolute server_subfolder (e.g. a folder on a mounted network share)
    overrides server_mount, exactly as os.path.join does.
    """
    return os.path.join(settings["server_mount"], machine["server_subfolder"])


def dest_writable(machine, settings, ismount=None):
    """Check the destination is ready. Under server_mount: the normal server check.
    Elsewhere (an absolute path on a mounted share): it must sit on a mounted
    filesystem and its nearest existing folder must be writable.
    Returns (ok, reason)."""
    dest = os.path.normpath(dest_path(machine, settings))
    if _is_under(dest, settings["server_mount"]):
        return server_writable(settings)
    probe = dest
    while probe and not os.path.isdir(probe):
        nxt = os.path.dirname(probe)
        if nxt == probe:
            break
        probe = nxt
    if not os.path.isdir(probe):
        return False, "Destination %s does not exist" % dest
    walk = probe
    while True:
        try:
            if ismount is not None:
                on_mount = ismount(walk)
            else:
                # Pass os.path.ismount at call time so tests can patch it.
                # is_share_mounted also consults /proc, so CIFS/SMB shares
                # still count when ismount() itself is false.
                on_mount = is_share_mounted({"mount_point": walk},
                                            ismount=os.path.ismount)
        except OSError:
            on_mount = False
        if on_mount:
            break
        nxt = os.path.dirname(walk)
        if nxt == walk:
            return False, "Destination %s is not on a mounted share" % dest
        walk = nxt
    if walk in ("/", ""):
        return False, "Destination %s is not on a mounted share" % dest
    try:
        fd, tmp = tempfile.mkstemp(prefix=".bs_probe_", dir=probe)
        os.close(fd)
        os.remove(tmp)
    except OSError as exc:
        return False, "Cannot write to %s: %s" % (probe, exc)
    return True, "Destination online"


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
    ok, reason = dest_writable(machine, settings)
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
