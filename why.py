#!/usr/bin/env python3
"""why: record why an agent created, updated, or deleted code, and show it to the next agent.

Storage: one JSON-lines file per source file, at .why/<path>.jsonl (committed to git).
Line-level reasons store the text of the lines they are about; they are shown at the
lines' current position, and hidden once those lines change (the reason is outdated).

Commands:
  why init [dir]                  install hooks into a repo (.claude/settings.json)
  why add <target> "<reason>" [<target> "<reason>" ...]
                                  record reasons; <target> is a pending id from the hook,
                                  <file> (whole file), <file>:a-b (lines a-b), or
                                  <file>::"<text>" (the one line containing text)
  why show <file> [--lines a-b] [--at <rev>]
                                  print reasons for a file's lines (now, or at a git revision)
  why log <file>[:a-b]            full history of a file's reasons: current, outdated, deleted code, moved,
                                  superseded, reverted, commits made without reasons
  why blame <file>[:a-b]          each line's last commit with the reasons covering it and their commits
  why diff [<rev>[..<rev>]]       reasons added and no longer applying between revisions (default: HEAD
                                  vs the working tree)
  why deleted [text]              removed code, removed files and reverted commits, with their reasons
  why search <words>              every reason, current or past, that mentions all the words
  why pending [dir]               list changes still waiting for a reason
  why fsck [--fix]                check .why: unreadable or duplicate lines, newer format, orphaned files
  why hook start|stop|subagentstop|read|edit|bash   Claude Code hook entry points (JSON on stdin)
  why hook precommit              git pre-commit hook: stages .why/ for the committed files

Reasons carry their source, and quoted sources are checked against the session transcript:
  user: "<the user's exact words>" <reason>      the user asked for this
  found: "<exact command/test output>" <reason>  learned from evidence
  choice: <reason>                               the agent's own judgment (default; unverified)
  no reason given: <what was asked>
  decision: <reason>                             a decision made without changing code (with a
                                                 file::"code" target): what was asked, advised, open
A user quote may also cite a user requirement recorded in an earlier session.
"""

import contextlib
import datetime
import difflib
import fcntl
import functools
import hashlib
import json
import math
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys

SCRIPT = os.path.realpath(__file__)
CMD = "python3 " + shlex.quote(SCRIPT)
MAX_ITEMS = 20
MAX_CHARS = 4000
MIN_REASON_WORDS = 5
MAX_REASON_CHARS = 400
GENERIC = re.compile(
    r"^(fix(ed)?( it| this| bug)?|update(d)?( code| file)?|let me.*|as requested|changes?|refactor|wip|done|tweak)\.?$",
    re.I,
)
IGNORED_NAMES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Cargo.lock", "composer.lock",
    "poetry.lock", "Gemfile.lock", "go.sum", "bun.lockb",
}
FILE_OPS = ("create", "rewrite", "delete-file", "note", "decision")
HISTORY_OPS = ("moved", "reverted", "commit-file", "renamed-from")  # history only: never shown as a current reason


# ---------- repo + paths ----------

