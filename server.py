"""FileSwipe - swipe through the biggest files on your PC and clear out what you don't need.

Run:  python server.py                 (starts on http://127.0.0.1:8790 and opens a browser)
      python server.py --port 9000 --no-browser

Standard library only. Everything stays on this machine; state lives in ./data.
"""
import argparse
import csv
import ctypes
import io
import json
import os
import pickle
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = "1.0.0"
APP_NAME = "FileSwipe"
FROZEN = getattr(sys, "frozen", False)  # running as a PyInstaller .exe
# ROOT = where index.html lives; APP_DIR = the folder the user sees (where ./data goes)
ROOT = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.dirname(os.path.abspath(sys.executable)) if FROZEN else ROOT
HOME = os.path.expanduser("~")
IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
TRASH_LABEL = "Recycle Bin" if IS_WIN else "Trash"
DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash-1017"
DEFAULT_SECOND_MODEL = "openai/gpt-6.1-sol"


def _usable(path):
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".write-test")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(probe)
        return True
    except OSError:
        return False


def pick_data_dir():
    """FILESWIPE_DATA wins; otherwise ./data, falling back to the user's app-data folder
    when the program sits somewhere read-only (Program Files, a mounted disk, etc.)."""
    env = os.environ.get("FILESWIPE_DATA")
    if env:
        p = os.path.abspath(os.path.expanduser(env))
        os.makedirs(p, exist_ok=True)
        return p
    local = os.path.join(APP_DIR, "data")
    if not FROZEN and _usable(local):  # the .exe keeps its data in app-data, not next to itself
        return local
    if IS_WIN:
        base = os.environ.get("LOCALAPPDATA") or os.path.join(HOME, "AppData", "Local")
    elif IS_MAC:
        base = os.path.join(HOME, "Library", "Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(HOME, ".local", "share")
    p = os.path.join(base, APP_NAME)
    os.makedirs(p, exist_ok=True)
    return p


DATA = pick_data_dir()
STATE_FILE = os.path.join(DATA, "state.json")
CANDS_FILE = os.path.join(DATA, "candidates.pkl")
SUMMARY_FILE = os.path.join(DATA, "summaries.json")
SECOND_FILE = os.path.join(DATA, "second_opinions.json")
CONFIG_FILE = os.path.join(DATA, "config.json")

CONFIG = {
    "onboarded": False,
    "aiEnabled": True,
    "apiKey": "",
    "model": DEFAULT_MODEL,
    "secondModel": DEFAULT_SECOND_MODEL,
    "defaults": {"minMB": 500, "order": "size", "skipDownloads": True, "forgetKeeps": True},
}


def load_config():
    global CONFIG, AI_KEY
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                CONFIG.update({k: v for k, v in saved.items() if k in CONFIG})
                if not isinstance(CONFIG.get("defaults"), dict):
                    CONFIG["defaults"] = {"minMB": 500, "order": "size",
                                          "skipDownloads": True, "forgetKeeps": True}
        except Exception:
            pass
    AI_KEY = effective_key()


def save_config():
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(CONFIG, f, indent=2)
    os.replace(tmp, CONFIG_FILE)


def effective_key():
    return (CONFIG.get("apiKey") or os.environ.get("OPENROUTER_API_KEY") or "").strip()


def ai_ready():
    return bool(CONFIG.get("aiEnabled")) and bool(AI_KEY)


def summary_model():
    return os.environ.get("FILESWIPE_MODEL") or CONFIG.get("model") or DEFAULT_MODEL


def second_model():
    return os.environ.get("FILESWIPE_SECOND_MODEL") or CONFIG.get("secondModel") or ""


def config_public():
    key = effective_key()
    return {
        "version": VERSION,
        "onboarded": bool(CONFIG.get("onboarded")),
        "aiEnabled": bool(CONFIG.get("aiEnabled")),
        "hasKey": bool(key),
        "keyHint": (key[:6] + "..." + key[-4:]) if len(key) > 12 else ("set" if key else ""),
        "model": summary_model(),
        "secondModel": second_model(),
        "defaults": CONFIG.get("defaults") or {},
        "dataDir": DATA,
        "platform": {"os": "windows" if IS_WIN else "macos" if IS_MAC else "linux",
                     "trash": TRASH_LABEL},
    }


PORT = int(os.environ.get("FILESWIPE_PORT", "8790"))
DOWNLOADS = os.path.join(HOME, "Downloads")
os.makedirs(DATA, exist_ok=True)
AI_KEY = ""

# ---------------------------------------------------------------- protection
# Top-level folders (on any drive) that never show up and can never be deleted.
PROTECTED_TOP = {
    "windows", "program files", "program files (x86)", "programdata",
    "$recycle.bin", "system volume information", "recovery", "$winreagent",
    "$windows.~bt", "$windows.~ws", "$sysreset", "$getcurrent", "boot", "efi",
    "config.msi", "msocache", "perflogs", "documents and settings",
    "windows.old", "intel", "amd", "nvidia", "drivers", "onedrivetemp",
}
# Paths inside a user profile (after C:\Users\<name>\) that Windows relies on.
USER_PROTECTED = (
    "appdata\\local\\microsoft\\windows\\",
    "appdata\\roaming\\microsoft\\windows\\",
    "appdata\\local\\microsoft\\windowsapps\\",
    "appdata\\local\\packages\\microsoft.windows",
    "appdata\\local\\packages\\microsoftwindows.",
    "appdata\\local\\microsoft\\credentials\\",
    "appdata\\roaming\\microsoft\\credentials\\",
    "appdata\\roaming\\microsoft\\protect\\",
    "appdata\\roaming\\microsoft\\crypto\\",
    "appdata\\roaming\\microsoft\\systemcertificates\\",
)
SYSTEM_PROFILES = {"default", "default user", "all users", "defaultapppool"}
POSIX_PROTECTED_TOP = {"etc", "bin", "sbin", "usr", "lib", "lib64", "boot", "dev", "proc",
                       "sys", "var", "private", "System", "Library", "Applications", "cores", "opt"}
ATTR_READONLY, ATTR_HIDDEN, ATTR_SYSTEM = 0x1, 0x2, 0x4

# ---------------------------------------------------------------- never-delete list
# Hard-coded and not configurable. A file matching anything here never becomes a card, can't be
# queued, and is refused again at the moment of deletion, wherever it lives on any drive.
# Each entry says why. Matching is case-insensitive.

# Exact file names (anywhere).
NEVER_DELETE_NAMES = {
    # Windows memory / boot files: deleting breaks booting, sleep or crash recovery
    "pagefile.sys": "Windows page file",
    "hiberfil.sys": "Windows hibernation file",
    "swapfile.sys": "Windows swap file",
    "dumpstack.log": "Windows boot log",
    "dumpstack.log.tmp": "Windows boot log",
    "bootmgr": "Windows boot manager",
    "bootnxt": "Windows boot manager",
    "bootsect.bak": "boot sector backup",
    "bcd": "Windows boot configuration",
    "ntldr": "Windows boot loader",
    "ntdetect.com": "Windows boot loader",
    "boot.ini": "Windows boot configuration",
    # registry hives: deleting breaks your Windows account
    "ntuser.dat": "your Windows account settings (registry)",
    "ntuser.ini": "your Windows account settings",
    "usrclass.dat": "your Windows account settings (registry)",
    # WSL / Docker / Hyper-V system disks: deleting wipes the whole Linux install or containers
    "ext4.vhdx": "a WSL Linux install (everything inside it would be lost)",
    "docker_data.vhdx": "Docker's data disk (all images and containers)",
    "swap.vhdx": "a WSL swap disk",
    # crypto wallets: irreplaceable money
    "wallet.dat": "a cryptocurrency wallet",
    "key4.db": "saved browser passwords",
    "logins.json": "saved browser passwords",
    "login data": "saved browser passwords",
}
# Name prefixes (registry hive logs etc: NTUSER.DAT.LOG1, NTUSER.DAT{guid}.TM.blf ...).
NEVER_DELETE_PREFIXES = {
    "ntuser.dat": "your Windows account settings (registry)",
    "usrclass.dat": "your Windows account settings (registry)",
}
# Extensions (anywhere). Files people can't get back once they're gone.
NEVER_DELETE_EXTS = {
    ".kdbx": "a password database (KeePass)",
    ".kdb": "a password database (KeePass)",
    ".1pif": "a password vault export (1Password)",
    ".opvault": "a password vault (1Password)",
    ".pst": "an Outlook mailbox archive",
    ".bek": "a BitLocker recovery key",
    ".pfx": "a security certificate with its private key",
    ".p12": "a security certificate with its private key",
    ".ppk": "an SSH private key",
    ".gpg": "an encrypted file / private key",
    ".asc": "an encryption key",
    ".keystore": "an app signing key (losing it means you can never update the app)",
    ".jks": "an app signing key (losing it means you can never update the app)",
    ".wallet": "a cryptocurrency wallet",
}
# Folder names: anything inside a folder with one of these names (at any depth).
NEVER_DELETE_DIRS = {
    ".ssh": "SSH keys",
    ".gnupg": "encryption keys",
    "system volume information": "Windows restore points",
    "$recycle.bin": "the Recycle Bin",
    "windowsapps": "Microsoft Store apps",
    "winsxs": "Windows components",
    "system32": "Windows system files",
    "syswow64": "Windows system files",
    "efi": "boot files",
    "recovery": "Windows recovery files",
    ".git": "a project's version history",
    "electrum": "a cryptocurrency wallet",
    "exodus": "a cryptocurrency wallet",
    "keystore": "cryptocurrency or signing keys",
}


def never_delete_reason(path):
    """Why this path is on the hard-coded never-delete list, or None."""
    p = path.replace("/", "\\").lower()
    parts = [x for x in p.split("\\") if x]
    if not parts:
        return None
    name = parts[-1]
    if name in NEVER_DELETE_NAMES:
        return NEVER_DELETE_NAMES[name]
    for pre, why in NEVER_DELETE_PREFIXES.items():
        if name.startswith(pre):
            return why
    ext = os.path.splitext(name)[1]
    if ext in NEVER_DELETE_EXTS:
        return NEVER_DELETE_EXTS[ext]
    for folder in parts[:-1]:
        if folder in NEVER_DELETE_DIRS:
            return NEVER_DELETE_DIRS[folder]
    return None


def norm(p):
    return os.path.normcase(os.path.normpath(p))


ROOT_N = norm(APP_DIR) + os.sep
DATA_N = norm(DATA) + os.sep
DOWNLOADS_N = norm(DOWNLOADS) + os.sep


def protected_reason(path, attrs=0):
    why = never_delete_reason(path)
    if why:
        return f"never-delete list: {why}"
    n = norm(path)
    if n.startswith(ROOT_N) or n.startswith(DATA_N):
        return "part of FileSwipe itself"
    if IS_WIN:
        parts = [x for x in path.replace("/", "\\").split("\\") if x]
        if len(parts) < 3:
            return "file in the root of a drive"
        low = [x.lower() for x in parts]
        if low[1] in PROTECTED_TOP:
            return "Windows / system folder"
        if low[1] == "users":
            if low[2] in SYSTEM_PROFILES:
                return "system user profile"
            if len(low) == 4 and (low[3].startswith("ntuser") or low[3].startswith("usrclass")):
                return "user registry hive"
            rest = "\\".join(low[3:])
            if any(rest.startswith(p) for p in USER_PROTECTED):
                return "Windows user-profile data"
        if attrs & ATTR_SYSTEM:
            return "marked as a system file"
    else:
        parts = [x for x in path.split("/") if x]
        if len(parts) < 2:
            return "file in the root of the filesystem"
        if parts[0] in POSIX_PROTECTED_TOP:
            return "system folder"
        if parts[0] in ("Users", "home") and len(parts) > 2 and parts[1].lower() in SYSTEM_PROFILES:
            return "system user profile"
    return None


# ---------------------------------------------------------------- state
LOCK = threading.Lock()
CANDS = []          # list of tuples (path, size, modified, accessed, created)
STATE = {"source": None, "imported_at": None, "options": {}, "cursor": 0,
         "decisions": {}, "history": [], "deleted_bytes": 0, "deleted_count": 0}
STATUS = {"state": "idle", "bytes": 0, "total": 0, "rows": 0, "kept": 0, "error": None}


def save_state():
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(STATE, f)
    os.replace(tmp, STATE_FILE)


def load_state():
    global CANDS
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                STATE.update(json.load(f))
        except Exception:
            pass
    if os.path.exists(CANDS_FILE):
        try:
            with open(CANDS_FILE, "rb") as f:
                CANDS = pickle.load(f)
            STATUS["state"] = "ready"
        except Exception:
            CANDS = []


# ---------------------------------------------------------------- import
class CountingRaw(io.RawIOBase):
    """Wraps a byte stream, stops at `length`, and counts bytes for progress."""

    def __init__(self, f, length):
        self.f, self.left = f, length

    def readable(self):
        return True

    def readinto(self, b):
        if self.left <= 0:
            return 0
        data = self.f.read(min(len(b), self.left))
        if not data:
            self.left = 0
            return 0
        n = len(data)
        b[:n] = data
        self.left -= n
        STATUS["bytes"] += n
        return n


def parse_csv(raw, total, source, opts):
    global CANDS
    STATUS.update(state="importing", bytes=0, total=total, rows=0, kept=0, error=None)
    try:
        min_size = int(float(opts.get("minMB", 500)) * 1024 * 1024)
        skip_dl = bool(opts.get("skipDownloads", True))
        order = opts.get("order", "size")
        text = io.TextIOWrapper(io.BufferedReader(raw, 1 << 20), encoding="utf-8-sig",
                                errors="replace", newline="")
        first = text.readline()
        header = text.readline() if first.startswith("Generated by WizTree") else first
        cols = [c.strip().lower() for c in next(csv.reader([header]))]
        if "file name" not in cols or "size" not in cols:
            raise ValueError("That doesn't look like a WizTree CSV (no 'File Name' / 'Size' columns).")
        ix = {c: i for i, c in enumerate(cols)}
        i_name, i_size = ix["file name"], ix["size"]
        i_mod, i_attr = ix.get("modified", -1), ix.get("attributes", -1)
        i_acc, i_cre = ix.get("lastaccessdate", -1), ix.get("createddate", -1)

        def col(row, i):
            return row[i] if 0 <= i < len(row) else ""

        out = []
        rows = 0
        for row in csv.reader(text):
            rows += 1
            if rows % 50000 == 0:
                STATUS["rows"], STATUS["kept"] = rows, len(out)
            if not row:
                continue
            name = row[0]
            if name.endswith("\\"):
                continue  # folder row
            try:
                size = int(row[i_size])
            except (ValueError, IndexError):
                continue  # WizTree redacts protected sizes
            if size < min_size:
                continue
            try:
                attrs = int(col(row, i_attr) or 0)
            except ValueError:
                attrs = 0
            if protected_reason(name, attrs):
                continue
            if skip_dl and norm(name).startswith(DOWNLOADS_N):
                continue
            head, _, tail = name.rpartition("\\")
            if tail != tail.rstrip(". "):  # Win32 drops trailing dots/spaces anyway
                name = head + "\\" + tail.rstrip(". ")
            out.append((name, size, col(row, i_mod), col(row, i_acc), col(row, i_cre)))
        STATUS["rows"], STATUS["kept"] = rows, len(out)

        if order == "accessed":
            out.sort(key=lambda t: (t[3] or "9999", -t[1]))
        elif order == "modified":
            out.sort(key=lambda t: (t[2] or "9999", -t[1]))
        else:
            out.sort(key=lambda t: -t[1])

        with LOCK:
            CANDS = out
            with open(CANDS_FILE, "wb") as f:
                pickle.dump(CANDS, f, protocol=pickle.HIGHEST_PROTOCOL)
            # keep previous keep/delete choices, forget stale bookkeeping
            keep_ok = ("delete",) if opts.get("forgetKeeps", True) else ("keep", "delete")
            STATE["decisions"] = {p: d for p, d in STATE["decisions"].items() if d in keep_ok}
            STATE.update(source=source, imported_at=time.time(), options=opts, cursor=0, history=[])
            save_state()
        STATUS["state"] = "ready"
    except Exception as e:  # noqa: BLE001
        STATUS.update(state="error", error=str(e))


# ---------------------------------------------------------------- card info
CACHEY = ("cache", "\\temp\\", "\\tmp\\", "\\logs\\", "crashdumps", "\\dxcache", "shadercache",
          "\\.cache\\", "\\pending\\", "updater")


def fmt_attrs(a):
    names = [(0x1, "Read-only"), (0x2, "Hidden"), (0x4, "System"), (0x20, "Archive"),
             (0x200, "Sparse"), (0x400, "Link/Reparse point"), (0x800, "Compressed"),
             (0x1000, "Offline"), (0x4000, "Encrypted")]
    return [n for bit, n in names if a & bit]


def area_of(path):
    parts = [x for x in path.split("\\") if x][:-1]
    low = [x.lower() for x in parts]
    try:
        if low[1] == "users" and len(parts) > 3:
            if low[3] == "appdata" and len(parts) > 5:
                return " › ".join(parts[3:6])
            return " › ".join(parts[3:5])
    except IndexError:
        pass
    return " › ".join(parts[1:3]) if len(parts) > 1 else parts[0] if parts else ""


def card(i):
    path, size, mod, acc, cre = CANDS[i]
    st = os.stat(path)
    if stat.S_ISDIR(st.st_mode):
        raise FileNotFoundError(path)  # only ever show real files
    attrs = getattr(st, "st_file_attributes", 0)
    parent = os.path.dirname(path)
    base = os.path.basename(path)
    stem = os.path.splitext(base)[0].lower()
    files, ndirs, total, scanned, truncated = [], 0, 0, 0, False
    try:
        with os.scandir(parent) as it:
            for e in it:
                scanned += 1
                if scanned > 20000:
                    truncated = True
                    break
                try:
                    if e.is_dir(follow_symlinks=False):
                        ndirs += 1
                        continue
                    s = e.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
                files.append((e.name, s))
                total += s
    except OSError:
        pass
    others = [(n, s) for n, s in files if n != base]
    same = [{"name": n, "size": s} for n, s in others
            if os.path.splitext(n)[0].lower() == stem or n.lower().startswith(stem + ".")][:8]
    same_names = {x["name"] for x in same}
    biggest = [{"name": n, "size": s} for n, s in sorted(others, key=lambda t: -t[1])
               if n not in same_names][:6]
    lp = path.lower()
    hints = []
    if any(c in lp.replace("localcache", "") for c in CACHEY):
        hints.append("Looks like cache / temp / logs")
    if lp.endswith((".exe", ".dll", ".sys")):
        hints.append("Program file — deleting may break an app")
    if "\\appdata\\" in lp:
        hints.append("App data")
    if "onedrive" in lp:
        hints.append("OneDrive — deleting syncs to the cloud")
    return {
        "idx": i, "total": len(CANDS), "path": path, "name": base, "folder": parent,
        "size": st.st_size, "csvSize": size,
        "modified": st.st_mtime, "accessed": st.st_atime,
        "created": getattr(st, "st_birthtime", st.st_ctime),
        "csvModified": mod, "csvAccessed": acc, "csvCreated": cre,
        "attrs": fmt_attrs(attrs), "area": area_of(path), "hints": hints,
        "folderFiles": len(files), "folderDirs": ndirs, "folderBytes": total,
        "folderTruncated": truncated, "sameName": same, "biggest": biggest,
        "decision": STATE["decisions"].get(path),
    }


def next_card(start):
    i = max(0, start)
    dec = STATE["decisions"]
    while i < len(CANDS):
        p = CANDS[i][0]
        if p not in dec and not never_delete_reason(p):
            try:
                return card(i)
            except FileNotFoundError:
                pass
            except OSError:
                pass
        i += 1
    return None


# ---------------------------------------------------------------- deleting
class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [("hwnd", ctypes.c_void_p), ("wFunc", ctypes.c_uint),
                ("pFrom", ctypes.c_wchar_p), ("pTo", ctypes.c_wchar_p),
                ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", ctypes.c_int),
                ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", ctypes.c_wchar_p)]


def recycle(path):
    """Move a file to the system trash (Recycle Bin / Trash)."""
    if IS_WIN:
        op = SHFILEOPSTRUCTW()
        op.wFunc = 3  # FO_DELETE
        op.pFrom = path + "\0"
        op.fFlags = 0x40 | 0x10 | 0x4 | 0x400  # ALLOWUNDO | NOCONFIRMATION | SILENT | NOERRORUI
        r = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        if r != 0 or op.fAnyOperationsAborted:
            raise OSError(f"Recycle Bin refused (code {r})")
    elif IS_MAC:
        script = ('on run argv\n'
                  '  tell application "Finder" to delete (POSIX file (item 1 of argv) as alias)\n'
                  'end run')
        r = subprocess.run(["osascript", "-e", script, path], capture_output=True, text=True)
        if r.returncode:
            raise OSError((r.stderr or "Finder refused the delete").strip()[:200])
    else:
        gio = shutil.which("gio")
        if not gio:
            raise OSError("No trash command found; turn off trash mode to delete permanently")
        r = subprocess.run([gio, "trash", "--", path], capture_output=True, text=True)
        if r.returncode:
            raise OSError((r.stderr or "gio trash failed").strip()[:200])


def reveal(path):
    """Show a file in the system file manager."""
    if IS_WIN:
        subprocess.Popen(["explorer", "/select," + path.replace('"', "")])
    elif IS_MAC:
        subprocess.Popen(["open", "-R", path])
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(path) or "/"])


