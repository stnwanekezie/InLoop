# Attention board contract (v1)

Written by `hook.py`, read by the server chunk. Evidence: `probe.jsonl` of 2026-11-21 (partial;
the full probe pass was waived). Fixtures are built from the key
sets observed there; anything not observed is a `provisional_*` fixture with a conservative rule.

## Data directory

`--data-dir <abs>` (written into the hook command by `install.py`), else `CLAUDE_ATTENTION_DIR`,
else `Path.home()/.claude-attention` (`%USERPROFILE%`). **Never under AppData**: the desktop app
is MSIX-packaged and redirects writes under `%LOCALAPPDATA%` into
`Packages\Claude_pzs8sxrjxfjjc\LocalCache\Local`, which a normal-process server cannot see.
`install.py` refuses an AppData data dir (unless `--force`) and a `WindowsApps` interpreter.

## Files

- `entries/<key>.json`: one waiting prompt. `key` = `<session_id>` (main turn) or
  `<session_id>.<agent_id>` (subagent). `safe_id` passes `^[0-9a-f-]{36}$` (uuid) and hex ids
  (`^[0-9a-f]{8,64}$`, e.g. `a`+16 hex agent ids); anything else becomes `h`+32 hex of its SHA-256.
- `resolved/<session_id>[.<agent_id>].<prompt_id>`: tombstone `{ts}`, life 30 s, expired ones are
  pruned on the next tombstone write.
- `hook-errors.log`: capped at 64 KB; `time ExcType line N event Name`, never `str(exc)`.
- `locks/state.lock`: cross-process mutation lock; the file remains present so writers share a
  stable lock target.
- `bin/attention-board-<hash>/`: copy of the hook the settings point at.

## Entry

`{v:1, session_id, agent_id|null, kind: permission|question|plan, message (<=200, one line,
redacted), cwd, branch|null, ts (first seen), updated, pid|null, pid_created|null, image|null,
transcript_path, agent_transcript_path?, tool_name?, tool_use_id?, prompt_id|null}`.
Readers ignore unknown fields and reject `v != 1`. `tool_input` is never stored.

`tool_use_id` is **optional**: `PermissionRequest` carries none (observed keys: `cwd, effort,
hook_event_name, permission_mode, permission_suggestions?, prompt_id, scratchpad_dir, session_id,
tool_input, tool_name, transcript_path`; no `agent_id`). Only `PreToolUse` carries it, and only
`AskUserQuestion|ExitPlanMode` are registered. For Bash, Edit and the rest the server matches the
transcript `tool_use` on `tool_name` plus `ts`: `ts` is when the hook ran and the `tool_use` line is written
to the transcript **before** `PermissionRequest` fires, so the match is the newest `tool_use` of that name whose
timestamp is at or before `ts` plus 5 s of clock skew.

## Event rules

`prompt_id` is per user turn (same on `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`).
Auto-allowed commands fire no `PermissionRequest`. Nothing branches on `permission_mode`.

| Event | Effect |
|---|---|
| `PermissionRequest` | Create or overwrite its key; keeps `pid*` always, and the earlier `ts` and `tool_use_id` only when the old entry is the **same prompt** (same `tool_name`, `prompt_id` and message; click-approvals fire no hook, so an older entry may be an already-approved prompt). Otherwise it is a new prompt with a fresh `ts` and no inherited `tool_use_id`. Kind from `tool_name` (`AskUserQuestion` question, `ExitPlanMode` plan, else permission). Keyed on `agent_id` when present, else the main key. |
| `PreToolUse` (`AskUserQuestion\|ExitPlanMode\|mcp__Claude_Browser__preview_start`, i.e. `attention_common.PRE_TOOL_USE_TOOLS`; the preview approval is the desktop app's own prompt and fires no reliable `PermissionRequest`, so it is a `permission` entry that lives until its `tool_result`) | Create the entry, or add `tool_use_id` to the existing one. A later `PermissionRequest` for the same prompt overwrites but keeps `ts` and `tool_use_id`. |
| `Notification` `permission_prompt` | Entry exists: bump `updated` and fill `message` only if empty (the generic "needs your permission" text must not replace `Bash: cmd`). No entry: create `permission` **unless** a live tombstone (30 s) exists for `<session>[.<agent>].<prompt_id>`. No `prompt_id`: nothing to suppress with, so it creates. Other notification types ignored. |
| `UserPromptSubmit`, `Stop` | Clear the **main** entry; tombstone from the **cleared entry's stored `prompt_id`** (the event carries the new turn's id). `Stop` may carry only `hook_event_name` and `session_id`; that works. |
| `Stop` (closing question) | After the clear, when this turn's transcript (`transcript_path`) holds a desktop-app wrap-up box (`mcp__ccd_turn__wrap_up`) with an `ask` (`attention_common.find_wrap_up_ask`; that box is a question the owner answers with buttons, and its tool result returns at once, so it can only be read from the transcript), or else when `last_assistant_message` ends by asking the owner something (`attention_common.find_question`), create a `question` entry for the main key with that line as `message`, the Stop's `prompt_id`, and **no `tool_name`/`tool_use_id`** (the server therefore keeps it: it has nothing to match in the transcript). The owner's next `UserPromptSubmit` clears it; so does `SessionEnd` or the next `Stop`. A `Stop` without the field (minimal payload) creates nothing. `SubagentStop` never creates one: a subagent's closing message is a report to its parent. |
| `Notification` `idle_prompt`, `elicitation_dialog`, `elicitation_url_dialog`, `agent_needs_input`, `auth_storage_failure` | Same create/enrich/tombstone rule as `permission_prompt`; kinds in `attention_common.NOTIFICATION_KINDS` (`question`, except `auth_storage_failure` = `permission`). No tool to match, so the card stays until `UserPromptSubmit`, `Stop` or `SessionEnd` clears it. |
| `Elicitation` | Create a `question` entry (message from the payload, else "<server> needs your input"). |
| `ElicitationResult` | Clear that key. |
| `SubagentStop` | Clear that agent's entry (same tombstone rule). |
| `SessionEnd` | Clear every entry of the session. |

