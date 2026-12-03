#!/usr/bin/env python3
"""agent-cleanup: find the files AI coding agents leave behind and move them to the Trash.

Works on macOS (~/.Trash), Linux (freedesktop Trash, ~/.local/share/Trash) and Windows (Recycle Bin).

Subcommands
  scan         Build a plan (a dry run). Nothing is moved. Writes plan JSON + a preview HTML report.
  apply        Move the confirmed plan items to the Trash. Writes a log JSON + the final HTML report.
  restore      Move the items of an earlier run back out of the Trash.
  empty-trash  Permanently delete what a run moved to the Trash (--log), or empty the whole Trash (--all).

Safety model (enforced here, not left to the caller):
  * Nothing is deleted by scan/apply. Items are moved to the Trash, and every move is logged so it
    can be undone with `restore`. The one exception is the Docker build cache in `full` mode,
    which can only be cleared with `docker builder prune`. Permanent deletion only happens through
    `empty-trash --yes`, and only for paths that are inside the Trash.
  * Main repo checkouts are never touched, nor is anything inside them except linked worktrees.
  * Your own agent data is never touched: ~/.claude, ~/.codex, T3 user data (except rotated
    logs), app data folders, credentials and config folders.
  * Worktrees and folders with work that exists nowhere else only move if their id is passed to
    `apply --approve`.
  * The current working directory, any --exclude path, anything a running process holds open, and
    anything an agent session touched within the active window (default 2h) is skipped.
  * `apply` refuses to run without --yes, refuses plans older than one hour, and re-checks every
    item (protection rules + in-use + git state fingerprint) right before moving it.
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import html
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

VERSION = "0.3.0"
SYSTEM = platform.system()  # "Darwin" | "Linux" | "Windows"
IS_MAC, IS_LINUX, IS_WIN = SYSTEM == "Darwin", SYSTEM == "Linux", SYSTEM == "Windows"
MODES = ["working", "worktrees", "full"]
PLAN_MAX_AGE_S = 3600
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
ROTATED_LOG_RE = re.compile(r"\.\d+$")

DEFAULT_REPO_ROOTS = [
    "Documents/GitHub", "Developer", "Projects", "projects", "code", "Code", "src", "dev",
    "repos", "workspace", "work", "git", "GitHub", "source/repos",
]

# category -> (label, minimum mode, one-line description)
CATEGORIES = {
    "agent-temp": ("Agent session temp folders", "working",
                   "Claude Code per-session scratchpads and task output in its temp folder (claude-<uid>)"),
    "build-output": ("Build output in worktrees & scratch", "working",
                     "node_modules, target, .next, dist… inside agent worktrees and scratch folders"),
    "logs": ("Rotated agent logs", "working", "Old rotated T3 trace logs"),
    "plugin-zips": ("Plugin download leftovers", "working", "claude-plugin-*.zip files in the temp folder"),
    "tool-temp": ("Tool temp folders", "working", "Jest and Node compile caches in the system temp folder"),
    "worktree": ("Git worktrees", "worktrees", "Linked git worktrees (main checkouts are never touched)"),
    "scratch": ("T3 scratch folders", "worktrees", "Per-thread scratch folders under ~/.t3/scratch"),
    "xcode": ("Xcode build data", "full", "DerivedData and device support files Xcode re-creates (macOS)"),
    "updates": ("App update downloads", "full", "Auto-updater caches for Codex, Claude, T3, Cursor…"),
    "pkg-cache": ("Package manager caches", "full", "npm, bun, uv, pnpm, yarn, pip download caches"),
    "claude-versions": ("Old Claude Code binaries", "full", "Previous Claude Code versions"),
    "docker": ("Docker build cache", "full", "Cleared with `docker builder prune` (cannot go to Trash)"),
}

BUILD_ALWAYS = {
    "node_modules", ".next", ".turbo", ".nuxt", ".svelte-kit", ".parcel-cache", ".gradle",
    "DerivedData", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".expo",
}
BUILD_IF_IGNORED = {"dist", "build", "out", "coverage", ".cache", ".build", ".output"}
WALK_SKIP = {".git", ".hg", ".svn"}
BUILD_NAMES = BUILD_ALWAYS | BUILD_IF_IGNORED | {"target", ".venv", "venv", "Pods", "__pycache__"}
JUNK_NAMES = {".DS_Store", ".eslintcache", "xcuserdata", ".idea", ".vscode", "Thumbs.db", "desktop.ini", ".swiftpm",
              "Package.resolved", "Cache", "Code Cache", "GPUCache", "Cache_Data", "ShaderCache", "GrShaderCache",
              "DawnCache", "DawnGraphiteCache", "DawnWebGPUCache"}
JUNK_SUFFIXES = (".log", ".tsbuildinfo", ".pyc")
JUNK_PATH_SUFFIXES = (".husky/_",)  # tool-generated folders that are git-ignored by design
CONFIRM_DETAIL = {
    "unsaved-work": "has work that exists nowhere else (default: keep)",
    "recent": "worktree used recently (default: keep)",
    "costly": "slow to get back (default: keep)",
}


# --------------------------------------------------------------------------------------------
# small helpers

def run(cmd, cwd=None, timeout=60):
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace")
        return p.returncode, (p.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 999, str(e)


def git(path, *args, timeout=60):
    # --no-optional-locks: never let a read (e.g. `git status`) rewrite the index of the user's repo
    return run(["git", "--no-optional-locks", "-C", str(path), *args], timeout=timeout)


def inside(p: Path, root: Path) -> bool:
    return p == root or root in p.parents


def overlaps(a: Path, b: Path) -> bool:
    return inside(a, b) or inside(b, a)


def dedupe(paths) -> list[Path]:
    out = []
    for p in paths:
        if p not in out:
            out.append(p)
    return out


def human(n: float) -> str:
    n = float(n)
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


def is_link(entry_or_path) -> bool:
    """Symlink or (on Windows) a junction — never followed, never moved."""
    p = entry_or_path if isinstance(entry_or_path, str) else os.fspath(entry_or_path)
    if os.path.islink(p):
        return True
    isj = getattr(os.path, "isjunction", None)
    return bool(isj and isj(p))


def tree_size(p) -> int:
    total, stack = 0, [os.fspath(p)]
    while stack:
        d = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    if is_link(e.path):
                        continue
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                    else:
                        total += e.stat(follow_symlinks=False).st_size
                except OSError:
                    pass
    return total


def size_of(p: Path) -> int:
    try:
        st = os.lstat(p)
    except OSError:
        return 0
    if not stat.S_ISDIR(st.st_mode):
        return (getattr(st, "st_blocks", 0) * 512) or st.st_size
    if not IS_WIN and shutil.which("du"):
        rc, out = run(["du", "-sk", str(p)], timeout=900)
        try:
            return int(out.split()[0]) * 1024
        except (ValueError, IndexError):
            pass
    return tree_size(p)


def remove_tree(p: Path):
    """Permanent delete (only ever called on paths verified to be inside the Trash)."""
    if os.path.isdir(p) and not is_link(p):
        def onerror(func, path, exc):
            try:
                os.chmod(path, stat.S_IWRITE)
                func(path)
            except OSError:
                pass
        shutil.rmtree(p, onerror=onerror)
    else:
        os.unlink(p)


def newest_mtime(p: Path, depth: int = 1) -> float:
    """Newest mtime of p and its children down to `depth` levels (cheap activity probe)."""
    best = 0.0
    stack = [(p, 0)]
    while stack:
        cur, d = stack.pop()
        try:
            st = os.lstat(cur)
        except OSError:
            continue
        best = max(best, st.st_mtime)
        if d < depth and stat.S_ISDIR(st.st_mode):
            try:
                with os.scandir(cur) as it:
                    for e in it:
                        if e.name in WALK_SKIP or e.name == "node_modules":
                            continue
                        stack.append((Path(e.path), d + 1))
            except OSError:
                pass
    return best


def encode_cwd(p: Path) -> str:
    """How Claude Code names a project folder in ~/.claude/projects and its temp folder."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(p))


def disk(path: Path):
    u = shutil.disk_usage(path)
    return {"total": u.total, "free": u.free, "used": u.used}


def open_in_browser(path: Path):
    try:
        if IS_MAC:
            run(["open", str(path)], timeout=20)
        elif IS_WIN:
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def trash_name(p: Path) -> str:
    return f"{p.parent.name}-{p.name}" if p.parent.name else p.name


def unique_in(folder: Path, base: str) -> Path:
    target, n = folder / base, 1
    while target.exists() or target.is_symlink():
        n += 1
        target = folder / f"{base} {time.strftime('%H.%M.%S')} {n}"
    return target


# --------------------------------------------------------------------------------------------
# Trash backends: macOS ~/.Trash, freedesktop Trash (Linux), Windows Recycle Bin.
# move() returns a record {"from", "to", "info"?} that restore()/purge() understand.

class DirTrash:
    """A plain folder (macOS ~/.Trash, or AGENT_CLEANUP_TRASH in tests). Items are renamed in."""
    label = "Trash"

    def __init__(self, root: Path, system: bool = False):
        self.root, self.system = root, system

    def locations(self) -> list[Path]:
        return [self.root]

    def is_trash_path(self, p: Path) -> bool:
        return p.parent == self.root  # we only ever put items at the top level

    def move(self, p: Path) -> dict:
        self.root.mkdir(parents=True, exist_ok=True)
        target = unique_in(self.root, trash_name(p))
        try:
            os.rename(p, target)
            return {"from": str(p), "to": str(target)}
        except OSError as e:
            # Different volume on macOS: let the system put it in that volume's Trash.
            if self.system and IS_MAC and e.errno == errno.EXDEV and shutil.which("trash"):
                rc, out = run(["trash", str(p)], timeout=600)
                if rc == 0:
                    return {"from": str(p), "to": "(system Trash on the item's own volume)"}
                raise OSError(f"trash command failed: {out}")
            raise

    def empty_all(self) -> tuple[bool, str]:
        if self.system and IS_MAC:
            rc, out = run(["osascript", "-e", 'tell application "Finder" to empty trash'], timeout=120)
            if rc == 0:
                return True, "Finder emptied the Trash."
            if "-1743" in out or "not allowed" in out.lower():
                return False, ("macOS blocked it: allow this app to control Finder in System Settings → "
                               "Privacy & Security → Automation, or empty the Trash from the Dock.")
            if rc == 999:
                return False, "Finder didn't answer — macOS is probably showing a permission prompt. Allow it, then try again."
            return False, f"Finder couldn't empty the Trash: {out or rc}"
        for e in safe_iterdir(self.root):
            remove_tree(e)
        return True, f"Emptied {self.root}."

    def size_all(self) -> int | None:
        try:
            list(os.scandir(self.root))
        except OSError:
            return None  # macOS privacy protection: the Trash can't be listed without Full Disk Access
        return size_of(self.root)

    def empty_all_note(self) -> str:
        if self.system and IS_MAC:
            return "Asks Finder to empty the Trash; macOS asks once for permission to control Finder."
        return ""


