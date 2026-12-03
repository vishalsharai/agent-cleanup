#!/usr/bin/env python3
"""agent-cleanup: find the files AI coding agents leave behind and move them to the Trash.

Subcommands
  scan     Build a plan (a dry run). Nothing is moved. Writes plan JSON + a preview HTML report.
  apply    Move the confirmed plan items to the Trash. Writes a log JSON + the final HTML report.
  restore  Move the items of an earlier run back out of the Trash.

Safety model (enforced here, not left to the caller):
  * Nothing is ever deleted. Items are renamed into the Trash, and every move is logged so it
    can be undone with `restore`. The one exception is the Docker build cache in `full` mode,
    which can only be cleared with `docker builder prune`.
  * Main repo checkouts are never touched, nor is anything inside them except linked worktrees.
  * Your own agent data is never touched: ~/.claude, ~/.codex, T3 user data (except rotated
    logs), ~/Library/Application Support, credentials and config folders.
  * Worktrees and scratch clones with uncommitted changes, untracked files, stashes or commits
    that exist nowhere else are only moved if their id is passed to `apply --approve`.
  * The current working directory, any --exclude path, and anything an agent session touched
    within the active window (default 2h) is skipped.
  * `apply` refuses to run without --yes, refuses plans older than one hour, and re-checks every
    item (protection rules + git state fingerprint) right before moving it.
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import html
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

VERSION = "0.2.0"
MODES = ["working", "worktrees", "full"]
PLAN_MAX_AGE_S = 3600
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
ROTATED_LOG_RE = re.compile(r"\.\d+$")

DEFAULT_REPO_ROOTS = [
    "Documents/GitHub", "Developer", "Projects", "projects", "code", "Code",
    "src", "dev", "repos", "workspace", "work",
]

# category -> (label, minimum mode, one-line description)
CATEGORIES = {
    "agent-temp": ("Agent session temp folders", "working",
                   "Claude Code per-session scratchpads and task output in /private/tmp"),
    "build-output": ("Build output in worktrees & scratch", "working",
                     "node_modules, target, .next, dist… inside agent worktrees and scratch folders"),
    "logs": ("Rotated agent logs", "working", "Old rotated T3 trace logs"),
    "plugin-zips": ("Plugin download leftovers", "working", "claude-plugin-*.zip files in /private/tmp"),
    "tool-temp": ("Tool temp folders", "working", "Jest and Node compile caches in $TMPDIR"),
    "worktree": ("Git worktrees", "worktrees", "Linked git worktrees (main checkouts are never touched)"),
    "scratch": ("T3 scratch folders", "worktrees", "Per-thread scratch folders under ~/.t3/scratch"),
    "xcode": ("Xcode build data", "full", "DerivedData and device support files Xcode re-creates"),
    "updates": ("App update downloads", "full", "Auto-updater caches for Codex, Claude, T3, Cursor…"),
    "pkg-cache": ("Package manager caches", "full", "npm, bun, uv, pnpm, yarn download caches"),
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
JUNK_NAMES = {".DS_Store", ".eslintcache", "xcuserdata", ".idea", ".vscode", "Thumbs.db", ".swiftpm",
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
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout.strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 999, str(e)


def git(path, *args, timeout=60):
    # --no-optional-locks: never let a read (e.g. `git status`) rewrite the index of the user's repo
    return run(["git", "--no-optional-locks", "-C", str(path), *args], timeout=timeout)


def inside(p: Path, root: Path) -> bool:
    return p == root or root in p.parents


def overlaps(a: Path, b: Path) -> bool:
    return inside(a, b) or inside(b, a)


def human(n: float) -> str:
    n = float(n)
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


def size_of(p: Path) -> int:
    try:
        st = os.lstat(p)
    except OSError:
        return 0
    if not stat.S_ISDIR(st.st_mode):
        return st.st_blocks * 512
    rc, out = run(["du", "-sk", str(p)], timeout=900)
    try:
        return int(out.split()[0]) * 1024
    except (ValueError, IndexError):
        return 0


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
    """How Claude Code names a project folder in ~/.claude/projects and /private/tmp/claude-<uid>."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(p))


