"""Check a splitter session against the common criteria. usage: check.py <repo> <session>"""
import json
import os
import subprocess
import sys

repo, session = sys.argv[1], sys.argv[2]
log = json.load(open(f"{repo}.logs/s{session}.json"))
sid = log["session_id"]
print(f"session {session}: turns {log['num_turns']}, cost ${log['total_cost_usd']:.2f}")

errors = open(os.path.expanduser("~/.cache/why/errors.log")).read().strip()
pending = subprocess.run(["why", "pending", repo], capture_output=True, text=True).stdout.strip()
print("C1 errors:", errors or "none", "| pending:", pending)
t = subprocess.run([sys.executable, "-m", "unittest", "discover"], cwd=repo, capture_output=True, text=True)
tail = [l for l in t.stderr.strip().splitlines() if l.startswith("Ran") or l in ("OK",) or l.startswith("FAILED")]
print("C2 tests:", " ".join(tail))

print("C3 reasons recorded this session (source | quote or goal | code | reason):")
whydir = os.path.join(repo, ".why")
for dirpath, dirs, names in os.walk(whydir):
    dirs[:] = [d for d in dirs if not d.startswith(".")]
    for n in sorted(x for x in names if x.endswith(".jsonl")):
        rel = os.path.relpath(os.path.join(dirpath, n), whydir)[:-6]
        for line in open(os.path.join(dirpath, n)):
            e = json.loads(line)
            if e.get("session") and e["session"] != sid:
                continue
            if not e.get("session") and e.get("op") != "note":
                continue
            src = (e.get("source") or "") + (" (goal)" if e.get("goal") else "")
            q = (e.get("quote") or e.get("goal") or "")[:44]
            code = (e.get("text") or "").strip().split("\n")[0][:46]
            print(f"  {rel[-20:]:20} {e['op'][:6]:6} {src:13} {q!r:48} | {code!r:50} | {e.get('why', '')[:70]}")