class FreedesktopTrash:
    """The XDG Trash spec used by GNOME, KDE, Xfce…: $XDG_DATA_HOME/Trash/{files,info}."""
    label = "Trash"

    def __init__(self, data_home: Path):
        self.home_trash = data_home / "Trash"
        self.data_home = data_home
        self.used: list[Path] = [self.home_trash]

    def locations(self) -> list[Path]:
        return self.used

    def is_trash_path(self, p: Path) -> bool:
        files = p.parent
        if files.name != "files":
            return False
        base = files.parent
        return base == self.home_trash or base.name.startswith(".Trash-") or base.parent.name == ".Trash"

    def _trash_for(self, p: Path) -> tuple[Path, Path | None]:
        self.data_home.mkdir(parents=True, exist_ok=True)
        dev = os.lstat(p).st_dev
        if dev == os.stat(self.data_home).st_dev:
            return self.home_trash, None
        top = p
        while top.parent != top and os.lstat(top.parent).st_dev == dev:
            top = top.parent
        trash = top / f".Trash-{os.getuid()}"
        if trash not in self.used:
            self.used.append(trash)
        return trash, top

    def move(self, p: Path) -> dict:
        trash, topdir = self._trash_for(p)
        files, info = trash / "files", trash / "info"
        for d in (trash, files, info):
            d.mkdir(mode=0o700, parents=True, exist_ok=True)
        base, n = p.name, 1
        while True:
            name = base if n == 1 else f"{base}.{n}"
            info_path = info / f"{name}.trashinfo"
            if not (files / name).exists():
                try:
                    fd = os.open(info_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    break
                except FileExistsError:
                    pass
            n += 1
        orig = os.path.relpath(p, topdir) if topdir else str(p)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f"[Trash Info]\nPath={quote(orig, safe='/')}\nDeletionDate={time.strftime('%Y-%m-%dT%H:%M:%S')}\n")
        try:
            os.rename(p, files / name)
        except OSError:
            info_path.unlink()
            raise
        return {"from": str(p), "to": str(files / name), "info": str(info_path)}

    def empty_all(self) -> tuple[bool, str]:
        if shutil.which("gio"):
            rc, out = run(["gio", "trash", "--empty"], timeout=600)
            if rc == 0:
                return True, "Emptied the Trash (gio trash --empty)."
        for sub in ("files", "info", "expunged"):
            for e in safe_iterdir(self.home_trash / sub):
                remove_tree(e)
        return True, f"Emptied {self.home_trash}."

    def size_all(self) -> int | None:
        return size_of(self.home_trash / "files") if (self.home_trash / "files").exists() else 0

    def empty_all_note(self) -> str:
        return ""


def parse_recycle_info(data: bytes) -> tuple[str, int, int]:
    """Parse a Windows Recycle Bin $I file -> (original path, size, FILETIME of deletion)."""
    version = int.from_bytes(data[0:8], "little")
    size = int.from_bytes(data[8:16], "little")
    filetime = int.from_bytes(data[16:24], "little")
    if version >= 2:
        n = int.from_bytes(data[24:28], "little")
        path = data[28:28 + 2 * n].decode("utf-16-le", errors="replace")
    else:
        path = data[24:24 + 520].decode("utf-16-le", errors="replace")
    return path.split("\x00")[0], size, filetime


class WindowsRecycleBin:
    """Windows Recycle Bin through the Shell API (undoable). Items land in <drive>\\$Recycle.Bin\\<SID>."""
    label = "Recycle Bin"

    def locations(self) -> list[Path]:
        return []

    def is_trash_path(self, p: Path) -> bool:
        return p.name.startswith("$R") and any(part.lower() == "$recycle.bin" for part in p.parts)

    @staticmethod
    def _shell_delete(path: str) -> int:
        import ctypes
        from ctypes import wintypes

        class SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                        ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_uint16), ("fAnyOperationsAborted", wintypes.BOOL),
                        ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]
        FO_DELETE, FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI = 3, 0x4, 0x10, 0x40, 0x400
        FOF_WANTNUKEWARNING = 0x4000  # if it's too big for the Recycle Bin, warn instead of silently deleting
        op = SHFILEOPSTRUCTW(None, FO_DELETE, path + "\0", None,
                             FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI | FOF_WANTNUKEWARNING,
                             False, None, None)
        rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        return -1 if op.fAnyOperationsAborted else rc

    @staticmethod
    def _find(p: Path, since: float) -> tuple[str, str] | None:
        bin_root = Path(p.anchor) / "$Recycle.Bin"
        best = None
        for sid in safe_iterdir(bin_root):
            for f in safe_iterdir(sid):
                if not f.name.startswith("$I"):
                    continue
                try:
                    if f.stat().st_mtime < since:
                        continue
                    orig, _, _ = parse_recycle_info(f.read_bytes())
                except OSError:
                    continue
                if os.path.normcase(orig) == os.path.normcase(str(p)):
                    if best is None or f.stat().st_mtime > best[0]:
                        best = (f.stat().st_mtime, f)
        if not best:
            return None
        info = best[1]
        return str(info.with_name("$R" + info.name[2:])), str(info)

    def move(self, p: Path) -> dict:
        # Renaming fails on Windows while any program has a file (or its working directory) inside,
        # so a rename-and-back is a reliable "is anything using this?" probe before recycling.
        probe = p.with_name(p.name + ".agent-cleanup-probe")
        os.rename(p, probe)
        try:
            os.rename(probe, p)
        except OSError as e:
            raise OSError(f"in use; it was left at {probe}: {e}")
        started = time.time() - 5
        rc = self._shell_delete(str(p))
        if rc != 0 or p.exists():
            raise OSError(f"the Recycle Bin refused it (code {rc})")
        found = self._find(p, started)
        if not found:
            return {"from": str(p), "to": "(Recycle Bin)"}
        return {"from": str(p), "to": found[0], "info": found[1]}

    def empty_all(self) -> tuple[bool, str]:
        import ctypes
        SHERB_NOCONFIRMATION, SHERB_NOPROGRESSUI, SHERB_NOSOUND = 0x1, 0x2, 0x4
        rc = ctypes.windll.shell32.SHEmptyRecycleBinW(None, None, SHERB_NOCONFIRMATION | SHERB_NOPROGRESSUI | SHERB_NOSOUND)
        rc &= 0xFFFFFFFF
        if rc in (0, 0x8000FFFF):  # S_OK, or E_UNEXPECTED when it was already empty
            return True, "Emptied the Recycle Bin."
        return False, f"Windows couldn't empty the Recycle Bin (HRESULT 0x{rc:08X})."

    def size_all(self) -> int | None:
        import ctypes

        class SHQUERYRBINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint32), ("i64Size", ctypes.c_int64), ("i64NumItems", ctypes.c_int64)]
        info = SHQUERYRBINFO()
        info.cbSize = ctypes.sizeof(SHQUERYRBINFO)
        if ctypes.windll.shell32.SHQueryRecycleBinW(None, ctypes.byref(info)) != 0:
            return None
        return int(info.i64Size)

    def empty_all_note(self) -> str:
        return ""


def make_trash(home: Path, data_home: Path):
    override = os.environ.get("AGENT_CLEANUP_TRASH")
    if override:
        return DirTrash(Path(override))
    if IS_WIN:
        return WindowsRecycleBin()
    if IS_MAC:
        return DirTrash(home / ".Trash", system=True)
    return FreedesktopTrash(data_home)


def safe_iterdir(p: Path):
    try:
        return sorted(p.iterdir())
    except OSError:
        return []


# --------------------------------------------------------------------------------------------
# context: where things live + protection rules

