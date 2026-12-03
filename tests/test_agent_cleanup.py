"""End-to-end tests for agent_cleanup.py against a fake HOME full of real git repos and worktrees.

Run:  python3 -m unittest discover -s tests -v
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "plugins/agent-cleanup/skills/clean/scripts/agent_cleanup.py"
OLD = time.time() - 10 * 86400
RECENT = time.time() - 1 * 86400
U1 = "11111111-1111-1111-1111-111111111111"
U2 = "22222222-2222-2222-2222-222222222222"


def sh(*cmd, cwd=None):
    subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t"})


def write(p: Path, text="x" * 2048):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def age_tree(root: Path, when=OLD):
    for dirpath, dirnames, filenames in os.walk(root):
        for n in filenames + dirnames:
            try:
                os.utime(os.path.join(dirpath, n), (when, when), follow_symlinks=False)
            except OSError:
                pass
    os.utime(root, (when, when))


class World:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name).resolve()
        self.t = t
        self.home = t / "home"
        self.ptmp = t / "ptmp"
        self.trash = t / "trash"
        self.state = t / "state"
        self.tdir = t / "tdir"
        self.cwd = t / "elsewhere"
        for d in (self.home, self.ptmp, self.trash, self.tdir, self.cwd):
            d.mkdir(parents=True)
        h = self.home
        gh = h / "Documents/GitHub"
        # main repo
        self.main = gh / "app"
        write(self.main / "src/index.js", "console.log(1)")
        write(self.main / ".gitignore", "node_modules/\ndist/\n.env.local\n")
        write(self.main / "build/keep.txt", "tracked build dir")
        sh("git", "init", "-q", "-b", "main", cwd=self.main)
        sh("git", "add", "-A", cwd=self.main)
        sh("git", "commit", "-qm", "init", cwd=self.main)
        write(self.main / "node_modules/pkg/index.js")
        # worktrees
        self.wt_clean = gh / "worktrees/app-clean"
        self.wt_dirty = gh / "worktrees/app-dirty"
        self.wt_locked = gh / "worktrees/app-locked"
        self.wt_env = gh / "worktrees/app-env"
        self.wt_recent = gh / "worktrees/app-recent"
        sh("git", "worktree", "add", "-q", "-b", "clean", str(self.wt_clean), cwd=self.main)
        sh("git", "worktree", "add", "-q", "-b", "dirty", str(self.wt_dirty), cwd=self.main)
        sh("git", "worktree", "add", "-q", "-b", "locked", str(self.wt_locked), cwd=self.main)
        sh("git", "worktree", "lock", str(self.wt_locked), cwd=self.main)
        sh("git", "worktree", "add", "-q", "-b", "env", str(self.wt_env), cwd=self.main)
        sh("git", "worktree", "add", "-q", "-b", "recent", str(self.wt_recent), cwd=self.main)
        write(self.wt_env / ".env.local", "SECRET=only-copy")
        write(self.wt_clean / "node_modules/pkg/index.js")
        write(self.wt_clean / "dist/bundle.js")
        write(self.wt_dirty / "src/index.js", "console.log('work in progress')")
        write(self.wt_dirty / "node_modules/pkg/index.js")
        # T3 scratch: plain folder + folder with a local-only clone
        self.scratch_plain = h / ".t3/scratch/2026-01-01-plain-aaaa1111"
        write(self.scratch_plain / ".DS_Store")
        write(self.scratch_plain / "node_modules/x/index.js")
        self.scratch_proto = h / ".t3/scratch/2026-01-01-proto-cccc3333"
        write(self.scratch_proto / "app/src/main.rs", "fn main() {}")
        write(self.scratch_proto / "app/node_modules/x/index.js")
        self.scratch_clone = h / ".t3/scratch/2026-01-01-clone-bbbb2222"
        repo = self.scratch_clone / "repo"
        write(repo / "a.txt")
        sh("git", "init", "-q", "-b", "main", cwd=repo)
        sh("git", "add", "-A", cwd=repo)
        sh("git", "commit", "-qm", "local only", cwd=repo)
        # agent data that must never move
        write(h / ".claude/settings.json", "{}")
        write(h / ".claude/CLAUDE.md", "me")
        write(h / ".t3/userdata/state.sqlite")
        write(h / ".t3/userdata/logs/server.trace.ndjson")
        write(h / ".t3/userdata/logs/server.trace.ndjson.1")
        # Claude Code temp: one finished session, one active
        uid = os.getuid()
        self.sess_old = self.ptmp / f"claude-{uid}/-proj/{U1}"
        self.sess_live = self.ptmp / f"claude-{uid}/-proj/{U2}"
        write(self.sess_old / "scratchpad/big.bin", "y" * 50_000)
        write(self.sess_live / "scratchpad/f.txt")
        write(self.ptmp / "claude-plugin-123-abc.zip")
        write(self.tdir / "jest_dx/cache.json")
        # Xcode
        self.device_support = h / "Library/Developer/Xcode/iOS DeviceSupport/iPhone15,2 18.0"
        self.derived = h / "Library/Developer/Xcode/DerivedData/app-abc"
        write(self.device_support / "Symbols/dyld")
        write(self.derived / "Build/x.o")
        age_tree(self.t)
        age_tree(self.wt_recent, RECENT)
        age_tree(self.main / ".git/worktrees/app-recent", RECENT)
        # live session: fresh transcript
        write(h / f".claude/projects/-proj/{U2}.jsonl", "{}")

    def env(self):
        return {**os.environ, "HOME": str(self.home), "AGENT_CLEANUP_TMP_ROOT": str(self.ptmp),
                "AGENT_CLEANUP_TRASH": str(self.trash), "AGENT_CLEANUP_STATE": str(self.state),
                "TMPDIR": str(self.tdir), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}

    def run(self, *args):
        p = subprocess.run([sys.executable, str(SCRIPT), *args], cwd=self.cwd, env=self.env(),
                           capture_output=True, text=True)
        return p.returncode, p.stdout + p.stderr

    def scan(self, mode):
        out = self.state / f"plan-{mode}.json"
        rc, text = self.run("scan", "--mode", mode, "--min-size-mb", "0", "--out", str(out))
        assert rc == 0, text
        return json.loads(out.read_text()), out

    def apply(self, plan_path, *extra):
        return self.run("apply", "--plan", str(plan_path), "--no-open", *extra)

    def last_log(self):
        logs = sorted((self.state / "logs").glob("*.json"))
        return json.loads(logs[-1].read_text()), logs[-1]


def paths(plan, cat=None):
    return {p for it in plan["items"] if cat is None or it["category"] == cat for p in it["paths"]}


def by_path(plan, p):
    return next(it for it in plan["items"] if str(p) in it["paths"])


class ScanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.w = World()
        cls.working, _ = cls.w.scan("working")
        cls.worktrees, _ = cls.w.scan("worktrees")

    @classmethod
    def tearDownClass(cls):
        cls.w.tmp.cleanup()

    def test_working_finds_temp_and_build_output(self):
        w, all_paths = self.w, paths(self.working)
        self.assertIn(str(w.sess_old), all_paths)
        self.assertIn(str(w.wt_clean / "node_modules"), all_paths)
        self.assertIn(str(w.wt_clean / "dist"), all_paths)  # git-ignored
        self.assertIn(str(w.scratch_plain / "node_modules"), all_paths)
        self.assertIn(str(w.ptmp / "claude-plugin-123-abc.zip"), all_paths)
        self.assertIn(str(w.home / ".t3/userdata/logs/server.trace.ndjson.1"), all_paths)
        self.assertIn(str(w.tdir / "jest_dx"), all_paths)

    def test_working_never_touches_worktrees_or_scratch_as_a_whole(self):
        cats = {it["category"] for it in self.working["items"]}
        self.assertNotIn("worktree", cats)
        self.assertNotIn("scratch", cats)

    def test_active_session_is_skipped(self):
        self.assertNotIn(str(self.w.sess_live), paths(self.working))
        self.assertTrue(any(s["path"] == str(self.w.sess_live) for s in self.working["skipped"]))

    def test_main_repo_never_in_plan(self):
        for plan in (self.working, self.worktrees):
            for p in paths(plan):
                self.assertFalse(Path(p) == self.w.main or (self.w.main in Path(p).parents
                                                             and "worktrees" not in p), p)
            self.assertNotIn(str(self.w.main / "node_modules"), paths(plan))

    def test_tracked_build_dir_is_not_output(self):
        self.assertNotIn(str(self.w.wt_clean / "build"), paths(self.working))

    def test_agent_data_never_in_plan(self):
        for p in paths(self.worktrees):
            self.assertNotIn("/.claude/", p + "/")
            self.assertFalse(p.endswith("state.sqlite"))
            self.assertFalse(p.endswith("server.trace.ndjson"))

    def test_worktree_mode_flags_unsaved_work(self):
        w = self.w
        self.assertFalse(by_path(self.worktrees, w.wt_clean)["needs_confirm"])
        dirty = by_path(self.worktrees, w.wt_dirty)
        self.assertTrue(dirty["needs_confirm"])
        self.assertTrue(any("not committed" in r for r in dirty["risks"]))
        clone = by_path(self.worktrees, w.scratch_clone)
        self.assertTrue(clone["needs_confirm"])
        self.assertTrue(any("no remote" in r for r in clone["risks"]))
        self.assertFalse(by_path(self.worktrees, w.scratch_plain)["needs_confirm"])

    def test_non_git_files_need_ok(self):
        it = by_path(self.worktrees, self.w.scratch_proto)
        self.assertTrue(it["needs_confirm"])
        self.assertEqual(it["confirm"], "unsaved-work")
        self.assertTrue(any("not in any git repo" in r and "main.rs" in r for r in it["risks"]), it["risks"])

    def test_gitignored_personal_file_needs_ok(self):
        it = by_path(self.worktrees, self.w.wt_env)
        self.assertTrue(it["needs_confirm"])
        self.assertTrue(any("git-ignored" in r and ".env.local" in r for r in it["risks"]), it["risks"])

    def test_recent_clean_worktree_needs_ok(self):
        it = by_path(self.worktrees, self.w.wt_recent)
        self.assertTrue(it["needs_confirm"])
        self.assertEqual(it["confirm"], "recent")
        self.assertFalse(by_path(self.worktrees, self.w.wt_clean)["needs_confirm"])

    def test_dirty_worktree_build_output_spared(self):
        nm = str(self.w.wt_dirty / "node_modules")
        self.assertNotIn(nm, paths(self.working))
        self.assertTrue(any(s["path"] == nm and "uncommitted" in s["reason"] for s in self.working["skipped"]))

    def test_mode_totals_present(self):
        mt = self.worktrees["mode_totals"]
        self.assertIn("working", mt)
        self.assertGreaterEqual(mt["worktrees"][0], mt["worktrees"][1])

    def test_locked_worktree_skipped(self):
        self.assertNotIn(str(self.w.wt_locked), paths(self.worktrees))
        self.assertTrue(any("locked" in s["reason"] for s in self.worktrees["skipped"]))

    def test_build_output_linked_to_parent(self):
        nm = by_path(self.worktrees, self.w.wt_clean / "node_modules")
        self.assertEqual(nm["parent"], by_path(self.worktrees, self.w.wt_clean)["id"])

    def test_preview_html_written(self):
        html = sorted((self.w.state / "reports").glob("*preview.html"))
        self.assertTrue(html)
        text = html[-1].read_text()
        self.assertIn("can be reclaimed", text)
        self.assertIn("class='dial'", text)


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.w = World()

    def tearDown(self):
        self.w.tmp.cleanup()

    def test_refuses_without_yes(self):
        _, plan_path = self.w.scan("worktrees")
        rc, text = self.w.apply(plan_path)
        self.assertEqual(rc, 2)
        self.assertTrue(self.w.wt_clean.exists())

    def test_default_apply_keeps_unsaved_work(self):
        w = self.w
        plan, plan_path = w.scan("worktrees")
        rc, text = w.apply(plan_path, "--yes")
        self.assertEqual(rc, 0, text)
        self.assertFalse(w.wt_clean.exists())
        self.assertFalse(w.scratch_plain.exists())
        self.assertFalse(w.sess_old.exists())
        # kept: unsaved work + everything protected
        self.assertTrue((w.wt_dirty / "src/index.js").exists())
        self.assertTrue((w.scratch_clone / "repo/a.txt").exists())
        self.assertTrue(w.wt_locked.exists())
        self.assertTrue((w.main / "node_modules").exists())
        self.assertTrue((w.home / ".claude/settings.json").exists())
        self.assertTrue((w.home / ".t3/userdata/state.sqlite").exists())
        # build output inside a worktree with uncommitted work is left alone
        self.assertTrue((w.wt_dirty / "node_modules").exists())
        # things that need an OK are kept by default
        self.assertTrue((w.wt_env / ".env.local").exists())
        self.assertTrue(w.wt_recent.exists())
        self.assertTrue((w.scratch_proto / "app/src/main.rs").exists())
        log, _ = w.last_log()
        status = {r["id"]: r["status"] for r in log["results"]}
        self.assertEqual(status[by_path(plan, w.wt_dirty)["id"]], "kept")
        self.assertEqual(status[by_path(plan, w.wt_clean / "node_modules")["id"]], "covered")
        self.assertGreater(log["reclaimed"], 50_000)
        html = sorted((w.state / "reports").glob("*.html"))
        final = [h for h in html if "preview" not in h.name][-1].read_text()
        self.assertIn("reclaimed", final)

    def test_approved_dirty_worktree_moves(self):
        w = self.w
        plan, plan_path = w.scan("worktrees")
        wid = by_path(plan, w.wt_dirty)["id"]
        summ = w.t / "summ.json"
        summ.write_text(json.dumps({wid: "Half-finished logging change; nothing important."}))
        rc, text = w.apply(plan_path, "--yes", "--approve", wid, "--summaries", str(summ))
        self.assertEqual(rc, 0, text)
        self.assertFalse(w.wt_dirty.exists())
        final = [h for h in sorted((w.state / "reports").glob("*.html")) if "preview" not in h.name][-1].read_text()
        self.assertIn("Half-finished logging change", final)

    def test_skip_keeps_item(self):
        w = self.w
        plan, plan_path = w.scan("worktrees")
        rc, text = w.apply(plan_path, "--yes", "--skip", by_path(plan, w.wt_clean)["id"])
        self.assertEqual(rc, 0, text)
        self.assertTrue((w.wt_clean / "src/index.js").exists())

    def test_change_after_scan_is_skipped(self):
        w = self.w
        plan, plan_path = w.scan("worktrees")
        age_tree(w.wt_clean)
        write(w.wt_clean / "src/new.js", "new work")  # now dirty
        age_tree(w.wt_clean)  # old mtimes, so only the git fingerprint can catch it
        rc, text = w.apply(plan_path, "--yes")
        self.assertEqual(rc, 0, text)
        self.assertTrue((w.wt_clean / "src/new.js").exists())
        log, _ = w.last_log()
        r = next(r for r in log["results"] if r["id"] == by_path(plan, w.wt_clean)["id"])
        self.assertEqual(r["status"], "skipped")
        self.assertIn("changed since the scan", r["detail"])

    def test_tampered_plan_cannot_escape_rules(self):
        w = self.w
        plan, plan_path = w.scan("working")
        plan["items"][0]["paths"] = [str(w.main)]
        plan["items"][1]["paths"] = [str(w.home / ".claude")]
        plan_path.write_text(json.dumps(plan))
        rc, text = w.apply(plan_path, "--yes")
        self.assertEqual(rc, 0, text)
        self.assertTrue((w.main / "src/index.js").exists())
        self.assertTrue((w.home / ".claude/settings.json").exists())

    def test_folder_with_running_process_is_skipped(self):
        w = self.w
        proc = subprocess.Popen(["sleep", "60"], cwd=w.sess_old)
        try:
            plan, plan_path = w.scan("working")
            self.assertNotIn(str(w.sess_old), paths(plan))
            hit = [s for s in plan["skipped"] if s["path"] == str(w.sess_old)]
            self.assertTrue(hit and "sleep" in hit[0]["reason"], plan["skipped"])
        finally:
            proc.kill()
            proc.wait()

    def test_process_started_after_scan_blocks_move(self):
        w = self.w
        plan, plan_path = w.scan("working")
        proc = subprocess.Popen(["sleep", "60"], cwd=w.sess_old)
        try:
            rc, text = w.apply(plan_path, "--yes")
            self.assertEqual(rc, 0, text)
            self.assertTrue(w.sess_old.exists())
        finally:
            proc.kill()
            proc.wait()

    def test_full_mode_device_support_needs_ok(self):
        w = self.w
        plan, _ = w.scan("full")
        ds = by_path(plan, w.device_support)
        self.assertTrue(ds["needs_confirm"])
        self.assertEqual(ds["confirm"], "costly")
        self.assertFalse(by_path(plan, w.derived)["needs_confirm"])

    def test_apply_mode_filter(self):
        w = self.w
        plan, plan_path = w.scan("full")
        rc, text = w.apply(plan_path, "--yes", "--mode", "working")
        self.assertEqual(rc, 0, text)
        self.assertFalse(w.sess_old.exists())
        self.assertFalse((w.wt_clean / "node_modules").exists())
        self.assertTrue((w.wt_clean / "src/index.js").exists())   # whole worktree is worktrees-mode only
        self.assertTrue(w.derived.exists())                         # xcode is full-mode only

    def test_apply_category_filter(self):
        w = self.w
        plan, plan_path = w.scan("full")
        rc, text = w.apply(plan_path, "--yes", "--categories", "agent-temp,xcode")
        self.assertEqual(rc, 0, text)
        self.assertFalse(w.sess_old.exists())
        self.assertFalse(w.derived.exists())
        self.assertTrue(w.device_support.exists())                 # needs its own OK
        self.assertTrue((w.wt_clean / "node_modules").exists())
        self.assertTrue((w.ptmp / "claude-plugin-123-abc.zip").exists())

    def test_check_moves_nothing(self):
        w = self.w
        plan, plan_path = w.scan("worktrees")
        rc, text = w.run("apply", "--plan", str(plan_path), "--check", "--mode", "working")
        self.assertEqual(rc, 0, text)
        self.assertIn("CHECK ONLY", text)
        self.assertTrue(w.sess_old.exists())
        self.assertTrue((w.wt_clean / "node_modules").exists())
        self.assertFalse((w.state / "logs").exists())

    def test_apply_mode_above_scan_refused(self):
        w = self.w
        plan, plan_path = w.scan("working")
        rc, text = w.apply(plan_path, "--yes", "--mode", "full")
        self.assertEqual(rc, 2)

    def test_stale_plan_refused(self):
        w = self.w
        plan, plan_path = w.scan("working")
        plan["created"] -= 7200
        plan_path.write_text(json.dumps(plan))
        rc, text = w.apply(plan_path, "--yes")
        self.assertEqual(rc, 2)
        self.assertTrue(w.sess_old.exists())

    def test_restore(self):
        w = self.w
        plan, plan_path = w.scan("worktrees")
        w.apply(plan_path, "--yes")
        self.assertFalse(w.wt_clean.exists())
        _, log_path = w.last_log()
        rc, text = w.run("restore", "--log", str(log_path))
        self.assertEqual(rc, 0, text)
        self.assertTrue((w.wt_clean / "src/index.js").exists())
        self.assertTrue((w.sess_old / "scratchpad/big.bin").exists())


if __name__ == "__main__":
    unittest.main()