def queue_items():
    sizes = {c[0]: c[1] for c in CANDS}
    items = []
    for p, d in STATE["decisions"].items():
        if d == "delete" and not never_delete_reason(p):
            items.append({"path": p, "name": os.path.basename(p), "folder": os.path.dirname(p),
                          "size": sizes.get(p, 0)})
    items.sort(key=lambda x: -x["size"])
    return items


def do_delete(use_recycle):
    results = {"deleted": [], "failed": [], "gone": [], "freed": 0}
    drives = set()
    for item in queue_items():
        p = item["path"]
        try:
            st = os.stat(p)
        except FileNotFoundError:
            results["gone"].append(p)
            STATE["decisions"][p] = "gone"
            continue
        except OSError as e:
            results["failed"].append({"path": p, "error": str(e)})
            continue
        reason = protected_reason(p, getattr(st, "st_file_attributes", 0))
        if stat.S_ISDIR(st.st_mode):
            reason = "it's a folder, not a file"
        if reason:
            results["failed"].append({"path": p, "error": f"Blocked: {reason}"})
            continue
        try:
            if use_recycle:
                recycle(p)
            else:
                if getattr(st, "st_file_attributes", 0) & ATTR_READONLY:
                    os.chmod(p, 0o666)
                os.remove(p)
            results["deleted"].append(p)
            results["freed"] += st.st_size
            STATE["decisions"][p] = "deleted"
            drives.add(os.path.splitdrive(p)[0] + "\\")
        except OSError as e:
            results["failed"].append({"path": p, "error": e.strerror or str(e)})
    STATE["deleted_bytes"] += results["freed"]
    STATE["deleted_count"] += len(results["deleted"])
    save_state()
    results["recycled"] = use_recycle
    results["free"] = {}
    for d in sorted(drives) or [os.path.splitdrive(HOME)[0] + "\\"]:
        try:
            u = shutil.disk_usage(d)
            results["free"][d] = {"free": u.free, "total": u.total}
        except OSError:
            pass
    return results