class Ctx:
    def __init__(self, extra_roots=(), excludes=(), active_window_h=2.0, min_size_mb=1.0, recent_days=7.0):
        env = os.environ
        self.home = Path(env.get("AGENT_CLEANUP_HOME") or Path.home()).resolve()
        h = self.home

        # Per-OS data / cache / config homes.
        if IS_WIN:
            self.local = Path(env.get("LOCALAPPDATA") or h / "AppData" / "Local").resolve()
            self.roaming = Path(env.get("APPDATA") or h / "AppData" / "Roaming").resolve()
            self.cache_home = self.data_home = self.local
            self.config_home = self.roaming
        elif IS_MAC:
            self.cache_home = h / "Library" / "Caches"
            self.data_home = h / "Library" / "Application Support"
            self.config_home = h / ".config"
        else:
            self.cache_home = Path(env.get("XDG_CACHE_HOME") or h / ".cache").resolve()
            self.data_home = Path(env.get("XDG_DATA_HOME") or h / ".local" / "share").resolve()
            self.config_home = Path(env.get("XDG_CONFIG_HOME") or h / ".config").resolve()

        # Claude Code's temp root is $CLAUDE_CODE_TMPDIR, else /tmp (on Windows "\tmp" on the current
        # drive), with a per-user folder named claude-<uid> (claude-0 on Windows, which has no uid).
        self.uid_dir = f"claude-{os.getuid()}" if hasattr(os, "getuid") else "claude-0"
        if env.get("AGENT_CLEANUP_TMP_ROOT"):
            roots = [Path(env["AGENT_CLEANUP_TMP_ROOT"])]
        else:
            roots = [Path(env["CLAUDE_CODE_TMPDIR"])] if env.get("CLAUDE_CODE_TMPDIR") else []
            if IS_WIN:
                drives = [h.anchor, Path.cwd().anchor, env.get("SystemDrive", "C:") + "\\"]
                roots += [Path(d) / "tmp" for d in drives if d]
            else:
                roots.append(Path("/tmp"))
        self.tmp_roots = dedupe(r.resolve() for r in roots)
        self.claude_tmps = [r / self.uid_dir for r in self.tmp_roots]
        self.tmpdir = Path(tempfile.gettempdir()).resolve()
        self.trash = make_trash(h, self.data_home)
        self.state = Path(env.get("AGENT_CLEANUP_STATE") or h / ".agent-cleanup")

        self.repo_roots = [h / r for r in DEFAULT_REPO_ROOTS] + [Path(r).expanduser().resolve() for r in extra_roots]
        self.scratch_roots = [h / ".t3" / "scratch"]
        self.agent_wt_roots = [h / ".t3" / "worktrees", h / ".codex" / "worktrees", h / ".claude" / "worktrees"]
        self.t3_logs = h / ".t3" / "userdata" / "logs"
        self.excludes = [Path(os.getcwd()).resolve()] + [Path(e).expanduser().resolve() for e in excludes if e]
        self.window = active_window_h * 3600
        self.min_size = int(min_size_mb * 1_000_000)
        self.recent_days = recent_days
        self.now = time.time()
        self.claude_projects = h / ".claude" / "projects"
        self.main_repos: list[Path] = []
        self.scratch_clones: list[Path] = []
        self.linked: dict[Path, dict] = {}
        self.open_files: list[tuple[str, str, str]] | None = None  # (path, command, pid)

        # Never remove these, and never remove anything that contains them.
        self.never_ancestor = dedupe([
            Path(h.anchor), h, *self.tmp_roots, *self.claude_tmps, self.tmpdir, self.state,
            h / "Documents", h / "Desktop", h / "Downloads", h / ".cache", h / ".npm", h / ".bun",
            h / ".local", h / ".local" / "share", self.cache_home, self.data_home, self.config_home,
            *self.trash.locations(), *self.repo_roots, *self.scratch_roots, *self.agent_wt_roots,
        ])
        if IS_MAC:
            self.never_ancestor += [h / "Library", h / "Library" / "Developer"]
        if IS_LINUX:
            self.never_ancestor += [Path("/var/tmp")]
        if IS_WIN:
            self.never_ancestor += [h / "AppData", self.local, self.roaming, h / "source"]
        # Never remove anything inside these (unless it is inside an allowed area of its category).
        self.protected_subtrees = [
            h / ".claude", h / ".codex", h / ".t3" / "userdata", h / ".t3" / "tools",
            h / ".ssh", h / ".aws", h / ".gnupg", h / ".kube", h / ".docker", h / ".colima", h / ".azure",
            self.config_home,
        ]
        if IS_MAC:
            self.protected_subtrees += [self.data_home, h / "Library" / "Mobile Documents", h / "Library" / "Keychains"]
        if IS_LINUX:
            self.protected_subtrees += [self.data_home, h / ".mozilla", h / ".pki", h / ".var"]
        if IS_WIN:
            self.protected_subtrees += [self.roaming, self.local, h / "OneDrive"]

    # ---- per-OS storage points ---------------------------------------------------------------
    def pkg_caches(self) -> list[Path]:
        h = self.home
        if IS_WIN:
            L = self.local
            return [L / "npm-cache" / "_cacache", h / ".bun" / "install" / "cache", L / "uv" / "cache",
                    L / "pnpm" / "store", L / "pnpm-cache", L / "Yarn" / "Cache", L / "pip" / "Cache"]
        if IS_MAC:
            c = self.cache_home
            return [h / ".npm" / "_cacache", h / ".bun" / "install" / "cache", h / ".cache" / "uv", c / "uv",
                    h / "Library" / "pnpm" / "store", c / "pnpm", c / "Yarn", c / "pip"]
        c, d = self.cache_home, self.data_home
        return [h / ".npm" / "_cacache", h / ".bun" / "install" / "cache", c / "uv", d / "pnpm" / "store",
                c / "pnpm", c / "yarn", c / "pip"]

    def updater_caches(self) -> list[Path]:
        c = self.cache_home
        out = sorted(c.glob("*-updater")) if c.is_dir() else []
        if IS_MAC:
            out += [c / "com.openai.codex" / "org.sparkle-project.Sparkle"] + (sorted(c.glob("*.ShipIt")) if c.is_dir() else [])
        return out

    def claude_versions_dirs(self) -> list[Path]:
        dirs = [self.home / ".local" / "share" / "claude" / "versions"]
        if IS_WIN:
            dirs.append(self.local / "claude" / "versions")
        return dirs

    # ---- discovery -------------------------------------------------------------------------
    def discover_repos(self):
        found = set()
        for root in self.repo_roots + self.agent_wt_roots + self.scratch_roots:
            if root.is_dir():
                found |= find_git_checkouts(root, maxdepth=3)
        mains = set()
        for p in found:
            m = main_of(p)
            if m:
                mains.add(m)
        for m in mains:
            for wt in worktree_list(m):
                if wt["path"] != m:
                    wt["main"] = str(m)
                    self.linked[wt["path"]] = wt
        agent_areas = self.scratch_roots + self.claude_tmps
        self.main_repos = sorted(m for m in mains if not any(inside(m, a) for a in agent_areas))
        self.scratch_clones = sorted(m for m in mains if any(inside(m, a) for a in agent_areas))

    # ---- activity ----------------------------------------------------------------------------
    def load_open_files(self):
        """Which files/folders running programs hold open: lsof on macOS, /proc on Linux.
        Windows has no cheap equivalent; there a move fails on its own while something is in use."""
        self.open_files = []
        prefixes = tuple(str(r) + os.sep for r in dedupe([*self.tmp_roots, self.home, self.tmpdir]))
        me = str(os.getpid())
        if IS_LINUX and os.path.isdir("/proc"):
            for pid in os.listdir("/proc"):
                if not pid.isdigit() or pid == me:
                    continue
                try:
                    with open(f"/proc/{pid}/comm", encoding="utf-8", errors="replace") as f:
                        cmd = f.read().strip()
                except OSError:
                    continue
                links = [f"/proc/{pid}/cwd"]
                try:
                    links += [f"/proc/{pid}/fd/{fd}" for fd in os.listdir(f"/proc/{pid}/fd")]
                except OSError:
                    pass
                for link in links:
                    try:
                        target = os.readlink(link)
                    except OSError:
                        continue
                    if target.startswith(prefixes):
                        self.open_files.append((target, cmd, pid))
            return
        if IS_WIN or not shutil.which("lsof"):
            return
        rc, out = run(["lsof", "-n", "-P", "-w", "-F", "pcn"], timeout=120)
        pid = cmd = ""
        for line in out.splitlines():
            tag, val = line[:1], line[1:]
            if tag == "p":
                pid = val
            elif tag == "c":
                cmd = val
            elif tag == "n" and val.startswith(prefixes) and pid != me:
                self.open_files.append((val, cmd, pid))

    def in_use(self, p: Path) -> str | None:
        if self.open_files is None:
            self.load_open_files()
        root = str(p)
        for path, cmd, pid in self.open_files:
            if path == root or path.startswith(root + os.sep):
                return f"open in a running process: {cmd} (pid {pid})"
        return None

    def recently_used(self, p: Path) -> str | None:
        """Return a reason string if an agent session or a write touched p within the window."""
        busy = self.in_use(p)
        if busy:
            return busy
        if self.window <= 0:
            return None
        cutoff = self.now - self.window
        enc = encode_cwd(p)
        if self.claude_projects.is_dir():
            try:
                for d in self.claude_projects.iterdir():
                    if d.name == enc or d.name.startswith(enc + "-"):
                        for f in d.glob("*.jsonl"):
                            try:
                                if f.stat().st_mtime > cutoff:
                                    return "an agent session used it in the last %.0fh" % (self.window / 3600)
                            except OSError:
                                pass
            except OSError:
                pass
        if newest_mtime(p, depth=1) > cutoff:
            return "files changed in the last %.0fh" % (self.window / 3600)
        return None

    def session_active(self, sess: Path) -> str | None:
        busy = self.in_use(sess)
        if busy:
            return busy
        if self.window <= 0:
            return None
        cutoff = self.now - self.window
        transcript = self.claude_projects / sess.parent.name / f"{sess.name}.jsonl"
        try:
            if transcript.stat().st_mtime > cutoff:
                return "session transcript updated in the last %.0fh" % (self.window / 3600)
        except OSError:
            pass
        if newest_mtime(sess, depth=2) > cutoff:
            return "files changed in the last %.0fh" % (self.window / 3600)
        return None

    # ---- protection --------------------------------------------------------------------------
    def allowed_roots(self, cat: str) -> list[Path]:
        h = self.home
        return {
            "agent-temp": self.claude_tmps,
            "plugin-zips": dedupe([*self.tmp_roots, self.tmpdir]),
            "build-output": list(self.linked) + self.scratch_roots,
            "logs": [self.t3_logs],
            "tool-temp": [self.tmpdir],
            "worktree": list(self.linked),
            "scratch": self.scratch_roots,
            "xcode": [h / "Library/Developer/Xcode/DerivedData", h / "Library/Developer/Xcode/iOS DeviceSupport"],
            "updates": [self.cache_home],
            "pkg-cache": dedupe(p.parent for p in self.pkg_caches()),
            "claude-versions": self.claude_versions_dirs(),
        }.get(cat, [])

    def violation(self, p: Path, cat: str) -> str | None:
        """Why p must not be moved, or None if it is safe for this category."""
        try:
            st = os.lstat(p)
        except OSError:
            return "no longer exists"
        if stat.S_ISLNK(st.st_mode) or is_link(p):
            return "is a symlink or junction"
        for ex in self.excludes:
            if overlaps(p, ex):
                return f"overlaps the current session / excluded path {ex}"
        for anc in self.never_ancestor:
            if inside(anc, p):
                return f"would remove protected location {anc}"
        allowed = self.allowed_roots(cat)
        # Cache categories must be exactly a known cache folder, not just "somewhere in AppData/Library".
        if cat == "updates" and p not in dedupe(self.updater_caches()):
            return "not a known app-updater cache"
        if cat == "pkg-cache" and p not in dedupe(self.pkg_caches()):
            return "not a known package-manager cache"
        if cat == "claude-versions" and p.parent not in self.claude_versions_dirs():
            return "not inside a Claude Code versions folder"
        for sub in self.protected_subtrees:
            if inside(p, sub):
                if cat == "logs" and not (inside(p, self.t3_logs) and ROTATED_LOG_RE.search(p.name)):
                    return f"inside protected folder {sub}"
                if cat in ("worktree", "build-output") and any(inside(p, r) and p != r for r in self.agent_wt_roots):
                    continue  # agent worktree folders (e.g. ~/.codex/worktrees) are fair game
                if any(inside(p, r) and p != r and inside(r, sub) for r in allowed):
                    continue  # an allowed cache/temp area inside a protected folder (e.g. %LOCALAPPDATA%\npm-cache)
                return f"inside protected folder {sub}"
        for repo in self.main_repos:
            if inside(repo, p):
                return f"is or contains the main repo {repo}"
            if inside(p, repo) and not any(inside(p, wt) for wt in self.linked if wt != repo):
                return f"inside the main repo {repo}"
        if cat == "worktree":
            if p not in self.linked:
                return "is not a linked git worktree"
            return None
        if cat == "scratch":
            if p.parent not in self.scratch_roots:
                return "is not a direct child of a scratch root"
            return None
        roots = self.allowed_roots(cat)
        if not any(inside(p, r) and p != r for r in roots):
            return "outside the allowed area for this category"
        return None