def disk(path: Path):
    u = shutil.disk_usage(path)
    return {"total": u.total, "free": u.free, "used": u.used}


# --------------------------------------------------------------------------------------------
# context: where things live + protection rules

class Ctx:
    def __init__(self, extra_roots=(), excludes=(), active_window_h=2.0, min_size_mb=1.0, recent_days=7.0):
        self.home = Path(os.environ["HOME"]).resolve()
        self.tmp_root = Path(os.environ.get("AGENT_CLEANUP_TMP_ROOT", "/private/tmp")).resolve()
        self.claude_tmp = self.tmp_root / f"claude-{os.getuid()}"
        self.trash = Path(os.environ.get("AGENT_CLEANUP_TRASH", self.home / ".Trash"))
        self.state = Path(os.environ.get("AGENT_CLEANUP_STATE", self.home / ".agent-cleanup"))
        td = os.environ.get("TMPDIR")
        self.tmpdir = Path(td).resolve() if td else None
        h = self.home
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
        self.never_ancestor = [
            Path("/"), h, self.tmp_root, self.claude_tmp, self.trash, self.state,
            h / "Library", h / "Library" / "Caches", h / "Library" / "Developer", h / "Documents",
            h / "Desktop", h / "Downloads", h / ".cache", h / ".npm", h / ".bun", h / ".local",
            *self.repo_roots, *self.scratch_roots, *self.agent_wt_roots,
        ]
        if self.tmpdir:
            self.never_ancestor.append(self.tmpdir)
        # Never remove anything inside these.
        self.protected_subtrees = [
            h / ".claude", h / ".codex", h / ".t3" / "userdata", h / ".t3" / "tools",
            h / "Library" / "Application Support", h / "Library" / "Mobile Documents",
            h / ".ssh", h / ".aws", h / ".gnupg", h / ".config", h / ".kube", h / ".docker",
            h / ".colima", h / "Library" / "Keychains",
        ]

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
        agent_areas = self.scratch_roots + [self.claude_tmp]
        self.main_repos = sorted(m for m in mains if not any(inside(m, a) for a in agent_areas))
        self.scratch_clones = sorted(m for m in mains if any(inside(m, a) for a in agent_areas))

    # ---- activity ----------------------------------------------------------------------------
    def load_open_files(self):
        """One lsof pass over the whole system; keep only files under the areas we might clean."""
        self.open_files = []
        if not shutil.which("lsof"):
            return
        rc, out = run(["lsof", "-n", "-P", "-w", "-F", "pcn"], timeout=120)
        prefixes = tuple(str(r) + "/" for r in [self.tmp_root, self.home] + ([self.tmpdir] if self.tmpdir else []))
        pid = cmd = ""
        me = str(os.getpid())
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
            if path == root or path.startswith(root + "/"):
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
            "agent-temp": [self.claude_tmp],
            "plugin-zips": [self.tmp_root],
            "build-output": list(self.linked) + self.scratch_roots,
            "logs": [self.t3_logs],
            "tool-temp": [self.tmpdir] if self.tmpdir else [],
            "worktree": list(self.linked),
            "scratch": self.scratch_roots,
            "xcode": [h / "Library/Developer/Xcode/DerivedData", h / "Library/Developer/Xcode/iOS DeviceSupport"],
            "updates": [h / "Library/Caches"],
            "pkg-cache": [h / ".npm", h / ".bun/install", h / ".cache", h / "Library/pnpm", h / "Library/Caches"],
            "claude-versions": [h / ".local/share/claude/versions"],
        }.get(cat, [])

    def violation(self, p: Path, cat: str) -> str | None:
        """Why p must not be moved, or None if it is safe for this category."""
        try:
            st = os.lstat(p)
        except OSError:
            return "no longer exists"
        if stat.S_ISLNK(st.st_mode):
            return "is a symlink"
        for ex in self.excludes:
            if overlaps(p, ex):
                return f"overlaps the current session / excluded path {ex}"
        for anc in self.never_ancestor:
            if inside(anc, p):
                return f"would remove protected location {anc}"
        for sub in self.protected_subtrees:
            if inside(p, sub):
                if cat == "logs" and inside(p, self.t3_logs) and ROTATED_LOG_RE.search(p.name):
                    continue
                if cat in ("worktree", "build-output") and any(inside(p, r) and p != r for r in self.agent_wt_roots):
                    continue  # agent worktree folders (e.g. ~/.codex/worktrees) are fair game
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
                            and not (e.name.startswith(".") and depth > 0) and e.name != "Library":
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