# ---------------------------------------------------------------- AI summaries
def openrouter_post(body, timeout):
    """POST to OpenRouter; on 401 re-read the key once (it may have been changed) and retry."""
    global AI_KEY
    for attempt in range(2):
        if not AI_KEY:
            raise RuntimeError("No OpenRouter API key. Add one in Settings > AI.")
        req = urllib.request.Request("https://openrouter.ai/api/v1/chat/completions",
                                     data=json.dumps(body).encode(),
                                     headers={"Authorization": "Bearer " + AI_KEY,
                                              "Content-Type": "application/json", "X-Title": APP_NAME})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 0:
                fresh = effective_key()
                if fresh and fresh != AI_KEY:
                    AI_KEY = fresh
                    continue
                raise RuntimeError("OpenRouter rejected the API key (401). Check it in Settings > AI.") from e
            raise


AI_SYSTEM = """You identify files on a Windows PC for a file-cleanup app. The user swipes keep/delete and wants a fast read.
You get a numbered list of files with metadata only (path, size, dates, neighbouring file names). You never see file contents.
Reply with JSON only: {"files": [{"i": <number>, "summary": str, "verdict": str, "impact": str}, ...]} with one entry per file.
- summary: what this file is and which app/game/tool it belongs to. Plain words, about 25 words.
- verdict: exactly one of
  "critical"   = deleting breaks Windows, a driver, or an installed app/game you'd have to reinstall
  "useful"     = the user's own data or something they likely still use (projects, saves, media, active models, VMs in use)
  "not useful" = cache, temp, logs, crash dumps, leftover installers, old updates, duplicates; safe to delete / regenerates
  "unsure"     = you genuinely can't tell what it is
- impact: what happens if it's deleted, about 15 words.
Base it on the path, extension, size and neighbours. Never guess contents from the file name alone; if there's no extension, say what it could plausibly be and that it's unclear."""
SUMMARIES = {}
AI_PENDING = {}
AI_ERRORS = {}
AI_MISSES = {}
CHUNK_LOCK = threading.Lock()
AI_POOL = ThreadPoolExecutor(max_workers=2)
AI_LOCK = threading.Lock()
if os.path.exists(SUMMARY_FILE):
    try:
        with open(SUMMARY_FILE, encoding="utf-8") as f:
            SUMMARIES = json.load(f)
    except Exception:
        SUMMARIES = {}