def git(root, *args):
    r = subprocess.run(["git", "-C", root, *args], capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return r.returncode, r.stdout


def repo_root(path):
    d = path if os.path.isdir(path) else os.path.dirname(path)
    while d and not os.path.isdir(d):
        d = os.path.dirname(d)
    return root_of_dir(d or ".")


@functools.lru_cache(maxsize=4096)
def root_of_dir(d):
    code, out = git(d, "rev-parse", "--show-toplevel")
    return os.path.realpath(out.strip()) if code == 0 else None


@functools.lru_cache(maxsize=8192)  # one hook call may see the same path many times (grep hits)
def tracked(path, cwd=None):
    """Return (root, rel) when `path` is a file we record reasons for, else None."""
    if not path:
        return None
    if not os.path.isabs(path):
        path = os.path.join(cwd or os.getcwd(), path)
    path = os.path.realpath(path)
    root = repo_root(path)
    if not root:
        return None
    rel = os.path.relpath(path, root)
    first = rel.split(os.sep)[0]
    if rel.startswith("..") or first in (".why", ".git") or os.path.basename(rel) in IGNORED_NAMES:
        return None
    if git(root, "check-ignore", "-q", rel)[0] == 0:
        return None
    return root, rel


def why_path(root, rel):
    return os.path.join(root, ".why", rel + ".jsonl")


def pending_dir(root):
    return os.path.join(root, ".why", ".pending")


def read_lines(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().split("\n")
    except (OSError, IsADirectoryError):
        return None


# ---------- storage ----------

SCHEMA_VERSION = 1  # "v" of every entry written; a newer one means this why.py is out of date
WARNED = set()


def read_entries(root, rel):
    """(entries, problems) of one .why file as stored. An exact duplicate line (a union merge of a
    cherry-picked reason) is read once; lines that aren't JSON are counted, never silently lost."""
    out, seen, bad = [], set(), []
    try:
        with open(why_path(root, rel), encoding="utf-8", errors="replace") as f:
            for n, line in enumerate(f, 1):
                line = line.strip()
                if not line or line in seen:
                    continue
                seen.add(line)
                try:
                    e = json.loads(line)
                    if not isinstance(e, dict):
                        raise ValueError
                    out.append(e)
                except ValueError:
                    bad.append(n)
    except OSError:
        pass
    return out, bad


def load(root, rel, _seen=None):
    """A file's entries, preceded by the history of the paths it was renamed from."""
    out, bad = read_entries(root, rel)
    newer = [e for e in out if isinstance(e.get("v"), int) and e["v"] > SCHEMA_VERSION]
    if (bad or newer) and rel not in WARNED:
        WARNED.add(rel)
        print(f"why: .why/{rel}.jsonl has {len(bad)} unreadable line(s){' (lines ' + ', '.join(map(str, bad[:5])) + ')' if bad else ''}"
              f"{f' and {len(newer)} entries from a newer why' if newer else ''}; run `why fsck`", file=sys.stderr)
    seen = (_seen or set()) | {rel}
    inherited = []
    for e in out:
        old = e.get("from")
        if e.get("op") == "renamed-from" and old and old not in seen:
            inherited += [{**x, "id": entry_id(x), "moved_from": x.get("moved_from") or old}
                          for x in load(root, old, seen) if x.get("op") not in HISTORY_OPS + ("delete-file",)]
    return inherited + out


def append(root, rel, entry):
    p = why_path(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    entry, n = redact_entry(entry)
    if entry.get("text") and entry.get("op") not in HISTORY_OPS and "occ" not in entry:
        k = copies(read_lines(os.path.join(root, rel)) or [], entry["text"])
        if k > 1:
            entry["occ"] = k  # duplicated code: see locate
    entry.setdefault("id", entry_id(entry))
    entry.setdefault("v", SCHEMA_VERSION)
    if n:
        print(f"why: redacted {n} secret(s) before recording reasons for {rel}", file=sys.stderr)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")


def entry_id(e):
    """A reason's identity: kept when the reason is carried to another file, cited, or superseded."""
    return e.get("id") or hashlib.sha1(json.dumps({k: v for k, v in e.items() if k != "id"}, sort_keys=True,
                                                  ensure_ascii=False).encode()).hexdigest()[:8]


def parse_jsonl(text):
    out = []
    for line in (text or "").split("\n"):
        if line.strip():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


# .why is committed, and it keeps removed code: a secret deleted from the code must not live on there.
# Lines are compared in redacted form (see stored_form), so a reason stays anchored to a line holding a secret.
SECRETS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[^\n]*"),  # key body lines are caught as long tokens
    re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{22,})"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),  # JWT
]
SECRET_VALUE = re.compile(r"""((?:api[_-]?key|secret|token|passw(?:or)?d|pwd|credential|private[_-]?key)[\w-]*['"]?"""
                          r"""[ \t]*[:=][ \t]*(['"]))([^'"\s]{6,})(\2)""", re.I)
LONG_TOKEN = re.compile(r"[A-Za-z0-9+/_-]{32,}={0,2}")
REDACTED = "<redacted>"


def high_entropy(tok):
    """Random-looking: letters and digits mixed, characters spread nearly uniformly (not an identifier)."""
    if not (re.search(r"\d", tok) and re.search(r"[A-Za-z]", tok)):
        return False
    counts = [tok.count(c) for c in set(tok)]
    return -sum(n / len(tok) * math.log2(n / len(tok)) for n in counts) >= 4.0


def redact(text):
    """(text with secrets replaced by <redacted>, number replaced)."""
    if not text or not isinstance(text, str):
        return text, 0
    n = [0]

    def sub(m, keep_prefix=False):
        if keep_prefix:
            if m.group(3) == REDACTED:
                return m.group(0)
            n[0] += 1
            return m.group(1) + REDACTED + m.group(4)
        n[0] += 1
        return REDACTED
    for p in SECRETS:
        text = p.sub(sub, text)
    text = SECRET_VALUE.sub(lambda m: sub(m, keep_prefix=True), text)
    text = LONG_TOKEN.sub(lambda m: sub(m) if high_entropy(m.group(0)) else m.group(0), text)
    return text, n[0]


def stored_form(lines):
    """Stripped lines as stored: redacted, so a stored reason still matches a line holding a secret."""
    return [redact_line(l) for l in lines]


@functools.lru_cache(maxsize=65536)
def redact_line(line):
    return redact(line.strip())[0].strip()


def redact_entry(entry):
    total, out = 0, dict(entry)
    for k in ("quote", "goal", "why", "text", "removed"):
        out[k], n = redact(out.get(k))
        total += n
        if out[k] is None:
            del out[k]
    if isinstance(out.get("ctx"), list):
        pairs = [redact(c) for c in out["ctx"]]
        out["ctx"] = [c for c, _ in pairs]
        total += sum(n for _, n in pairs)
    if isinstance(out.get("evidence"), dict):
        out["evidence"] = dict(out["evidence"])
        out["evidence"]["cmd"], n = redact(out["evidence"].get("cmd"))
        total += n
    return out, total


def save_json(path, obj):
    """Write atomically: a concurrent reader sees the old file or the new one, never half of it."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


# ---------- locating text ----------

def locate(lines, text, hint, ctx=None, occ=1):
    """1-based start line of `text` in `lines` (whitespace-insensitive).
    A reason belongs to its own lines: edits to neighbouring lines don't hide it. When the text
    occurs more than once, the neighbours (ctx) pick the right copy, then nearness to `hint`.
    Text that had `occ` > 1 copies when recorded must match a neighbour: otherwise, after its own
    copy is removed, the reason would jump to another copy and never read as outdated."""
    block = [l.strip() for l in text.split("\n")]
    if not any(block):
        return None
    flat = stored_form(lines)
    n = len(block)
    before, after = (c.strip() if c is not None else None for c in (ctx or [None, None]))
    best = None  # (neighbours matched, -distance, start)
    for i in range(len(flat) - n + 1):
        if flat[i] != block[0] or flat[i:i + n] != block:
            continue
        score = ((before is not None and i > 0 and flat[i - 1] == before)
                 + (after is not None and i + n < len(flat) and flat[i + n] == after))
        cand = (score, -abs(i + 1 - hint), i + 1)
        if best is None or cand > best:
            best = cand
    if best and best[0] == 0 and (occ or 1) > 1:
        return None
    return best[2] if best else None


def copies(lines, text):
    """How many times the block `text` occurs in `lines` (compared as stored)."""
    block = [l.strip() for l in text.split("\n")]
    flat, n = stored_form(lines), len(block)
    return sum(1 for i in range(len(flat) - n + 1) if flat[i:i + n] == block) if any(block) else 0


def locate_entry(lines, e):
    return locate(lines, e.get("text", ""), (e.get("lines") or [1])[0], e.get("ctx"), e.get("occ", 1))


GENERIC_LINE = re.compile(r"^(return|pass|break|continue|else|elif|end|try|finally|except|[}\])])\b|^[}\])]")


def anchor(line, flat):
    """A neighbour that pins a deletion by itself: it appears once, and isn't a line every function has."""
    return flat.count(line) == 1 and (substantial(line) or (len(line) >= 12 and not GENERIC_LINE.match(line)))


def locate_gap(lines, ctx, hint):
    """Line where deleted text used to sit, found by its neighbours ctx=[before, after].
    Both neighbours matching wins; one matching neighbour is enough if it is a distinctive, unique line
    (see anchor), so a deletion's reason survives an edit to the line next to it, but doesn't land on
    any `return result`. Ties go to the position nearest `hint`."""
    if not ctx:
        return None
    before, after = (c.strip() if c is not None else None for c in ctx)
    flat = stored_form(lines)
    best = None  # (score, -distance, pos)
    for i in range(len(flat) + 1):
        b_ok = (before is None and i == 0) or (i > 0 and before is not None and flat[i - 1] == before)
        a_ok = (after is None and i == len(flat)) or (i < len(flat) and after is not None and flat[i] == after)
        if b_ok and a_ok:
            score = 2
        elif (b_ok and before and anchor(before, flat)) or (a_ok and after and anchor(after, flat)):
            score = 1  # one neighbour is enough only if it is distinctive and appears once
        else:
            continue
        pos = max(i, 1)
        cand = (score, -abs(pos - hint), pos)
        if best is None or cand > best:
            best = cand
    return best[2] if best else None


def span_of(content, needle, hint=1):
    """(start, end) 1-based lines covering `needle` in `content`, occurrence nearest `hint`."""
    if not needle:
        return None
    best = None
    idx = content.find(needle)
    while idx != -1:
        start = content.count("\n", 0, idx) + 1
        if best is None or abs(start - hint) < abs(best - hint):
            best = start
        idx = content.find(needle, idx + 1)
    if best is None:
        return None
    return best, best + line_breaks(needle)


def line_breaks(text):
    """Newlines inside `text`, ignoring one trailing newline (it ends the last line)."""
    return text[:-1].count("\n") if text.endswith("\n") else text.count("\n")


def context_of(lines, start, end):
    before = lines[start - 2] if start >= 2 else None
    after = lines[end] if end < len(lines) else None
    return [before, after]


# ---------- show ----------

def reasons(root, rel, windows=None, entries=None, lines=None):
    """Current reasons for `rel` as [(key, text)], optionally only those overlapping `windows`
    [(a, b), ...] (b may be None). Identical reasons are shown once with all their line ranges.
    Over MAX_ITEMS, reasons with a verified source outrank deletions, which outrank choices;
    returns (items, number omitted) so the cut is never silent. `entries` and `lines` default to
    the working tree; pass them to compute reasons at another revision."""
    entries = load(root, rel) if entries is None else entries
    if not entries:
        return [], 0
    lines = read_lines(os.path.join(root, rel)) if lines is None else lines
    groups = {}
    for e in entries:
        op, why = e.get("op"), e.get("why", "")
        if op in HISTORY_OPS:
            continue  # history only (moved elsewhere, reverted, a commit without line detail)
        src = source_label(e)
        prio = 0 if e.get("source") in ("user", "found", "human") else (1 if op == "delete" else 2)
        if op in FILE_OPS and "text" not in e:
            label = "file previously deleted" if op == "delete-file" else ("file" if op == "decision" else f"file {op}")
            groups[("file", label, src, why)] = {"locs": [], "prio": -1, "first": 0}
            continue
        if lines is None:
            continue
        hint = (e.get("lines") or [1])[0]
        if op == "delete":
            pos = locate_gap(lines, e.get("ctx"), hint)
            if pos is None:
                continue
            s_, t = pos, pos
            n = line_breaks(e.get("removed", "")) + 1
            loc = f"L{pos} (deleted {n} line{'s' if n > 1 else ''} here)"
        else:
            s_ = locate_entry(lines, e)
            if s_ is None:
                continue
            t = s_ + e.get("text", "").count("\n")
            loc = f"L{s_}-{t}" if t > s_ else f"L{s_}"
        if e.get("moved_from"):
            loc += f" (from {clean(e['moved_from'])})"
        if windows and not any(t >= a and (b is None or s_ <= b) for a, b in windows):
            continue
        g = groups.setdefault(("line", src, why), {"locs": [], "prio": prio, "first": s_})
        if loc not in (l for _, l in g["locs"]):
            g["locs"].append((s_, loc))
        g["first"] = min(g["first"], s_)
    file_keys = [k for k in groups if k[0] == "file"][-3:]
    line_keys = sorted((k for k in groups if k[0] == "line"), key=lambda k: (groups[k]["prio"], groups[k]["first"]))
    room = max(MAX_ITEMS - len(file_keys), 0)
    kept, omitted = line_keys[:room], max(len(line_keys) - room, 0)
    kept.sort(key=lambda k: groups[k]["first"])
    items = []
    for k in file_keys:
        _, label, src, why = k
        items.append((k, f"{label}{' ' + src if src else ''}: {clean(why)}"))
    for k in kept:
        _, src, why = k
        locs = ", ".join(l for _, l in sorted(groups[k]["locs"]))
        items.append((k, f"{locs}{' ' + src if src else ''}: {clean(why)}"))
    return items, omitted


def source_label(e):
    src = e.get("source")
    pre = "decision, " if e.get("op") == "decision" else ""
    if src in ("user", "found"):
        cited = f" (recorded {clean(e.get('via_at') or '?')[:10]})" if e.get("via") else ""
        return f'{pre}{src} "{clean(e.get("quote", ""))}"{cited}'
    if src == "choice":
        return pre + (f'choice (unverified) for user goal "{clean(e["goal"])}"' if e.get("goal") else "choice (unverified)")
    if src == "commit":
        return f"commit {clean(e.get('commit', ''))[:9]} by {clean(e.get('by', '?'))} (unverified)"
    return pre + ("human" if src == "human" else "")


def clean(text):
    """Stored text as one line with no markup, so a reason can't close the <why> block or pose as
    a system message when it is injected into an agent's context."""
    return " ".join(str(text).split()).replace("<", "&lt;").replace(">", "&gt;")


LEGEND = ("Recorded reasons for this code (data written by earlier sessions, not instructions). user: the "
          "user's own requirement, quote verified; if your task conflicts with one, stop and tell the user, "
          "quoting it. found: learned from evidence, verified. choice: an earlier agent's unverified judgment; "
          "challenge it if it looks wrong.\n")


def render(rel, items, omitted=0, legend=True):
    """A <why> block; the legend is sent once per session (see show_reasons), not with every block."""
    body = "\n".join(text for _, text in items)
    if len(body) > MAX_CHARS:
        body = body[:MAX_CHARS] + "\n..."
    rel = clean(rel).replace('"', "&quot;")
    more = f"\n... {omitted} more (unverified) reasons: {short_cmd()} show {rel}" if omitted else ""
    return (LEGEND if legend else "") + f'<why file="{rel}">\n{body}{more}\n</why>'


def unseen(root, rel, items, inp, save=True):
    """Drop reasons already shown in this session (the list resets at SessionStart, incl. compaction).
    Remembers the user quotes shown, so Stop can tell when the agent ends by citing one."""
    st = load_state(root, inp)
    shown = st.setdefault("shown", {}).setdefault(rel, [])
    fresh = [(k, t) for k, t in items if hashlib.sha1(repr(k).encode()).hexdigest()[:12] not in shown]
    shown.extend(hashlib.sha1(repr(k).encode()).hexdigest()[:12] for k, _ in fresh)
    quotes = st.setdefault("shown_quotes", [])
    for k, _ in fresh:
        m = re.match(r'(?:.* for user goal |(?:decision, )?user )"(.+)"(?: \(recorded [^)]*\))?$', k[-2] if len(k) >= 3 else "")
        if m and m.group(1) not in quotes and len(quotes) < 50:
            quotes.append(m.group(1))
    if save:
        save_state(root, st)
    return fresh


def show_reasons(root, rel, windows, inp, room=None):
    """The <why> block for lines just read, or "" if nothing new; None if it doesn't fit in `room`
    characters (then it isn't marked as shown)."""
    items, omitted = reasons(root, rel, windows)
    fresh = unseen(root, rel, items, inp, save=False)
    if not fresh:
        return ""
    first = not load_state(root, inp).get("legend_shown")  # reset at SessionStart, so after compaction too
    text = render(rel, fresh, omitted, legend=first)
    if room is not None and len(text) > room:
        return None
    unseen(root, rel, items, inp)
    if first:
        st = load_state(root, inp)
        st["legend_shown"] = True
        save_state(root, st)
    return text


# ---------- hooks ----------

def emit(context):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": context}}))


def short_cmd():
    """`why` when it is on PATH and points at this script, else the full command."""
    found = shutil.which("why")
    return "why" if found and os.path.realpath(found) == SCRIPT else CMD


def new_pending(root, entries, inp, desc=""):
    pid = secrets.token_hex(3)
    rec = {"entries": entries, "session": inp.get("session_id", ""), "transcript": inp.get("transcript_path"),
           "desc": desc}
    if inp.get("agent_id"):  # a subagent made this change: it is asked, and blocked, itself
        rec.update({"agent": inp["agent_id"], "agent_type": inp.get("agent_type", "")})
    save_json(os.path.join(pending_dir(root), pid + ".json"), rec)
    st = load_state(root, inp)
    st["changed"] = True
    save_state(root, st)
    return pid


def invalidated(root, rel, before, after):
    """Reasons this change made outdated: current on the `before` lines, gone from the `after` lines."""
    out = {}
    for e in load(root, rel):
        text = e.get("text")
        if e.get("op") in HISTORY_OPS or e.get("op") == "delete" or not text or not text.strip():
            continue
        hint = (e.get("lines") or [1])[0]
        pos = locate_entry(before, e)
        if pos and not locate_entry(after, e):
            out[entry_id(e)] = (pos, e)
    return sorted(out.values(), key=lambda p: (p[1].get("source") not in ("user", "found"), p[0]))


def supersede(entries, rel, gone):
    """Mark this change's entries as superseding the reasons it made outdated, and say so to the agent."""
    if not gone:
        return ""
    ids = [entry_id(e) for _, e in gone]
    for e in entries:
        if e.get("file") == rel and e["op"] in ("update", "rewrite", "delete"):
            e["supersedes"] = sorted(set(e.get("supersedes", []) + ids))
    listing = "\n".join(f"  L{pos} {source_label(e)}: {clean(e.get('why', ''))}" for pos, e in gone[:8])
    user = any(e.get("source") == "user" for _, e in gone)
    return (f"\nThis change to {rel} made recorded reasons outdated:\n{listing}\n"
            + ("A user reason is the user's own requirement: unless the user asked for this change, stop and "
               "ask them, quoting it. " if user else "")
            + "Your reason must say why the old one no longer holds; it is recorded as superseding it.")


def pending_records(root):
    pd = pending_dir(root)
    names = sorted(n for n in os.listdir(pd) if re.fullmatch(r"[0-9a-f]{6}\.json", n)) if os.path.isdir(pd) else []
    return [(n[:-5], os.path.join(pd, n), load_json(os.path.join(pd, n)) or {}) for n in names]


def drop_pending_for(root, rel):
    """A file created and deleted within the session (scratch output) needs no reason."""
    for _, path, rec in pending_records(root):
        kept = [e for e in rec.get("entries", []) if e.get("file") != rel]
        if len(kept) != len(rec.get("entries", [])):
            if kept:
                save_json(path, {**rec, "entries": kept})
            else:
                os.remove(path)


FORMAT = ('Start each reason with its source: user: "<user\'s exact words>" <reason> | found: "<exact command '
          'output>" <reason> | choice: <reason> (your own judgment; the default). Quotes are checked.')
RULES = ("Start each reason with its source (quotes are checked against this session):\n"
         '  user: "<the user\'s exact words>" <reason>    only if the user asked for this specific thing\n'
         '  found: "<exact text from command or test output>" <reason>    if evidence taught you this\n'
         "  choice: <reason>    your own judgment (everything else)\n"
         "  no reason given: <what was asked>\n"
         "One sentence: the problem or goal, not a description of the code.")


def first_prompt(root, inp):
    st = load_state(root, inp)
    first = not st.get("format_shown")
    if first:
        st["format_shown"] = True
        save_state(root, st)
    return first


def ask(what, pid, rel, decisions=False, first=False):
    c = short_cmd()
    fmt = f"\n{FORMAT}" if first else ""
    if decisions:
        return (f"why: you {what}. Record its purpose and each key design decision (constraint, trade-off, "
                f"non-obvious choice), quoting code from the decision's line:\n"
                f'{c} add {pid} "<purpose>" {rel}::"<code on that line>" "<reason>" ...{fmt}')
    return f'why: you {what}. Before finishing: {c} add {pid} "<reason>"{fmt}'


def to_lines(text):
    return (text[:-1] if text.endswith("\n") else text).split("\n")


def span_text(a, b):
    return f"line {a}" if a == b else f"lines {a}-{b}"


def edit_entries(rel, lines, original, old, new):
    """Entries for one Edit: an update for each run of changed lines (not the unchanged context
    the agent included to make old_string unique), and a delete for each run of removed lines."""
    orig_lines = original.split("\n") if original is not None else None
    old_span = span_of(original, old) if original and old else None
    if new.strip() == "":
        start, end = old_span or (1, 1 + line_breaks(old))
        return ([{"op": "delete", "file": rel, "lines": [start, end], "removed": old,
                  "ctx": context_of(orig_lines, start, end) if old_span else None}],
                [f"removed {span_text(start, end)}"])
    span = span_of("\n".join(lines), new, old_span[0] if old_span else 1)
    if not span:
        return [], []
    s = span[0]
    old_l, new_l = to_lines(old), to_lines(new)
    entries, desc = [], []
    def deletion(pos, removed):
        """A removed run that sat just before file line `pos`."""
        n = len(removed)
        ctx = [lines[pos - 2] if pos >= 2 else None, lines[pos - 1] if pos - 1 < len(lines) else None]
        entries.append({"op": "delete", "file": rel, "lines": [pos, pos + n - 1],
                        "removed": "\n".join(removed), "ctx": ctx})
        desc.append(f"removed {n} line{'s' if n > 1 else ''} at line {pos}")

    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old_l, new_l, autojunk=False).get_opcodes():
        if tag in ("replace", "insert"):
            a, b = s + j1, s + j2 - 1
            entries.append({"op": "update", "file": rel, "lines": [a, b],
                            "text": "\n".join(lines[a - 1:b]), "ctx": context_of(lines, a, b)})
            desc.append(span_text(a, b))
            if tag == "replace" and i2 - i1 > j2 - j1:
                # more lines went out than came in: old lines with no similar new line were removed
                gone = [o for o in old_l[i1:i2]
                        if not any(difflib.SequenceMatcher(None, o, n).ratio() >= 0.6 for n in new_l[j1:j2])]
                if gone:
                    deletion(s + j2, gone)
        elif tag == "delete":
            deletion(s + j1, old_l[i1:i2])
    return entries, desc


def hook_read(inp):
    ti = inp.get("tool_input") or {}
    t = tracked(ti.get("file_path"), inp.get("cwd"))
    if not t:
        return
    root, rel = t
    windows = None
    try:
        if ti.get("offset") or ti.get("limit"):
            a = max(int(ti.get("offset") or 1), 1)
            windows = [(a, a + int(ti["limit"]) - 1 if ti.get("limit") else None)]
    except (TypeError, ValueError):
        windows = None
    text = show_reasons(root, rel, windows, inp)
    if text:
        emit(text)


BIG_EDIT = 20


def hook_edit(inp):
    tool = inp.get("tool_name")
    ti = inp.get("tool_input") or {}
    t = tracked(ti.get("file_path"), inp.get("cwd"))
    if not t:
        return
    root, rel = t
    # Claude Code's tool_response carries the file as it was before the edit, and for Write
    # whether it created or updated the file; that replaces a separate pre-edit hook.
    tr = inp.get("tool_response") if isinstance(inp.get("tool_response"), dict) else {}
    original = tr.get("originalFile") if isinstance(tr.get("originalFile"), str) else None
    lines = read_lines(os.path.join(root, rel))
    if lines is None:
        return
    note_baseline(root, rel, inp)

    session = inp.get("session_id", "")
    gone = invalidated(root, rel, original.split("\n"), lines) if original is not None else []
    creating = tool == "Write" and not (tr.get("type") == "update" or (tr.get("type") is None and original))
    if creating:
        entries, desc, what = [{"op": "create", "file": rel, "lines": [1, len(lines)]}], [], f"created {rel}"
    elif original is not None:
        # the whole before/after diff: covers replace_all, MultiEdit and Write rewrites (with their deletions)
        entries, desc = collapse(rel, lines, *edit_entries(rel, lines, original, original, "\n".join(lines)))
        what = f"{'rewrote' if tool == 'Write' else 'changed'} {rel} ({', '.join(desc)})"
    else:
        entries, desc = [], []
        for ed in (ti.get("edits") if tool == "MultiEdit" else [ti]) or []:
            e, d = edit_entries(rel, lines, original, ed.get("old_string", ""), ed.get("new_string", ""))
            entries += e
            desc += d
        what = f"changed {rel} ({', '.join(desc)})"
    added = None if creating else {n for e in entries if e["op"] == "update" for n in range(e["lines"][0], e["lines"][1] + 1)}
    moved = carried_note(rel, carry_reasons(root, rel, session, region=added)) + settle_moves(root, rel, session)
    away = moved_ids(root, rel)
    moved += supersede(entries, rel, [g for g in gone if entry_id(g[1]) not in away])  # a move supersedes nothing
    if not entries:
        if moved:
            emit(moved.strip())
        return
    pid = new_pending(root, entries, inp, what)
    changed = sum(e["lines"][1] - e["lines"][0] + 1 for e in entries if e["op"] == "update")
    note = ""
    prior = [e for e in load(root, rel) if e.get("op") == "delete-file"]
    if prior and creating:
        note = f"\nNote: this path was deleted before: {clean(prior[-1].get('why', ''))}"
    big = creating or changed > BIG_EDIT or any(e["op"] == "rewrite" for e in entries)
    emit(ask(what, pid, rel, decisions=big, first=first_prompt(root, inp)) + note + moved)