def safe_iterdir(p: Path):
    try:
        return sorted(p.iterdir())
    except OSError:
        return []


def scan_agent_temp(ctx: Ctx, skipped):
    out = []
    for proj in safe_iterdir(ctx.claude_tmp):
        if not proj.is_dir() or proj.is_symlink():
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
    zips = [z for z in ctx.tmp_root.glob("claude-plugin-*.zip") if z.is_file() and not z.is_symlink()
            and z.stat().st_mtime < ctx.now - 3600]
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
    agent_areas = ctx.scratch_roots + [ctx.claude_tmp]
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
    for sub, why in [("Library/Developer/Xcode/DerivedData", "Xcode re-creates it on the next build"),
                     ("Library/Developer/Xcode/iOS DeviceSupport", "Xcode re-downloads it when that device connects")]:
        for d in safe_iterdir(h / sub):
            if d.is_dir() and not d.is_symlink():
                if ctx.recently_used(d) and "DerivedData" in sub:
                    skipped.append({"path": str(d), "reason": "Xcode used it recently"})
                    continue
                if "DeviceSupport" in sub:
                    out.append(item("xcode", [d], why, needs_confirm=True, confirm="costly",
                                    risks=["Xcode copies this back from the phone the next time it's connected, "
                                           "which takes several minutes"]))
                else:
                    out.append(item("xcode", [d], why))
    caches = h / "Library/Caches"
    upd = [caches / "com.openai.codex/org.sparkle-project.Sparkle", caches / "t3code-updater"]
    upd += sorted(caches.glob("*.ShipIt")) if caches.is_dir() else []
    for u in upd:
        if u.exists() and not u.is_symlink():
            busy = ctx.in_use(u)
            if busy:
                skipped.append({"path": str(u), "reason": f"in use: {busy}"})
                continue
            out.append(item("updates", [u], "App auto-updater download cache"))
    for p in [h / ".npm/_cacache", h / ".bun/install/cache", h / ".cache/uv", h / "Library/pnpm/store",
              caches / "Yarn", caches / "pnpm"]:
        if p.exists() and not p.is_symlink():
            busy = ctx.in_use(p)
            if busy:
                skipped.append({"path": str(p), "reason": f"in use: {busy}"})
                continue
            out.append(item("pkg-cache", [p], "Package manager download cache, refilled on next install"))
    vers = h / ".local/share/claude/versions"
    if vers.is_dir():
        current = None
        exe = shutil.which("claude")
        if exe:
            current = Path(exe).resolve()
        files = sorted((f for f in vers.iterdir() if not f.is_symlink()), key=lambda f: f.stat().st_mtime)
        keep = {files[-1]} if files else set()
        if current:
            keep.add(current)
        old = [f for f in files if f not in keep]
        if old:
            out.append(item("claude-versions", old, f"{len(old)} older Claude Code version(s); current and newest kept"))
    if shutil.which("docker"):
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

def trash_name(p: Path) -> str:
    return f"{p.parent.name}-{p.name}" if p.parent.name else p.name