def save_summaries():
    with AI_LOCK:
        data = json.dumps(SUMMARIES)
    tmp = SUMMARY_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(data)
    os.replace(tmp, SUMMARY_FILE)


CHUNK = 50          # files per summary call
LOOKAHEAD = 15      # start the next chunk when you're this close to the end of the summarised ones


def ai_line(n, c):
    ext = os.path.splitext(c["name"])[1]
    bits = [f"#{n} FILE {c['path']}", f"ext {ext or 'none'}",
            f"{c['size'] / 1048576:.1f} MB ({c['size']} bytes)",
            "attrs " + (", ".join(c["attrs"]) or "normal"),
            "modified " + time.strftime('%Y-%m-%d', time.localtime(c['modified'])),
            "accessed " + time.strftime('%Y-%m-%d', time.localtime(c['accessed']))]
    if c["sameName"]:
        bits.append("same-name: " + ", ".join(x["name"] for x in c["sameName"]))
    if c["biggest"]:
        bits.append("next to it: " + ", ".join(x["name"] for x in c["biggest"]))
    bits.append(f"parent has {c['folderFiles']} files, {c['folderDirs']} subfolders")
    return " | ".join(bits)


def ai_batch_call(cards):
    user = (f"Classify these {len(cards)} files. Every entry is a single FILE, never a folder.\n"
            "Return one result per file, using the same # number.\n\n"
            + "\n".join(ai_line(n + 1, c) for n, c in enumerate(cards)))
    body = {"model": summary_model(), "temperature": 0.2, "provider": {"sort": "throughput"},
            "reasoning": {"enabled": False}, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": AI_SYSTEM}, {"role": "user", "content": user}]}
    t0 = time.time()
    resp = openrouter_post(body, 300)
    ch = resp["choices"][0]
    text = ch["message"]["content"] or ""
    try:
        with open(os.path.join(DATA, "ai_log.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": time.time(), "secs": round(time.time() - t0, 1), "files": len(cards),
                                "finish": ch.get("finish_reason"), "provider": resp.get("provider"),
                                "usage": resp.get("usage")}) + "\n")
    except OSError:
        pass
    m = re.search(r"\{.*\}", text, re.S)
    out = json.loads(m.group(0) if m else text)
    items = out.get("files", out if isinstance(out, list) else [])
    cost = ((resp.get("usage") or {}).get("cost") or 0) / max(1, len(cards))
    results = {}
    for it in items:
        try:
            n = int(str(it.get("i", it.get("n", ""))).lstrip("#"))
        except ValueError:
            continue
        v = str(it.get("verdict", "")).lower().strip()
        results[n] = {"summary": str(it.get("summary", "")).strip(),
                      "verdict": v if v in ("critical", "useful", "not useful", "unsure") else "unsure",
                      "impact": str(it.get("impact", "")).strip(), "model": summary_model(), "cost": cost}
    return results