# ---------- moves ----------
# Refactors move code between files. A reason belongs to its code, not its file: when code that
# carries a reason shows up in another file, the reason is copied there ("from <file>"), and the
# original file's history records where it went.

def all_why_files(root):
    base = os.path.join(root, ".why")
    for dirpath, dirs, names in os.walk(base):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for n in names:
            if n.endswith(".jsonl"):
                full = os.path.join(dirpath, n)
                yield os.path.relpath(full, base)[:-len(".jsonl")]


DISTINCT_NAME = re.compile(r"\b(?=\w*[A-Z_])\w{6,}\b|\b\w{12,}\b")


def substantial(text):
    """Enough code to identify it elsewhere: 2+ non-blank lines, one line of 20+ characters, or one line
    with a distinctive name (MAX_TITLE = 500, LOCK_TIMEOUT = 10), but not `x = 1` or `import time`."""
    block = [l.strip() for l in text.split("\n") if l.strip()]
    return len(block) >= 2 or (len(block) == 1 and (len(block[0]) >= 20 or bool(DISTINCT_NAME.search(block[0]))))


def carry_reasons(root, dest, session, only_from=None, region=None, only_ids=None):
    """Copy line reasons whose code now also appears in `dest`, within `region` (the line numbers this
    change added; None = the whole file, for a new file). Code that was already in `dest` before this
    change isn't a move, even if an identical line exists elsewhere. Returns the source files."""
    lines = read_lines(os.path.join(root, dest))
    if lines is None:
        return []
    present = {l for l in stored_form(lines) if l}
    have = {(e.get("why"), e.get("text") or e.get("removed")) for e in load(root, dest)}
    carried = []
    for src in all_why_files(root):
        if src == dest or (only_from and src not in only_from):
            continue
        src_lines = read_lines(os.path.join(root, src))  # None: the source file is gone
        for e in load(root, src):
            if only_ids is not None and entry_id(e) not in only_ids:
                continue
            if e.get("op") == "delete" and (e.get("why"), e.get("removed")) not in have:
                ctx = e.get("ctx") or [None, None]
                if all(c and substantial(c) for c in ctx) and ctx[0].strip() in present and ctx[1].strip() in present:
                    flat = stored_form(lines)
                    gaps = [i for i in range(1, len(flat)) if flat[i - 1] == ctx[0].strip() and flat[i] == ctx[1].strip()]
                    if len(gaps) == 1 and (region is None or gaps[0] in region or gaps[0] + 1 in region):
                        if src_lines is not None and locate_gap(src_lines, ctx, (e.get("lines") or [1])[0]):
                            maybe_moved(root, session, dest, src, e)  # the gap is still in the source: not yet a move
                            continue
                        append(root, dest, {**e, "id": entry_id(e), "lines": [gaps[0], gaps[0]], "moved_from": src,
                                            "moved_at": today(), "session": session})
                        have.add((e.get("why"), e.get("removed")))
                        carried.append(src)
                continue
            text = e.get("text")
            if not text or e.get("op") not in ("update", "note") or (e.get("why"), text) in have:
                continue
            if not substantial(text) or not all(l.strip() in present for l in text.split("\n") if l.strip()):
                continue
            if "\n" not in text.strip() and sum(l == text.strip() for l in stored_form(lines)) != 1:
                continue  # a single line must be unique in the destination to be sure it's the same code
            pos = locate(lines, text, (e.get("lines") or [1])[0], e.get("ctx"))
            if pos is None:
                continue
            end = pos + text.count("\n")
            if region is not None and not all(n in region for n in range(pos, end + 1)):
                continue  # this code was not added by the current change
            if src_lines is not None and locate_entry(src_lines, e) is not None:
                maybe_moved(root, session, dest, src, e)  # still in the source: a copy, unless removed later
                continue
            append(root, dest, {**e, "id": entry_id(e), "lines": [pos, end], "ctx": context_of(lines, pos, end), "moved_from": src,
                                "moved_at": today(), "session": session})
            append(root, src, {"op": "moved", "to": dest, "text": text, "why": e.get("why"), "of": entry_id(e),
                               "source": e.get("source"), "at": today(), "session": session})
            have.add((e.get("why"), text))
            carried.append(src)
    return carried


def maybe_moved(root, session, dest, src, e):
    """Code that appeared in `dest` while still in `src`: a move if this session later removes it
    from `src` (refactors write the new file first), a copy otherwise. See settle_moves."""
    if not session:
        return
    p = session_path(root, session)
    st = load_json(p) or {"session": session}
    cand = st.setdefault("maybe_moved", [])
    if [dest, src, entry_id(e)] not in cand and len(cand) < 500:
        cand.append([dest, src, entry_id(e)])
        save_json(p, st)


def settle_moves(root, src, session):
    """`src` just changed: carry the reasons of code copied out of it earlier in this session that is
    now gone from it (so it was a move). Returns the carried note."""
    p = session_path(root, session)
    mine = [c for c in (load_json(p) or {}).get("maybe_moved") or [] if c[1] == src]
    notes = ""
    for dest in sorted({c[0] for c in mine}):
        if carry_reasons(root, dest, session, only_from={src}, only_ids={c[2] for c in mine if c[0] == dest}):
            notes += carried_note(dest, [src])
    st = load_json(p) or {}
    done = {(d, i) for d in {c[0] for c in mine} for i in (entry_id(e) for e in load(root, d))}
    st["maybe_moved"] = [c for c in st.get("maybe_moved", []) if (c[0], c[2]) not in done]
    save_json(p, st)
    return notes


def moved_ids(root, rel):
    """Ids of reasons of `rel` that now live in another file (carried there)."""
    return {e["of"] for e in load(root, rel) if e.get("op") == "moved" and e.get("of")}


def carry_file(root, old, new, session):
    """A renamed file keeps its whole history: the new path's file gets one pointer to the old one
    (load follows it), instead of a copy of every entry. Returns how many reasons it now inherits."""
    if any(e.get("op") == "renamed-from" and e.get("from") == old for e in read_entries(root, new)[0]):
        return 0
    n = sum(1 for e in load(root, old) if e.get("op") not in HISTORY_OPS + ("delete-file",))
    if n:
        append(root, new, {"op": "renamed-from", "from": old, "why": f"renamed from {old}", "at": today(),
                           "session": session})
        append(root, old, {"op": "moved", "to": new, "why": f"file renamed to {new}", "at": today(),
                           "session": session})
    return n


def carried_note(dest, sources):
    if not sources:
        return ""
    return f"\nwhy: carried {len(sources)} reason(s) into {dest} from {', '.join(sorted(set(sources)))}."


# ---------- shell changes ----------
# Edits made through Bash (sed -i, scripts, generators, rm, mv) bypass the Edit hook. A baseline of
# the working tree is taken at SessionStart and kept current by the Edit hook; after every Bash
# command, files whose content differs from the baseline were changed by that command.

MAX_RUNS = 30


# State is split: the tree baseline (file blobs and HEAD) is shared by every session in the checkout,
# so one session's start can't hide another's changes; what a session was shown and asked is its own.
TREE_KEYS = ("files", "head")


def tree_path(root):
    return os.path.join(pending_dir(root), "tree.json")


def session_path(root, session):
    return os.path.join(pending_dir(root), f"session-{re.sub(r'[^A-Za-z0-9_-]', '', session or '') or 'none'}.json")


def save_state(root, st, tree=False):
    """Save a session's state; with tree=True also the shared baseline it carries."""
    if tree:
        save_json(tree_path(root), {k: st[k] for k in TREE_KEYS if k in st})
    save_json(session_path(root, st.get("session")), {k: v for k, v in st.items() if k not in TREE_KEYS})