def move_to_trash(ctx: Ctx, p: Path) -> str:
    ctx.trash.mkdir(parents=True, exist_ok=True)
    base = trash_name(p)
    target, n = ctx.trash / base, 1
    while target.exists() or target.is_symlink():
        n += 1
        target = ctx.trash / f"{base} {time.strftime('%H.%M.%S')} {n}"
    try:
        os.rename(p, target)
        return str(target)
    except OSError as e:
        if e.errno == errno.EXDEV and "AGENT_CLEANUP_TRASH" not in os.environ and shutil.which("trash"):
            rc, out = run(["trash", str(p)], timeout=600)
            if rc == 0:
                return "(system Trash on the item's own volume)"
            raise OSError(f"trash command failed: {out}")
        raise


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
                to = move_to_trash(ctx, Path(p))
                r["moves"].append({"from": p, "to": to})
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
        "trash_dir": str(ctx.trash), "items": plan["items"], "skipped": plan["skipped"],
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
                msgs.append(f"{r['id']}: restore {dst} from the Trash in Finder (Put Back)")
            elif not src.exists():
                msgs.append(f"{r['id']}: not in the Trash any more: {src}")
            elif dst.exists():
                msgs.append(f"{r['id']}: something already exists at {dst}; left in Trash")
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.rename(src, dst)
                msgs.append(f"{r['id']}: restored {dst}")
    return msgs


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
    return "~" + p[len(home):] if p.startswith(home + "/") else p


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
        return {"trashed": ("ok", "moved to Trash"), "pruned": ("ok", "pruned"), "covered": ("ok", "moved with parent"),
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
        if not amount:
            note = "Nothing was moved this time."
        else:
            note = "Moved to the Trash — empty it to free the space on disk. Anything can be put back until then."
            if data["pruned_bytes"]:
                note += f" Includes {human(data['pruned_bytes'])} of Docker build cache, freed straight away."
        facts = [(counts.get("trashed", 0) + counts.get("pruned", 0), "cleaned"), (counts.get("kept", 0), "kept"),
                 (counts.get("skipped", 0) + counts.get("failed", 0), "skipped"),
                 (human(data["disk_after"]["free"] + data["trashed_bytes"]), "free once the Trash is emptied")]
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
    args = ap.parse_args(argv)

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
        plan_path.write_text(json.dumps(plan, indent=1))
        html_path = ctx.state / "reports" / f"{stamp}-{args.mode}-preview.html"
        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(render_html(plan, final=False))
        print_plan(plan, plan_path, html_path)
        return 0

    if args.cmd == "apply":
        if not args.yes and not args.check:
            print("Refusing to move anything: pass --yes only after the user has confirmed the list.", file=sys.stderr)
            return 2
        plan = json.loads(Path(args.plan).read_text())
        if plan.get("tool") != "agent-cleanup":
            print("Not an agent-cleanup plan.", file=sys.stderr)
            return 2
        age = time.time() - plan["created"]
        if age > PLAN_MAX_AGE_S:
            print(f"Plan is {age / 60:.0f} minutes old (limit 60). Run the scan again.", file=sys.stderr)
            return 2
        ctx = Ctx(extra_roots=plan.get("roots", []), excludes=plan["excludes"],
                  active_window_h=plan.get("active_window_h", 2.0))
        summaries = json.loads(Path(args.summaries).read_text()) if args.summaries else {}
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
        log_path.write_text(json.dumps(log, indent=1))
        html_path = ctx.state / "reports" / f"{stamp}-{plan['mode']}.html"
        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(render_html(log, final=True, log_path=str(log_path)))
        counts = {}
        for r in log["results"]:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        print(f"Reclaimed: {human(log['reclaimed'])}  (in Trash: {human(log['trashed_bytes'])}, "
              f"docker pruned: {human(log['pruned_bytes'])})")
        print("Results: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
        for r, it in zip(log["results"], log["items"]):
            if r["status"] in ("skipped", "failed"):
                print(f"  {r['id']} {r['status']}: {r['detail']}")
        print(f"Report: {html_path}\nLog: {log_path}")
        if not args.no_open and sys.platform == "darwin":
            run(["open", str(html_path)], timeout=20)
        return 0

    if args.cmd == "restore":
        log = json.loads(Path(args.log).read_text())
        for m in do_restore(log, split(args.id)):
            print(m)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
