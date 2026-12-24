"""Mine real Claude Code transcripts of sessions that used why for friction and failure signals.
usage: harvest.py <project-dir-glob> [...]   (dirs under ~/.claude/projects)
Reports per group: why add attempts and failures by kind, injected context size, raw .why reads, Stop blocks."""
import collections
import glob
import json
import os
import re
import sys

ADD = re.compile(r"\bwhy(\.py)?\s+add\b")
KINDS = [("not in user", r"is not in the user's messages"), ("not in output", r"is not in any command or test output"),
         ("wrote itself", r"text you wrote yourself"), ("question", r"from a question"), ("too short", r"too short"),
         ("vague", r"too vague"), ("restated", r"don't restate"), ("no line", r"no line in"),
         ("ambiguous", r"matches lines"), ("blank/end", r"blank or past the end"), ("no pending", r"no pending change"),
         ("no transcript", r"can't check|can't be checked"), ("one line", r"as one line"), ("too long", r"keep it under"),
         ("untracked", r"is not a tracked file"), ("usage", r"usage:")]


def text_of(content):
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict))


def scan(path, s):
    calls = {}
    s["sessions"] += 1
    for line in open(path, encoding="utf-8", errors="replace"):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        a = d.get("attachment") if isinstance(d.get("attachment"), dict) else {}
        if a.get("type") == "hook_success":
            try:
                ctx = json.loads(a.get("stdout") or "{}").get("hookSpecificOutput", {}).get("additionalContext", "")
            except ValueError:
                ctx = ""
            if "<why file=" in ctx or ctx.startswith("why:") or "records why code was written" in ctx:
                s["injected_chars"] += len(ctx)
                s["injections"] += 1
                s["max_injection"] = max(s["max_injection"], len(ctx))
        if a.get("type") == "hook_blocking_error":  # one per block (the same text also appears as a message)
            s["stop_blocks"] += "no recorded reason yet" in line
            s["decision_asks"] += "without changing code. Record" in line
        m = d.get("message") or {}
        c = m.get("content")
        if m.get("role") == "assistant" and isinstance(c, list):
            for b in c:
                if b.get("type") == "tool_use":
                    raw = json.dumps(b.get("input", {}))
                    calls[b.get("id")] = raw
                    if ".why/" in raw and "why add" not in raw:
                        s["raw_why_reads"] += 1
                        s.setdefault("raw_examples", []).append(raw[:140])
        if m.get("role") == "user" and isinstance(c, list):
            for b in c:
                if b.get("type") != "tool_result" or not ADD.search(calls.get(b.get("tool_use_id"), "")):
                    continue
                out = text_of(b.get("content"))
                s["add_calls"] += 1
                neutral = ("why: recorded", "why: redacted", "why: nothing pending", "why: carried")
                bad = [l for l in out.splitlines() if l.startswith("why:") and not l.startswith(neutral)]
                if "why: recorded" in out and not bad:
                    s["add_ok"] += 1
                    continue
                kind = next((k for k, p in KINDS if re.search(p, out)), "other")
                s["fail:" + kind] += 1
                if kind == "other":
                    s.setdefault("other_examples", []).append(out.strip()[:160])


def main(globs):
    base = os.path.expanduser("~/.claude/projects/")
    for g in globs:
        s = collections.Counter()
        s["max_injection"] = 0
        for d in sorted(glob.glob(base + g)):
            for f in glob.glob(os.path.join(d, "*.jsonl")):
                scan(f, s)
        others = s.pop("other_examples", [])
        raws = s.pop("raw_examples", [])
        fails = {k[5:]: v for k, v in s.items() if k.startswith("fail:")}
        print(f"== {g}: {s['sessions']} sessions | why add calls {s['add_calls']}, ok {s['add_ok']}, failed "
              f"{sum(fails.values())} {dict(sorted(fails.items(), key=lambda x: -x[1]))}")
        print(f"   injected {s['injected_chars']} chars in {s['injections']} injections (max {s['max_injection']}), "
              f"raw .why reads {s['raw_why_reads']}, stop blocks {s['stop_blocks']}, decision asks {s['decision_asks']}")
        for o in others[:6]:
            print("   other:", o.replace("\n", " | "))
        if "-v" in sys.argv:
            for r in raws[:8]:
                print("   raw .why:", r)


if __name__ == "__main__":
    main([a for a in sys.argv[1:] if a != "-v"] or sys.exit(__doc__))