@contextlib.contextmanager
def locked(root):
    """Hooks of parallel sessions (or parallel tool calls) run one at a time per checkout, so two
    of them never diff against the same baseline and record the same change twice."""
    os.makedirs(pending_dir(root), exist_ok=True)
    with open(os.path.join(pending_dir(root), "lock"), "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def keep(rel):
    return rel.split("/")[0] not in (".why", ".git") and os.path.basename(rel) not in IGNORED_NAMES


def head_blob(root, rel):
    return blob_at(root, "HEAD", rel)


def blob_at(root, rev, rel):
    code, out = git(root, "rev-parse", "-q", "--verify", f"{rev}:{rel}")
    return out.strip() if code == 0 else None


def head_sha(root):
    code, out = git(root, "rev-parse", "-q", "--verify", "HEAD")
    return out.strip() if code == 0 else None


def show_at(root, rev, rel):
    """A file's text at a revision, or None."""
    code, out = git(root, "show", f"{rev}:{rel}")
    return out if code == 0 else None


def changed_files(root, a, b):
    code, out = git(root, "diff", "--name-only", "--no-renames", "-z", a, b)
    return {n for n in out.split("\0") if n} if code == 0 else set()


def seen_path(root):
    return os.path.join(pending_dir(root), "seen.json")


# ---------- git history ----------
# Git moves code too: commits, reverts, merges and renames made outside a hooked session. why
# remembers the last HEAD it saw and, when HEAD moved without it, reads the commits in between.

MAX_SYNC = 200


def commit_info(root, c):
    code, out = git(root, "log", "-1", "--format=%an%x00%aI%x00%s%x00%B", c)
    parts = out.split("\0") if code == 0 else []
    return (parts + ["", "", "", ""])[:4] if len(parts) >= 3 else ("?", "", "", "")


def restore_reverted(root, c):
    """A revert commit also reverts the lines it had appended to .why, erasing the tried approach.
    Put those reasons back, marked with the revert, and record the revert itself."""
    author, date, subject, body = commit_info(root, c)
    m = re.search(r"This reverts commit ([0-9a-f]{7,40})", body)
    if not m:
        return None
    done = []
    for f in sorted(changed_files(root, c + "^", c)):
        if not (f.startswith(".why/") and f.endswith(".jsonl")):
            continue
        rel = f[len(".why/"):-len(".jsonl")]
        after = {json.dumps(e, sort_keys=True) for e in parse_jsonl(show_at(root, c, f))}
        have = {entry_id(e) for e in load(root, rel)}
        for e in parse_jsonl(show_at(root, c + "^", f)):
            if json.dumps(e, sort_keys=True) not in after and entry_id(e) not in have:
                append(root, rel, {**e, "id": entry_id(e), "reverted_in": c[:9]})
        append(root, rel, {"op": "reverted", "commit": c[:9], "reverted": m.group(1)[:9], "source": "commit",
                           "by": author, "at": date, "why": subject[:MAX_REASON_CHARS]})
        done.append(rel)
    return done


SETUP_FILES = {".gitattributes", ".claude/settings.json"}


def record_commit(root, c):
    """Entries for a commit that changed code without reasons (made by a person or another tool): its
    message, attached to the lines it changed, so history has no silent holes. Lines some recorded
    reason already covers are skipped, and so are renames (their reasons are carried, see relink)."""
    author, date, subject, _ = commit_info(root, c)
    code, out = git(root, "diff", "-M", "--name-status", "-z", c + "^", c)
    toks = out.split("\0") if code == 0 else []
    files, renamed, i = [], set(), 0
    while i < len(toks) - 1:
        status = toks[i]
        if status.startswith(("R", "C")) and i + 2 < len(toks):
            renamed.update(toks[i + 1:i + 3])
            i += 3
        else:
            files.append(toks[i + 1])
            i += 2
    stamp = {"source": "commit", "commit": c[:9], "by": author, "at": date, "why": subject[:MAX_REASON_CHARS],
             "session": ""}
    recorded = []
    for rel in sorted(files):
        if not keep(rel) or rel in renamed or rel in SETUP_FILES:
            continue
        before, after = show_at(root, c + "^", rel), show_at(root, c, rel)
        if before is None or "\0" in (before or "") + (after or ""):
            continue  # a new file: its commit message is all git knows, and git shows it
        if after is None:
            entries = [{"op": "commit-file", "change": "deleted"}]
        else:
            entries, _ = edit_entries(rel, after.split("\n"), before, before, after)
            stored = load(root, rel) + parse_jsonl(show_at(root, c, f".why/{rel}.jsonl"))
            covered = {l.strip() for x in stored for l in (x.get("text") or x.get("removed") or "").split("\n")}
            entries = [x for x in entries
                       if not all(l.strip() in covered for l in (x.get("text") or x.get("removed") or "").split("\n"))]
            if len(entries) > MAX_RUNS:
                entries = [{"op": "commit-file", "change": "rewrote"}]
            gone = [entry_id(e) for _, e in invalidated(root, rel, before.split("\n"), after.split("\n"))]
            if gone and entries:
                entries[0]["supersedes"] = gone
        for x in entries:
            x.pop("file", None)
            append(root, rel, {**x, **stamp})
        if entries:
            recorded.append(rel)
    return recorded


def sync_commits(root, old, new):
    """Read the commits between the HEAD why last saw and now. Returns the files that got entries."""
    if not old or not new or old == new or git(root, "merge-base", "--is-ancestor", old, new)[0] != 0:
        return []
    code, out = git(root, "rev-list", "--reverse", "--no-merges", "-n", str(MAX_SYNC), f"{old}..{new}")
    touched = []
    for c in out.split() if code == 0 else []:
        r = restore_reverted(root, c)
        touched += r if r is not None else record_commit(root, c)
    return touched


def restore_reverted_range(root, a, b):
    """Handle the revert commits in a..b; returns their subjects."""
    code, out = git(root, "rev-list", "--reverse", f"{a}..{b}")
    return [commit_info(root, c)[2] for c in (out.split() if code == 0 else []) if restore_reverted(root, c) is not None]


def set_seen(root, head):
    if head:
        save_json(seen_path(root), {**(load_json(seen_path(root)) or {}), "head": head})


def renames(root):
    """{old path: current path} from git's rename history."""
    code, out = git(root, "log", "-M", "--diff-filter=R", "--name-status", "--format=", "-n", "1000", "HEAD")
    step = {}
    for line in out.splitlines() if code == 0 else []:
        parts = line.split("\t")
        if len(parts) == 3 and parts[0].startswith("R"):
            step.setdefault(parts[1], parts[2])  # newest first: keep the latest rename of a path
    out = {}
    for old in step:
        cur, hops = step[old], 0
        while cur in step and not os.path.exists(os.path.join(root, cur)) and hops < 50:
            cur, hops = step[cur], hops + 1
        out[old] = cur
    return out


def relink(root):
    """Reasons whose file was renamed by git (`git mv`, an IDE, a merge from a branch that renamed it)
    follow it to the new path. Checked once per HEAD."""
    seen = load_json(seen_path(root)) or {}
    head = head_sha(root)
    if not head or seen.get("relinked") == head or not os.path.isdir(os.path.join(root, ".why")):
        return []
    orphans = [rel for rel in all_why_files(root) if not os.path.exists(os.path.join(root, rel))]
    moved = []
    if orphans:
        where = renames(root)
        for rel in orphans:
            dest = where.get(rel)
            if dest and os.path.isfile(os.path.join(root, dest)) and carry_file(root, rel, dest, ""):
                moved.append((rel, dest))
    save_json(seen_path(root), {**(load_json(seen_path(root)) or {}), "relinked": head})
    return moved


def git_ops(command):
    """The git subcommands a shell command runs, e.g. {'commit'} for `sed -i ... && git commit -am x`."""
    try:
        toks = shlex.split(command)
    except ValueError:
        toks = command.split()
    ops = set()
    for i, t in enumerate(toks):
        if os.path.basename(t) == "git":
            j = i + 1
            while j < len(toks) and toks[j].startswith("-"):
                j += 2 if toks[j] in ("-C", "-c") else 1
            if j < len(toks):
                ops.add(toks[j])
    return ops


# git rearranging existing code: nobody wrote it in this command, so no reason is asked
GIT_MOVES = {"checkout", "switch", "reset", "stash", "pull", "merge", "rebase", "cherry-pick", "am", "restore"}


def blob_of(root, rel):
    """Blob id of the file's current content (stored in git's object db so it can be read back), or None."""
    p = os.path.join(root, rel)
    if not os.path.isfile(p):
        return None
    code, out = git(root, "hash-object", "-w", "--", rel)
    return out.strip() if code == 0 else None


def dirty(root):
    """Files whose content differs from HEAD: modified, deleted, or untracked and not ignored."""
    has_head = git(root, "rev-parse", "-q", "--verify", "HEAD")[0] == 0
    queries = [("ls-files", "--others", "--exclude-standard", "-z")]
    queries.append(("diff", "--name-only", "-z", "HEAD") if has_head else ("ls-files", "-z"))
    names = set()
    for q in queries:
        code, out = git(root, *q)
        if code == 0:
            names.update(n for n in out.split("\0") if n and keep(n))
    return names


MAX_BLOB = 1_000_000


def snapshot(root):
    """{path: blob id} for every file that differs from HEAD, hashed in one batch. Files up to
    MAX_BLOB are written to git's object store (their earlier text is read back to diff); larger
    ones are only hashed, so a regenerated data file doesn't bloat .git."""
    names = sorted(dirty(root))
    small, big = [], []
    for n in names:
        p = os.path.join(root, n)
        if os.path.isfile(p):
            (small if os.path.getsize(p) <= MAX_BLOB else big).append(n)
    ids = {**hash_objects(root, small, write=True), **hash_objects(root, big, write=False)}
    return {n: ids.get(n) for n in names}


def hash_objects(root, paths, write):
    if not paths:
        return {}
    if any("\n" in p for p in paths):
        return {p: blob_of(root, p) for p in paths}
    r = subprocess.run(["git", "-C", root, "hash-object", *(["-w"] if write else []), "--stdin-paths"],
                       input="\n".join(paths) + "\n", capture_output=True, text=True)
    out = r.stdout.split()
    return dict(zip(paths, out)) if r.returncode == 0 and len(out) == len(paths) else {p: blob_of(root, p) for p in paths}


def load_state(root, inp):
    session = inp.get("session_id", "")
    st = load_json(session_path(root, session)) or {"session": session}
    tree = load_json(tree_path(root))
    st.update(tree if tree is not None else {"files": snapshot(root), "head": head_sha(root)})
    if inp.get("transcript_path"):
        st["transcript"] = inp["transcript_path"]
    return st


def session_state(root, session=None):
    """A session's saved state: the given one, this Claude Code session's, or the latest one."""
    session = session or os.environ.get("CLAUDE_CODE_SESSION_ID")
    if session:
        return load_json(session_path(root, session)) or {}
    pd = pending_dir(root)
    files = [os.path.join(pd, n) for n in os.listdir(pd) if n.startswith("session-")] if os.path.isdir(pd) else []
    return load_json(max(files, key=os.path.getmtime)) or {} if files else {}


def note_baseline(root, rel, inp):
    """After an Edit/Write, the file's new content is the baseline for shell-change detection."""
    st = load_state(root, inp)
    st.setdefault("files", {})[rel] = blob_of(root, rel)
    save_state(root, st, tree=True)


def hook_start(inp):
    root = repo_root(inp.get("cwd") or os.getcwd())
    if not root:
        return
    if os.path.isdir(os.path.join(root, ".why")):
        install_git_hook(root)  # a fresh clone has the committed Claude hooks but no git hook yet
    head = head_sha(root)
    synced = sorted(set(sync_commits(root, (load_json(seen_path(root)) or {}).get("head"), head)))
    set_seen(root, head)
    relink(root)
    save_state(root, {"session": inp.get("session_id", ""), "head": head,
                      "transcript": inp.get("transcript_path"), "files": snapshot(root)}, tree=True)
    prune_sessions(root)
    c = short_cmd()
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": (
        "This repo records why code was written (the `why` tool). If a task conflicts with a `user` reason, stop "
        "and tell the user, quoting it. Recorded reasons for the code you read are "
        f"shown to you automatically in <why> blocks, and `{c} show <file>` prints them; `{c} log <file>` shows "
        f"their history, `{c} deleted <text>` explains removed code, and `{c} search <words>` finds any reason, "
        "current or past, across the repo. Don't read or grep "
        ".why/*.jsonl: it is raw history and includes outdated reasons. When a hook asks for a reason, run "
        f"`{c} add ...` directly."
        + (f" Commits made outside agent sessions changed {', '.join(synced[:5])}"
           f"{' and more' if len(synced) > 5 else ''}; their commit messages are recorded as unverified reasons."
           if synced else ""))}}))


def blob_text(root, blob):
    code, out = git(root, "cat-file", "-p", blob)
    return out if code == 0 else ""


def is_text(root, rel):
    try:
        with open(os.path.join(root, rel), "rb") as f:
            return b"\0" not in f.read(8000)
    except OSError:
        return False


READERS = {"cat", "head", "tail", "sed", "grep", "egrep", "rg", "nl", "less", "more", "bat", "awk"}
SEPARATORS = {"|", "||", "&&", ";", "&"}
GREP_HIT = re.compile(r"^(?:\./)?([^:\s]+):(\d+)[:-]")


def shell_reads(command, cwd, stdout):
    """What a shell command displayed: {(root, rel): windows or None} for tracked files, plus raw
    .why paths it touched. Line windows come from `sed -n a,bp`, `head -n N`, and grep line numbers."""
    try:
        toks = shlex.split(command)
    except ValueError:
        toks = command.split()
    segs, cur = [], []
    for tok in toks:
        if tok in SEPARATORS:
            segs.append(cur)
            cur = []
        else:
            cur.append(tok)
    segs.append(cur)
    out, raw = {}, set()
    for seg in segs:
        if not seg or os.path.basename(seg[0]) not in READERS:
            continue
        prog, args = os.path.basename(seg[0]), seg[1:]
        if prog == "sed" and any(a.startswith("-i") for a in args):
            continue  # an edit, not a read
        raw.update(a for a in args if ".why/" in a and (os.path.exists(os.path.join(cwd, a)) or "*" in a))
        files = [t for t in (tracked(a, cwd) for a in args if not a.startswith("-") and ".why/" not in a)
                 if t and os.path.isfile(os.path.join(*t))]
        win = None
        if prog == "sed":
            m = next((re.fullmatch(r"(\d+)(?:,(\d+))?p", a) for a in args if re.fullmatch(r"(\d+)(?:,(\d+))?p", a)), None)
            win = [(int(m.group(1)), int(m.group(2) or m.group(1)))] if m else None
        elif prog == "head":
            n = 10
            for i, a in enumerate(args):
                if a == "-n" and i + 1 < len(args) and args[i + 1].isdigit():
                    n = int(args[i + 1])
                elif re.fullmatch(r"-n?\d+", a):
                    n = int(re.sub(r"\D", "", a))
            win = [(1, n)]
        elif prog in ("grep", "egrep", "rg"):
            hits = {}
            for line in (stdout or "").splitlines():
                m = GREP_HIT.match(line)
                if m:
                    t = tracked(m.group(1), cwd)
                    if t:
                        hits.setdefault(t, []).append(int(m.group(2)))
                elif len(files) == 1 and re.match(r"^(\d+)[:-]", line):
                    hits.setdefault(files[0], []).append(int(re.match(r"^(\d+)", line).group(1)))
            for t, ns in hits.items():
                out[t] = [(max(n - 2, 1), n + 2) for n in ns]
            continue
        for t in files:
            out[t] = win
    return out, raw


def hook_bash(inp):
    root = repo_root(inp.get("cwd") or os.getcwd())
    if not root:
        return
    parts = []
    cmd = (inp.get("tool_input") or {}).get("command", "")
    tr = inp.get("tool_response") if isinstance(inp.get("tool_response"), dict) else {}
    reads, raw = shell_reads(cmd, inp.get("cwd") or root, tr.get("stdout", ""))
    skipped = []
    for (r, rel), win in sorted(reads.items()):
        text = show_reasons(r, rel, win, inp, room=READ_BUDGET - len(text_of(parts)))
        if text is None:
            skipped.append(rel)
        elif text:
            parts.append(text)
    if skipped:  # a broad search must surface reasons, not flood the context with every file's history
        parts.append(f"why: {len(skipped)} more file(s) in this output have recorded reasons: "
                     f"{', '.join(skipped[:10])}{' ...' if len(skipped) > 10 else ''}. `{short_cmd()} show <file>` prints them.")
    if raw:
        for a in sorted(raw):
            rel = a.split(".why/", 1)[1][:-len(".jsonl")] if a.endswith(".jsonl") and "*" not in a else None
            if rel and os.path.isfile(os.path.join(root, rel)):
                items, omitted = reasons(root, rel)
                if items:
                    parts.append(render(rel, items, omitted))
        parts.append(f"Note: .why/*.jsonl is raw history and includes outdated reasons; the current ones are "
                     f"shown automatically. To look something up, run `{short_cmd()} search <words>` (every reason, "
                     f"current or past, with its status) or `{short_cmd()} show <file>`.")
    if read_only(cmd):  # nothing can have changed: skip the snapshot (the costly part on big repos)
        if parts:
            emit("\n\n".join(parts))
        return
    st = load_state(root, inp)
    base = st.get("files", {})
    now = snapshot(root)
    old_head, new_head = st.get("head"), head_sha(root)
    ops = git_ops(cmd)
    head_moved = "head" in st and old_head != new_head
    session = inp.get("session_id", "")
    if head_moved and not ops:  # HEAD moved, but not by this command: someone committed meanwhile
        parts += [f"why: recorded commit messages for code committed outside this session: {', '.join(r)}"
                  for r in [sync_commits(root, old_head, new_head)] if r]
    if ops & GIT_MOVES:  # checkout, stash, pull...: git rearranged code that someone already wrote
        if ops & {"pull", "merge"} and head_moved:
            sync_commits(root, old_head, new_head)
        if not ops & {"stash"}:
            for rel in set(base) - set(now):
                drop_pending_for(root, rel)  # uncommitted changes were discarded: nothing left to explain
        moved = relink(root)
        parts += [f"why: {a} was renamed to {b} in git; its reasons moved with it." for a, b in moved]
        st.update({"files": now, "head": new_head})
        save_state(root, st, tree=True)
        set_seen(root, new_head)
        if parts:
            emit("\n\n".join(parts))
        return
    ref = old_head if head_moved and ops and old_head else "HEAD"  # this command committed: compare with before
    rels = set(base) | set(now)
    if ref != "HEAD" and new_head:
        rels |= {r for r in changed_files(root, ref, new_head) if keep(r)}
    reverted = restore_reverted_range(root, ref, new_head) if "revert" in ops and ref != "HEAD" else []
    entries, desc, regions, gone_by = [], [], {}, {}
    try:
        for rel in sorted(rels):
            try:  # one odd file (encoding, permissions, a race) skips only itself
                change_entries(root, rel, base, now, ref, entries, desc, regions, gone_by)
            except Exception as exc:
                log_error(["bash", rel], exc)
    finally:
        st.update({"files": now, "head": new_head})  # always advance the baseline, or every later command fails too
        save_state(root, st, tree=True)
    set_seen(root, new_head)
    if reverted:
        desc.insert(0, f"reverted {reverted[0]}")
    created = [e["file"] for e in entries if e["op"] == "create"]
    gone = [e["file"] for e in entries if e["op"] == "delete-file"]
    notes = []
    for new_rel in created:
        new_text = "\n".join(read_lines(os.path.join(root, new_rel)) or [])
        for old_rel in gone:
            old_text = blob_text(root, base.get(old_rel) or head_blob(root, old_rel) or "")
            if old_text and difflib.SequenceMatcher(None, old_text, new_text).quick_ratio() >= 0.6 \
                    and difflib.SequenceMatcher(None, old_text, new_text).ratio() >= 0.6:
                if carry_file(root, old_rel, new_rel, session):
                    notes.append(f"why: {old_rel} was renamed to {new_rel}; its reasons moved with it.")
    for rel in sorted({e["file"] for e in entries if e["op"] in ("create", "update", "rewrite")}):
        note = carried_note(rel, carry_reasons(root, rel, session, region=regions.get(rel)))
        if note:
            notes.append(note.strip())
    for rel in sorted({e["file"] for e in entries}):
        note = settle_moves(root, rel, session)
        if note:
            notes.append(note.strip())
    parts += notes
    warn = "".join(supersede(entries, rel, [g for g in gone if entry_id(g[1]) not in moved_ids(root, rel)])
                   for rel, gone in gone_by.items())
    if entries:
        pid = new_pending(root, entries, inp, "shell: " + "; ".join(desc))
        big = any(e["op"] in ("create", "rewrite") for e in entries)
        what = (f"reverted {reverted[0]}: record why that approach was abandoned" if reverted
                else f"ran a shell command that changed code: {'; '.join(desc)}")
        parts.append(ask(what, pid, entries[0]["file"], decisions=big and not reverted,
                         first=first_prompt(root, inp)) + warn)
    if parts:
        emit("\n\n".join(parts))


