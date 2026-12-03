# agent-cleanup

**Get your disk back from the files AI coding agents leave behind, without losing anything you still need.**

When Claude Code, T3, Codex and the tools they run work in worktrees, they leave things behind:
- session scratchpads;
- `node_modules` and `target` folders;
- stale worktrees and thread scratch folders;
- Xcode build data;
- updater downloads;
- package caches;
- dev servers that are still running.

`agent-cleanup` is a Claude Code plugin that finds all of it, decides what is safe to remove, asks you about the rest with clickable questions, and moves it to the Trash. Then it opens a report showing how much space you got back.

<p align="center">
  <img src="docs/report-dial.png" alt="The final report: a dial around the amount of space reclaimed" width="560">
</p>

---

## Contents

- [Install](#install)
- [Usage](#usage)
- [How a run works](#how-a-run-works)
- [Modes](#modes)
- [Conditions: what is removed, asked about or never touched](#conditions)
- [Undo](#undo)
- [The report](#the-report)
- [Running the script directly](#running-the-script-directly)
- [Project layout](#project-layout)
- [Tests](#tests)
- [Limitations](#limitations)

---

## Install

```bash
claude plugin marketplace add ~/Documents/GitHub/agent-cleanup
claude plugin install agent-cleanup@agent-cleanup
```

Start a new Claude Code session after installing. Requirements: macOS, Python 3.9 or later, and git. Nothing else is needed; the script uses only the standard library.

## Usage

```
/agent-cleanup:clean               # scan everything, then pick a mode with a click
/agent-cleanup:clean working       # temp folders, logs and build output only
/agent-cleanup:clean worktrees     # + whole worktrees and scratch folders
/agent-cleanup:clean full          # + Xcode, updater and package caches, Docker build cache
```

You can also just ask: *"clean up the files my agents left behind"*.

You never have to type anything after the first message. Every decision is a question you answer with a click.

---

## How a run works

```
scan ──▶ summarise ──▶ ask ──▶ check ──▶ confirm ──▶ move to Trash ──▶ report ──▶ follow-ups
(dry run)  (subagents)  (clicks)  (no-op)    (click)    (re-verified)    (dial)     (clicks)
```

1. **Scan (dry run).** The bundled script walks every place agents write to. It sizes each item, applies all the safety rules and writes a plan. Nothing is moved, and a preview report is saved.
2. **Summarise unsaved work.** For each worktree or folder with work that exists nowhere else, Claude starts a small, read-only Haiku subagent. It reads the diff, the untracked files and the history, then answers in four sentences: what the work is, how far along it is, what would be lost, and whether to keep it.
3. **Ask, with clicks only:**
   - **Mode:** `working`, `worktrees` or `full`, each shown with the space it would free, or *stop here*.
   - **Each flagged item:** *Keep* (the default) or *Move to Trash*. The question includes the path, branch, risks and the subagent's summary.
   - **Categories:** tick boxes with sizes, such as *Xcode build data · 33 GB*. Anything left unticked stays.
4. **Check.** The script runs everything again in check-only mode and reports exactly how many items and how much space your choices add up to.
5. **Confirm.** One last click: *Move them*, *Show me the list first* or *Cancel*.
6. **Move.** Each item is checked again just before it moves. Anything that changed since the scan is skipped. The items are then renamed into the Trash.
7. **Report.** An HTML report opens, with a dial around the amount reclaimed.
8. **Follow-ups, also clicks:**
   - What to do about space a running program is holding: *leave it*, *show what it is*, or *stop it and clean up*.
   - Whether to put anything back.

---

## Modes

| Mode | What it moves to the Trash |
|---|---|
| **`working`** | Finished Claude Code session folders in `/private/tmp/claude-<uid>`, build output inside linked worktrees and T3 scratch folders, rotated T3 logs, leftover `claude-plugin-*.zip` downloads, and Jest and Node temp caches. It never removes a worktree or scratch folder itself. |
| **`worktrees`** | Everything in `working`, **plus** whole linked git worktrees and whole T3 scratch folders. |
| **`full`** | Everything in `worktrees`, **plus** Xcode DerivedData and iOS DeviceSupport, app updater downloads (Codex, Claude, T3, Cursor), npm, bun, uv, pnpm and yarn caches, older Claude Code binaries, and the Docker build cache. |

The scan always covers `full`, so the mode question can show you each mode's total. The mode you pick limits what is actually moved.

---

<a name="conditions"></a>
## Conditions: what is removed, asked about or never touched

Every rule below is enforced by the script, [`agent_cleanup.py`](plugins/agent-cleanup/skills/clean/scripts/agent_cleanup.py), not by the prompt. A plan file that was edited by hand still cannot break them.

### Never touched, in any mode

| Protected | Why |
|---|---|
| **Main repo checkouts** and everything inside them, except linked worktrees | Your real repos. Only worktrees set up on top of them can be removed. |
| `~/.claude` | Memory, settings, skills, plugins, session history, `CLAUDE.md` |
| `~/.codex` | Codex sessions, history and config |
| `~/.t3/userdata` (except rotated logs) and `~/.t3/tools` | T3's database and tools |
| `~/Library/Application Support`, `~/Library/Keychains`, iCloud Drive | App data |
| `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.config`, `~/.kube`, `~/.docker`, `~/.colima` | Credentials and config |
| Your home folder, Documents, Desktop, Downloads, repo roots, and the Trash itself | Nothing that contains these can be removed |
| Locked worktrees (`git worktree lock`) | You asked git to keep them |
| Symlinks | Never followed or moved |

Each category also has an allowed area. An item outside its category's area, such as a "build folder" that isn't inside a worktree or scratch folder, is refused.

### Skipped because it is in use

| Condition | How it is detected |
|---|---|
| **A running program has files open there** | A single `lsof` pass. The report names the program and its process ID, such as `postgres (pid 72562)`. |
| **An agent session used it recently** | The session's transcript in `~/.claude/projects` was updated within the last 2 hours. |
| **Files changed recently** | Something in the folder was modified within the last 2 hours. |
| **It is the current session** | The current directory and the session's scratchpad are always excluded. |
| **Build output inside a worktree with uncommitted work** | You're probably still working there, so its `node_modules` stays. |

Space held by a running program is listed in the report under *Held by running programs*, so you know what to stop.

### Asked about first (default: keep)

These items appear as their own *Keep / Move to Trash* question. Nothing moves unless you click *Move to Trash*.

| Kind | Condition |
|---|---|
| **Unsaved work** | Any of the following, which exist nowhere else: uncommitted changes or untracked files; stashes or commits not on any remote (for scratch clones); a detached HEAD with commits that aren't on any branch; **git-ignored files that aren't build output**, such as `.env.local` or `docs/plans`; or **files in a scratch folder that aren't in any git repo**, such as prototype source, CSVs or screenshots. |
| **Recently used worktree** | A clean worktree that was used within the last **7 days**. |
| **Slow to get back** | Each iOS DeviceSupport folder, about 7 GB per device. Xcode copies it back from the phone, which takes several minutes. |

For unsaved work, a subagent explains what the work is before you're asked.

### What counts as build output

A folder is removed as build output only if it is safe to regenerate:

| Rule | Folders |
|---|---|
| Always build output | `node_modules`, `.next`, `.turbo`, `.nuxt`, `.svelte-kit`, `.parcel-cache`, `.gradle`, `DerivedData`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache`, `.expo` |
| Build output only with a marker | `target` (next to `Cargo.toml`, or containing `CACHEDIR.TAG`), `.venv` and `venv` (containing `pyvenv.cfg`), `Pods` (next to a `Podfile`) |
| Build output only if git ignores it | `dist`, `build`, `out`, `coverage`, `.cache`, `.build`, `.output` |
| **Never** build output | Any of the above that contains a file tracked by git, because then it's source |

### Checked again right before anything moves

Between your click and the move, every item is checked again:
- **The protection rules** above.
- **Whether it's in use:** a new `lsof` pass, plus the recent-activity check.
- **Whether its git state changed:** a fingerprint of `HEAD` plus `git status` taken at scan time, which also covers files outside git. If you edited a worktree after the scan, it is skipped.
- **Whether the plan is too old:** plans older than an hour are refused, and you're asked to scan again.

The scanner runs git with `--no-optional-locks`, so reading your repos never rewrites their index.

---

## Undo

Nothing is deleted. Items are renamed into `~/.Trash`, and every move is logged:

```bash
python3 plugins/agent-cleanup/skills/clean/scripts/agent_cleanup.py restore --log ~/.agent-cleanup/logs/<run>.json
python3 plugins/agent-cleanup/skills/clean/scripts/agent_cleanup.py restore --log ~/.agent-cleanup/logs/<run>.json --id w2
```

Disk space is freed only when you **empty the Trash**. The report tells you how much free space you'll have once you do.

The **Docker build cache** is the one exception. It can only be cleared with `docker builder prune`, which frees the space immediately and can't be undone. The skill tells you this before you confirm.

---

## The report

Every run writes a self-contained HTML file to `~/.agent-cleanup/reports/` and opens it:

- **A dial** around the amount reclaimed, showing it as a share of the disk space in use.
- **Held by running programs:** big folders left alone, and which program is holding each one.
- **Where it came from:** a thin bar for each category.
- **Your call:** every flagged item, what you decided, its risks and the subagent's summary.
- **Everything:** expandable lists of every item with its path, size, status and reason, plus everything that was protected or skipped.

It follows your system's light or dark mode and works on a phone-width screen. A dry run writes the same report as a *preview*.

---

## Running the script directly

The skill drives everything. You can still run the script yourself:

```bash
CLEAN=plugins/agent-cleanup/skills/clean/scripts/agent_cleanup.py

python3 $CLEAN scan --mode full                       # dry run: plan + preview report
python3 $CLEAN apply --plan <plan> --check --mode working   # what would move; moves nothing
python3 $CLEAN apply --plan <plan> --yes --mode full \
        --categories agent-temp,build-output,xcode --approve w2,X3 --summaries notes.json
python3 $CLEAN restore --log <log> [--id <id>]
```

| Flag | Command | Meaning |
|---|---|---|
| `--mode working\|worktrees\|full` | scan, apply | What to scan, or what to move from the plan |
| `--exclude <path>` | scan | Never touch this path (repeatable) |
| `--root <dir>` | scan | Extra folder that holds git repos. The defaults are `~/Documents/GitHub`, `~/Developer`, `~/Projects`, `~/code`, `~/src`, `~/dev`, `~/repos`, `~/workspace` and `~/work`. |
| `--active-window-hours <n>` | scan | Skip anything used within *n* hours (default 2) |
| `--recent-days <n>` | scan | Ask about clean worktrees used within *n* days (default 7) |
| `--min-size-mb <n>` | scan | Ignore smaller build folders (default 1) |
| `--check` | apply | Run every check, print what would move, move nothing |
| `--yes` | apply | Required to move anything. Pass it only after the user has confirmed. |
| `--categories a,b` | apply | Only move these categories |
| `--approve id,…` | apply | Flagged items the user chose to move |
| `--skip id,…` | apply | Items to keep |
| `--summaries file.json` | apply | `{id: summary}` shown in the report |

Category keys: `agent-temp`, `build-output`, `logs`, `plugin-zips`, `tool-temp`, `worktree`, `scratch`, `xcode`, `updates`, `pkg-cache`, `claude-versions`, `docker`.

Plans, logs and reports are kept in `~/.agent-cleanup/`.

---

## Project layout

```
agent-cleanup/
├── .claude-plugin/marketplace.json          # local marketplace, so it can be installed
├── plugins/agent-cleanup/
│   ├── .claude-plugin/plugin.json
│   └── skills/clean/
│       ├── SKILL.md                         # the workflow Claude follows (scan → ask → apply → report)
│       └── scripts/agent_cleanup.py         # scanning, safety rules, Trash moves, restore, HTML report
├── tests/test_agent_cleanup.py              # end-to-end safety tests
└── docs/report-dial.png
```

## Tests

```bash
python3 -m unittest discover -s tests -v
```

The 30 tests build a fake home folder with real git repos, linked worktrees (clean, dirty, locked, recently used, and one holding a git-ignored `.env.local`), scratch folders (empty, a prototype with no git, and a local-only clone), agent temp folders, and Xcode data. Then they check, end to end:

- Main repos and agent data never appear in a plan, even if the plan is edited by hand.
- Unsaved work, non-git files, recent worktrees and DeviceSupport all need an OK.
- Folders held open by a running process are skipped, including ones opened after the scan.
- Changes made after the scan are caught by the fingerprint.
- `--check` moves nothing; mode and category filters work; old plans are refused.
- `restore` puts everything back.

## Limitations

- **macOS only.** It relies on `~/.Trash`, `lsof` and macOS locations such as `~/Library/Caches` and Xcode.
- **The Trash must be emptied** to actually free the space.
- **Session detection is tuned for Claude Code and T3.** Other agents are covered through their worktrees and the caches they leave.
- **"In use" is a snapshot.** A program that starts writing after the final re-check, a fraction of a second before the move, isn't caught. Anything moved can still be put back from the Trash.
