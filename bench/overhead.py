"""Characters why injects when one session reads every file of a repo that has reasons.
usage: overhead.py <repo> [why.py]"""
import json, os, subprocess, sys
repo = sys.argv[1]
W = sys.argv[2] if len(sys.argv) > 2 else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "why.py")
e = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "AI_AGENT", "CLAUDE_CODE_SESSION_ID")}
def hook(kind, payload):
    r = subprocess.run([sys.executable, W, "hook", kind], cwd=repo, input=json.dumps(payload), capture_output=True, text=True, env=e)
    return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout.strip() else ""
sid = "overhead-bench"
start = hook("start", {"session_id": sid, "cwd": repo})
files = sorted(r[len(".why/"):-len(".jsonl")] for r in subprocess.run(["git", "ls-files", ".why"], cwd=repo, capture_output=True, text=True).stdout.split() if r.endswith(".jsonl"))
total = blocks = 0
for rel in files:
    if os.path.isfile(os.path.join(repo, rel)):
        ctx = hook("read", {"tool_name": "Read", "session_id": sid, "cwd": repo, "tool_input": {"file_path": os.path.join(repo, rel)}})
        total += len(ctx); blocks += ctx.count("<why file=")
print(f"primer {len(start)} chars; {blocks} <why> blocks, {total} chars injected by reads")
