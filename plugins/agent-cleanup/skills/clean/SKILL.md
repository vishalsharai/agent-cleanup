---
name: clean
description: Reclaim disk space from files AI coding agents leave behind on macOS, Linux or Windows — Claude Code / T3 / Codex temp and scratch folders, build output in agent worktrees, stale git worktrees, and (in full mode) Xcode, updater and package caches. Scans first, asks every decision as a clickable question, moves items to the Trash / Recycle Bin after safety checks, opens an HTML report with a dial showing how much space came back, then asks whether to empty the Trash. Use when the user asks to clean up agent files, worktrees, scratch folders, or free disk space taken by agents.
argument-hint: "[working|worktrees|full]"
---

# Agent cleanup

A bundled script does all scanning, safety checks and moving. You never delete or move files yourself — no `rm`, `mv`, `del`, `trash`, `Remove-Item`, `kill` without the user's click, or `git worktree remove` — and you never edit a plan or log file. Your job: scan, summarise unsaved work with small subagents, ask the user **only through clickable questions**, run `apply` with exactly what they picked, and show the report.

Script: `python3 "<this skill's base directory>/scripts/agent_cleanup.py"` (the base directory is shown when this skill loads; on Windows use `python` or `py -3` if `python3` isn't found). Below it is written as `$CLEAN`.

Works on macOS, Linux and Windows. Items go to the **Trash** on macOS (`~/.Trash`), the **Trash** on Linux (freedesktop: `~/.local/share/Trash`), and the **Recycle Bin** on Windows — say whichever applies; the script prints the right name.

## The one rule about asking

Every decision is an AskUserQuestion with options to click. Never ask the user to type ids, paths, numbers or "yes". Never end a turn with an open text question. Put everything the user needs to decide (sizes, paths, risks, subagent summaries) inside the question itself — they may see only the dialog. Up to 4 questions per call, 2–4 options each; the recommended option goes first with "(Recommended)" in its label. Anything not explicitly chosen is kept. If AskUserQuestion isn't available, give numbered options the user can answer with a single number.

## Modes

| Mode | Moves to the Trash |
|---|---|
| `working` | Finished Claude Code session temp folders in `/private/tmp/claude-<uid>`, build output (`node_modules`, `target`, `.next`, git-ignored `dist`/`build`…) inside linked worktrees and T3 scratch folders, rotated T3 logs, leftover plugin zips, Jest/Node temp caches. Never removes a worktree or scratch folder itself. |
| `worktrees` | Everything in `working`, plus whole linked git worktrees and whole T3 scratch folders. |
| `full` | Everything in `worktrees`, plus Xcode DerivedData and iOS DeviceSupport (macOS), app updater downloads, npm/bun/uv/pnpm/yarn/pip caches, older Claude Code binaries, and the Docker build cache (`docker builder prune` — the only thing that does not go to the Trash). |

Always protected (the script enforces this): main repo checkouts and everything in them except linked worktrees; `~/.claude`, `~/.codex`, T3 user data except rotated logs, app data (`~/Library/Application Support`, `~/.local/share`, `%APPDATA%`, `%LOCALAPPDATA%` — except the exact cache folders listed), credential and config folders; the current directory; locked worktrees; anything a running process has open; anything an agent session touched in the last 2 hours; build output inside worktrees with uncommitted work.

Items that need the user's OK (`[NEEDS OK: …]` in the scan output):
- `unsaved-work` — uncommitted changes, untracked files, stashes, local-only commits, git-ignored files that aren't build output (e.g. `.env.local`), or files in a scratch folder that aren't in any git repo.
- `recent` — a clean worktree used within the last 7 days.
- `costly` — iOS DeviceSupport for a device (Xcode takes several minutes to copy it back).

## Steps

### 1. Scan (dry run)

```bash
python3 "$CLEAN" scan --mode full --exclude "<your scratchpad directory, if you have one>"
```

Scan in `full` even if the user named a smaller mode — the apply step narrows it, and the per-mode totals feed the first question. If the scan fails, stop and show the error; never improvise a cleanup.

The output gives the plan path, a preview report path, `By mode` totals (everything / leaving every NEEDS OK item in place), each category with its key in brackets (e.g. `[xcode]`), and the NEEDS OK ids grouped by kind.

### 2. Summarise unsaved work

For every `unsaved-work` id, launch one small read-only subagent — all in one message so they run in parallel. Use the Agent tool with `subagent_type: "Explore"` and `model: "haiku"` (omit `model` if unavailable):

> Read-only. Do not modify, stage, commit, stash, checkout or delete anything.
> Folder: `<path>`. It is a <git worktree of REPO on branch BRANCH | T3 scratch folder containing …>.
> The cleanup flagged it because: <risks from the scan output>.
> Look at `git status`, `git diff --stat`, `git diff` (skim), `git log -5 --oneline`, `git stash list`, untracked and git-ignored file names, file times, and any README/notes at the top level. For files outside git, list what kind of files they are.
> Reply in at most 4 short sentences, plain text: what this work appears to be, how far along it looks and when it was last touched, whether anything here exists nowhere else, and whether it looks safe to discard or worth keeping. No preamble.

Save the answers to a JSON file in your scratchpad: `{"<id>": "<summary>", ...}`. No subagents for `recent` or `costly` items.

### 3. Ask — all clicks

**a. Mode** (skip if the user named one). Header `Mode`. Options, each label with the size from `By mode` (the second number — what moves without any extra OKs):
- `Full — <X> GB (Recommended)` — "Also clears Xcode, updater and package caches. Each item that needs an OK is asked separately."
- `Worktrees — <X> GB` — "Temp, build output, plus whole worktrees and scratch folders."
- `Working — <X> GB` — "Only temp folders, logs and build output."
- `Stop here` — "Keep the preview report; move nothing."

**b. Each NEEDS OK item in the chosen mode.** One question per item, batched 4 per call. Header: a short name (≤12 chars, e.g. `api worktree`, `iPhone 15`). Question: path, branch or device, size, the risks, and for `unsaved-work` the subagent summary. Options: `Keep (Recommended)` — "Leave it as it is" / `Move to Trash` — "Recoverable from the Trash until it's emptied". For a `recent` worktree with no unsaved work you may recommend either; say why.

**c. Categories.** One call with multi-select questions that group the categories present in the chosen mode — e.g. *Temp & logs* (`agent-temp`, `logs`, `plugin-zips`, `tool-temp`), *Code folders* (`build-output`, `worktree`, `scratch`), *Caches* (`xcode`, `updates`, `pkg-cache`), *Other* (`claude-versions`, `docker`). Each option: label `<Category> · <size>`, description saying what it is and what it costs to get back (e.g. "Next Xcode build is a full build", "Next npm install re-downloads"). Question text: "Which of these should go to the Trash? Unticked ones stay." Every multi-select needs at least 2 options — merge small groups; if the mode has only one category, ask it as a single Move/Keep question. If nothing is ticked anywhere, stop and move nothing.

**d. Final confirmation.** First run the check (it moves nothing):

```bash
python3 "$CLEAN" apply --plan <plan> --check --mode <mode> --categories <ticked keys> --approve <ids chosen "Move to Trash">
```

Then ask, header `Confirm`: "Move <N> items (<X GB>) to the Trash now?" with the check's numbers; in `full` mode mention the Docker build cache is pruned, not trashed. Options: `Move them (Recommended)` / `Show me the list first` (open the preview report — `open` on macOS, `xdg-open` on Linux, `start "" <path>` on Windows — then ask this question again) / `Cancel`.

### 4. Apply

```bash
python3 "$CLEAN" apply --plan <plan> --yes --mode <mode> --categories <ticked keys> \
  --approve <ids chosen "Move to Trash"> --summaries <summaries json>
```

Leave out flags that would be empty. `--yes` only after the user clicked `Move them`. The script re-checks every item right before moving it and skips anything that changed since the scan. If it says the plan is too old, re-scan and ask again from 3a with the new numbers.

`apply` writes the final report (dial with the amount saved, where it came from, what was kept and why, the subagent summaries) and opens it in the browser. If your harness has an HTML preview tool, show it there too.

### 5. Report back, then follow up with clicks

Lead with the script's number ("Reclaimed X"), then one line each on what was kept or skipped, and that the space is freed on disk only once the Trash / Recycle Bin is emptied.

Then check what emptying would do (deletes nothing):

```bash
python3 "$CLEAN" empty-trash --log <log> --all --check
```

It prints this run's items still in the Trash and the whole Trash's size (or that the OS won't say).

Ask the follow-ups in one AskUserQuestion call, only the ones that apply:

- **Empty the Trash** (always, if anything was moved). Header `Trash`. "Empty the <Trash/Recycle Bin> now? <X> from this cleanup is in it. Emptying is permanent — nothing can be put back afterwards." Options:
  - `Empty this cleanup's items (Recommended)` — "Permanently deletes the <X> this run moved. Anything else in the <Trash> stays." → `python3 "$CLEAN" empty-trash --log <log> --yes`
  - `Empty the whole <Trash>` — "Also deletes everything else already in it (<size>, or 'size unknown')." Add the note the check printed (on macOS: "macOS will ask once to let this app control Finder"). → `python3 "$CLEAN" empty-trash --log <log> --all --yes`
  - `Not now` — "Keep everything recoverable. Empty it yourself later."
  - `Put something back first` — then a multi-select of the moved worktrees / scratch folders / biggest items; run `python3 "$CLEAN" restore --log <log> --id <ids>` (or without `--id` for everything), then ask the Trash question again.
- **Held by a running program** (the report's "Held by running programs" section, ≥1 GB): header `Held space`. "<size> is held by <program> (pid <n>) in <path>. What should I do?" Options: `Leave it (Recommended)` / `Show what it is` (macOS/Linux: `ps -p <pid> -o pid,etime,command`; Windows: `Get-Process -Id <pid> | Format-List Name,Path,StartTime` — explain, and ask again) / `Stop it and clean up` (macOS/Linux: `kill -TERM <pid>` once; Windows: `Stop-Process -Id <pid>` — never `-9`/`-Force`; wait for it to exit, then re-run this skill in `working` mode for just that space).

`empty-trash` only ever deletes paths that are inside the Trash and were recorded by this run (unless the user picked the whole Trash), updates the report to "free on disk now", and prints the new free space — tell the user that number. If emptying the whole Trash fails (e.g. macOS permission), say what the script printed and that this run's items were still deleted.

Undo after a run, while items are still in the Trash:

```bash
python3 "$CLEAN" restore --log <log>              # everything
python3 "$CLEAN" restore --log <log> --id w2      # one item
```

## Options

- `--root <dir>` (scan): extra folder holding git repos, if repos live outside `~/Documents/GitHub`, `~/Developer`, `~/Projects`, `~/code`, `~/src`, `~/dev`, `~/repos`, `~/workspace`, `~/work`.
- `--active-window-hours <n>` (scan, default 2): skip folders an agent touched within this window. `0` only if the user asks.
- `--recent-days <n>` (scan, default 7): clean worktrees used within this many days need an OK.
- `--min-size-mb <n>` (scan, default 1): ignore smaller build folders.