def ai_chunk_job(cards):
    keys = [summary_key(c["path"], c["size"]) for c in cards]
    results, err = {}, None
    for attempt in range(2):
        try:
            results, err = ai_batch_call(cards), None
            break
        except Exception as e:  # noqa: BLE001
            err = str(e)[:200]
    with AI_LOCK:
        for n, key in enumerate(keys, 1):
            AI_PENDING.pop(key, None)
            res = results.get(n)
            if res and res["summary"]:
                SUMMARIES[key] = res
                AI_ERRORS.pop(key, None)
                AI_MISSES.pop(key, None)
            else:
                AI_MISSES[key] = AI_MISSES.get(key, 0) + 1
                if AI_MISSES[key] >= 2:  # give up after two tries; card shows a retry button
                    AI_ERRORS[key] = {"error": err or "DeepSeek skipped this file twice"}
                # otherwise: uncovered again, so the next chunk picks it up
    save_summaries()
    if cards:  # top up straight away if this batch left gaps near where you are
        threading.Thread(target=ensure_chunks, args=(STATE["cursor"],), daemon=True).start()


def summary_key(path, size):
    return f"{path}|{size}"


def covered(key):
    return key in SUMMARIES or key in AI_PENDING or key in AI_ERRORS


def ensure_chunks(start):
    """If any of the next LOOKAHEAD undecided files has no summary yet, send the next CHUNK of
    unsummarised files to DeepSeek in one call."""
    if not AI_KEY or not CHUNK_LOCK.acquire(blocking=False):
        return
    try:
        _ensure_chunks(start)
    finally:
        CHUNK_LOCK.release()


def _ensure_chunks(start):
    dec = STATE["decisions"]
    i, seen, need = max(0, start), 0, False
    while i < len(CANDS) and seen < LOOKAHEAD:
        p, size = CANDS[i][0], CANDS[i][1]
        if p not in dec:
            seen += 1
            try:
                k = summary_key(p, os.stat(p).st_size)
            except OSError:
                i += 1
                continue
            with AI_LOCK:
                if not covered(k):
                    need = True
                    break
        i += 1
    if not need:
        return
    batch = []
    while i < len(CANDS) and len(batch) < CHUNK:
        if CANDS[i][0] not in dec:
            try:
                c = card(i)
                k = summary_key(c["path"], c["size"])
                with AI_LOCK:
                    if not covered(k):
                        AI_PENDING[k] = True
                        batch.append(c)
            except OSError:
                pass
        i += 1
    if batch:
        AI_POOL.submit(ai_chunk_job, batch)


