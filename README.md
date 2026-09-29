# why

Git records *what* changed. `why` records *why* an agent created, updated, or deleted code,
**where that reason came from**, and shows it to the next agent that touches the same lines.

## How it works

| When | Hook | What happens |
|---|---|---|
| Session starts | SessionStart | Snapshot the working tree (to detect shell edits) and inject a short primer: reasons arrive automatically, don't read raw `.why/*.jsonl` |
| Agent edits a file | PostToolUse Edit/Write | Record which lines changed (only the changed ones, plus removed lines as deletions); ask for the reason |
| Agent runs a shell command | PostToolUse Bash | Compare the tree with the snapshot: `sed -i`, scripts, generators, `rm`, `mv` are caught like edits. Scratch files created and removed in the session are ignored. Shell *reads* (`cat`, `head`, `sed -n a,bp`, `grep -n`, ...) get reasons too, narrowed to the lines shown |
| Agent reads a file | PostToolUse Read | If recorded reasons cover the lines read, inject them after the file content; otherwise nothing |
| Agent tries to finish | Stop | If this session left changes without a reason, block (at most twice per turn, so it never loops) and list them |

Reasons are tied to the **text** of the lines, not line numbers: they follow code that moves,
survive edits to neighbouring lines, and disappear once their own lines change (outdated).

**Moves.** A reason belongs to its code, not its file. When code carrying a reason appears in another
file (Edit, Write, a refactor script, `mv`), the reason is copied there, shown as `(from <file>)`, and
the old file's history records `moved to <file>`. Renames detected by content similarity carry the whole
history. Code must be identifiable to carry a reason: 2+ lines, one line of 20+ characters, or one line
with a distinctive name (`MAX_TITLE = 500`), unique in the destination; `x = 1` or `import time` don't.
Deletion reasons carry when both neighbouring lines still sit side by side in the new file. In a live
refactor of a 160-line file into three modules, 18 of 20 visible reasons followed the code.

Display rules: identical reasons are shown once with all their line ranges; each reason is shown
at most once per session (reset at compaction); past 20 items, verified reasons outrank deletions,
which outrank choices, and the number omitted is stated (`why show <file>` lists all).

## Every reason carries its source

Agents' explanations of their own choices can sound right and be wrong (in testing, an agent enabled
SQLite WAL "to reduce lock contention"; it actually lost writes). So a reason says where it came
from, and quoted sources are checked mechanically against the session transcript:

| Source | Written as | Checked |
|---|---|---|
| `user` | `user: "<the user's exact words>" <reason>` | the quote's words appear, in order, in the user's messages (contractions and parenthetical asides tolerated; a skipped negation fails, so "SQLite, not a JSON file" can't become "a JSON file") |
| `found` | `found: "<exact command/test output>" <reason>` | the quote appears in a tool result of this session (not in `why`'s own output or injected text) |
| `choice` | `choice: <reason>` (default) | not checkable: shown as unverified |
| choice for a user goal | automatic | a `user` quote that doesn't mention anything on the lines it's attached to (no shared term between the user's sentence and the code) describes the *goal*, not the *means*: it's stored as `choice (unverified) for user goal "<quote>"`. "Two terminals" says nothing about `PRAGMA journal_mode=WAL`, so WAL stays an unverified choice even when justified with the user's words |
| none | `no reason given: <what was asked>` | the user gave no reason; stated instead of guessed |

What the next agent sees:

```
Recorded reasons for earlier changes to this code. user/found: source quoted and verified.
choice: an earlier agent's unverified judgment; challenge it if it looks wrong.
<why file="todo.py">
L10 user "Titles are limited to 120 characters": shown in a phone widget that truncates longer text
L27 choice (unverified): WAL lets one terminal read while the other writes
L36 found "database is locked": WAL on a fresh DB lost a concurrent write
</why>
```

## Install

```bash
chmod +x ~/Herd/why/why.py && ln -s ~/Herd/why/why.py ~/.local/bin/why   # once; any dir on PATH
why init /path/to/repo                                                  # per repo
```

`init` adds the hooks and an allow rule for `why add` to `.claude/settings.json`,
`.why/** merge=union` to `.gitattributes`, and `.why/.gitignore` (ignores `.pending/`).
Commit `.why/` with your code.

## Commands

```
why init [dir]                      install hooks into a repo
why add <target> "<reason>" [...]   record one or more reasons; <target> is:
                                      <id>            a pending change (id comes from the hook)
                                      <file>          the whole file
                                      <file>::"text"  the one line containing text (preferred)
                                      <file>:a-b      lines a-b
why show <file> [--lines a-b]       print reasons for a file's current lines
why log <file>[:a-b]                full history: every reason ever recorded, marked current, OUTDATED
                                    (with what the lines were), deleted code (with the removed text), moved
why deleted [text]                  search removed code and removed files across the repo, with reasons
why pending [dir]                   list changes still waiting for a reason
```

`why add` validates every target and source first and writes nothing if any fails (text not found
or ambiguous, blank lines, quote not in the session, vague or restated reason). Reasons added by a
human outside Claude Code are recorded with source `human`.

## Storage

`.why/<path>.jsonl`, one JSON object per line, e.g.

```json
{"op": "note", "lines": [10, 10], "text": "MAX_TITLE = 120", "ctx": ["", "ID_LENGTH = 6"],
 "why": "shown in a phone widget that truncates longer text", "source": "user",
 "quote": "Titles are limited to 120 characters", "at": "2026-09-29", "by": "agent", "session": "..."}
```

`op`: `create`, `rewrite`, `update`, `delete` (with `removed` text), `delete-file`, `note`.
Working state lives in `.why/.pending/` (git-ignored): pending changes and the session snapshot.

## Limits

- Reasons are per repository; a lesson learned in one repo doesn't reach another.
- `choice` reasons are unverified by design; the label tells the next agent to challenge them.
- When any line in a recorded range changes, the whole reason is hidden (conservative).
- Changes made by a human in an editor between agent commands are attributed to the next shell command.
- Hook errors never block the agent; they are logged to `~/.cache/why/errors.log`.
- `WHY_DEBUG=/path/log` logs raw hook payloads.

## Tests

```bash
python3 -m unittest test_why -v
```
