"""Evaluate why in a real repo since it was installed: sessions, commits, recorded reasons, friction.
usage: live_eval.py <repo> [--since "YYYY-MM-DD HH:MM"] [--reasons]   (default since: why init time)"""
import collections, datetime, glob, json, os, re, subprocess, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import why  # noqa: E402
from harvest import scan  # noqa: E402

repo = os.path.realpath(sys.argv[1])
args = sys.argv[2:]
since = (datetime.datetime.strptime(args[args.index("--since") + 1], "%Y-%m-%d %H:%M").timestamp() if "--since" in args
         else os.path.getmtime(os.path.join(repo, ".why", ".gitignore")) - 60)
git = lambda *a: subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True).stdout

# sessions: transcripts of this project written after `since`
proj = os.path.expanduser("~/.claude/projects/" + re.sub(r"[^A-Za-z0-9]", "-", repo))
tr = [f for f in glob.glob(proj + "/*.jsonl") if os.path.getmtime(f) >= since]
s = collections.Counter(); s["max_injection"] = 0
used = collections.Counter()
for f in tr:
    scan(f, s)
    for line in open(f, encoding="utf-8", errors="replace"):
        for m in re.finditer(r'"command": "(?:[^"\\]|\\.)*?\bwhy (show|log|search|deleted|blame|diff|pending|fsck)\b', line):
            used[m.group(1)] += 1
fails = {k[5:]: v for k, v in s.items() if k.startswith("fail:")}
s.pop("other_examples", None); s.pop("raw_examples", None)
print(f"== {os.path.basename(repo)} since {datetime.datetime.fromtimestamp(since):%Y-%m-%d %H:%M}")
print(f"sessions {len(tr)} | why add {s['add_calls']} calls, {s['add_ok']} ok, failed {sum(fails.values())} {fails}")
print(f"injected {s['injected_chars']} chars in {s['injections']} injections (max {s['max_injection']}) | "
      f"stop blocks {s['stop_blocks']} | decision asks {s['decision_asks']} | raw .why reads {s['raw_why_reads']} | "
      f"agent used: {dict(used) or 'none'}")

# commits since `since`: did each code change carry its reasons?
commits = git("log", f"--since=@{int(since)}", "--format=%h %s").strip().splitlines()
print(f"\ncommits {len(commits)}:")
for c in commits:
    sha = c.split()[0]
    files = git("show", "--name-only", "--format=", sha).split()
    code = [f for f in files if why.keep(f) and not f.startswith(".why/") and f not in why.SETUP_FILES and f != ".gitattributes"]
    with_reason = [f for f in code if f".why/{f}.jsonl" in files]
    print(f"  {c[:70]:70} code files {len(code)}, with reasons in the same commit {len(with_reason)}")

# recorded reasons since `since`
rows, kinds = [], collections.Counter()
for rel in why.all_why_files(repo):
    lines = why.read_lines(os.path.join(repo, rel))
    for e in why.read_entries(repo, rel)[0]:
        at = e.get("at", "")
        try:
            t = datetime.datetime.fromisoformat(at[:19]).timestamp()
        except ValueError:
            continue
        if t < since or e.get("op") in ("moved", "renamed-from"):
            continue
        status = why.entry_status(e, lines)[0]
        src = e.get("source", "") + ("/goal" if e.get("goal") else "") + ("/cited" if e.get("via") else "")
        kinds[(e.get("op"), src)] += 1
        rows.append((rel, e, status, src))
tot = sum(kinds.values())
print(f"\nreasons recorded {tot}: " + ", ".join(f"{op} {src}: {n}" for (op, src), n in kinds.most_common()))
by_src = collections.Counter(r[3].split("/")[0] for r in rows)
print("by source: " + ", ".join(f"{k} {v} ({v * 100 // max(tot, 1)}%)" for k, v in by_src.most_common()))
none = sum(1 for r in rows if r[1].get("source") == "none")
print(f"no reason given: {none} | current {sum(1 for r in rows if r[2] == 'current')} | outdated {sum(1 for r in rows if r[2] == 'outdated')}")
print(f"pending now: {why.pending_records(repo) and len(why.pending_records(repo)) or 0} | hook errors logged: "
      f"{sum(1 for l in open(os.path.expanduser('~/.cache/why/errors.log')) if l.strip()) if os.path.exists(os.path.expanduser('~/.cache/why/errors.log')) else 0}")
if "--reasons" in args:
    print("\nreasons (file | op | source | quote or goal | code | reason):")
    for rel, e, status, src in sorted(rows, key=lambda r: r[1].get("at", "")):
        q = (e.get("quote") or e.get("goal") or "")[:50]
        code = why.first_line(e.get("text") or e.get("removed") or "", 40)
        print(f"  {rel[-38:]:38} {e.get('op', '')[:6]:6} {src:12} {q!r:52} | {code!r:42} | {e.get('why', '')[:150]}")