def request_summary(c):
    """Cached summary, error, or pending. Never blocks."""
    if not ai_ready():
        return {"disabled": True, "reason": "off" if not CONFIG.get("aiEnabled") else "nokey"}
    key = summary_key(c["path"], c["size"])
    with AI_LOCK:
        if key in SUMMARIES:
            return SUMMARIES[key]
        if key in AI_ERRORS:
            return AI_ERRORS[key]
        if key in AI_PENDING:
            return {"pending": True, "batch": True}
    threading.Thread(target=ensure_chunks, args=(c["idx"],), daemon=True).start()
    return {"pending": True, "batch": True}


# ---------------------------------------------------------------- second opinion
SECOND_SYSTEM = """You are the careful second reviewer in a Windows file-cleanup app. A fast model already
labelled this file; you take a longer, more careful look. You only get metadata (path, size, dates, attributes,
neighbouring file and folder names), never the file contents.
Think through: which app/game/tool owns it, whether that app is still installed (judge from the paths),
whether it regenerates or re-downloads, whether it's the user's own irreplaceable data, and whether it's a
duplicate of something nearby. Say plainly when the metadata can't settle it and what the user should check.
Reply with JSON only:
{"verdict": "critical" | "useful" | "not useful" | "unsure",
 "agrees": true | false,            // with the fast model's verdict
 "confidence": "low" | "medium" | "high",
 "what": "what the file is, about 60-90 words",
 "reasons": ["3 to 5 short points behind your verdict"],
 "recommendation": "one sentence: keep / safe to delete / move elsewhere / check X first"}"""
SECONDS = {}
SECOND_PENDING = {}
SECOND_ERRORS = {}
SECOND_LOCK = threading.Lock()
if os.path.exists(SECOND_FILE):
    try:
        with open(SECOND_FILE, encoding="utf-8") as f:
            SECONDS = json.load(f)
    except Exception:
        SECONDS = {}


def second_context(c):
    """Everything on the card plus a wider look at the surroundings (names only)."""
    parent = c["folder"]
    sib, sub, up = [], [], []
    try:
        with os.scandir(parent) as it:
            for n, e in enumerate(it):
                if n >= 120:
                    break
                (sub if e.is_dir(follow_symlinks=False) else sib).append(e.name)
    except OSError:
        pass
    try:
        with os.scandir(os.path.dirname(parent)) as it:
            up = [e.name for n, e in zip(range(60), it)]
    except OSError:
        pass
    fmt = lambda t: time.strftime("%Y-%m-%d %H:%M", time.localtime(t))
    lines = [
        "FILE (a single file, not a folder)",
        f"Path: {c['path']}",
        f"Extension: {os.path.splitext(c['name'])[1] or 'none'}",
        f"Size: {c['size'] / 1048576:.1f} MB ({c['size']} bytes)",
        f"Modified: {fmt(c['modified'])}   Last accessed: {fmt(c['accessed'])}   Created: {fmt(c['created'])}",
        "Attributes: " + (", ".join(c["attrs"]) or "normal"),
        f"Lives under: {c['area']}",
        "App hints: " + (", ".join(c["hints"]) or "none"),
        "Same-name files: " + (", ".join(f"{x['name']} ({x['size'] / 1048576:.1f} MB)" for x in c["sameName"]) or "none"),
        "Biggest neighbours: " + (", ".join(f"{x['name']} ({x['size'] / 1048576:.1f} MB)" for x in c["biggest"]) or "none"),
        f"Parent folder: {c['folderFiles']} files, {c['folderDirs']} subfolders, {c['folderBytes'] / 1048576:.0f} MB total",
        "Files next to it: " + (", ".join(sib) or "none"),
        "Subfolders next to it: " + (", ".join(sub) or "none"),
        "One level up contains: " + (", ".join(up) or "nothing readable"),
    ]
    ai = c.get("ai") or {}
    if ai.get("summary"):
        lines += ["", "FAST MODEL'S TAKE",
                  f"Verdict: {ai.get('verdict')}", f"Summary: {ai.get('summary')}", f"If deleted: {ai.get('impact')}"]
    else:
        lines += ["", "FAST MODEL'S TAKE: none yet"]
    return "\n".join(lines)


def second_call(c):
    body = {"model": second_model(), "reasoning": {"effort": "high"},
            "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": SECOND_SYSTEM},
                         {"role": "user", "content": second_context(c)}]}
    t0 = time.time()
    resp = openrouter_post(body, 600)
    text = resp["choices"][0]["message"]["content"] or ""
    m = re.search(r"\{.*\}", text, re.S)
    out = json.loads(m.group(0) if m else text)
    v = str(out.get("verdict", "")).lower().strip()
    reasons = out.get("reasons") or []
    return {"verdict": v if v in ("critical", "useful", "not useful", "unsure") else "unsure",
            "agrees": bool(out.get("agrees")), "confidence": str(out.get("confidence", "")).lower(),
            "what": str(out.get("what", "")).strip(),
            "reasons": [str(x) for x in reasons][:6] if isinstance(reasons, list) else [str(reasons)],
            "recommendation": str(out.get("recommendation", "")).strip(),
            "model": second_model(), "secs": round(time.time() - t0, 1),
            "cost": (resp.get("usage") or {}).get("cost", 0)}


def second_job(key, c):
    try:
        res = second_call(c)
    except Exception as e:  # noqa: BLE001
        res = {"error": str(e)[:200]}
    with SECOND_LOCK:
        SECOND_PENDING.pop(key, None)
        if "error" not in res:
            SECONDS[key] = res
            data = json.dumps(SECONDS)
        else:
            SECOND_ERRORS[key] = res
    if "error" not in res:
        tmp = SECOND_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(data)
        os.replace(tmp, SECOND_FILE)
    return res


