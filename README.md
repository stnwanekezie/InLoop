# InLoop

InLoop is a small Windows window that lists your Claude Code sessions (every project, chats and
scheduled tasks) that are **waiting on you**: a permission to approve, a question to answer or a plan
to accept. Each card says what the session needs and has an **Open** button; the card disappears once
you answer. Nothing leaves your machine, and it uses only Python's standard library (no `pip install`).

## Set it up (about 5 minutes)

**You need:** Windows 10 or 11, [Git](https://git-scm.com/download/win), and
[Python 3.11 or newer from python.org](https://www.python.org/downloads/windows/). In the Python
installer tick **"Add python.exe to PATH"** and keep **tcl/tk** selected (it is by default; the window
needs it). The Microsoft Store version of Python is refused on purpose, because its path can change.

Run these in PowerShell or Command Prompt. Replace `<repo-url>` and `<repo-folder>` with your repo's
address and the folder `git clone` creates.

1. **Get the code.**

   ```
   git clone <repo-url>
   cd <repo-folder>
   ```

   (If this tool lives in a repo of its own, `cd <repo-folder>` is enough: you want the folder that
   contains `install.py`.)

2. **Preview the install.** This prints what would change and writes nothing:

   ```
   python install.py --dry-run
   ```

3. **Install the hooks.** A hook is a small program Claude Code runs when something happens (for
   example, when it asks you for permission). This registers InLoop's hook in your Claude settings:

   ```
   python install.py
   ```

   It prints `backup: ...` (a copy of your old `settings.json`, which is never overwritten) and then
   `installed 9 events into ...`. Your other hooks and settings are left alone. Running it again is
   safe: it prints `already installed`.

4. **Sessions that are already open.** Claude Code watches its settings files and normally loads
   hook edits into a running session within a few seconds (documented in the Claude Code hooks
   guide). Run `/hooks` in that session to see the new hooks; if they are not listed after a few
   seconds, restart that session. Independently of that, when the window starts, backfill reads the
   transcripts of sessions active in the last 7 days and shows a card for each one that is waiting
   on you: an unanswered question, an unanswered plan, or a permission prompt left unanswered for
   at least 10 minutes (details in the Reference section).

5. **Open the window.** Double-click `board_tk.pyw` in this folder. To get an icon on your Desktop and
   have InLoop start when you log in, run this once:

   ```
   python make_shortcuts.py
   ```

   It prints where it put `InLoop.lnk`. Add `--dry-run` to preview it first.

**Check that it works:** in a new Claude Code session, ask for something that needs approval (for
example, "run `git status`" with permissions on default). A card should appear in InLoop within about
2 seconds and disappear when you answer.

### Updating later

`git pull`, then close and reopen the InLoop window. At start-up it notices that its hook files are
older than the ones in this folder and reinstalls them by itself. Sessions that are already open
load the updated hook through Claude Code's settings watcher (see "Sessions that are already open");
anything they raised before that is re-read by backfill. (Only if you had installed before: it never installs for someone who has not.)

### Removing it

```
python make_shortcuts.py --remove     # deletes the Desktop and Startup shortcuts
python install.py --uninstall         # removes only InLoop's hooks from settings.json
```

### If something goes wrong

| Symptom | Fix |
| --- | --- |
| `python` is not recognised, or opens the Microsoft Store | Reinstall Python from python.org with "Add to PATH" ticked, or use `py -3` in place of `python`. |
| `interpreter is under WindowsApps` | You are using the Store Python. Install it from python.org, or pass `--python C:\path\to\python.exe`. |
| `interpreter is inside a virtual environment` | Run the command with your system Python, not from an activated venv. |
| `... is under AppData` | Pass a data folder under your home folder: `--data-dir ~/.claude-attention`. |
| `settings.json is not valid JSON` | Fix the file it names, then run the install again. Nothing was changed. |
| The window opens but stays empty | Start a **new** Claude Code session (see step 4) and trigger a permission prompt. Run `python install.py --status` to see which events are installed. |
| No window appears at all | Run `python ui.py` instead: it shows errors in the terminal. Under `pythonw` they go to `hook-errors.log` in the data folder. |

Where things live: hooks go in `~/.claude/settings.json` (or `$CLAUDE_CONFIG_DIR/settings.json`);
InLoop's own data, the frozen copy of the hook and its error log are in `~/.claude-attention`
(override with `--data-dir` or the `CLAUDE_ATTENTION_DIR` environment variable). The hook runs from a
copy under that folder, so editing files in the repo does not change a running session's hook until
the install runs again.

---

# Reference

What the install does in detail: it merges nine events without touching any other key or hook, and
points settings at a copy of the hook under `<data_dir>/bin/` so a git pull cannot swap code under
live sessions. Uninstall restores the *content* of `settings.json` (other hooks and keys untouched,
hook groups you left empty are kept); byte-exact restoration holds only when the file was already in
canonical 2-space JSON, otherwise install re-serialises it, says so, and the timestamped backup keeps
the original bytes. The hook and server contract: `docs/CONTRACT.md`.

**What the hooks capture** (every point where Claude waits on a person): `PermissionRequest` and the
`permission_prompt` notification (tool approvals); `PreToolUse` for `AskUserQuestion` (questions),
`ExitPlanMode` (plan approval) and `mcp__Claude_Browser__preview_start` (the desktop app's own
approval to start a preview server); `Elicitation` (an MCP server asks you for input, cleared by
`ElicitationResult`); the notifications `idle_prompt` (Claude finished and has waited about 60
seconds for your next message), `elicitation_dialog`, `elicitation_url_dialog`,
`agent_needs_input` and `auth_storage_failure`; and `Stop` when the turn's wrap-up box carries a question (read from the transcript) or the closing message ends in a
question. `UserPromptSubmit`, `Stop`, `SubagentStop` and `SessionEnd` clear cards.

**How long a card stays:** until you answer it (the server reads your answer from the session
transcript), the next turn starts, the session ends or is archived, its Claude process exits, or
7 days pass, whichever comes first.

At start-up, and then every 45 seconds for transcripts changed in the last 30 minutes (so a session that starts
later, or whose hooks never fire, still shows), the window looks at the transcripts of sessions active in the last 7 days and
creates the card a hook would have created for any that stopped waiting on you (`backfill.py`;
read-only on transcripts; a dismissed card is not brought back). It recovers, from the end of the
transcript: a final `AskUserQuestion` (question), a final `ExitPlanMode` (plan), any other final
tool call with no result once the transcript has been idle for 10 minutes (permission prompt; the
10 minutes keep a long-running command from showing as a prompt), and a last turn of prose ending
in a question with no reply after it. This covers prompts raised while InLoop was closed or before
the hooks were updated. `--data-dir` runs never reinstall hooks.

This project is self-contained and uses only the Python standard library. Run its test suite from the project root:

```powershell
python -X utf8 -m unittest discover -s tests -v
```

## Probe pass

`probe.py` logs event names, payload keys, opaque ids and transcript sizes (never message text or
commands) to `~/.claude-attention/probe.jsonl` (override: `CLAUDE_ATTENTION_DIR`).

1. In a disposable test folder, add these hooks to its
   `.claude/settings.local.json` (do not commit; never put them in `~/.claude/settings.json`). Use
   absolute paths; the label after `probe.py` names the event in the log:

   ```json
   {"hooks": {
     "PermissionRequest": [{"matcher": "", "hooks": [{"type": "command", "command": "\"C:/path/python.exe\" \"C:/path/InLoop/probe.py\" PermissionRequest", "timeout": 5}]}],
     "Notification":      [{"matcher": "", "hooks": [{"type": "command", "command": "\"C:/path/python.exe\" \"C:/path/InLoop/probe.py\" Notification", "timeout": 5}]}],
     "PreToolUse":        [{"matcher": "", "hooks": [{"type": "command", "command": "\"C:/path/python.exe\" \"C:/path/InLoop/probe.py\" PreToolUse", "timeout": 5}]}],
     "PostToolUse":       [{"matcher": "", "hooks": [{"type": "command", "command": "\"C:/path/python.exe\" \"C:/path/InLoop/probe.py\" PostToolUse", "timeout": 5}]}],
     "UserPromptSubmit":  [{"matcher": "", "hooks": [{"type": "command", "command": "\"C:/path/python.exe\" \"C:/path/InLoop/probe.py\" UserPromptSubmit", "timeout": 5}]}],
     "Stop":              [{"matcher": "", "hooks": [{"type": "command", "command": "\"C:/path/python.exe\" \"C:/path/InLoop/probe.py\" Stop", "timeout": 5}]}],
     "SubagentStop":      [{"matcher": "", "hooks": [{"type": "command", "command": "\"C:/path/python.exe\" \"C:/path/InLoop/probe.py\" SubagentStop", "timeout": 5}]}],
     "SessionEnd":        [{"matcher": "", "hooks": [{"type": "command", "command": "\"C:/path/python.exe\" \"C:/path/InLoop/probe.py\" SessionEnd", "timeout": 5}]}]
   }}
   ```

2. Start a session in that folder in **default** permission mode and run each scenario, noting the
   time you answered:
   1. A Bash command that needs approval; approve it by clicking. (Does anything fire on approval
      before the tool result? Compare `PostToolUse` and `transcript_size` rows.)
   2. One assistant turn that issues a Read (auto-allowed) and a Bash (needs approval) together.
      (Does the transcript grow while the prompt is open?)
   3. A question via AskUserQuestion, and a plan via plan mode + ExitPlanMode.
   4. A subagent whose Bash command needs approval (the prompt appears from the subagent).
      (Does `PermissionRequest` carry `agent_id`? Which `transcript_path`?)
   5. Two subagents prompting at the same time.
   6. A prompt you answer in under 6 seconds (late `Notification`), and a prompt you Deny.
   7. The same Bash prompt in `acceptEdits` and in `auto` mode (does `PermissionRequest` fire?).
   8. A scheduled task (Run now) that hits a permission prompt (do hooks fire; what does the
      payload carry?).
   9. Open `claude://claude.ai/epitaxy/<local_uuid>` for a real session by hand (does the app
      focus that session?).
3. Record the findings (which events fired per scenario, which ids matched) as a dated note in
   `docs/audits/` and use the findings to guide future changes.



## Local server

`python server.py [--data-dir DIR] [--port N]` serves the JSON API on `127.0.0.1` only (API and
staleness rules: `docs/CONTRACT.md`). Optional enrichment comes from the desktop app's session files
(`%LOCALAPPDATA%\Claude-Data\*\claude-code-sessions`, override `CLAUDE_ATTENTION_META_DIR`); without
them the board still works but cannot open sessions.

Notes:

- **Open** launches the `claude://claude.ai/epitaxy/<sessionId>` deep link through the registered
  `claude://` handler. Whether the desktop app focuses that session depends on the app version;
  **Resume cmd** always works.
- **Scheduled flag**: `scheduled` is true for about 94% of real sessions (1403 of 1500 files carry a non-empty `scheduledTaskId`), so it must not drive a badge or any label: the UI chunk must not show one on this basis.
- The transcript rules rely on the `tool_use` line being written before `PermissionRequest` fires (observed in the probe capture, `docs/CONTRACT.md`).
- The first metadata scan of a real profile (about 1500 files) takes tens of seconds; it runs in a background thread, so entries have no title or Open until it finishes.

## InLoop, the native window

Double-click `board_tk.pyw` (runs under `pythonw`, no console) or run `python ui.py [--data-dir DIR]
[--force]`. `python make_shortcuts.py` creates the shortcuts (options: `--dry-run`, `--force` to replace an existing one, `--allow-venv`, `--remove`). A small resizable Tk window lists what waits: kind (Permission, Question, Plan), project
and branch, message, age, and **Open**, **Dismiss**, **Resume cmd** (`cd "<cwd>" && claude
--resume <uuid>`, built from the local entry; a note warns that resuming a session the desktop app has
open puts two processes on one transcript). It polls `Board.listing()` every 2 s on a worker thread,
plays the Windows "Asterisk" sound for each new entry (the first listing is silent; the Sound switch is
remembered), shows the count in the window title (`(N) InLoop`), has a "Keep on top" switch, and a
second launch raises the first (via `<data>/raise.flag`). Keys: Tab, Enter (open, else copy), Delete
(dismiss), Up/Down between cards. There is no scheduled badge (the flag is true for about 94% of
sessions). It refuses a venv or WindowsApps interpreter unless `--force`. Errors under `pythonw` show
in a banner and `hook-errors.log` (exception type and line only). It supersedes the web UI front-end.

Open uses `os.startfile` on the deep link, which succeeds whenever the `claude://` handler is
registered even if the app ignores the link; Resume cmd is the fallback. The sound is the Windows
"Asterisk" system sound, so it follows your system sound settings. 

Look (part B): the Claude-desktop style with light and dark palettes. The theme button in the title strip (or
Ctrl+T) cycles Auto (follows the Windows app theme, re-read every 250 ms), Light and Dark, and its tooltip names
the mode. `<data>/window.json` remembers position (kept on the visible desktop), size, Keep on top, Sound and
theme. Cards, pills, dots, switches and icons are anti-aliased sprites rendered by `raster.py` (pure Python, PNG
through `tk.PhotoImage`); text stays real Tk text so ClearType is kept.