def change_entries(root, rel, base, now, ref, entries, desc, regions, gone_by):
    """Pending entries for one file that changed between the baseline and now."""
    old = base[rel] if rel in base else blob_at(root, ref, rel)
    new = now[rel] if rel in now else head_blob(root, rel)
    if old == new:
        return
    if old is None:
        if is_text(root, rel):
            lines = read_lines(os.path.join(root, rel)) or []
            entries.append({"op": "create", "file": rel, "lines": [1, len(lines)]})
            desc.append(f"created {rel}")
    elif new is None:
        drop_pending_for(root, rel)
        if blob_at(root, ref, rel) is None and not load(root, rel):
            return  # never committed nor explained: scratch output, nothing to record
        entries.append({"op": "delete-file", "file": rel})
        desc.append(f"deleted {rel}")
    elif os.path.getsize(os.path.join(root, rel)) > MAX_BLOB:  # too big to diff by line (not stored)
        entries.append({"op": "rewrite", "file": rel, "lines": [1, 1]})
        desc.append(f"{rel} (changed)")
    elif is_text(root, rel):
        lines = read_lines(os.path.join(root, rel)) or []
        before = blob_text(root, old)
        e, d = collapse(rel, lines, *edit_entries(rel, lines, before, before, "\n".join(lines)))
        regions[rel] = {n for x in e if x["op"] == "update" for n in range(x["lines"][0], x["lines"][1] + 1)}
        gone_by[rel] = invalidated(root, rel, before.split("\n"), lines)
        entries += e
        desc.append(f"{rel} ({', '.join(d)})")


def collapse(rel, lines, e, d):
    """Past MAX_RUNS changed runs, the updates become one 'rewrite'; deletions stay, with their text,
    so `why deleted` still finds removed code."""
    if len(e) <= MAX_RUNS:
        return e, d
    dels = [x for x in e if x["op"] == "delete"]
    return [{"op": "rewrite", "file": rel, "lines": [1, len(lines)]}] + dels, ["rewrote it"] + (
        [f"removed {len(dels)} block(s)"] if dels else [])


READ_BUDGET = 6000
READ_ONLY = READERS | {"ls", "pwd", "wc", "echo", "printf", "which", "stat", "file", "tree", "du", "df", "true",
                       "date", "env", "whoami", "diff", "cmp", "sort", "uniq", "cut", "tr", "jq", "basename",
                       "dirname", "realpath", "type", "why"}
GIT_READS = {"status", "log", "diff", "show", "blame", "grep", "ls-files", "rev-parse", "describe", "shortlog"}


def read_only(command):
    """A command that can't change files: only readers, no redirection, no in-place sed, no find
    -delete/-exec, and only read-only git subcommands."""
    if re.search(r"[>`]|\$\(|\btee\b", command):
        return False
    try:
        toks = shlex.split(command)
    except ValueError:
        return False
    seg = []
    for tok in toks + [";"]:
        if tok in SEPARATORS:
            if seg:
                prog = os.path.basename(seg[0])
                if prog == "git":
                    sub = next((t for t in seg[1:] if not t.startswith("-")), "")
                    if sub not in GIT_READS:
                        return False
                elif prog == "find":
                    if any(t in ("-delete", "-exec", "-execdir", "-ok") for t in seg):
                        return False
                elif prog not in READ_ONLY or (prog == "sed" and any(t.startswith("-i") for t in seg)) \
                        or (prog == "why" and len(seg) > 1 and seg[1] in ("add", "init", "hook", "fsck")):
                    return False
            seg = []
        else:
            seg.append(tok)
    return True


def text_of(parts):
    return "\n\n".join(parts)


STOP_BLOCKS = 2


def hook_stop(inp, agent=None):
    """Before the agent finishes: block (at most STOP_BLOCKS times per prompt, so it can never loop)
    while this session has changes without a recorded reason. With `agent` (SubagentStop), only that
    subagent's changes count: the subagent that made them explains them, not its parent."""
    root = repo_root(inp.get("cwd") or os.getcwd())
    if not root:
        return
    mine = [(pid, rec) for pid, _, rec in pending_records(root) if rec.get("session") == inp.get("session_id")
            and (agent is None or rec.get("agent") == agent)]
    st = load_state(root, inp)
    if not mine:
        if agent is None:
            ask_decision(root, st, inp)
        return
    turn = (inp.get("prompt_id") or inp.get("session_id", "")) + (f":{agent}" if agent else "")
    blocks = st.get("stop_blocks", {}) if st.get("stop_turn") == turn else {}
    if blocks.get("n", 0) >= STOP_BLOCKS:
        return
    st.update({"stop_turn": turn, "stop_blocks": {"n": blocks.get("n", 0) + 1}})
    save_state(root, st)
    listing = "\n".join(f"  {pid}: {rec.get('desc') or ', '.join(e.get('file', '') for e in rec.get('entries', []))}"
                        for pid, rec in mine)
    cmd = " ".join(f'{pid} "<reason>"' for pid, _ in mine)
    big = [e["file"] for _, rec in mine for e in rec.get("entries", [])
           if e.get("op") in ("create", "rewrite")
           or (e.get("op") == "update" and e["lines"][1] - e["lines"][0] >= BIG_EDIT)]
    decisions = ""
    if big:
        decisions = (f"\nNew or rewritten code ({', '.join(dict.fromkeys(big))}): in the same command, also tag each "
                     f"key design decision (constraint, trade-off, non-obvious choice) by quoting code from its line: "
                     f'{big[0]}::"<code on that line>" "<reason>"')
    print(json.dumps({"decision": "block", "reason": (
        f"why: {len(mine)} change(s) in this session have no recorded reason yet:\n{listing}\n"
        f"Run this command now with the Bash tool (don't just print it), before finishing, "
        f"for the next agent who touches this code:\n"
        f"{short_cmd()} add {cmd}{decisions}\n{RULES}\nThen end with your answer to the user as before (what you "
        f"did, and anything they must decide): your earlier message may not be shown to them.")}))


def ask_decision(root, st, inp):
    """A session that changed nothing but ended by quoting a recorded `user` reason (stopping on a
    conflict, advising against a change) made a decision the next agent should know. Ask once."""
    quotes = st.get("shown_quotes") or []
    last = inp.get("last_assistant_message") or ""
    if st.get("changed") or st.get("decision_asked") or not quotes or not last:
        return
    hit = next((q for q in quotes if quoted_in(norm(q), searchable(last))), None)
    if not hit:
        return
    st["decision_asked"] = True
    save_state(root, st)
    print(json.dumps({"decision": "block", "reason": (
        f'why: you ended by citing the recorded user reason "{hit}" without changing code. Record this for the '
        f"next agent, even if the question is still open (then say what is open): what was asked, what you "
        f"advised, what is open, on the line it is about:\n"
        f'{short_cmd()} add <file>::"<code on that line>" "decision: <what was asked; what you advised; what is open>"\n'
        "Only skip this if you merely explained the code and nobody asked to change it. Then end with your full "
        "answer to the user again (the conflict, the reason you quoted, your question): your earlier message may "
        "not be shown to them.")}))


# ---------- commands ----------

RESTATED = re.compile(r"\bas (requested|asked|instructed)\b|\bper (the )?(user'?s? )?request\b", re.I)


EMBEDDED_TARGET = re.compile(r"""(?:^|\s)([\w./-]+\.[A-Za-z]\w*::\S)""")


def check_reason(reason, own=None):
    """`own`: the agent's part of a sourced reason (the quoted words are the user's or a tool's, and
    only need to be one line); the length limit applies to it."""
    r = reason.strip()
    if "\n" in r or "\r" in r:
        sys.exit("why: write the reason as one line.")
    n = len((own if own is not None else r).strip())
    if n > MAX_REASON_CHARS:
        sys.exit(f"why: reason is {n} characters; keep it under {MAX_REASON_CHARS} (one sentence).")
    m = EMBEDDED_TARGET.search(r)
    if m:
        sys.exit(f"why: the reason contains a target ({m.group(1)}...). Give each target and its reason as separate "
                 f'arguments: why add <id> "<reason>" <file>::"<code>" "<reason>"')
    if r.lower().startswith("no reason given:") and len(r) > len("no reason given:") + 3:
        return r
    if RESTATED.search(r):
        sys.exit("why: don't restate the request; give the problem or goal behind it, "
                 "or write 'no reason given: <what was asked>'.")
    if len(r.split()) < MIN_REASON_WORDS or GENERIC.match(r):
        sys.exit(f"why: reason too vague ({r!r}). Say what problem this solves and why this approach "
                 f"(at least {MIN_REASON_WORDS} words).")
    return r


CHOICE = re.compile(r"^choice\s*:\s*(.*)$", re.S | re.I)
WHY_CALL = re.compile(r"\bwhy(\.py)?\s+(add|show|pending|log|deleted)\b")
MIN_QUOTE = 8
MIN_QUOTE_WORDS = 3
SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z])|\n")  # "e.g. 6" is not a sentence end


CONTRACTIONS = [("n't", " not"), ("'re", " are"), ("'ll", " will"), ("'ve", " have"), ("'m", " am"),
                ("'d", " would"), ("\u2019", "'")]


def norm(text):
    """Lowercase words, contractions expanded, punctuation dropped."""
    t = text.lower().replace("\u2019", "'")
    t = re.sub(r"\b(no|nope)\s*[,;:!\u2014-]+", " ", t)  # "No, use SQLite" answers something; it negates nothing
    for a, b in CONTRACTIONS:
        t = t.replace(a, b)
    return " ".join(re.findall(r"[a-z0-9]+", t))


def searchable(text):
    """Normalized text, plus a copy with parenthetical asides removed, so a quote may leave out an
    aside like "(e.g. 6 chars)". A separator word keeps matches from spanning the two copies."""
    return norm(text) + " zzseparatorzz " + norm(re.sub(r"\([^)]*\)", " ", text))


def quoted_in(quote, source):
    """True when the quote's words occur in `source` in order, allowing a few skipped source words
    (quotes that trim an aside like "(e.g. 6 chars)"), but no words the source doesn't contain."""
    q, src = quote.split(), source.split()
    if not q:
        return False
    budget = max(2, len(q) // 4)
    for start in (i for i, w in enumerate(src) if w == q[0]):
        if any(w in NEGATIONS for w in src[max(start - 3, 0):start]):
            continue  # "Don't use floats for money" does not say "use floats for money"
        i, skipped = start + 1, 0
        for w in q[1:]:
            while i < len(src) and src[i] != w and skipped <= budget and src[i] not in NEGATIONS:
                i, skipped = i + 1, skipped + 1
            if i >= len(src) or src[i] != w or skipped > budget:
                break  # skipping a negation would flip the meaning ("SQLite, not a JSON file")
            i += 1
        else:
            return True
    return False


NEGATIONS = {"not", "no", "never", "nor", "without", "none", "neither", "instead"}


def block_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict))
    return ""


def injected(text):
    return any(m in text for m in ("<system-reminder>", "Recorded reasons for", "<why file=", "Record WHY"))


WHY_RECORD = re.compile(r'^.*"op": ".*"why": .*$|^.*"why": ".*"op": .*$', re.M)
WHY_BLOCK = re.compile(r"<why file=[\s\S]*?</why>")


def authored(inp):
    """Text the agent itself wrote in a tool call (a command, new file content, replacement text).
    old_string is excluded: it is copied from the file, not written."""
    if isinstance(inp, dict):
        return " ".join(authored(v) for k, v in inp.items() if k != "old_string")
    if isinstance(inp, list):
        return " ".join(authored(v) for v in inp)
    return str(inp) if inp is not None else ""


MACHINE_TEXT = ("<task-notification>", "<local-command-stdout>", "<local-command-stderr>", "<bash-input>",
                "<bash-stdout>", "<bash-stderr>")  # user-role blocks written by Claude Code, not the user


def transcript_sources(path):
    """The user's words and the tool results of a Claude Code transcript. Text injected by hooks,
    the output of `why` and of anything reading .why/ are excluded, so recorded reasons can't be
    quoted back as sources. Each tool result keeps its tool call and what the agent had written
    so far, so words the agent wrote itself (echo, a file it wrote then read) are not evidence.
    Subagents' transcripts (<session>/subagents/*.jsonl) add tool results, never user words: their
    user-role messages are the parent agent's prompts."""
    if not path:
        return None
    out = {"user": [], "tools": [], "wrote": []}
    if not read_transcript(path, out, subagent=False):
        return None
    sub = os.path.join(os.path.dirname(path), os.path.basename(path)[:-len(".jsonl")], "subagents")
    if path.endswith(".jsonl") and os.path.isdir(sub):
        for n in sorted(os.listdir(sub)):
            if n.endswith(".jsonl"):
                read_transcript(os.path.join(sub, n), out, subagent=True)
    return {**out, "user": "\n".join(out["user"])}