# --------------------------------------------------------------------------------------------
# git

def find_git_checkouts(root: Path, maxdepth: int) -> set[Path]:
    out, stack = set(), [(root, 0)]
    while stack:
        d, depth = stack.pop()
        if (d / ".git").exists():
            out.add(d.resolve())
            continue
        if depth >= maxdepth:
            continue
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.is_dir(follow_symlinks=False) and e.name not in WALK_SKIP and e.name != "node_modules" \
                            and not (e.name.startswith(".") and depth > 0) and e.name not in ("Library", "AppData"):
                        stack.append((Path(e.path), depth + 1))
        except OSError:
            pass
    return out


def main_of(p: Path) -> Path | None:
    rc, out = git(p, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if rc != 0 or not out:
        return None
    common = Path(out).resolve()
    return common.parent if common.name == ".git" else common


def worktree_list(main: Path) -> list[dict]:
    rc, out = git(main, "worktree", "list", "--porcelain")
    if rc != 0:
        return []
    res, cur = [], {}
    for line in out.splitlines() + [""]:
        if not line:
            if cur:
                res.append(cur)
            cur = {}
            continue
        key, _, val = line.partition(" ")
        if key == "worktree":
            cur["path"] = Path(val).resolve()
        elif key == "branch":
            cur["branch"] = val.removeprefix("refs/heads/")
        elif key in ("locked", "prunable", "detached", "bare"):
            cur[key] = val or True
        elif key == "HEAD":
            cur["head"] = val
    return res


def repo_state(path: Path, linked: bool) -> dict:
    """Git facts for one checkout, the list of risks, and a fingerprint of its state."""
    _, branch = git(path, "rev-parse", "--abbrev-ref", "HEAD")
    rc_head, head = git(path, "rev-parse", "HEAD")
    _, status = git(path, "status", "--porcelain=v1", "--untracked-files=normal")
    lines = [l for l in status.splitlines() if l.strip()]
    _, ign = git(path, "status", "--porcelain=v1", "--ignored=traditional", "--untracked-files=normal")
    personal = []
    for l in ign.splitlines():
        if not l.startswith("!! "):
            continue
        rel = l[3:].strip().strip('"').rstrip("/")
        if any(pt in BUILD_NAMES or pt in JUNK_NAMES for pt in rel.split("/")) or rel.endswith(JUNK_SUFFIXES) \
                or rel.endswith(JUNK_PATH_SUFFIXES):
            continue
        personal.append(rel)
    untracked = sum(1 for l in lines if l.startswith("??"))
    modified = len(lines) - untracked
    _, remotes = git(path, "remote")
    has_remote = bool(remotes.strip())
    unpushed = 0
    if rc_head == 0:
        args = ["rev-list", "--count", "HEAD", "--not", "--remotes"] if has_remote else ["rev-list", "--count", "HEAD"]
        rc, out = git(path, *args)
        unpushed = int(out) if rc == 0 and out.isdigit() else 0
    _, stashes = git(path, "stash", "list")
    stash_n = len([s for s in stashes.splitlines() if s.strip()])
    detached = branch == "HEAD"
    orphaned = False
    if detached and rc_head == 0:
        _, contains = git(path, "branch", "-a", "--contains", "HEAD")
        orphaned = not contains.strip()
    _, last = git(path, "log", "-1", "--format=%cr · %s")

    risks = []
    if modified:
        risks.append(f"{modified} changed file(s) not committed")
    if untracked:
        risks.append(f"{untracked} untracked file(s)")
    if not linked and unpushed:
        risks.append(f"{unpushed} commit(s) not on any remote" + ("" if has_remote else " (no remote configured)"))
    if not linked and stash_n:
        risks.append(f"{stash_n} stash(es)")
    if linked and orphaned:
        risks.append("detached HEAD with commits not on any branch")
    if personal:
        risks.append(f"{len(personal)} git-ignored item(s) that aren't build output, e.g. {', '.join(personal[:3])}")
    info = {
        "path": str(path), "branch": branch, "head": head[:12] if rc_head == 0 else None,
        "modified": modified, "untracked": untracked, "unpushed": unpushed, "stashes": stash_n,
        "has_remote": has_remote, "linked": linked, "last_commit": last, "risks": risks,
        "status_preview": lines[:15], "ignored_personal": personal[:20],
    }
    if linked and unpushed:
        info["note"] = f"{unpushed} commit(s) not pushed — they stay safe on branch '{branch}' in the main repo"
    info["fingerprint"] = hashlib.sha1((head + "\n" + status).encode()).hexdigest()
    return info


def loose_files(root: Path, skip_roots, limit=5000) -> list[tuple[str, int, float]]:
    """Files under root that are not in a git checkout, not build output and not OS junk."""
    skip = set(skip_roots)
    out, stack = [], [root]
    while stack and len(out) < limit:
        d = stack.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            p = Path(e.path)
            if e.is_symlink() or e.name in JUNK_NAMES:
                continue
            if e.is_dir():
                if e.name in WALK_SKIP or e.name in BUILD_NAMES or p in skip:
                    continue
                stack.append(p)
            elif e.is_file() and not e.name.endswith(JUNK_SUFFIXES):
                try:
                    st = e.stat()
                except OSError:
                    continue
                out.append((str(p.relative_to(root)), st.st_size, st.st_mtime))
    return out


def container_state(p: Path, cat: str, ctx: Ctx) -> list[dict]:
    if cat == "worktree":
        return [repo_state(p, linked=True)]
    checkouts = sorted(find_git_checkouts(p, maxdepth=3))
    states = [repo_state(r, linked=(r in ctx.linked)) for r in checkouts]
    loose = loose_files(p, checkouts)
    if loose:
        total = sum(f[1] for f in loose)
        biggest = [f[0] for f in sorted(loose, key=lambda f: -f[1])[:3]]
        states.append({
            "path": str(p), "label": "files outside git", "linked": False, "modified": 0, "untracked": len(loose),
            "risks": [f"{len(loose)} file(s) ({human(total)}) not in any git repo, e.g. {', '.join(biggest)}"],
            "loose_preview": [f[0] for f in loose[:20]],
            "fingerprint": hashlib.sha1(json.dumps(sorted(loose)).encode()).hexdigest(),
        })
    return states


def last_activity(p: Path) -> float:
    t = newest_mtime(p, depth=2)
    rc, gd = git(p, "rev-parse", "--absolute-git-dir")
    if rc == 0:
        for f in ("HEAD", "logs/HEAD"):  # written by checkout/commit/reset, not by reads
            try:
                t = max(t, (Path(gd) / f).stat().st_mtime)
            except OSError:
                pass
    return t


def ago(sec: float) -> str:
    return f"{sec / 3600:.0f} hours" if sec < 48 * 3600 else f"{sec / 86400:.0f} days"


def fingerprint(states: list[dict]) -> str:
    return hashlib.sha1("|".join(s["fingerprint"] for s in states).encode()).hexdigest()


# --------------------------------------------------------------------------------------------
# scanning

def item(cat, paths, reason, **kw):
    d = {"id": None, "category": cat, "paths": [str(p) for p in paths], "reason": reason, "size": 0,
         "needs_confirm": False, "confirm": None, "risks": [], "git": [], "fingerprint": None, "parent": None,
         "kind": "trash"}
    d.update(kw)
    return d


def scan_agent_temp(ctx: Ctx, skipped):
    out = []
    projects = [proj for ct in ctx.claude_tmps for proj in safe_iterdir(ct)]
    for proj in projects:
        if not proj.is_dir() or is_link(proj):
            continue
        for sess in safe_iterdir(proj):
            if not sess.is_dir() or sess.is_symlink() or not UUID_RE.match(sess.name):
                continue
            why = ctx.session_active(sess)
            if why:
                skipped.append({"path": str(sess), "reason": f"in use: {why}"})
                continue
            out.append(item("agent-temp", [sess], f"Claude Code session temp for {proj.name[:60]}"))
    return out


def scan_plugin_zips(ctx: Ctx, skipped):
    zips = [z for root in ctx.allowed_roots("plugin-zips") if root.is_dir() for z in sorted(root.glob("claude-plugin-*.zip"))
            if z.is_file() and not z.is_symlink() and z.stat().st_mtime < ctx.now - 3600]
    return [item("plugin-zips", zips, f"{len(zips)} leftover plugin download zip(s)")] if zips else []


def scan_logs(ctx: Ctx, skipped):
    if not ctx.t3_logs.is_dir():
        return []
    logs = [f for f in ctx.t3_logs.rglob("*") if f.is_file() and not f.is_symlink() and ROTATED_LOG_RE.search(f.name)]
    return [item("logs", logs, f"{len(logs)} rotated T3 log file(s); current logs are kept")] if logs else []


def scan_tool_temp(ctx: Ctx, skipped):
    if not ctx.tmpdir or not ctx.tmpdir.is_dir():
        return []
    out = []
    for p in sorted(list(ctx.tmpdir.glob("jest_*")) + [ctx.tmpdir / "node-compile-cache"]):
        if p.is_dir() and not p.is_symlink():
            if ctx.recently_used(p):
                skipped.append({"path": str(p), "reason": "recently used"})
                continue
            out.append(item("tool-temp", [p], "Regenerated automatically by Jest / Node"))
    return out


def build_dir_ok(p: Path) -> bool:
    name = p.name
    parent = p.parent
    if name in BUILD_ALWAYS:
        kind = "always"
    elif name == "target" and ((parent / "Cargo.toml").exists() or (p / "CACHEDIR.TAG").exists()):
        kind = "always"
    elif name in (".venv", "venv") and (p / "pyvenv.cfg").exists():
        kind = "always"
    elif name == "Pods" and (parent / "Podfile").exists():
        kind = "always"
    elif name in BUILD_IF_IGNORED:
        kind = "ignored"
    else:
        return False
    rc_ign, _ = git(parent, "check-ignore", "-q", name)
    in_git = rc_ign in (0, 1)
    if in_git:
        _, tracked = git(parent, "ls-files", "--", name, timeout=60)
        if tracked.strip():
            return False  # something under it is committed: it is source, not output
    if kind == "ignored":
        return in_git and rc_ign == 0
    return True


def find_build_dirs(root: Path, maxdepth=7) -> list[Path]:
    out, stack = [], [(root, 0)]
    while stack:
        d, depth = stack.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            if not e.is_dir(follow_symlinks=False) or e.name in WALK_SKIP:
                continue
            p = Path(e.path)
            if e.name in BUILD_ALWAYS or e.name in BUILD_IF_IGNORED or e.name in ("target", ".venv", "venv", "Pods"):
                if build_dir_ok(p):
                    out.append(p)
                    continue
            if depth + 1 < maxdepth:
                stack.append((p, depth + 1))
    return out


def scan_containers(ctx: Ctx, level: int, skipped):
    """Linked worktrees + scratch folders: whole-folder items (worktrees mode) and build output inside."""
    containers = []  # (path, category)
    agent_areas = ctx.scratch_roots + ctx.claude_tmps
    for wt_path, wt in sorted(ctx.linked.items()):
        if any(inside(wt_path, a) for a in agent_areas):
            continue  # covered by the scratch / temp folder that holds it
        if wt.get("prunable") or not wt_path.exists():
            skipped.append({"path": str(wt_path), "reason": "worktree folder already gone (run `git worktree prune` in its repo)"})
            continue
        if wt.get("locked"):
            skipped.append({"path": str(wt_path), "reason": "worktree is locked (`git worktree lock`)"})
            continue
        containers.append((wt_path, "worktree"))
    for root in ctx.scratch_roots:
        for d in safe_iterdir(root):
            if d.is_dir() and not d.is_symlink():
                containers.append((d, "scratch"))

    whole, builds = [], []
    for path, cat in containers:
        why = next((f"overlaps the current session ({ex})" for ex in ctx.excludes if overlaps(path, ex)), None) \
            or ctx.recently_used(path)
        if why:
            skipped.append({"path": str(path), "reason": f"in use: {why}"})
            continue
        states = container_state(path, cat, ctx)
        risks = [f"{s.get('label') or Path(s['path']).name}: {r}" if cat == "scratch" else r
                 for s in states for r in s["risks"]]
        confirm = "unsaved-work" if risks else None
        parent_item = None
        if level >= 1:
            if cat == "worktree":
                wt = ctx.linked[path]
                reason = f"Worktree of {Path(wt['main']).name} on branch {wt.get('branch', 'detached')}"
                if not risks:
                    idle = ctx.now - last_activity(path)
                    if idle < ctx.recent_days * 86400:
                        confirm = "recent"
                        risks = [f"last used {ago(idle)} ago — nothing uncommitted, but you may still be working in it"]
            else:
                n_git = sum(1 for s in states if "label" not in s)
                reason = "T3 thread scratch folder" + (f" with {n_git} git checkout(s)" if n_git else "")
            parent_item = item(cat, [path], reason, needs_confirm=bool(risks), confirm=confirm, risks=risks,
                               git=states, fingerprint=fingerprint(states))
            whole.append(parent_item)
        dirty_wt = cat == "worktree" and any(s.get("modified") or s.get("untracked") for s in states)
        for b in find_build_dirs(path):
            if dirty_wt:
                skipped.append({"path": str(b), "reason": f"kept: {path.name} has uncommitted work, so you're likely still using it"})
            else:
                builds.append(item("build-output", [b], f"{b.name} in {path.name}", _parent_obj=parent_item))
    return whole, builds


def scan_full(ctx: Ctx, skipped):
    h, out = ctx.home, []

    def add_unless_busy(cat, p, why):
        if not p.exists() or is_link(p):
            return
        busy = ctx.in_use(p)
        if busy:
            skipped.append({"path": str(p), "reason": f"in use: {busy}"})
            return
        out.append(item(cat, [p], why))

    if IS_MAC:
        for sub, why in [("Library/Developer/Xcode/DerivedData", "Xcode re-creates it on the next build"),
                         ("Library/Developer/Xcode/iOS DeviceSupport", "Xcode re-downloads it when that device connects")]:
            for d in safe_iterdir(h / sub):
                if d.is_dir() and not is_link(d):
                    if ctx.recently_used(d) and "DerivedData" in sub:
                        skipped.append({"path": str(d), "reason": "Xcode used it recently"})
                        continue
                    if "DeviceSupport" in sub:
                        out.append(item("xcode", [d], why, needs_confirm=True, confirm="costly",
                                        risks=["Xcode copies this back from the phone the next time it's connected, "
                                               "which takes several minutes"]))
                    else:
                        out.append(item("xcode", [d], why))
    for u in dedupe(ctx.updater_caches()):
        add_unless_busy("updates", u, "App auto-updater download cache")
    for p in dedupe(ctx.pkg_caches()):
        add_unless_busy("pkg-cache", p, "Package manager download cache, refilled on next install")
    for vers in ctx.claude_versions_dirs():
        if not vers.is_dir():
            continue
        exe = shutil.which("claude")
        current = Path(exe).resolve() if exe else None
        files = sorted((f for f in vers.iterdir() if not is_link(f)), key=lambda f: f.stat().st_mtime)
        keep = {files[-1]} if files else set()
        if current:
            keep.add(current)
        old = [f for f in files if f not in keep]
        if old:
            out.append(item("claude-versions", old, f"{len(old)} older Claude Code version(s); current and newest kept"))
    if shutil.which("docker") and not os.environ.get("AGENT_CLEANUP_NO_DOCKER"):
        rc, outp = run(["docker", "system", "df", "--format", "{{json .}}"], timeout=20)
        if rc == 0:
            for line in outp.splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("Type") == "Build Cache":
                    rec = parse_docker_size(row.get("Reclaimable", "0B"))
                    if rec > 0:
                        out.append(item("docker", [], "Docker build cache not used by any image", kind="docker-prune", size=rec))
        else:
            skipped.append({"path": "docker", "reason": "Docker is not running; build cache not checked"})
    return out


def parse_docker_size(s: str) -> int:
    m = re.match(r"\s*([\d.]+)\s*([kKMGT]?B)", s or "")
    if not m:
        return 0
    mult = {"B": 1, "kB": 1e3, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12}[m.group(2)]
    return int(float(m.group(1)) * mult)


def do_scan(ctx: Ctx, mode: str):
    level = MODES.index(mode)
    ctx.discover_repos()
    skipped: list[dict] = []
    items = []
    items += scan_agent_temp(ctx, skipped)
    items += scan_plugin_zips(ctx, skipped)
    items += scan_logs(ctx, skipped)
    items += scan_tool_temp(ctx, skipped)
    whole, builds = scan_containers(ctx, level, skipped)
    items += whole + builds
    if level >= 2:
        items += scan_full(ctx, skipped)

    # Belt and braces: every path must pass the protection rules for its category.
    kept = []
    for it in items:
        bad = next(((p, ctx.violation(Path(p), it["category"])) for p in it["paths"]
                    if ctx.violation(Path(p), it["category"])), None)
        if bad:
            skipped.append({"path": bad[0], "reason": f"protected: {bad[1]}"})
        else:
            kept.append(it)
    items = kept

    # sizes (parallel; du is the slow part)
    todo = [it for it in items if it["kind"] == "trash"]
    with ThreadPoolExecutor(max_workers=8) as ex:
        sizes = list(ex.map(lambda it: sum(size_of(Path(p)) for p in it["paths"]), todo))
    for it, s in zip(todo, sizes):
        it["size"] = s
    items = [it for it in items if it["category"] != "build-output" or it["size"] >= ctx.min_size]
    small = [it for it in items if it["category"] == "agent-temp" and it["size"] < ctx.min_size]
    if len(small) > 1:
        small_ids = {id(it) for it in small}
        items = [it for it in items if id(it) not in small_ids]
        items.append(item("agent-temp", [p for it in small for p in it["paths"]],
                          f"{len(small)} empty or tiny finished session folders", size=sum(it["size"] for it in small)))
    sizable = [s for s in skipped if s["path"].startswith("/") and Path(s["path"]).is_dir()]
    with ThreadPoolExecutor(max_workers=8) as ex:
        for s, sz in zip(sizable, ex.map(lambda s: size_of(Path(s["path"])), sizable)):
            s["size"] = sz
    skipped.sort(key=lambda s: -s.get("size", 0))

    # ids, ordered by category then size
    order = list(CATEGORIES)
    items.sort(key=lambda it: (order.index(it["category"]), -it["size"]))
    prefix = {c: c[0] for c in CATEGORIES} | {"worktree": "w", "scratch": "s", "build-output": "b", "agent-temp": "t",
                                               "tool-temp": "x", "pkg-cache": "p", "plugin-zips": "z", "logs": "l",
                                               "xcode": "X", "updates": "u", "claude-versions": "c", "docker": "d"}
    counters: dict[str, int] = {}
    for it in items:
        pre = prefix[it["category"]]
        counters[pre] = counters.get(pre, 0) + 1
        it["id"] = f"{pre}{counters[pre]}"
    alive = {id(it) for it in items}
    for it in items:
        parent = it.pop("_parent_obj", None)
        if parent is not None and id(parent) in alive:
            it["parent"] = parent["id"]
    return {
        "tool": "agent-cleanup", "version": VERSION, "created": ctx.now, "mode": mode,
        "home": str(ctx.home), "excludes": [str(e) for e in ctx.excludes],
        "active_window_h": ctx.window / 3600, "disk": disk(ctx.home),
        "main_repos": [str(m) for m in ctx.main_repos], "items": items, "skipped": skipped,
        "mode_totals": mode_totals(items),
    }


def mode_totals(items) -> dict:
    """Per mode: (everything, without the items that need the user's OK)."""
    out = {}
    for m in MODES:
        allowed = {c for c, v in CATEGORIES.items() if MODES.index(v[1]) <= MODES.index(m)}
        sel = [it for it in items if it["category"] in allowed]
        auto = [it for it in sel if not it["needs_confirm"]]
        out[m] = [potential(sel), potential(auto)]
    return out


def potential(items) -> int:
    ids = {it["id"] for it in items}
    return sum(it["size"] for it in items if not (it["parent"] and it["parent"] in ids))


# --------------------------------------------------------------------------------------------
# applying

def do_apply(ctx: Ctx, plan: dict, approve: set, skip: set, summaries: dict, allowed: set | None = None,
             check_only: bool = False):
    by_id = {it["id"]: it for it in plan["items"]}
    unknown = (approve | skip) - set(by_id)
    if unknown:
        raise SystemExit(f"Unknown item id(s): {', '.join(sorted(unknown))}")
    ctx.discover_repos()
    disk_before = disk(ctx.home)
    results = {}
    ordered = [it for it in plan["items"] if not it["parent"]] + [it for it in plan["items"] if it["parent"]]
    for it in ordered:
        r = {"id": it["id"], "status": None, "detail": "", "moves": [], "freed": 0}
        results[it["id"]] = r
        pid = it["parent"]
        if it["id"] in skip:
            r["status"], r["detail"] = "kept", "you chose to keep it"
            continue
        if allowed is not None and it["category"] not in allowed and it["id"] not in approve:
            r["status"], r["detail"] = "kept", "category not selected"
            continue
        if it["needs_confirm"] and it["id"] not in approve:
            r["status"], r["detail"] = "kept", CONFIRM_DETAIL.get(it.get("confirm"), "needs your OK (default: keep)")
            continue
        if pid and results.get(pid, {}).get("status") in ("trashed", "would move"):
            r["status"], r["detail"] = "covered", f"moved together with {pid}"
            continue
        if it["kind"] == "docker-prune" and check_only:
            r.update(status="would prune", freed=it["size"])
            continue
        if it["kind"] == "docker-prune":
            rc, out = run(["docker", "builder", "prune", "-f"], timeout=1800)
            m = re.search(r"Total(?: reclaimed space|):\s*([\d.]+\s*[kKMGT]?B)", out)
            freed = parse_docker_size(m.group(1)) if m else 0
            r.update(status="pruned" if rc == 0 else "failed", detail=out.splitlines()[-1] if out else "", freed=freed)
            continue
        bad = next((f"{p}: {ctx.violation(Path(p), it['category'])}" for p in it["paths"]
                    if ctx.violation(Path(p), it["category"])), None)
        if bad:
            r["status"], r["detail"] = "skipped", f"failed safety re-check — {bad}"
            continue
        if it["fingerprint"] is not None:
            now_fp = fingerprint(container_state(Path(it["paths"][0]), it["category"], ctx))
            if now_fp != it["fingerprint"]:
                r["status"], r["detail"] = "skipped", "git state changed since the scan — re-run the scan"
                continue
        busy = next((ctx.in_use(Path(p)) for p in it["paths"] if ctx.in_use(Path(p))), None)
        if busy:
            r["status"], r["detail"] = "skipped", f"became busy since the scan: {busy}"
            continue
        if it["category"] in ("worktree", "scratch"):
            why = ctx.recently_used(Path(it["paths"][0]))
            if why:
                r["status"], r["detail"] = "skipped", f"became active since the scan: {why}"
                continue
        if check_only:
            r["status"], r["freed"] = "would move", it["size"]
            continue
        try:
            for p in it["paths"]:
                r["moves"].append(ctx.trash.move(Path(p)))
            r["status"], r["freed"] = "trashed", it["size"]
        except OSError as e:
            r["status"], r["detail"] = ("trashed" if r["moves"] else "failed"), f"error: {e}"
            if r["moves"]:
                r["freed"] = sum(size_of(Path(m["to"])) for m in r["moves"] if not m["to"].startswith("("))
    trashed = sum(r["freed"] for r in results.values() if r["status"] == "trashed")
    pruned = sum(r["freed"] for r in results.values() if r["status"] == "pruned")
    return {
        "tool": "agent-cleanup", "version": VERSION, "finished": time.time(), "plan_created": plan["created"],
        "mode": plan["mode"], "home": plan["home"], "disk_before": disk_before, "disk_after": disk(ctx.home),
        "reclaimed": trashed + pruned, "trashed_bytes": trashed, "pruned_bytes": pruned,
        "trash_label": ctx.trash.label, "platform": SYSTEM, "items": plan["items"], "skipped": plan["skipped"],
        "results": [results[it["id"]] for it in plan["items"]], "summaries": summaries,
    }


def do_restore(log: dict, ids: set) -> list[str]:
    msgs = []
    for r in log["results"]:
        if ids and r["id"] not in ids:
            continue
        for m in r.get("moves", []):
            src, dst = Path(m["to"]), Path(m["from"])
            if m["to"].startswith("("):
                msgs.append(f"{r['id']}: restore {dst} from the Trash / Recycle Bin by hand (Put Back / Restore)")
            elif not src.exists():
                msgs.append(f"{r['id']}: not in the Trash any more: {src}")
            elif dst.exists():
                msgs.append(f"{r['id']}: something already exists at {dst}; left in Trash")
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.rename(src, dst)
                if m.get("info"):
                    try:
                        os.unlink(m["info"])
                    except OSError:
                        pass
                msgs.append(f"{r['id']}: restored {dst}")
    return msgs


def purge_candidates(ctx: Ctx, log: dict) -> list[tuple[str, dict, Path, int]]:
    """Items a run moved that are still in the Trash, re-verified to really be inside the Trash."""
    out = []
    for r in log["results"]:
        for m in r.get("moves", []):
            to = m.get("to", "")
            if not to or to.startswith("("):
                continue
            tp = Path(os.path.normpath(os.path.abspath(to)))
            if not ctx.trash.is_trash_path(tp):
                continue
            if not (tp.exists() or tp.is_symlink()):
                continue
            out.append((r["id"], m, tp, size_of(tp)))
    return out


def do_purge(cands) -> tuple[int, list[str]]:
    freed, problems = 0, []
    for rid, m, tp, sz in cands:
        try:
            remove_tree(tp)
        except OSError as e:
            problems.append(f"{rid}: could not delete {tp}: {e}")
            continue
        if m.get("info"):
            try:
                os.unlink(m["info"])
            except OSError:
                pass
        freed += sz
    return freed, problems


# --------------------------------------------------------------------------------------------
# HTML report

CSS = """
:root{--bg:#fafaf9;--fg:#18181b;--muted:#6b6b73;--faint:#a1a1aa;--line:#e9e7e4;--track:#edebe8;
--accent:#0f9f75;--warn:#c27a0e;--bad:#d14343}
@media (prefers-color-scheme:dark){:root{--bg:#0b0b0c;--fg:#f4f4f5;--muted:#a1a1aa;--faint:#6f6f78;--line:#222225;
--track:#1c1c1f;--accent:#34d399;--warn:#f5b454;--bad:#f87171}}
*{box-sizing:border-box}
html{background:var(--bg)}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.55 -apple-system,BlinkMacSystemFont,"SF Pro Text",Inter,"Segoe UI",sans-serif;-webkit-font-smoothing:antialiased}
main{max-width:720px;margin:0 auto;padding:56px 16px 72px}
.eyebrow{text-align:center;color:var(--faint);font-size:11.5px;letter-spacing:.14em;text-transform:uppercase}
.dial{position:relative;width:min(320px,82vw);aspect-ratio:1;margin:18px auto 0}
.dial svg{width:100%;height:100%;display:block;overflow:visible}
.d-track{stroke:var(--track)}
.d-value{stroke:var(--accent);animation:sweep 1.5s cubic-bezier(.22,1,.36,1) both}
.d-tick{stroke:var(--line)}
.d-tick.on{stroke:var(--accent);opacity:.45}
@keyframes sweep{from{stroke-dasharray:0 1000}}
@media (prefers-reduced-motion:reduce){.d-value{animation:none}}
.center{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center}
.amount{font-size:clamp(46px,12vw,64px);font-weight:650;letter-spacing:-.04em;line-height:1;font-variant-numeric:tabular-nums}
.amount span{font-size:.4em;font-weight:500;letter-spacing:0;color:var(--muted);margin-left:5px}
.label{margin-top:10px;color:var(--muted);font-size:14px}
.pct{margin-top:3px;color:var(--faint);font-size:12px}
.note{text-align:center;color:var(--muted);font-size:14px;max-width:460px;margin:0 auto}
.facts{display:flex;justify-content:center;flex-wrap:wrap;gap:6px 26px;margin:26px 0 0;color:var(--muted);font-size:13px}
.facts b{color:var(--fg);font-weight:600;font-variant-numeric:tabular-nums;margin-right:5px}
section{margin-top:56px}
h2{font-size:11.5px;font-weight:600;letter-spacing:.14em;text-transform:uppercase;color:var(--faint);margin:0 0 6px}
.src{display:grid;grid-template-columns:1fr auto;gap:5px 16px;padding:11px 0}
.src .bar{grid-column:1/-1;height:3px;background:var(--track);border-radius:3px;overflow:hidden}
.src .bar i{display:block;height:100%;background:var(--accent);border-radius:3px}
.n{font-variant-numeric:tabular-nums;color:var(--muted);white-space:nowrap}
.row{padding:14px 0;border-bottom:1px solid var(--line)}
.row:first-of-type{border-top:1px solid var(--line)}
.top{display:flex;justify-content:space-between;gap:14px;align-items:baseline}
.path{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px;word-break:break-all}
.muted{color:var(--muted)}.faint{color:var(--faint)}.sm{font-size:12.5px}
.state{white-space:nowrap;font-size:12.5px;color:var(--muted)}
.state::before{content:"";display:inline-block;width:6px;height:6px;border-radius:50%;margin-right:7px;background:var(--faint);vertical-align:2px}
.state.ok::before{background:var(--accent)}.state.keep::before{background:var(--warn)}.state.bad::before{background:var(--bad)}
.risks{margin:6px 0 0;padding:0;list-style:none;font-size:13px;color:var(--muted)}
.risks li::before{content:"—  ";color:var(--faint)}
.summary{margin-top:10px;font-size:13.5px;line-height:1.6;border-left:2px solid var(--line);padding-left:12px}
details{border-bottom:1px solid var(--line)}
details:first-of-type{border-top:1px solid var(--line)}
summary{list-style:none;cursor:pointer;display:flex;gap:12px;padding:13px 0;align-items:baseline}
summary::-webkit-details-marker{display:none}
summary .n{margin-left:auto;font-size:14px}
summary::after{content:"+";color:var(--faint);width:12px;text-align:right}
details[open] summary::after{content:"−"}
table{width:100%;border-collapse:collapse;font-size:13px;margin:0 0 12px}
td{padding:9px 0;border-top:1px solid var(--line);vertical-align:top}
td+td{padding-left:16px}
td.sz{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums;color:var(--muted)}
.scroll{overflow-x:auto}
code{font-family:ui-monospace,Menlo,monospace;font-size:12px;background:var(--track);padding:2px 6px;border-radius:5px;word-break:break-all}
footer{margin-top:60px;color:var(--faint);font-size:12.5px;text-align:center;line-height:1.9}
@media (max-width:520px){main{padding-top:36px}td.st{display:none}}
"""


def tilde(p: str, home: str) -> str:
    return "~" + p[len(home):] if p.startswith(home + os.sep) else p


def dial_svg(frac: float) -> str:
    """A 270° gauge: faint track, accent arc for `frac`, and a ring of ticks."""
    import math
    cx = cy = 120
    r, sweep = 98, 270
    circ = 2 * math.pi * r
    arc = circ * sweep / 360
    f = max(0.0, min(1.0, frac))
    val = arc * f
    if 0 < val < 2:
        val = 2
    ticks = []
    n = 54
    for i in range(n + 1):
        a = math.radians(135 + sweep * i / n)
        r1, r2 = (111, 119) if i % 9 == 0 else (112, 116)
        on = f > 0 and i / n <= f + 1e-9
        ticks.append(f"<line class='d-tick{' on' if on else ''}' x1='{cx + r1 * math.cos(a):.2f}' y1='{cy + r1 * math.sin(a):.2f}' "
                     f"x2='{cx + r2 * math.cos(a):.2f}' y2='{cy + r2 * math.sin(a):.2f}' stroke-width='1.4' stroke-linecap='round'/>")
    value = (f"<circle class='d-value' cx='{cx}' cy='{cy}' r='{r}' fill='none' stroke-width='9' stroke-linecap='round' "
             f"stroke-dasharray='{val:.2f} {circ:.2f}'/>") if val > 0 else ""
    return (f"<svg viewBox='0 0 240 240' aria-hidden='true'><g transform='rotate(135 {cx} {cy})'>"
            f"<circle class='d-track' cx='{cx}' cy='{cy}' r='{r}' fill='none' stroke-width='9' stroke-linecap='round' "
            f"stroke-dasharray='{arc:.2f} {circ:.2f}'/>{value}</g>{''.join(ticks)}</svg>")


def render_html(data: dict, final: bool, log_path: str | None = None) -> str:
    e = html.escape
    home = data["home"]
    items = data["items"]
    res = {r["id"]: r for r in data.get("results", [])}
    summaries = data.get("summaries", {}) or {}
    when = time.strftime("%d %b %Y · %H:%M", time.localtime(data.get("finished", data.get("created", time.time()))))

    def state(it):
        if not final:
            return ("keep", "needs your OK") if it["needs_confirm"] else ("ok", "will move")
        s = res.get(it["id"], {}).get("status") or "skipped"
        return {"trashed": ("ok", "deleted" if data.get("emptied") else f"moved to {data.get('trash_label', 'Trash')}"), "pruned": ("ok", "pruned"), "covered": ("ok", "moved with parent"),
                "kept": ("keep", "kept"), "skipped": ("bad", "skipped"), "failed": ("bad", "failed")}.get(s, ("", s))

    ids = {it["id"] for it in items}
    by_cat: dict[str, int] = {}
    if final:
        amount = data["reclaimed"]
        used = data["disk_before"]["used"]
        label = "reclaimed"
        counts: dict[str, int] = {}
        for r in data["results"]:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        tl = data.get("trash_label", "Trash")
        em = data.get("emptied")
        if not amount:
            note = "Nothing was moved this time."
        elif em:
            note = (f"The {tl} was emptied, so this space is free on disk now." if em.get("scope") == "all" or
                    em.get("bytes", 0) >= data["trashed_bytes"] else
                    f"{human(em.get('bytes', 0))} of it was deleted from the {tl} and is free on disk now.")
        else:
            note = f"Moved to the {tl} — empty it to free the space on disk. Anything can be put back until then."
        if amount and data["pruned_bytes"]:
            note += f" Includes {human(data['pruned_bytes'])} of Docker build cache, freed straight away."
        free_fact = (human(em["disk_after"]["free"]), "free on disk now") if em else \
            (human(data["disk_after"]["free"] + data["trashed_bytes"]), f"free once the {tl} is emptied")
        facts = [(counts.get("trashed", 0) + counts.get("pruned", 0), "cleaned"), (counts.get("kept", 0), "kept"),
                 (counts.get("skipped", 0) + counts.get("failed", 0), "skipped"), free_fact]
        for it in items:
            r = res.get(it["id"], {})
            if r.get("status") in ("trashed", "pruned"):
                by_cat[it["category"]] = by_cat.get(it["category"], 0) + r.get("freed", 0)
    else:
        amount = potential(items)
        used = data["disk"]["used"]
        label = "can be reclaimed"
        note = "Preview — nothing has been moved yet."
        facts = [(len(items), "items"), (sum(1 for it in items if it["needs_confirm"]), "need your OK"),
                 (len(data["skipped"]), "protected"), (human(data["disk"]["free"]), "free now")]
        for it in items:
            if not (it["parent"] and it["parent"] in ids):
                by_cat[it["category"]] = by_cat.get(it["category"], 0) + it["size"]

    frac = amount / used if used else 0.0
    pct = 100 * frac
    pct_txt = "under 1%" if 0 < pct < 1 else f"{pct:.0f}%"
    num, _, unit = human(amount).partition(" ")

    o = [f"<!doctype html><html lang='en'><head><meta charset='utf-8'>"
         f"<meta name='viewport' content='width=device-width,initial-scale=1'><title>Agent Cleanup Report</title>"
         f"<style>{CSS}</style></head><body><main>"]
    o.append(f"<div class='eyebrow'>Agent cleanup · {e(data['mode'])} · {e(when)}</div>")
    o.append(f"<div class='dial'>{dial_svg(frac)}<div class='center'><div class='amount'>{e(num)}<span>{e(unit)}</span></div>"
             f"<div class='label'>{e(label)}</div><div class='pct'>{e(pct_txt)} of the space in use</div></div></div>")
    o.append(f"<p class='note'>{e(note)}</p>")
    o.append("<div class='facts'>" + "".join(f"<div><b>{e(str(v))}</b>{e(k)}</div>" for v, k in facts) + "</div>")

    held = [s for s in data["skipped"] if "running process" in s["reason"] and s.get("size", 0) >= 100_000_000]
    if held:
        o.append(f"<section><h2>Held by running programs · {e(human(sum(s['size'] for s in held)))}</h2>"
                 "<p class='muted sm' style='margin:0 0 10px'>Left alone because a program still has files open there. "
                 "Stop it and run the cleanup again to reclaim this too.</p>")
        for s in held:
            o.append(f"<div class='row'><div class='top'><span class='path'>{e(tilde(s['path'], home))}</span>"
                     f"<span class='n'>{e(human(s['size']))}</span></div>"
                     f"<div class='faint sm'>{e(s['reason'].replace('in use: open in a running process: ', ''))}</div></div>")
        o.append("</section>")

    if by_cat:
        top = max(by_cat.values()) or 1
        o.append("<section><h2>Where it came from</h2>")
        for cat, sz in sorted(by_cat.items(), key=lambda kv: -kv[1]):
            o.append(f"<div class='src'><span>{e(CATEGORIES[cat][0])}</span><span class='n'>{e(human(sz))}</span>"
                     f"<div class='bar'><i style='width:{max(1.0, 100 * sz / top):.1f}%'></i></div></div>")
        o.append("</section>")

    confirm = [it for it in items if it["needs_confirm"]]
    if confirm:
        o.append(f"<section><h2>{'Your call' if final else 'Needs your OK'}</h2>")
        for it in confirm:
            cls, lab = state(it)
            g = it["git"][0] if it["git"] else {}
            meta = [it["reason"], human(it["size"])] + ([f"last commit {g['last_commit']}"] if g.get("last_commit") else [])
            o.append(f"<div class='row'><div class='top'><span class='path'>{e(tilde(it['paths'][0], home))}</span>"
                     f"<span class='state {cls}'>{e(lab)}</span></div><div class='faint sm'>{e(' · '.join(meta))}</div>"
                     "<ul class='risks'>" + "".join(f"<li>{e(r)}</li>" for r in it["risks"]) + "</ul>")
            if summaries.get(it["id"]):
                o.append(f"<div class='summary'>{e(summaries[it['id']])}</div>")
            o.append("</div>")
        o.append("</section>")

    o.append("<section><h2>Everything</h2>")
    for cat, (label_c, _, desc) in CATEGORIES.items():
        rows = [it for it in items if it["category"] == cat]
        if not rows:
            continue
        total = sum(it["size"] for it in rows)
        o.append(f"<details><summary><span>{e(label_c)}</span><span class='n'>{len(rows)} · {e(human(total))}</span></summary>"
                 f"<p class='faint sm' style='margin:0 0 6px'>{e(desc)}</p><div class='scroll'><table>")
        for it in rows:
            cls, lab = state(it)
            detail = res.get(it["id"], {}).get("detail", "") if final else ""
            paths = it["paths"] or ["Docker build cache"]
            shown = "<br>".join(e(tilde(p, home)) for p in paths[:3])
            if len(paths) > 3:
                shown += f"<br><span class='faint'>+{len(paths) - 3} more</span>"
            why = " · ".join(x for x in (it["reason"], detail) if x)
            o.append(f"<tr><td><div class='path'>{shown}</div><div class='faint sm'>{e(why)}</div></td>"
                     f"<td class='sz'>{e(human(it['size']))}</td><td class='st'><span class='state {cls}'>{e(lab)}</span></td></tr>")
        o.append("</table></div></details>")
    if data["skipped"]:
        o.append(f"<details><summary><span>Protected or skipped</span><span class='n'>{len(data['skipped'])}</span></summary><div class='scroll'><table>")
        for s in data["skipped"]:
            o.append(f"<tr><td><div class='path'>{e(tilde(s['path'], home))}</div><div class='faint sm'>{e(s['reason'])}</div></td>"
                     f"<td class='sz'>{e(human(s['size'])) if s.get('size') else ''}</td></tr>")
        o.append("</table></div></details>")
    o.append("</section>")

    foot = ["Main repos, ~/.claude, ~/.codex, T3 user data and app support folders are never touched."]
    if final and log_path:
        foot.append(f"Undo anything: <code>agent_cleanup.py restore --log {e(log_path)}</code>")
    o.append("<footer>" + "<br>".join(foot) + "</footer></main></body></html>")
    return "".join(o)


# --------------------------------------------------------------------------------------------
# CLI

def print_plan(plan: dict, plan_path: Path, html_path: Path):
    home = plan["home"]
    items = plan["items"]
    print(f"agent-cleanup {VERSION} — scan ({plan['mode']} mode). Nothing has been moved.")
    print(f"Plan: {plan_path}\nPreview report: {html_path}")
    print(f"Disk free now: {human(plan['disk']['free'])} of {human(plan['disk']['total'])}")
    print(f"Could reclaim: {human(potential(items))} across {len(items)} item(s)")
    mt = plan.get("mode_totals", {})
    if mt:
        print("By mode (everything / leaving every NEEDS OK item in place):")
        for m in MODES:
            if MODES.index(m) <= MODES.index(plan["mode"]):
                print(f"  {m:<10} {human(mt[m][0]):>9} / {human(mt[m][1]):>9}")
    print()
    for cat, (label, _, _) in CATEGORIES.items():
        rows = [it for it in items if it["category"] == cat]
        if not rows:
            continue
        print(f"== {label} [{cat}] ({human(sum(it['size'] for it in rows))})")
        for it in rows:
            flag = f"  [NEEDS OK: {it.get('confirm') or 'review'}]" if it["needs_confirm"] else ""
            par = f" (inside {it['parent']})" if it["parent"] else ""
            print(f"  {it['id']:>4}  {human(it['size']):>9}  {tilde(it['paths'][0] if it['paths'] else 'docker', home)}"
                  f"{' +%d more' % (len(it['paths']) - 1) if len(it['paths']) > 1 else ''}{par}{flag}")
            for r in it["risks"]:
                print(f"              ! {r}")
    if plan["skipped"]:
        print(f"\n== Protected / skipped ({len(plan['skipped'])})")
        for s in plan["skipped"][:40]:
            sz = f"{human(s['size']):>9}  " if s.get("size") else " " * 11
            print(f"  - {sz}{tilde(s['path'], home)}: {s['reason']}")
        if len(plan["skipped"]) > 40:
            print(f"  … and {len(plan['skipped']) - 40} more (see the preview report)")
    for kind, what in [("unsaved-work", "work that exists nowhere else — summarise with a subagent, then ask"),
                       ("recent", "clean worktree used recently — ask"),
                       ("costly", "slow to get back — ask")]:
        ids = [it["id"] for it in items if it["needs_confirm"] and it.get("confirm") == kind]
        if ids:
            print(f"\nNEEDS OK ({what}): {', '.join(ids)}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="agent_cleanup.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan", help="dry run: build a plan and a preview report")
    s.add_argument("--mode", choices=MODES, default="working")
    s.add_argument("--exclude", action="append", default=[], help="path to never touch (repeatable); cwd is always excluded")
    s.add_argument("--root", action="append", default=[], help="extra folder that holds git repos (repeatable)")
    s.add_argument("--active-window-hours", type=float, default=2.0)
    s.add_argument("--min-size-mb", type=float, default=1.0, help="ignore build folders smaller than this")
    s.add_argument("--recent-days", type=float, default=7.0, help="clean worktrees used within this many days need an OK")
    s.add_argument("--out", help="plan path (default: ~/.agent-cleanup/plans/<time>.json)")
    a = sub.add_parser("apply", help="move confirmed plan items to the Trash")
    a.add_argument("--plan", required=True)
    a.add_argument("--yes", action="store_true", help="required: the user confirmed the list")
    a.add_argument("--check", action="store_true", help="run every check and print what would move, but move nothing")
    a.add_argument("--approve", action="append", default=[], help="id of an item with unsaved work the user chose to move")
    a.add_argument("--skip", action="append", default=[], help="id the user wants to keep")
    a.add_argument("--summaries", help="JSON file {id: summary text} shown in the report")
    a.add_argument("--no-open", action="store_true", help="do not open the report in the browser")
    a.add_argument("--mode", choices=MODES, help="only move categories that belong to this mode (default: the scan's mode)")
    a.add_argument("--categories", action="append", default=[], help="only move these categories (comma-separated keys)")
    r = sub.add_parser("restore", help="move items from an earlier run back out of the Trash")
    r.add_argument("--log", required=True)
    r.add_argument("--id", action="append", default=[])
    e = sub.add_parser("empty-trash", help="permanently delete what a run moved to the Trash, or empty it all")
    e.add_argument("--log", help="the run whose items to delete (and whose report to update)")
    e.add_argument("--all", action="store_true", help="empty the whole Trash / Recycle Bin, not just this run's items")
    e.add_argument("--check", action="store_true", help="say what would be deleted and whether it is possible; delete nothing")
    e.add_argument("--yes", action="store_true", help="required: the user chose to empty the Trash")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    def split(vals):
        return {v.strip() for val in vals for v in val.split(",") if v.strip()}

    if args.cmd == "scan":
        ctx = Ctx(extra_roots=args.root, excludes=args.exclude, active_window_h=args.active_window_hours,
                  min_size_mb=args.min_size_mb, recent_days=args.recent_days)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        plan = do_scan(ctx, args.mode)
        plan["roots"] = args.root
        plan_path = Path(args.out) if args.out else ctx.state / "plans" / f"{stamp}-{args.mode}.json"
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        plan_path.write_text(json.dumps(plan, indent=1), encoding="utf-8")
        html_path = ctx.state / "reports" / f"{stamp}-{args.mode}-preview.html"
        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(render_html(plan, final=False), encoding="utf-8")
        print_plan(plan, plan_path, html_path)
        return 0

    if args.cmd == "apply":
        if not args.yes and not args.check:
            print("Refusing to move anything: pass --yes only after the user has confirmed the list.", file=sys.stderr)
            return 2
        plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
        if plan.get("tool") != "agent-cleanup":
            print("Not an agent-cleanup plan.", file=sys.stderr)
            return 2
        age = time.time() - plan["created"]
        if age > PLAN_MAX_AGE_S:
            print(f"Plan is {age / 60:.0f} minutes old (limit 60). Run the scan again.", file=sys.stderr)
            return 2
        ctx = Ctx(extra_roots=plan.get("roots", []), excludes=plan["excludes"],
                  active_window_h=plan.get("active_window_h", 2.0))
        summaries = json.loads(Path(args.summaries).read_text(encoding="utf-8")) if args.summaries else {}
        mode = args.mode or plan["mode"]
        if MODES.index(mode) > MODES.index(plan["mode"]):
            print(f"The plan was scanned in {plan['mode']} mode; scan again with --mode {mode}.", file=sys.stderr)
            return 2
        allowed = {c for c, v in CATEGORIES.items() if MODES.index(v[1]) <= MODES.index(mode)}
        cats = split(args.categories)
        bad = cats - set(CATEGORIES)
        if bad:
            print(f"Unknown categories: {', '.join(sorted(bad))}. Valid: {', '.join(CATEGORIES)}", file=sys.stderr)
            return 2
        if cats:
            allowed &= cats
        log = do_apply(ctx, plan, split(args.approve), split(args.skip), summaries, allowed, check_only=args.check)
        if args.check:
            by_status: dict[str, list] = {}
            for r in log["results"]:
                by_status.setdefault(r["status"], []).append(r)
            moving = by_status.get("would move", []) + by_status.get("would prune", [])
            total = sum(r["freed"] for r in moving)
            print(f"CHECK ONLY — nothing moved. Would reclaim {human(total)} from {len(moving)} item(s) "
                  f"({len(by_status.get('would prune', []))} Docker prune).")
            for st in ("kept", "skipped", "covered"):
                if by_status.get(st):
                    print(f"  {st}: {len(by_status[st])}")
                    if st == "skipped":
                        for r in by_status[st]:
                            print(f"    {r['id']}: {r['detail']}")
            return 0
        log["mode"] = mode
        plan["mode"] = mode
        stamp = time.strftime("%Y%m%d-%H%M%S")
        log_path = ctx.state / "logs" / f"{stamp}-{plan['mode']}.json"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        html_path = ctx.state / "reports" / f"{stamp}-{plan['mode']}.html"
        html_path.parent.mkdir(parents=True, exist_ok=True)
        log["report_path"] = str(html_path)
        log_path.write_text(json.dumps(log, indent=1), encoding="utf-8")
        html_path.write_text(render_html(log, final=True, log_path=str(log_path)), encoding="utf-8")
        counts = {}
        for r in log["results"]:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        print(f"Reclaimed: {human(log['reclaimed'])}  (in {ctx.trash.label}: {human(log['trashed_bytes'])}, "
              f"docker pruned: {human(log['pruned_bytes'])})")
        print("Results: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
        for r, it in zip(log["results"], log["items"]):
            if r["status"] in ("skipped", "failed"):
                print(f"  {r['id']} {r['status']}: {r['detail']}")
        print(f"Report: {html_path}\nLog: {log_path}")
        if not args.no_open:
            open_in_browser(html_path)
        return 0

    if args.cmd == "restore":
        log = json.loads(Path(args.log).read_text(encoding="utf-8"))
        for m in do_restore(log, split(args.id)):
            print(m)
        return 0

    if args.cmd == "empty-trash":
        if not args.log and not args.all:
            print("Pass --log <run log> (this run's items) and/or --all (the whole Trash).", file=sys.stderr)
            return 2
        if not args.check and not args.yes:
            print("Refusing to delete anything: pass --yes only after the user chose to empty the Trash.", file=sys.stderr)
            return 2
        ctx = Ctx()
        tl = ctx.trash.label
        log = json.loads(Path(args.log).read_text(encoding="utf-8")) if args.log else None
        cands = purge_candidates(ctx, log) if log else []
        ours = sum(c[3] for c in cands)
        if args.check:
            if log:
                print(f"This run: {len(cands)} item(s), {human(ours)} still in the {tl} — can be deleted.")
            whole = ctx.trash.size_all()
            note = ctx.trash.empty_all_note()
            print(f"Whole {tl}: " + (human(whole) if whole is not None else "size unknown (the OS doesn't let it be listed)")
                  + (f" — {note}" if note else ""))
            return 0
        before = disk(ctx.home)["free"]
        freed, problems = do_purge(cands) if cands else (0, [])
        scope = "run"
        ok_msg = ""
        if args.all:
            ok, ok_msg = ctx.trash.empty_all()
            if not ok:
                print(f"Deleted this run's items ({human(freed)}), but the whole {tl} was not emptied: {ok_msg}")
                problems.append(ok_msg)
            else:
                scope = "all"
        after = disk(ctx.home)
        gained = max(0, after["free"] - before)
        for p in problems:
            print(f"  ! {p}")
        print(f"Permanently deleted {human(freed)} of this run's items" + (f"; {ok_msg}" if ok_msg and scope == "all" else ".")
              + f" Free on disk now: {human(after['free'])} (+{human(gained)}).")
        if log:
            log["emptied"] = {"bytes": freed, "scope": scope, "at": time.time(), "disk_after": after, "problems": problems}
            Path(args.log).write_text(json.dumps(log, indent=1), encoding="utf-8")
            rp = log.get("report_path")
            if rp:
                Path(rp).write_text(render_html(log, final=True, log_path=args.log), encoding="utf-8")
                print(f"Report updated: {rp}")
        return 0 if not problems else 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
