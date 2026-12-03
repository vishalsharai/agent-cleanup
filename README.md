# agent-cleanup

[![tests](https://github.com/vishalsharai/agent-cleanup/actions/workflows/tests.yml/badge.svg)](https://github.com/vishalsharai/agent-cleanup/actions/workflows/tests.yml)
![macOS](https://img.shields.io/badge/macOS-supported-0f9f75) ![Linux](https://img.shields.io/badge/Linux-supported-0f9f75) ![Windows](https://img.shields.io/badge/Windows-supported-0f9f75)

**Get your disk back from the files AI coding agents leave behind, without losing anything you still need.**

When Claude Code, T3, Codex and the tools they run work in worktrees, they leave things behind:
- session scratchpads;
- `node_modules` and `target` folders;
- stale worktrees and thread scratch folders;
- Xcode build data (on macOS);
- updater downloads;
- package caches;
- dev servers that are still running.

`agent-cleanup` is a Claude Code plugin that finds all of it, decides what is safe to remove, asks you about the rest with clickable questions, and moves it to the Trash (the Recycle Bin on Windows). Then it opens a report showing how much space you got back, and asks whether to empty the Trash. It works on **macOS, Linux and Windows**.

<p align="center">
  <img src="docs/report-dial.png" alt="The final report: a dial around the amount of space reclaimed" width="560">
</p>

---

## Contents

- [Install](#install)
- [Usage](#usage)
- [How a run works](#how-a-run-works)
- [Modes](#modes)
- [Platforms and storage points](#platforms-and-storage-points)
- [Conditions: what is removed, asked about or never touched](#conditions)
- [Undo and emptying the Trash](#undo-and-emptying-the-trash)
- [The report](#the-report)
- [Running the script directly](#running-the-script-directly)
- [Project layout](#project-layout)
- [Tests](#tests)
- [Limitations](#limitations)

---

## Install

```bash
claude plugin marketplace add vishalsharai/agent-cleanup     # straight from GitHub
claude plugin install agent-cleanup@agent-cleanup
```

Or, from a local clone, `claude plugin marketplace add ./agent-cleanup`.

Start a new Claude Code session after installing. Requirements: macOS, Linux or Windows, with Python 3.9 or later and git. Nothing else is needed; the script uses only the standard library. On Windows, Claude runs it with `python` or `py -3`.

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
6. **Move.** Each item is checked again just before it moves. Anything that changed since the scan is skipped. The items then go to the Trash (macOS and Linux) or the Recycle Bin (Windows).
7. **Report.** An HTML report opens, with a dial around the amount reclaimed.
8. **Follow-ups, also clicks:**
   - **Empty the Trash?** *Empty this cleanup's items* (the default), *Empty the whole Trash*, *Not now*, or *Put something back first*. Emptying updates the report to show the space as free on disk.
   - What to do about space a running program is holding: *leave it*, *show what it is*, or *stop it and clean up*.

---

## Modes

| Mode | What it moves to the Trash |
|---|---|
| **`working`** | Finished Claude Code session folders in its temp folder (see [storage points](#platforms-and-storage-points)), build output inside linked worktrees and T3 scratch folders, rotated T3 logs, leftover `claude-plugin-*.zip` downloads, and Jest and Node temp caches. It never removes a worktree or scratch folder itself. |
| **`worktrees`** | Everything in `working`, **plus** whole linked git worktrees and whole T3 scratch folders. |
| **`full`** | Everything in `worktrees`, **plus** Xcode DerivedData and iOS DeviceSupport (macOS), app updater downloads (Codex, Claude, T3, Cursor), npm, bun, uv, pnpm, yarn and pip caches, older Claude Code binaries, and the Docker build cache. |

The scan always covers `full`, so the mode question can show you each mode's total. The mode you pick limits what is actually moved.

---

## Platforms and storage points

Where each kind of leftover lives on each OS. `~` is your home folder (`%USERPROFILE%` on Windows).

| What | macOS | Linux | Windows |
|---|---|---|---|
| **Claude Code session temp** | `/private/tmp/claude-<uid>/` | `/tmp/claude-<uid>/` | `C:\tmp\claude-0\` |
| | *If `$CLAUDE_CODE_TMPDIR` is set, `$CLAUDE_CODE_TMPDIR/claude-<uid>` is used on every OS* | | |
| **Plugin download zips** | `/private/tmp/claude-plugin-*.zip` | `/tmp/claude-plugin-*.zip` | `%TEMP%\claude-plugin-*.zip` |
| **Jest / Node temp caches** | `$TMPDIR/jest_*`, `node-compile-cache` | `/tmp/jest_*`, `node-compile-cache` | `%TEMP%\jest_*`, `node-compile-cache` |
| **T3 scratch folders and logs** | `~/.t3/scratch/`, `~/.t3/userdata/logs/` | same | same |
| **Agent worktrees** | wherever their repo puts them: `~/.t3/worktrees`, `~/.codex/worktrees`, `<repo>/.claude/worktrees`, sibling folders… | same | same |
| **Repos searched** | `~/Documents/GitHub`, `~/Developer`, `~/Projects`, `~/code`, `~/src`, `~/dev`, `~/repos`, `~/git`, `~/workspace`, `~/work` | same | same, plus `~\source\repos` |
| **Xcode** | `~/Library/Developer/Xcode/DerivedData`, `…/iOS DeviceSupport` | — | — |
| **App updater caches** | `~/Library/Caches/*-updater`, `*.ShipIt`, Codex Sparkle | `~/.cache/*-updater` | `%LOCALAPPDATA%\*-updater` |
| **npm** | `~/.npm/_cacache` | `~/.npm/_cacache` | `%LOCALAPPDATA%\npm-cache\_cacache` |
| **bun** | `~/.bun/install/cache` | same | same |
| **uv** | `~/.cache/uv` | `~/.cache/uv` | `%LOCALAPPDATA%\uv\cache` |
| **pnpm** | `~/Library/pnpm/store`, `~/Library/Caches/pnpm` | `~/.local/share/pnpm/store`, `~/.cache/pnpm` | `%LOCALAPPDATA%\pnpm\store`, `%LOCALAPPDATA%\pnpm-cache` |
| **yarn** | `~/Library/Caches/Yarn` | `~/.cache/yarn` | `%LOCALAPPDATA%\Yarn\Cache` |
| **pip** | `~/Library/Caches/pip` | `~/.cache/pip` | `%LOCALAPPDATA%\pip\Cache` |
| **Old Claude Code binaries** | `~/.local/share/claude/versions/` | same | same, and `%LOCALAPPDATA%\claude\versions` |
| **Trash** | `~/.Trash` | `~/.local/share/Trash` (freedesktop spec), or `<mount>/.Trash-<uid>` for other drives | Recycle Bin (`<drive>:\$Recycle.Bin\<SID>`) |
| **"In use" check** | `lsof` | `/proc/<pid>/cwd` and `/proc/<pid>/fd` | the move itself fails while anything has a file open there |
| **Plans, logs, reports** | `~/.agent-cleanup/` | same | same |

On Linux, `$XDG_CACHE_HOME`, `$XDG_DATA_HOME` and `$XDG_CONFIG_HOME` are respected when set.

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
| App data: `~/Library/Application Support`, `~/Library/Keychains` and iCloud Drive (macOS); `~/.local/share`, `~/.mozilla` and Flatpak's `~/.var` (Linux); `%APPDATA%`, `%LOCALAPPDATA%` and OneDrive (Windows) | Only the exact cache folders listed in [storage points](#platforms-and-storage-points) can be removed from inside these |
| `~/.ssh`, `~/.aws`, `~/.azure`, `~/.gnupg`, `~/.config`, `~/.kube`, `~/.docker`, `~/.colima` | Credentials and config |
| Your home folder, Documents, Desktop, Downloads, repo roots, and the Trash itself | Nothing that contains these can be removed |
| Locked worktrees (`git worktree lock`) | You asked git to keep them |
| Symlinks and Windows junctions | Never followed or moved |

Each category also has an allowed area. An item outside its category's area, such as a "build folder" that isn't inside a worktree or scratch folder, is refused.

### Skipped because it is in use

| Condition | How it is detected |
|---|---|
| **A running program has files open there** | macOS: a single `lsof` pass. Linux: every process's working directory and open files in `/proc`. Either way, the report names the program and its process ID, such as `postgres (pid 72562)`. Windows: the move itself is refused while anything is in use, so the item is skipped. |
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
- **Whether it's in use:** a new `lsof` or `/proc` pass, plus the recent-activity check. On Windows, a rename-and-back probe; Windows refuses it while anything has a file open there.
- **Whether its git state changed:** a fingerprint of `HEAD` plus `git status` taken at scan time, which also covers files outside git. If you edited a worktree after the scan, it is skipped.
- **Whether the plan is too old:** plans older than an hour are refused, and you're asked to scan again.

The scanner runs git with `--no-optional-locks`, so reading your repos never rewrites their index.

---

## Undo and emptying the Trash

`scan` and `apply` never delete anything. Items go to the Trash on macOS and Linux, or the Recycle Bin on Windows, and every move is logged, so a run can be undone:

```bash
python3 plugins/agent-cleanup/skills/clean/scripts/agent_cleanup.py restore --log ~/.agent-cleanup/logs/<run>.json
python3 plugins/agent-cleanup/skills/clean/scripts/agent_cleanup.py restore --log ~/.agent-cleanup/logs/<run>.json --id w2
```

Disk space is only freed once the Trash is **emptied**. At the end of a run, the skill asks:

| Choice | What happens |
|---|---|
| **Empty this cleanup's items** (default) | Permanently deletes exactly what this run moved. Anything else in your Trash stays. |
| **Empty the whole Trash** | Also deletes everything else that's already in it. |
| **Not now** | Everything stays recoverable. |
| **Put something back first** | Restores the items you pick, then asks again. |

```bash
python3 plugins/agent-cleanup/skills/clean/scripts/agent_cleanup.py empty-trash --log <log> --all --check   # deletes nothing
python3 plugins/agent-cleanup/skills/clean/scripts/agent_cleanup.py empty-trash --log <log> --yes         # this run's items only
python3 plugins/agent-cleanup/skills/clean/scripts/agent_cleanup.py empty-trash --log <log> --all --yes   # the whole Trash
```

`empty-trash` only ever deletes paths that were recorded by the run **and** are still inside the Trash. A log that was edited to point somewhere else is ignored. Afterwards the report is updated to show the space as free on disk.

### Can an agent actually empty the Trash?

| | This run's items | The whole Trash |
|---|---|---|
| **macOS** | **Yes.** It deletes the exact paths it moved into `~/.Trash`. | **With your OK, once.** macOS privacy protection stops apps from listing `~/.Trash`, so this asks Finder to empty it. The first time, macOS asks whether the app (Terminal, T3, VS Code…) may control Finder. Alternatively, give the app Full Disk Access. |
| **Linux** | **Yes.** It deletes the item from `Trash/files` and its `.trashinfo`. | **Yes.** It uses `gio trash --empty` when available, or clears `~/.local/share/Trash` directly. |
| **Windows** | **Yes.** It deletes the item's `$R…` and `$I…` entries in `$Recycle.Bin`. | **Yes.** It uses the Shell API (`SHEmptyRecycleBin`), with no confirmation dialog. |

On Windows, an item too large for the Recycle Bin makes Windows ask before deleting it outright. It is never deleted silently.

The **Docker build cache** is the one exception to the Trash. It can only be cleared with `docker builder prune`, which frees the space immediately and can't be undone. The skill tells you this before you confirm.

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
python3 $CLEAN empty-trash --log <log> [--all] (--check | --yes)
```

| Flag | Command | Meaning |
|---|---|---|
| `--mode working\|worktrees\|full` | scan, apply | What to scan, or what to move from the plan |
| `--exclude <path>` | scan | Never touch this path (repeatable) |
| `--root <dir>` | scan | Extra folder that holds git repos, beyond the [defaults](#platforms-and-storage-points) |
| `--active-window-hours <n>` | scan | Skip anything used within *n* hours (default 2) |
| `--recent-days <n>` | scan | Ask about clean worktrees used within *n* days (default 7) |
| `--min-size-mb <n>` | scan | Ignore smaller build folders (default 1) |
| `--check` | apply | Run every check, print what would move, move nothing |
| `--yes` | apply | Required to move anything. Pass it only after the user has confirmed. |
| `--categories a,b` | apply | Only move these categories |
| `--approve id,…` | apply | Flagged items the user chose to move |
| `--skip id,…` | apply | Items to keep |
| `--summaries file.json` | apply | `{id: summary}` shown in the report |
| `--log <log>` | restore, empty-trash | The run to undo, or whose items to delete |
| `--all` | empty-trash | Empty the whole Trash or Recycle Bin, not just the run's items |
| `--check` | empty-trash | Show sizes and whether it's possible; delete nothing |
| `--yes` | empty-trash | Required to delete anything. Pass it only after the user has chosen. |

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
│       └── scripts/agent_cleanup.py         # scanning, safety rules, Trash backends, restore, empty-trash, report
├── tests/test_agent_cleanup.py              # end-to-end safety tests
├── .github/workflows/tests.yml              # runs them on macOS, Linux and Windows
└── docs/report-dial.png
```

## Tests

```bash
python3 -m unittest discover -s tests -v
```

The 43 tests run in CI on **macOS, Linux and Windows**. They build a fake home folder with real git repos, linked worktrees (clean, dirty, locked, recently used, and one holding a git-ignored `.env.local`), scratch folders (empty, a prototype with no git, and a local-only clone), agent temp folders, per-OS caches and Xcode data. Then they check, end to end:

- Main repos and agent data never appear in a plan, even if the plan is edited by hand.
- Unsaved work, non-git files, recent worktrees and DeviceSupport all need an OK.
- Folders held open by a running process are skipped, including ones opened after the scan.
- Changes made after the scan are caught by the fingerprint.
- `--check` moves nothing; mode and category filters work; old plans are refused.
- `restore` puts everything back.
- Each Trash backend works for real: the macOS folder, freedesktop `files/` plus `.trashinfo` on Linux, and the actual Recycle Bin on Windows (in CI). That covers moving, restoring and emptying.
- `empty-trash` deletes only the run's own items, never anything outside the Trash, and refuses without `--yes`.
- Full mode finds each OS's package-manager, updater and Claude Code version folders.

## Limitations

- **The Trash must be emptied** to actually free the space. The skill offers to do it at the end.
- **Emptying the whole Trash on macOS** needs a one-time permission for the app to control Finder.
- **Windows "in use" detection happens at move time, not at scan time.** A folder a program is using shows up in the preview, then gets skipped when you confirm.
- **On Linux, items on another drive** go to that drive's `.Trash-<uid>` folder, as the freedesktop spec says. If `/tmp` is a RAM disk, that means a `.Trash-<uid>` folder inside `/tmp`.
- **Session detection is tuned for Claude Code and T3.** Other agents are covered through their worktrees and the caches they leave.
- **"In use" is a snapshot.** A program that starts writing after the final re-check, a fraction of a second before the move, isn't caught. Anything moved can still be put back from the Trash.