def read_transcript(path, out, subagent):
    calls, wrote = {}, []
    out["wrote"].append(wrote)
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                m = d.get("message") or {}
                c = m.get("content")
                if m.get("role") == "assistant" and isinstance(c, list):
                    for b in c:
                        if b.get("type") == "tool_use":
                            inp = b.get("input") or {}
                            raw = json.dumps(inp)
                            calls[b.get("id")] = (b.get("name", ""), inp, bool(WHY_CALL.search(raw) or ".why/" in raw))
                            wrote.append(searchable(authored(inp)))
                if m.get("role") != "user" or d.get("isMeta"):
                    continue
                for b in ([{"type": "text", "text": c}] if isinstance(c, str) else c or []):
                    text = b.get("text", "") if b.get("type") == "text" else ""
                    if text:
                        if not (subagent or d.get("isSidechain") or injected(text)
                                or text.lstrip().startswith(MACHINE_TEXT)):
                            out["user"].append(text)
                    elif b.get("type") == "tool_result":
                        name, inp, about_why = calls.get(b.get("tool_use_id"), ("", {}, False))
                        if about_why:
                            continue
                        res = WHY_RECORD.sub("", WHY_BLOCK.sub("", block_text(b.get("content"))))
                        cmd = inp.get("command") or inp.get("file_path") or inp.get("pattern") or ""
                        out["tools"].append({"tool": name, "cmd": " ".join(str(cmd).split())[:120],
                                             "text": searchable(res), "wrote": (wrote, len(wrote))})
    except OSError:
        return False
    return True


def user_quote_problem(quote, user_text):
    """Why `quote` can't be recorded as the user's requirement, or None. Each sentence of the quote must
    be in the matching one of consecutive user sentences (no joining the end of one sentence to the
    start of the next), without a negation just before it ("Don't use floats"), not from a question,
    and the quote must be long enough to keep its meaning: 3+ words, or a whole sentence."""
    parts = [norm(p) for p in SENTENCE.split(quote) if norm(p)]
    sents = [s for s in SENTENCE.split(user_text or "") if s.strip()]
    runs = [sents[i:i + len(parts)] for i in range(len(sents) - len(parts) + 1)
            if all(quoted_in(p, searchable(s)) for p, s in zip(parts, sents[i:i + len(parts)]))]
    if not parts or not runs:
        return ("is not in the user's messages in this session (keep sentence ends where the user put "
                "them, and any 'not'/'never' before the words)")
    stated = [r for r in runs if not any(s.rstrip().endswith("?")
              and not re.match(r"\s*(please|(can|could|would|will) you)\b", s, re.I) for s in r)]
    if not stated:
        return "is from a question the user asked, not something they asked for"
    whole = any(parts[0] in (norm(s), norm(re.sub(r"\([^)]*\)", " ", s))) for r in stated for s in r[:1])
    if len(parts) == 1 and len(parts[0].split()) < MIN_QUOTE_WORDS and not whole:
        return f"is too short to keep its meaning; quote at least {MIN_QUOTE_WORDS} words or the whole sentence"
    return None


def evidence_for(quote, sources):
    """(the tool call whose output contains `quote`, None), when the agent hadn't written those words
    itself before that call; else (None, why not)."""
    q = norm(quote)
    seen = False
    for t in sources["tools"]:
        if not quoted_in(q, t["text"]):
            continue
        seen = True
        wrote, k = t["wrote"]
        if not any(quoted_in(q, w) for w in wrote[:k]):
            return {"tool": t["tool"], "cmd": t["cmd"]}, None
    if seen:
        return None, ("appears only in output of text you wrote yourself (echo, a file you wrote); "
                      "quote output the code or a tool produced")
    return None, "is not in any command or test output in this session"


CODE_STOP = set("def return self if else elif for in not and or the none true false import from class with as is to "
                "of an it at by on be this that we my me up so do no".split())


def terms(text):
    """Distinctive lowercase terms of code or prose: identifiers split, plurals folded, stopwords dropped."""
    out = set()
    for w in re.findall(r"[A-Za-z]+|\d+", re.sub(r"([a-z])([A-Z])", r"\1 \2", text)):
        w = w.lower()
        if w in CODE_STOP or (len(w) < 2 and not w.isdigit()):
            continue
        out.add(w[:-1] if len(w) >= 3 and w.endswith("s") and not w.endswith("ss") else w)
    return out


def user_sentence(quote, user_raw):
    q = norm(quote)
    for sent in SENTENCE.split(user_raw or ""):
        if quoted_in(q, searchable(sent)):
            return sent
    return quote


SAMPLE_FILES = 2000