A new prompt after a clear creates a new entry (a second `PermissionRequest` in the same turn
included), so follow-ups resurface. A late `Notification` (about 6 s after `PermissionRequest`)
after the reply: entry present means message only, entry cleared means the tombstone suppresses it.
Click-approvals fire no hook; the server resolves them from the transcript.

Known limitation: a main-turn `Stop` clears the main key only, so a background subagent prompt that
arrived **without** `agent_id` (stored under the main key) is cleared with it.

## Closing-question rule

`find_question` looks at the last 20,000 characters, drops code fences (closed or not), and takes the
final paragraph; when that paragraph is only a bullet or numbered list it also takes the paragraph
before it ("Which do you prefer?" then options). The first line, scanning that paragraph from its
end, that ends in `?` or the full-width `?` (ignoring trailing markdown emphasis, quotes and
brackets) is the message, redacted like every other message. Lines containing `://` never count.
It is deliberately inclusive: a question followed by a line in the same paragraph still flags, since
a missed ask costs more than an extra card. A question the message went on to answer in a later
paragraph does not flag.

### Closing-request rule (keywords)

A closing message with no `?` can still wait on the owner ("Please commit the reports", "Waiting on your
approval"). When `find_question` finds nothing, `find_request` scans the same closing paragraph(s) for English
phrases (`attention_common._REQUEST_RE`: please, let me know, over to you, action required, "I/we need you", "you
need/must/should ... to", could/can/would you, "needs your/owner/a decision", waiting/awaiting/blocked on you or
approval, "your approval/decision/input/go-ahead/call"). A phrase followed within 30 characters by none, nothing,
no new, no one, nobody, n/a, not needed or no action is a report that nothing is needed and does not flag. A bare
header line ending in `:` takes the line under it. The match becomes a `question` entry exactly like a closing
question (hook `Stop` and the transcript rescan). It is a heuristic: it misses some asks and flags some statements,
and it is English only. Measured on 641 real session endings over 7 days (2026-11-25): 9 closing questions, 328
request-only before the next rule, 5 cards after it.

**Newer run replaces older (rescan only).** Scheduled tasks start a new session each run, each ending in a similar
report. A prose ending (question or request) is skipped when another live session with the same title and folder
has a newer transcript. A blocked tool prompt (permission, question tool, plan) is never replaced.

## Process identity

`pid`, `pid_created` (FILETIME) and `image` are stored only when the ancestor walk (toolhelp,
`GetProcessTimes`) finds a `claude`, `Claude` or `node` ancestor, else null; the walk runs only when
an entry is created. `pid_alive` compares creation time and image so PID reuse cannot resurrect.

## Redaction

Both sides apply `attention_common.redact`: first line, control and bidi characters removed,
whitespace collapsed, secret patterns masked, then cut to 200. Bash is `Bash: <line>`; Edit and
Write the file basename (Windows paths too); AskUserQuestion the first question; ExitPlanMode the
first non-empty plan line without `#`; other and MCP tools the tool name only.

## Hook behaviour

Stdout and stderr are byte-empty and the exit code is 0 on every path (malformed, empty, non-dict,
over 1 MB, non-UTF-8, unwritable data dir). Writes are atomic (temp file plus `os.replace`, 3 tries
20 ms apart on `PermissionError`). Hook event read-modify-write operations share a cross-process
lock with backfill creation and dismissals, preventing concurrent writers from overwriting a newer
entry or losing `tool_use_id`.

The automated suite exercises saved payload fixtures and synthetic transcript cases; it does not
establish that every installed Claude Code hook fires or that every current Claude Code version
emits the same payload. A low-cost `claude --print` smoke attempt did not produce an isolated probe
record, so actual hook delivery in print mode remains unverified. Scheduled-task sessions,
subagent payload variations, and permission-mode behavior remain open questions above.

## Open questions (unproven, handled conservatively)

- Does a subagent's `PermissionRequest` carry `agent_id`? Not observed. We key on it when present.
- Do hooks fire in scheduled-task sessions, and with what payload?
- Does `PermissionRequest` fire in `acceptEdits` and `auto`? If it does not, `Notification`
  (`permission_prompt`) creates the entry under the tombstone rule (`provisional_auto_notification_only`).
- Does the `claude://claude.ai/epitaxy/local_<uuid>` deep link focus a session? Still unproven: `can_open`
  only means the metadata mapping exists; Open is a manual check (README).
- Resolved: `%LOCALAPPDATA%\Claude-Data\claude_pzs8sxrjxfjjc\claude-code-sessions` is the real path
  (verified not MSIX-redirected).

## Known limitations

- `git_branch` does not resolve a relative `gitdir:` pointer; `branch` is then null.
- `find_claude_ancestor` takes the nearest `claude`/`Claude`/`node` ancestor, which can be loose.
- Secret masking does not catch attached-value flags such as `-pSECRET`.
- Redaction looks at the first 2000 characters of the first line only (keeps the hook fast).

## Staleness (server)

An entry is listed unless: its `pid` is an int and that exact process is gone (a null `pid` means
unknown, keep); the mapped desktop session is archived; `ts` is over 7 days old (hook and backfill entries alike; owner decision 2026-11-24); or the transcript
shows it answered. The transcript is `agent_transcript_path` for subagents, else `transcript_path`,
read backwards in 64 KB blocks until a line older than `ts` minus 60 s (cap 2 MB). The target is the
stored `tool_use_id`, else the newest `tool_use` named `tool_name` at or before `ts` + 5 s. It is
resolved by its own `tool_result`, or by a main-thread (not `isSidechain`) `assistant` line newer
than `ts`. A parallel tool's result alone never resolves it. No target found, an unreadable file or
a cap hit keeps the entry. Transcript mtime is never a rule.

## API

Polling only (no SSE). Every `/api/*` request needs header `X-Attention-Token` (never the query
string), `Host` of `127.0.0.1:<port>` or `localhost:<port>`, and any `Origin` the same. The page is
served at `/` with the token substituted for `__ATTENTION_TOKEN__`. No CORS headers.

- `GET /api/entries` -> `{v:1, entries:[{id, kind, message, project, branch, title, ts, age_s,
  scheduled, can_open, board}], more}`. Oldest first, at most 50; `more` counts the rest. `ts` is epoch
  seconds (first seen); never `transcript_path`, `pid` or the full `cwd`.
- `POST /api/dismiss/<id>` -> `{ok:true}`: deletes the entry and, when it has a `prompt_id`, writes
  the tombstone. 404 when `id` is not among the current entries.
- `POST /api/open/<id>` -> `{ok:true}`: opens `claude://claude.ai/epitaxy/<sessionId>` built from the
  validated metadata `sessionId`. Any failure (no mapping, archived, opener error) is 404.
- `id` is the entry file key; it must match
  `^(?:[0-9a-f-]{36}|h[0-9a-f]{32})(?:\.(?:[0-9a-f]{8,64}|h[0-9a-f]{32}))?$` (a superset of the
  chunk's regex that also admits hashed agent ids) and is only compared with current entries, never
  turned into a path. Bodies over 1 KB are 413.

`server.json` in the data dir (`{port, token, pid, pid_created}`, atomic, removed on exit) is the
handshake `launch.py` uses. Default port 47615 (`CLAUDE_ATTENTION_PORT`, `--port`); a taken port exits 1.

Note on `scheduled`: `scheduled` is true for about 94% of real sessions (1403 of 1500 files carry a non-empty `scheduledTaskId`), so it must not drive a badge or any label: the UI chunk must not show one on this basis.

## Rescan (`backfill.py`)

Besides the start-up pass (last 7 days), the window re-runs the transcript scan every 45 s over transcripts changed in
the last 30 min, after asking the session index to rescan (it otherwise only rescans while a card exists, so a session
created after start-up would be unknown). It catches sessions whose hooks never fired. `backfilled.json` (the ledger)
also records the stamp of a prompt a hook already wrote, so a Dismiss (which deletes the entry) is not undone.