def second_status(c, start=False):
    if not ai_ready() or not second_model():
        return {"disabled": True}
    key = summary_key(c["path"], c["size"])
    with SECOND_LOCK:
        if key in SECONDS:
            return SECONDS[key]
        fut = SECOND_PENDING.get(key)
        if fut is None:
            if not start:
                return SECOND_ERRORS.get(key)
            SECOND_ERRORS.pop(key, None)
            if not ai_ready():
                return {"error": "AI summaries are off. Turn them on in Settings > AI."}
            c["ai"] = request_summary(c)
            SECOND_PENDING[key] = AI_POOL_SECOND.submit(second_job, key, c)
            return {"pending": True}
    if fut.done():
        return fut.result()
    return {"pending": True}


AI_POOL_SECOND = ThreadPoolExecutor(max_workers=4)


# ---------------------------------------------------------------- http
def suggest():
    out = []
    try:
        for e in os.scandir(DOWNLOADS):
            n = e.name.lower()
            if e.is_file() and n.endswith(".csv") and "wiztree" in n:
                s = e.stat()
                out.append({"path": e.path, "name": e.name, "size": s.st_size, "mtime": s.st_mtime})
    except OSError:
        pass
    out.sort(key=lambda x: -x["mtime"])
    return out[:6]


def status_payload():
    q = queue_items() if STATUS["state"] == "ready" else []
    return {**STATUS, "version": VERSION, "count": len(CANDS), "cursor": STATE["cursor"], "source": STATE["source"],
            "options": STATE["options"], "queueCount": len(q), "queueBytes": sum(x["size"] for x in q),
            "kept": sum(1 for d in STATE["decisions"].values() if d == "keep"),
            "parsedKept": STATUS["kept"],
            "deletedBytes": STATE["deleted_bytes"], "deletedCount": STATE["deleted_count"]}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def trusted(self, post):
        """Block other websites from driving this local server.
        Host check stops DNS rebinding; Origin + a non-simple request shape (JSON body or a
        custom header) forces a CORS preflight that this server never approves."""
        port = self.server.server_address[1]
        ok_hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
        if (self.headers.get("Host") or "").lower() not in ok_hosts:
            return False
        origin = self.headers.get("Origin")
        if origin and origin.lower().rstrip("/") not in {"http://" + h for h in ok_hosts}:
            return False
        if post:
            if urlparse(self.path).path == "/api/upload":
                return bool(self.headers.get("X-Filename"))
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            return ctype == "application/json"
        return True

    def do_GET(self):
        if not self.trusted(False):
            return self.send_json({"error": "forbidden"}, 403)
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            with open(os.path.join(ROOT, "index.html"), "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif u.path == "/api/status":
            self.send_json(status_payload())
        elif u.path == "/api/config":
            self.send_json(config_public())
        elif u.path == "/api/suggest":
            self.send_json(suggest())
        elif u.path == "/api/next":
            start = int(q.get("from", [STATE["cursor"]])[0])
            with LOCK:
                c = next_card(start)
            if c:
                c["ai"] = request_summary(c)
                c["second"] = second_status(c)
                threading.Thread(target=ensure_chunks, args=(c["idx"],), daemon=True).start()
            self.send_json(c or {"done": True})
        elif u.path == "/api/second":
            i = int(q.get("idx", ["0"])[0])
            try:
                c = card(i)
            except (OSError, IndexError) as e:
                return self.send_json({"error": str(e)})
            self.send_json(second_status(c, start=bool(q.get("start"))) or {"none": True})
        elif u.path == "/api/summary":
            i = int(q.get("idx", ["0"])[0])
            try:
                c = card(i)
            except (OSError, IndexError) as e:
                return self.send_json({"error": str(e)})
            if q.get("retry"):
                with AI_LOCK:
                    SUMMARIES.pop(summary_key(c["path"], c["size"]), None)
                    AI_ERRORS.clear()  # failed ones get re-batched together
                    AI_MISSES.clear()
            self.send_json(request_summary(c))
        elif u.path == "/api/queue":
            with LOCK:
                self.send_json(queue_items())
        else:
            self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        global AI_KEY
        if not self.trusted(True):
            return self.send_json({"error": "forbidden"}, 403)
        u = urlparse(self.path)
        if u.path == "/api/config":
            b = self.body()
            if isinstance(b.get("onboarded"), bool):
                CONFIG["onboarded"] = b["onboarded"]
            d = b.get("defaults")
            if isinstance(d, dict):
                cur = CONFIG.setdefault("defaults", {})
                try:
                    cur["minMB"] = max(1.0, min(102400.0, float(d.get("minMB", cur.get("minMB", 500)))))
                except (TypeError, ValueError):
                    pass
                if d.get("order") in ("size", "accessed", "modified"):
                    cur["order"] = d["order"]
                for k in ("skipDownloads", "forgetKeeps"):
                    if isinstance(d.get(k), bool):
                        cur[k] = d[k]
            ai = b.get("ai") if isinstance(b.get("ai"), dict) else {}
            if isinstance(ai.get("enabled"), bool):
                CONFIG["aiEnabled"] = ai["enabled"]
            if isinstance(ai.get("apiKey"), str) and ai["apiKey"].strip():
                CONFIG["apiKey"] = ai["apiKey"].strip()[:300]
            if ai.get("clearKey"):
                CONFIG["apiKey"] = ""
            clean = lambda v: re.sub(r"[^A-Za-z0-9._:/~-]", "", str(v).strip())[:120]
            if isinstance(ai.get("model"), str) and clean(ai["model"]):
                CONFIG["model"] = clean(ai["model"])
            if isinstance(ai.get("secondModel"), str):
                CONFIG["secondModel"] = clean(ai["secondModel"])
            save_config()
            AI_KEY = effective_key()
            return self.send_json(config_public())
        if u.path == "/api/config/test":
            b = self.body()
            key = (b.get("apiKey") or effective_key()).strip()
            if not key:
                return self.send_json({"ok": False, "error": "Paste a key first."}, 400)
            try:
                req = urllib.request.Request("https://openrouter.ai/api/v1/key",
                                             headers={"Authorization": "Bearer " + key})
                with urllib.request.urlopen(req, timeout=20) as r:
                    j = json.loads(r.read())
                d = j.get("data") or {}
                return self.send_json({"ok": True, "label": d.get("label") or "key",
                                       "usage": d.get("usage"), "limit": d.get("limit")})
            except urllib.error.HTTPError as e:
                msg = ("OpenRouter rejected that key (401)." if e.code in (401, 403)
                       else f"OpenRouter returned HTTP {e.code}.")
                return self.send_json({"ok": False, "error": msg}, 400)
            except Exception as e:  # noqa: BLE001
                return self.send_json({"ok": False, "error": f"Could not reach OpenRouter: {e}"}, 400)
        if u.path == "/api/upload":
            if STATUS["state"] == "importing":
                return self.send_json({"error": "Already importing"}, 409)
            q = parse_qs(u.query)
            opts = {"minMB": float(q.get("minMB", ["500"])[0]), "order": q.get("order", ["size"])[0],
                    "skipDownloads": q.get("skipDownloads", ["1"])[0] == "1",
                    "forgetKeeps": q.get("forgetKeeps", ["1"])[0] == "1"}
            n = int(self.headers.get("Content-Length") or 0)
            name = self.headers.get("X-Filename", "upload.csv")
            parse_csv(CountingRaw(self.rfile, n), n, name, opts)
            return self.send_json(status_payload())
        b = self.body()
        if u.path == "/api/import":
            if STATUS["state"] == "importing":
                return self.send_json({"error": "Already importing"}, 409)
            p = b.get("path", "").strip().strip('"')
            if not os.path.isfile(p):
                return self.send_json({"error": f"File not found: {p}"}, 400)
            opts = {k: b.get(k) for k in ("minMB", "order", "skipDownloads", "forgetKeeps")}
            f = open(p, "rb")

            def run():
                try:
                    parse_csv(CountingRaw(f, os.path.getsize(p)), os.path.getsize(p), p, opts)
                finally:
                    f.close()
            threading.Thread(target=run, daemon=True).start()
            self.send_json({"ok": True})
        elif u.path == "/api/decide":
            with LOCK:
                i, d = int(b["idx"]), b["decision"]
                if d not in ("keep", "delete") or not 0 <= i < len(CANDS):
                    return self.send_json({"error": "bad request"}, 400)
                p = CANDS[i][0]
                if d == "delete" and never_delete_reason(p):
                    return self.send_json({"error": f"Can't delete this: {never_delete_reason(p)}."}, 400)
                STATE["history"].append([i, p, STATE["decisions"].get(p)])
                STATE["history"] = STATE["history"][-500:]
                STATE["decisions"][p] = d
                STATE["cursor"] = max(STATE["cursor"], i + 1)
                save_state()
            self.send_json(status_payload())
        elif u.path == "/api/undo":
            with LOCK:
                if not STATE["history"]:
                    return self.send_json({"error": "Nothing to undo"}, 400)
                i, p, prev = STATE["history"].pop()
                if prev is None:
                    STATE["decisions"].pop(p, None)
                else:
                    STATE["decisions"][p] = prev
                STATE["cursor"] = i
                save_state()
            self.send_json({"idx": i, **status_payload()})
        elif u.path == "/api/reset_keeps":
            with LOCK:
                STATE["decisions"] = {p: d for p, d in STATE["decisions"].items() if d != "keep"}
                STATE["cursor"], STATE["history"] = 0, []
                save_state()
            self.send_json(status_payload())
        elif u.path == "/api/unqueue":
            with LOCK:
                p = b.get("path")
                if STATE["decisions"].get(p) == "delete":
                    STATE["decisions"][p] = "keep"
                    save_state()
            self.send_json(status_payload())
        elif u.path == "/api/open":
            p = b.get("path", "")
            if os.path.exists(p):
                reveal(p)
            elif os.path.isdir(os.path.dirname(p)):
                reveal(os.path.dirname(p))
            else:
                return self.send_json({"error": "That location no longer exists"}, 404)
            self.send_json({"ok": True})
        elif u.path == "/api/reset":
            mode = b.get("mode")
            if mode == "all":
                with LOCK:
                    for p in (STATE_FILE, CANDS_FILE, SUMMARY_FILE, SECOND_FILE,
                              os.path.join(DATA, "ai_log.jsonl")):
                        try:
                            os.remove(p)
                        except OSError:
                            pass
                    CANDS.clear()
                    STATE.update(source=None, imported_at=None, options={}, cursor=0,
                                 decisions={}, history=[], deleted_bytes=0, deleted_count=0)
                    STATUS.update(state="idle", bytes=0, total=0, rows=0, kept=0, error=None)
                    SUMMARIES.clear()
                    AI_PENDING.clear()
                    AI_ERRORS.clear()
                    AI_MISSES.clear()
                    SECONDS.clear()
                    SECOND_PENDING.clear()
                    SECOND_ERRORS.clear()
                    save_state()
            elif mode == "swipes":
                with LOCK:
                    STATE.update(cursor=0, decisions={}, history=[])
                    save_state()
            else:
                return self.send_json({"error": "Unknown reset mode"}, 400)
            self.send_json(status_payload())
        elif u.path == "/api/delete":
            with LOCK:
                res = do_delete(bool(b.get("recycle")))
            self.send_json(res)
        else:
            self.send_json({"error": "not found"}, 404)


def bind(start_port):
    for port in range(start_port, start_port + 10):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    else:
        raise SystemExit(f"Could not find a free port in {start_port}-{start_port + 9}.")
    try:  # also answer on IPv6 loopback so "localhost" doesn't stall on Windows
        import socket

        class V6(ThreadingHTTPServer):
            address_family = socket.AF_INET6
        threading.Thread(target=V6(("::1", port), Handler).serve_forever, daemon=True).start()
    except OSError:
        pass
    return srv, port


def main():
    ap = argparse.ArgumentParser(description="FileSwipe - swipe through big files and clean up.")
    ap.add_argument("--port", type=int, default=PORT, help="port to listen on (default 8790)")
    ap.add_argument("--no-browser", action="store_true", help="don't open a browser window")
    ap.add_argument("--version", action="version", version=f"{APP_NAME} {VERSION}")
    args = ap.parse_args()
    load_config()
    load_state()
    srv, port = bind(args.port)
    url = f"http://127.0.0.1:{port}/"
    print(f"{APP_NAME} {VERSION} running at {url}")
    print(f"Data folder: {DATA}")
    print("Press Ctrl+C to stop.")
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