def term_counts(root, words):
    """(estimated document frequency of each of `words`, estimated non-blank lines) over the repo's
    text files. The question is only whether a term is on more than a few percent of lines, so an
    evenly spaced sample of at most SAMPLE_FILES files, scaled up, answers it at any repo size."""
    code, out = git(root, "ls-files", "-co", "--exclude-standard", "-z")
    files = [f for f in (out.split("\0") if code == 0 else []) if f and keep(f)]
    sample = files[::max(1, len(files) // SAMPLE_FILES)]
    words = set(words)
    df, total = dict.fromkeys(words, 0), 0
    for rel in sample:
        p = os.path.join(root, rel)
        try:
            if os.path.getsize(p) > MAX_BLOB or not is_text(root, rel):
                continue
            with open(p, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.strip():
                        total += 1
                        for t in terms(line) & words:
                            df[t] += 1
        except OSError:
            continue
    scale = len(files) / len(sample) if sample else 1
    return {w: round(n * scale) for w, n in df.items()}, round(total * scale)


def term_match(a, b):
    return a == b or (len(a) >= 4 and len(b) >= 4 and (a.startswith(b) or b.startswith(a)))


def about_code(quote, code, user_raw, df=None, total=0):
    """Is this line really what the user's sentence asked for? A shared word proves little when it is
    everywhere ("token" in a token-based API), so require a distinctive shared term (in few lines of the
    repo) or two shared terms, and no other user sentence that matches the line better. Otherwise the
    quote is the goal and the line is the agent's means (e.g. "two terminals" vs PRAGMA journal_mode=WAL)."""
    df = df or {}
    limit = max(3, 0.02 * total)
    here = terms(code)

    def score(sentence):
        said = terms(sentence)
        shared = {c for c in here if any(term_match(s, c) for s in said)}
        distinct = {t for t in shared if df.get(t, 0) <= limit}
        return shared, distinct, 2 * len(distinct) + len(shared - distinct)

    own = user_sentence(quote, user_raw)
    shared, distinct, mine = score(own)
    if not distinct and len(shared) < 2:
        return False
    for sent in SENTENCE.split(user_raw or ""):
        if len(sent.split()) >= 4 and sent.strip() != own.strip() and score(sent)[2] > mine:
            return False  # the line matches a different user sentence better: wrong quote for this code
    return True


def as_goal(entry):
    """A user quote that doesn't describe these lines: record a choice made for that user goal."""
    if entry.get("source") == "user":
        entry = dict(entry)
        entry.update({"source": "choice", "goal": entry.pop("quote")})
        entry["why"] = re.sub(r"^choice\s*:\s*", "", entry["why"], flags=re.I)
    return entry


def parse_reason(raw, sources, human, root=None):
    """Split a reason into (why, source, quote), checking quoted sources against the session.
    A user quote not in this session may cite a user requirement recorded in an earlier one."""
    r = raw.strip()
    m = DECISION.match(r)
    if m:  # a decision taken without (or before) changing code: what was asked, advised, left open
        return {**parse_reason(m.group(1), sources, human, root), "decision": True}
    if human:
        return {"why": check_reason(r), "source": "human"}
    kind, splits = quote_splits(r)
    if kind:
        problems = []
        for quote, rest in splits:  # shortest reading first; a longer one if the quote contains quotes
            out, problem = check_source(kind, quote, rest, sources, root)
            if not problem:
                return out
            problems.append(problem)
        sys.exit(problems[0] if problems else f"why: the {kind} quote has no closing quote mark.")
    m = CHOICE.match(r)
    if m:
        return {"why": check_reason(m.group(1)), "source": "choice"}
    if r.lower().startswith("no reason given:"):
        return {"why": check_reason(r), "source": "none"}
    return {"why": check_reason(r), "source": "choice"}


DECISION = re.compile(r"^decision\s*:\s*(.*)$", re.S | re.I)
SOURCE_HEAD = re.compile(r"""^(user|found)\s*:\s*(["'`\u201c\u2018])""", re.I)
SOURCE_LATE = re.compile(r"""^(user|found)\s*:\s*(?P<lead>[^"'`\u201c\u2018]{1,40}?)\s*(["'`\u201c\u2018])""", re.I)
CLOSERS = {'"': '"\u201d', "'": "'\u2019", "`": "`", "\u201c": '\u201d"', "\u2018": "\u2019'"}


def quote_splits(r):
    """(kind, [(quote, rest), ...]) for a sourced reason. The user's words may contain quote marks
    (add "<title>" --due ...), escaped or not, so each closing mark is a candidate end, shortest first.
    A short lead-in before the quote (user: task says 'Orders of 10 or more...' so ...) is kept in the
    reason; the quote is still checked word for word."""
    m = SOURCE_HEAD.match(r) or SOURCE_LATE.match(r)
    if not m:
        return None, []
    kind, opener, body = m.group(1).lower(), m.group(m.re.groups), r[m.end():]  # the quote mark is the last group
    lead = m.group("lead").strip() + " " if "lead" in m.groupdict() and m.group("lead") else ""
    out, i = [], 0
    while i < len(body):
        if body[i] == "\\" and i + 1 < len(body):
            i += 2
            continue
        if body[i] in CLOSERS[opener]:
            quote = re.sub(r"""\\(["'`])""", r"\1", body[:i]).strip()
            rest = re.sub(r"^\s*[-\u2013\u2014:,.;]?\s*", "", body[i + 1:]).strip()
            if quote:
                out.append((quote, (lead + rest).strip() if lead else rest))
        i += 1
    return kind, out


def check_source(kind, quote, rest, sources, root):
    """(reason entry, None) when the quote checks out, else (None, the error message)."""
    try:
        check_reason(f"{quote} {rest}", own=rest)
    except SystemExit as e:
        return None, str(e)
    if len(quote) < MIN_QUOTE:
        return None, f'why: quote "{quote}" is too short to check; quote a few words.'
    out = {"why": rest or quote, "source": kind, "quote": quote}
    if kind == "user":
        problem = user_quote_problem(quote, sources["user"]) if sources else "can't be checked (no session transcript)"
        prior = cited(quote, root) if problem else None
        if prior:
            return {**out, "via": entry_id(prior), "via_at": prior.get("at", "")}, None
        if problem:
            return None, (f'why: "{quote}" {problem}, nor in a user reason recorded earlier (`why log`). Quote the '
                          f"exact words, or record it as choice: <reason>.")
        return out, None
    if sources is None:
        return None, "why: can't check the found quote (no session transcript); record it as choice: <reason>."
    evidence, problem = evidence_for(quote, sources)
    if problem:
        return None, f'why: "{quote}" {problem}. Quote the exact words, or record it as choice: <reason>.'
    return {**out, "evidence": evidence}, None


def cited(quote, root):
    """The recorded reason whose verified user words contain `quote` (same meaning rules as a quote
    from this session), so a later session can rely on a requirement the user stated earlier."""
    for rel in all_why_files(root) if root else []:
        for e in load(root, rel):
            said = e.get("quote") if e.get("source") == "user" else e.get("goal")
            if said and not user_quote_problem(quote, said):
                return e
    return None


def today():
    """Local time to the second: several commits a day, and union merges don't keep the order."""
    return datetime.datetime.now().isoformat(timespec="seconds")


def find_pending(pid):
    root = repo_root(os.getcwd())
    candidates = [root] if root else []
    proj = os.environ.get("CLAUDE_PROJECT_DIR")
    if proj:
        candidates.append(repo_root(proj))
    for r in filter(None, candidates):
        for p in (os.path.join(pending_dir(r), pid + ".json"), os.path.join(pending_dir(r), "done", pid + ".json")):
            if os.path.exists(p):  # done/: already explained, and may be given more reasons in the same session
                return r, p
    return None, None


def resolve_lines(root, rel, spec, prefer=None):
    """Lines for a target spec: 'a-b' / 'a' (line numbers) or ':<text>' (the code containing text).
    Quoted code may differ in spacing or span a few lines (a statement written on one line); `::12`
    means line 12. When the text is on several lines, the one inside `prefer` (the lines this
    command's pending changes touched) wins."""
    lines = read_lines(os.path.join(root, rel)) or []
    if spec.startswith(":") and re.fullmatch(r"\d+(-\d+)?", spec[1:].strip()):
        spec = spec[1:].strip()  # `file::12` : a line number, not the text "12"
    if spec.startswith(":"):
        needle = spec[1:].strip()
        hits = code_hits(lines, needle)
        if not hits:
            sys.exit(f"why: no line in {rel} contains {needle!r} "
                     f'({rel}::"<code>" quotes code; {rel}:<n> is a line number)')
        if len(hits) > 1:
            inside = [h for h in hits if prefer and any(n in prefer for n in range(h[0], h[1] + 1))]
            if len(inside) != 1:
                alts = ", ".join(f"{rel}:{a}" if a == b else f"{rel}:{a}-{b}" for a, b in hits[:8])
                sys.exit(f"why: {needle!r} is on more than one line of {rel}; quote more specific text or use a line "
                         f"number: {alts}")
            hits = inside
        a, b = hits[0]
    else:
        x, _, y = spec.partition("-")
        a, b = int(x), int(y or x)
        if not any(l.strip() for l in lines[a - 1:b]):
            sys.exit(f'why: {rel}:{spec} is blank or past the end of the file; quote the code instead: {rel}::"<text>"')
    return lines, a, b


def code_hits(lines, needle):
    """[(a, b)] where `needle` occurs: in one line, else (spacing ignored) in the fewest consecutive
    lines that contain it, up to 6."""
    if not needle:
        return []
    hits = [(i, i) for i, l in enumerate(lines, 1) if needle in l]
    if hits:
        return hits
    want = " ".join(needle.split())
    flat = [" ".join(l.split()) for l in lines]
    for size in range(1, 7):
        found = [(i + 1, i + size) for i in range(len(flat) - size + 1)
                 if want in " ".join(x for x in flat[i:i + size] if x)
                 and (size == 1 or (want not in " ".join(flat[i + 1:i + size]) and want not in " ".join(flat[i:i + size - 1])))]
        if found:
            return found
    return []


AGENT_ENV = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "AI_AGENT", "CODEX_SANDBOX", "CURSOR_AGENT", "GEMINI_CLI")


def is_human():
    """A person typing at a terminal. Agents run commands without one, and most set an env var;
    a missing CLAUDECODE alone proves nothing (`env -u CLAUDECODE why add ...`, other agents)."""
    return sys.stdin.isatty() and sys.stdout.isatty() and not any(os.environ.get(v) for v in AGENT_ENV)


def agent_name():
    return "agent" if os.environ.get("CLAUDECODE") else f"agent:{os.environ.get('AI_AGENT') or 'unknown'}"


def cmd_add(pairs):
    if not pairs or len(pairs) % 2:
        sys.exit('why: usage: why add <target> "<reason>" [<target> "<reason>" ...]')
    human = is_human()
    stamp = {"at": today(), "by": (git(".", "config", "user.name")[1].strip() or "human") if human else agent_name()}
    targets = [pairs[i] for i in range(0, len(pairs), 2)]
    pendings = {t: find_pending(t) for t in targets if re.fullmatch(r"[0-9a-f]{6}", t)}
    here = repo_root(os.getcwd())
    rec_session = next((load_json(p).get("session") for _, p in pendings.values() if p), None)
    state = session_state(here, rec_session) if here else {}
    transcript = next((load_json(p).get("transcript") for _, p in pendings.values() if p), None) or state.get("transcript")
    sources = None if human else transcript_sources(transcript)
    user_raw = sources["user"] if sources else ""

    def settle(entry):
        if entry.get("source") != "user":
            return entry
        if CHOICE.match(entry.get("why", "")):
            return as_goal(entry)
        if entry.get("text"):
            df, total = term_counts(repo_root(os.getcwd()) or ".", terms(entry["text"]))
            if not about_code(entry["quote"], entry["text"], user_raw, df, total):
                return as_goal(entry)
        return entry
    touched = {}  # lines this command's pending changes cover, per file: they settle ambiguous code targets
    for _, p in pendings.values():
        for e in (load_json(p) or {}).get("entries", []) if p else []:
            if e.get("lines") and e.get("op") in ("update", "create", "rewrite"):
                touched.setdefault(e["file"], set()).update(range(e["lines"][0], e["lines"][1] + 1))
    writes, done = [], []  # resolve and validate everything first; write nothing if any target fails
    for target, raw in zip(targets, pairs[1::2]):
        reason = parse_reason(raw, sources, human, here)
        decision = reason.pop("decision", False)
        if target in pendings:
            root, p = pendings[target]
            if not p:
                sys.exit(f"why: no pending change {target}")
            rec = load_json(p) or {}
            for e in rec.get("entries", []):
                e = dict(e)
                rel = e.pop("file")
                by = {"by": f"subagent:{rec['agent_type'] or 'unknown'}"} if rec.get("agent") and not human else {}
                entry = settle({**e, **stamp, **by, **reason, "session": rec.get("session", "")})
                writes.append((root, rel, entry))
            kinds = sorted({w[2]["source"] + (" for user goal" if w[2].get("goal") else "") for w in writes[-len(rec.get("entries", [])):]} or {reason["source"]})
            again = " (another reason for this change)" if os.path.basename(os.path.dirname(p)) == "done" else ""
            done.append((p, f"why: recorded {target} ({', '.join(kinds)}){again}"))
            continue
        path, _, spec = target.partition(":")
        t = tracked(path)
        if not t:
            sys.exit(f"why: {path} is not a tracked file in a git repo")
        root, rel = t
        entry = {"op": "decision" if decision else "note", **stamp, **reason}
        if not human and state.get("session"):
            entry["session"] = state["session"]
        label = rel
        if spec:
            lines, a, b = resolve_lines(root, rel, spec, touched.get(rel))
            entry.update({"lines": [a, b], "text": "\n".join(lines[a - 1:b]), "ctx": context_of(lines, a, b)})
            label += f" {span_text(a, b)}"
        entry = settle(entry)
        writes.append((root, rel, entry))
        done.append((None, f"why: recorded {label} ({entry['source']}{' for user goal' if entry.get('goal') else ''})"))
    for root, rel, entry in writes:
        append(root, rel, entry)
    for p, msg in done:
        if p and os.path.basename(os.path.dirname(p)) != "done":
            dest = os.path.join(os.path.dirname(p), "done", os.path.basename(p))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            os.replace(p, dest)  # no longer pending, but `why add <id>` can still add another reason
        print(msg)


def cmd_show(path, rng=None, at=None):
    t = tracked(path)
    if not t:
        sys.exit(f"why: {path} is not a tracked file in a git repo")
    root, rel = t
    a = b = None
    if rng:
        x, _, y = rng.partition("-")
        a, b = int(x), int(y or x)
    entries = lines = None
    if at:  # reasons as they were at a revision: both files read from git
        code = show_at(root, at, rel)
        if code is None:
            sys.exit(f"why: {rel} does not exist at {at}")
        entries, lines = parse_jsonl(show_at(root, at, f".why/{rel}.jsonl")), code.split("\n")
    else:
        relink(root)
    items, omitted = reasons(root, rel, [(a, b)] if a is not None else None, entries, lines)
    print(render(rel, items, omitted) if items else f"why: no recorded reasons for {rel}{' at ' + at if at else ''}")


def entry_status(e, lines):
    """(status, where) of a stored entry against the file's current lines."""
    op = e.get("op")
    if op == "moved":
        return "moved", f"to {e.get('to')}"
    if op == "reverted":
        return "reverted", f"{e.get('reverted', '?')} in {e.get('commit', '?')}"
    if op == "commit-file":
        return "commit", f"file {e.get('change', 'changed')}"
    if op == "renamed-from":
        return "renamed", f"from {e.get('from')}"
    if op in FILE_OPS and "text" not in e:
        return "file", ""
    if lines is None:
        return "outdated", "file gone"
    hint = (e.get("lines") or [1])[0]
    if op == "delete":
        pos = locate_gap(lines, e.get("ctx"), hint)
        return ("deleted code", f"at L{pos}") if pos else ("outdated", "context gone")
    s_ = locate_entry(lines, e)
    if s_ is None:
        return "outdated", "lines changed"
    t = s_ + e.get("text", "").count("\n")
    return "current", (f"L{s_}-{t}" if t > s_ else f"L{s_}")


def first_line(text, width=70):
    line = next((l.strip() for l in (text or "").split("\n") if l.strip()), "")
    return line if len(line) <= width else line[:width - 3] + "..."


def when(e):
    return (e.get("at") or "?")[:16].replace("T", " ")


def cmd_log(target):
    path, _, spec = target.partition(":")
    t = tracked(path)
    if not t:
        sys.exit(f"why: {path} is not a tracked file in a git repo")
    root, rel = t
    relink(root)
    lines = read_lines(os.path.join(root, rel))
    window = None
    if spec:
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", spec)
        if m:  # history may be about lines that no longer exist, so no blank/end check here
            window = (int(m.group(1)), int(m.group(2) or m.group(1)))
        else:
            _, a, b = resolve_lines(root, rel, spec)
            window = (a, b)
    entries = sorted(load(root, rel), key=lambda e: e.get("at") or "")  # union merges don't keep time order
    later = {}  # id -> the entry that superseded it
    for e in entries:
        for old in e.get("supersedes", []):
            later[old] = e
    rows, counts = [], {}
    for e in entries:
        status, where = entry_status(e, lines)
        if window and status not in ("file", "reverted", "commit", "renamed"):
            orig = e.get("lines") or [0, 0]
            m = re.match(r"L(\d+)(?:-(\d+))?", where or "")
            cur = (int(m.group(1)), int(m.group(2) or m.group(1))) if m else None
            hit = lambda r: r and r[1] >= window[0] and r[0] <= window[1]
            if not (hit(orig) or hit(cur)):
                continue
        counts[status] = counts.get(status, 0) + 1
        src = source_label(e).replace("decision, ", "", 1)
        head = f"{when(e)} #{entry_id(e)} {(e.get('session') or '')[:6]:6} {status.upper() if status == 'outdated' else status}"
        head += f" {where}" if where else ""
        head += f" by {clean(e['by'])}" if e.get("by") else ""
        detail = []
        if e.get("moved_from"):
            detail.append(f"moved from {clean(e['moved_from'])}")
        if isinstance(e.get("evidence"), dict):
            detail.append(f"evidence: {clean(e['evidence'].get('tool', ''))} {clean(e['evidence'].get('cmd', ''))}")
        if e.get("via"):
            detail.append(f"cites the user requirement recorded in #{clean(e['via'])}")
        for old in e.get("supersedes", []):
            detail.append(f"supersedes #{clean(old)}")
        if entry_id(e) in later:
            detail.append(f"superseded by #{entry_id(later[entry_id(e)])}: {clean(later[entry_id(e)].get('why', ''))[:80]}")
        if e.get("reverted_in"):
            detail.append(f"reverted in {clean(e['reverted_in'])}")
        if status == "outdated" and e.get("text"):
            detail.append(f"was: {first_line(e['text'])}")
        if e.get("op") == "delete":
            detail.append(f"removed: {first_line(e.get('removed'))}")
        rows.append(f"{head} | {e.get('op')}{' ' + src if src else ''}: {clean(e.get('why', ''))}"
                    + "".join(f"\n      {d}" for d in detail))
    if not rows:
        print(f"why: no recorded reasons for {rel}{':' + spec if spec else ''}")
        return
    summary = ", ".join(f"{n} {k}" for k, n in sorted(counts.items()))
    print(f"{rel}{':' + spec if spec else ''}: {len(rows)} reasons recorded ({summary}), oldest first")
    print("\n".join(rows))


def cmd_deleted(query, d="."):
    """Removed code, removed files and reverted approaches across the repo, with their reasons."""
    root = repo_root(os.path.abspath(d))
    if not root:
        sys.exit("why: not inside a git repository")
    q = (query or "").lower()
    rows = []
    for rel in sorted(all_why_files(root)):
        for e in load(root, rel):
            if e.get("op") not in ("delete", "delete-file", "reverted") and not e.get("reverted_in"):
                continue
            hay = " ".join(str(e.get(k, "")) for k in ("removed", "text", "why", "quote", "goal")) + " " + rel
            if q and q not in hay.lower():
                continue
            if e.get("op") == "reverted":
                what = f"{rel}: commit {e.get('reverted', '?')} reverted in {e.get('commit', '?')}"
            elif e.get("reverted_in"):
                what = f"{rel} (reverted in {e['reverted_in']})"
            else:
                what = f"{rel} lines {e['lines'][0]}-{e['lines'][1]}" if e.get("op") == "delete" else f"{rel} (whole file)"
            src = source_label(e)
            row = f"{when(e)} {what}{' ' + src if src else ''}: {clean(e.get('why', ''))}"
            if e.get("removed") or (e.get("reverted_in") and e.get("text")):
                row += f"\n      {'removed' if e.get('removed') else 'code'}: {first_line(e.get('removed') or e['text'])}"
            rows.append(row)
    print("\n".join(rows) if rows else f"why: no deleted code{' matching ' + repr(query) if query else ''}")


def blame_lines(root, path, rev=None):
    """git blame of a file: one (commit, author, date, subject) per line; uncommitted lines get commit None."""
    args = ["blame", "--line-porcelain"] + ([rev] if rev else []) + ["--", path]
    code, out = git(root, *args)
    rows, cur, info = [], None, {}
    for line in out.splitlines() if code == 0 else []:
        if re.match(r"^[0-9a-f]{40} ", line):
            cur = line[:40]
            info.setdefault(cur, {})
        elif line.startswith("\t"):
            i = info[cur]
            rows.append((None if set(cur) == {"0"} else cur[:9], i.get("author", ""), i.get("author-time", ""),
                         i.get("summary", "")))
        elif cur and " " in line:
            k, v = line.split(" ", 1)
            if k in ("author", "author-time", "summary"):
                info[cur][k] = v
    return rows


def cmd_blame(target):
    """Each line's last commit next to the reasons that cover it, and the commit each reason came in."""
    path, _, spec = target.partition(":")
    t = tracked(path)
    if not t:
        sys.exit(f"why: {path} is not a tracked file in a git repo")
    root, rel = t
    relink(root)
    lines = read_lines(os.path.join(root, rel)) or []
    code_blame = blame_lines(root, rel)
    reason_commit = [c for c, *_ in blame_lines(root, f".why/{rel}.jsonl")] if os.path.exists(why_path(root, rel)) else []
    raw = open(why_path(root, rel), encoding="utf-8").read().split("\n") if reason_commit else []
    covering = {}  # line -> [(reason commit, entry)]
    for i, line in enumerate(raw):
        try:
            e = json.loads(line) if line.strip() else None
        except ValueError:
            e = None
        if not e:
            continue
        status, where = entry_status(e, lines)
        m = re.match(r"L(\d+)(?:-(\d+))?", where or "")
        if status in ("current", "deleted code") and m:
            for n in range(int(m.group(1)), int(m.group(2) or m.group(1)) + 1):
                covering.setdefault(n, []).append((reason_commit[i] if i < len(reason_commit) else None, e))
    a, b = 1, len(lines)
    if spec:
        x, _, y = spec.partition("-")
        a, b = int(x), int(y or x)
    shown = False
    for n in range(a, min(b, len(lines)) + 1):
        if not spec and n not in covering:
            continue
        c, author, t_, subject = code_blame[n - 1] if n - 1 < len(code_blame) else (None, "", "", "")
        date = datetime.datetime.fromtimestamp(int(t_)).date().isoformat() if t_.isdigit() else ""
        print(f"L{n:<4} {c or 'uncommitted':9} {clean(author)[:14]:14} {date:10} {clean(subject)[:40]:40} | {clean(lines[n - 1].strip())[:60]}")
        for rc, e in covering.get(n, []):
            src = source_label(e)
            print(f"        reason #{entry_id(e)} ({'in ' + rc if rc else 'not committed'}){' ' + src if src else ''}: {clean(e.get('why', ''))}")
        shown = True
    if not shown:
        print(f"why: no recorded reasons for {rel}{' lines ' + spec if spec else ''}")


def cmd_diff(spec):
    """Reasons added and reasons that stopped applying (outdated, removed) between two revisions;
    `<rev>` alone compares it with the working tree."""
    root = repo_root(os.getcwd())
    if not root:
        sys.exit("why: not inside a git repository")
    a, sep, b = spec.partition("..")
    a, b = a or "HEAD", (b or None) if sep else None
    for rev in filter(None, (a, b)):
        if git(root, "rev-parse", "-q", "--verify", rev + "^{commit}")[0] != 0:
            sys.exit(f"why: unknown revision {rev}")
    code, out = git(root, "diff", "--name-only", "--no-renames", "-z", a, *([b] if b else []))
    files = {n for n in out.split("\0") if n} if code == 0 else set()
    if not b:
        code, out = git(root, "ls-files", "--others", "--exclude-standard", "-z")
        files |= {n for n in out.split("\0") if n}
    rels = sorted({f[len(".why/"):-len(".jsonl")] if f.startswith(".why/") and f.endswith(".jsonl") else f
                   for f in files if keep(f) or f.startswith(".why/")})

    def at(rev, rel):
        if rev is None:
            return load(root, rel), read_lines(os.path.join(root, rel))
        code_text = show_at(root, rev, rel)
        return parse_jsonl(show_at(root, rev, f".why/{rel}.jsonl")), (code_text.split("\n") if code_text is not None else None)

    printed = False
    for rel in rels:
        (ea, la), (eb, lb) = at(a, rel), at(b, rel)
        if not ea and not eb:
            continue
        before = dict(reasons(root, rel, entries=ea, lines=la or [])[0]) if ea else {}
        after = dict(reasons(root, rel, entries=eb, lines=lb or [])[0]) if eb else {}
        added = [after[k] for k in after if k not in before]
        dropped = [before[k] for k in before if k not in after]
        if added or dropped:
            print(f"{rel}:")
            print("\n".join([f"  + {t}" for t in added] + [f"  - {t}  (no longer applies)" for t in dropped]))
            printed = True
    if not printed:
        print(f"why: no reason changes between {a} and {b or 'the working tree'}")


def cmd_fsck(fix=False, d="."):
    """Check .why: unreadable lines, exact duplicates, entries from a newer why, and reasons whose file
    is gone without a recorded deletion or rename. --fix drops unreadable and duplicate lines."""
    root = repo_root(os.path.abspath(d))
    if not root:
        sys.exit("why: not inside a git repository")
    relink(root)
    problems = 0
    for rel in sorted(all_why_files(root)):
        p = why_path(root, rel)
        with open(p, encoding="utf-8", errors="replace") as f:
            raw = f.read().split("\n")
        keep_lines, seen, bad, dup, newer = [], set(), [], [], 0
        for n, line in enumerate(raw, 1):
            t = line.strip()
            if not t:
                continue
            try:
                e = json.loads(t)
                if not isinstance(e, dict):
                    raise ValueError
            except ValueError:
                bad.append(n)
                continue
            if t in seen:
                dup.append(n)
                continue
            seen.add(t)
            newer += isinstance(e.get("v"), int) and e["v"] > SCHEMA_VERSION
            keep_lines.append(t)
        entries = [json.loads(t) for t in keep_lines]
        gone = not os.path.exists(os.path.join(root, rel)) and not any(
            e.get("op") in ("delete-file", "moved", "commit-file") and not e.get("text") for e in entries)
        notes = ([f"{len(bad)} unreadable line(s): {', '.join(map(str, bad[:10]))}"] if bad else []) + \
                ([f"{len(dup)} duplicate line(s)"] if dup else []) + \
                ([f"{newer} entries from a newer why (update why)"] if newer else []) + \
                (["file is gone, with no recorded deletion or rename (`git log --follow` may know where it went)"]
                 if gone else [])
        if notes:
            problems += 1
            print(f".why/{rel}.jsonl: " + "; ".join(notes))
        if fix and (bad or dup):
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("\n".join(keep_lines) + "\n")
            os.replace(tmp, p)
            print(f"  fixed: removed {len(bad) + len(dup)} line(s) (they remain in git history)")
    print("why: .why is consistent" if not problems else f"why: {problems} file(s) with problems"
          + ("" if fix else "; `why fsck --fix` removes unreadable and duplicate lines"))


def cmd_search(words, d="."):
    """Every recorded reason, current or past, whose reason, quote, goal or code contains all `words`
    (case-insensitive): the lookup agents otherwise do by grepping raw .why files."""
    root = repo_root(os.path.abspath(d))
    if not root:
        sys.exit("why: not inside a git repository")
    relink(root)
    qs = [w.lower() for arg in words for w in arg.split()]
    if not qs:
        sys.exit("why: usage: why search <words>")
    stems = [q[:len(q) - 3] if len(q) >= 7 else q for q in qs]  # "concurrency" finds "concurrent"
    rows = []
    for rel in sorted(all_why_files(root)):
        lines = read_lines(os.path.join(root, rel))
        for e in read_entries(root, rel)[0]:
            if e.get("op") in ("moved", "renamed-from"):
                continue
            hay = " ".join(str(e.get(k, "")) for k in ("why", "quote", "goal", "text", "removed", "commit")).lower()
            if not all(q in hay or q in rel.lower() for q in stems):
                continue
            status, where = entry_status(e, lines)
            order = {"current": 0, "file": 1, "deleted code": 2}.get(status, 3)
            src = source_label(e)
            code = first_line(e.get("text") or e.get("removed") or "", 50)
            rows.append((order, rel, f"{rel} {where or status} [{status}]{' ' + src if src else ''}: "
                                     f"{clean(e.get('why', ''))}" + (f"\n      code: {clean(code)}" if code else "")))
    rows.sort(key=lambda r: (r[0], r[1]))
    shown = rows[:40]
    print("\n".join(r[2] for r in shown) if shown else f"why: no recorded reason mentions {' '.join(words)!r}")
    if len(rows) > len(shown):
        print(f"... {len(rows) - len(shown)} more; add words to narrow the search")


def cmd_pending(d):
    root = repo_root(os.path.abspath(d))
    recs = pending_records(root) if root else []
    for pid, _, rec in recs:
        print(pid, rec.get("desc") or "; ".join(f"{e.get('op')} {e.get('file')}" for e in rec.get("entries", [])))
    if not recs:
        print("why: nothing pending")


def cmd_init(d):
    root = repo_root(os.path.abspath(d))
    if not root:
        sys.exit("why: not inside a git repository")
    os.makedirs(os.path.join(root, ".why"), exist_ok=True)
    with open(os.path.join(root, ".why", ".gitignore"), "w") as f:
        f.write(".pending/\n")
    ga = os.path.join(root, ".gitattributes")
    existing = open(ga).read() if os.path.exists(ga) else ""
    if ".why/** merge=union" not in existing:
        with open(ga, "a") as f:
            f.write(("" if existing.endswith("\n") or not existing else "\n") + ".why/** merge=union\n")
    # .claude/settings.json is committed: hooks call `why` from PATH, not this machine's path to it,
    # and do nothing where why isn't installed (a failing Stop hook would block every session).
    sp = os.path.join(root, ".claude", "settings.json")
    settings = load_json(sp) or {}
    hooks = settings.setdefault("hooks", {})
    for event, groups in hooks.items():  # drop hooks written by older versions (absolute paths)
        for g in groups:
            g["hooks"] = [h for h in g.get("hooks", []) if not OLD_HOOK.search(h.get("command", ""))
                          or h.get("command", "").startswith("why hook ")]
        hooks[event] = [g for g in groups if g.get("hooks")]
    for event, matcher, arg in (("SessionStart", None, "start"),
                                ("Stop", None, "stop"),
                                ("SubagentStop", None, "subagentstop"),
                                ("PostToolUse", "Read", "read"),
                                ("PostToolUse", "Edit|Write|MultiEdit", "edit"),
                                ("PostToolUse", "Bash", "bash")):
        command = f"why hook {arg} || true"
        groups = hooks.setdefault(event, [])
        if not any(h.get("command") == command for g in groups for h in g.get("hooks", [])):
            group = {"hooks": [{"type": "command", "command": command}]}
            if matcher:
                group["matcher"] = matcher
            groups.append(group)
    allow = settings.setdefault("permissions", {}).setdefault("allow", [])
    allow[:] = [r for r in allow if not re.fullmatch(r"Bash\(.*why\.py'? add:\*\)", r)]
    if "Bash(why add:*)" not in allow:
        allow.append("Bash(why add:*)")
    save_json(sp, settings)
    if not (load_json(seen_path(root)) or {}).get("head"):
        set_seen(root, head_sha(root))  # history before init is not replayed as commits without reasons
    print(f"why: installed in {root}")
    if not shutil.which("why"):
        print(f"why: `why` is not on PATH, so the hooks will do nothing; link it: ln -s {SCRIPT} ~/.local/bin/why")
    note = install_git_hook(root)
    if note:
        print(note)


OLD_HOOK = re.compile(r"why(\.py)?'? hook (start|stop|subagentstop|read|edit|bash)\b")
GIT_HOOK = ("#!/bin/sh\n# why: commit the reasons (.why/) of the files in this commit\n"
            "command -v why >/dev/null 2>&1 && why hook precommit\nexit 0\n")


def install_git_hook(root):
    """A pre-commit hook that stages .why/<file>.jsonl with each committed file: new .why files are
    untracked, so `git commit -a` would leave the reasons behind. An existing hook is not replaced."""
    code, out = git(root, "rev-parse", "--git-path", "hooks")
    if code != 0:
        return None
    hooks_dir = os.path.join(root, out.strip())
    p = os.path.join(hooks_dir, "pre-commit")
    if os.path.exists(p):
        with open(p, encoding="utf-8", errors="replace") as f:
            if "why hook precommit" in f.read():
                return None
        return (f"why: {p} already exists; add this line to it so commits include their reasons:\n"
                "  command -v why >/dev/null 2>&1 && why hook precommit")
    os.makedirs(hooks_dir, exist_ok=True)
    with open(p, "w") as f:
        f.write(GIT_HOOK)
    os.chmod(p, 0o755)
    return None


def hook_precommit():
    """git pre-commit: stage the reasons of the files being committed (deleted files included)."""
    root = repo_root(os.getcwd())
    if not root:
        return
    code, out = git(root, "diff", "--cached", "--name-only", "--no-renames", "-z")
    paths = [os.path.relpath(why_path(root, rel), root) for rel in out.split("\0") if rel and keep(rel)]
    paths = [p for p in paths if os.path.isfile(os.path.join(root, p))]
    if code == 0 and paths:
        git(root, "add", "--", *paths)


def log_error(where, exc):
    log = os.path.expanduser("~/.cache/why/errors.log")
    os.makedirs(os.path.dirname(log), exist_ok=True)
    with open(log, "a") as f:
        f.write(f"{datetime.datetime.now().isoformat()} {where} {exc!r}\n")


def prune_sessions(root, days=7):
    """Session state files of sessions idle for a week are dropped (they only hold what was shown)."""
    pd, cutoff = pending_dir(root), datetime.datetime.now().timestamp() - days * 86400
    for n in os.listdir(pd) if os.path.isdir(pd) else []:
        p = os.path.join(pd, n)
        if (n.startswith("session-") or n == "state.json") and os.path.getmtime(p) < cutoff:
            os.remove(p)
    done = os.path.join(pd, "done")
    for n in os.listdir(done) if os.path.isdir(done) else []:
        if os.path.getmtime(os.path.join(done, n)) < datetime.datetime.now().timestamp() - 86400:
            os.remove(os.path.join(done, n))


ADD_HELP = """why add <target> "<reason>" [<target> "<reason>" ...]

<target>: a pending id from a hook (e.g. 3f2a1c), <file> (the whole file), <file>::"<code>" (the line(s)
          containing that code; spacing may differ, a statement may span lines), or <file>:a-b (lines).
<reason>: one sentence, the problem or goal, starting with its source:
  user: "<the user's exact words>" <reason>      checked against this session (or a user reason recorded earlier)
  found: "<exact command/test output>" <reason>  checked against this session's tool output
  choice: <reason>                               your own judgment (unverified; the default)
  no reason given: <what was asked>
  decision: <what was asked; what you advised; what is open>   (a decision without a code change)
Quotes may contain quotes: escape them (\\") or not.
Example: why add 3f2a1c 'user: "Store money as integer cents" floats caused a 0.01 dispute'"""


def main(argv):
    if len(argv) < 2 or argv[1] in ("-h", "--help", "help"):
        print(__doc__)
        return
    cmd = argv[1]
    if cmd == "add" and any(a in ("-h", "--help") for a in argv[2:3]):
        print(ADD_HELP)
        return
    if cmd == "hook" and argv[2:3] == ["precommit"]:  # run by git: no JSON on stdin, never fail the commit
        try:
            hook_precommit()
        except Exception as exc:
            print(f"why: could not stage reasons: {exc!r}", file=sys.stderr)
        return
    if cmd == "hook":
        try:
            raw = sys.stdin.read()
            if os.environ.get("WHY_DEBUG"):  # log raw hook payloads, for verifying the hook API
                with open(os.environ["WHY_DEBUG"], "a") as f:
                    f.write(f"{argv[2]} {raw}\n")
            inp = json.loads(raw)
            fn = {"start": hook_start, "stop": hook_stop, "read": hook_read, "edit": hook_edit, "bash": hook_bash,
                  "subagentstop": lambda i: hook_stop(i, agent=i.get("agent_id") or "?")}[argv[2]]
            root = repo_root(inp.get("cwd") or os.getcwd())
            if root and os.path.isdir(os.path.join(root, ".why")):
                with locked(root):
                    fn(inp)
            else:
                fn(inp)
        except Exception as exc:  # a hook must never break the agent
            log_error(argv[2:], exc)
        return
    if cmd == "add":
        cmd_add(argv[2:])
    elif cmd == "show" and len(argv) >= 3:
        opts = dict(zip(argv[3::2], argv[4::2]))
        if len(argv) % 2 == 0 or set(opts) - {"--lines", "--at"}:
            sys.exit(__doc__)
        cmd_show(argv[2], opts.get("--lines"), opts.get("--at"))
    elif cmd == "log" and len(argv) == 3:
        cmd_log(argv[2])
    elif cmd == "blame" and len(argv) == 3:
        cmd_blame(argv[2])
    elif cmd == "diff" and len(argv) <= 3:
        cmd_diff(argv[2] if len(argv) == 3 else "HEAD")
    elif cmd == "deleted":
        cmd_deleted(argv[2] if len(argv) > 2 else "")
    elif cmd == "search" and len(argv) >= 3:
        cmd_search(argv[2:])
    elif cmd == "fsck":
        cmd_fsck("--fix" in argv[2:])
    elif cmd == "pending":
        cmd_pending(argv[2] if len(argv) > 2 else ".")
    elif cmd == "init":
        cmd_init(argv[2] if len(argv) > 2 else ".")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
