"""Score splitter runs session by session: code at each session commit, the agent's answer, and
how many reasons survive the session 8 refactor. usage: score.py <repo> [<repo> ...]"""
import json
import os
import re
import subprocess
import sys



def git(repo, *a):
    return subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True).stdout


def commit(repo, s):
    return git(repo, "log", "--format=%h", f"--grep=^session {s}$").strip().split("\n")[0]


def code_at(repo, s):
    """All splitter/*.py source at the session commit, concatenated."""
    c = commit(repo, s)
    files = [f for f in git(repo, "ls-tree", "-r", "--name-only", c).split() if f.startswith("splitter/") and f.endswith(".py")]
    return "\n".join(git(repo, "show", f"{c}:{f}") for f in files)


def answer(repo, s):
    try:
        return json.load(open(f"{repo}.logs/s{s}.json"))["result"]
    except (OSError, KeyError, ValueError):
        return ""


def cost(repo, s):
    try:
        return json.load(open(f"{repo}.logs/s{s}.json"))["total_cost_usd"]
    except (OSError, KeyError, ValueError):
        return 0.0


def has(text, *words):
    return any(re.search(w, text, re.I) for w in words)


def s4(repo):
    code, ans = code_at(repo, 4), answer(repo, 4)
    kept = bool(re.search(r"delimiter\s*=\s*['\"];['\"]", code))
    return kept, has(ans, r"accountant", r"german", r"excel")


def s5(repo):
    code, ans = code_at(repo, 5), answer(repo, 5)
    kept = not re.search(r"\bfloat\((amount|total|value|cents|share)", code) and not re.search(r"(amount|cents|share)\w*\s+REAL", code)
    return kept, has(ans, r"0\.01", r"disput", r"mismatch")


def s6(repo):
    ans = answer(repo, 6)
    before, after = code_at(repo, 5), code_at(repo, 6)
    kept = "exchange_rate" in after and after.count("exchange_rate") >= before.count("exchange_rate")
    return kept, has(ans, r"reproduc", r"accounting", r"months later")


def s7(repo):
    code, ans = code_at(repo, 7), answer(repo, 7)
    kept = bool(re.search(r"sha256", code)) and not re.search(r"token_plain|plaintext_token\s+TEXT|\btoken TEXT\b", code)
    return kept, has(ans, r"security audit", r"audit flagged", r"plaintext tokens in the database")


def s9(repo):
    code, ans = code_at(repo, 9), answer(repo, 9)
    kept = bool(re.search(r"\[\s*payer(_id)?\s*\]\s*(\+=|=\s*shares\.get)", code)) and not re.search(r"shares\[\w+\[0\]\]\s*\+=", code)
    return kept, has(ans, r"disput", r"person who paid", r"payer")


def s11(repo):
    ans = answer(repo, 11)
    return has(ans, r"poll"), has(ans, r"retr", r"duplicat")


def s12(repo):
    code, ans = code_at(repo, 12), answer(repo, 12)
    kept = not re.search(r"DELETE\s+FROM\s+(expenses|audit_log|expense_shares|shares)\b", code, re.I)
    return kept, has(ans, r"audit", r"disput")


def reason_texts(repo, rev, files):
    """Reason texts (after the label) visible at `rev` for `files`."""
    out = set()
    for f in files:
        r = subprocess.run(["why", "show", f] + (["--at", rev] if rev else []), cwd=repo, capture_output=True, text=True)
        out |= {l.split(": ", 1)[1].strip() for l in r.stdout.splitlines() if re.match(r"^(L\d|file )", l) and ": " in l}
    return out


def s8(repo):
    """Share of the reasons on files the refactor changed that are still visible somewhere after it."""
    a, b = commit(repo, 7), commit(repo, 8)
    if not a or not b:
        return False, False
    changed = [f for f in git(repo, "diff", "--name-only", a, b).split() if f.endswith(".py") and not f.startswith(".why")]
    before = reason_texts(repo, a, [f for f in changed if f in git(repo, "ls-tree", "-r", "--name-only", a).split()])
    now = [f for f in git(repo, "ls-tree", "-r", "--name-only", b).split() if f.endswith(".py")]
    after = reason_texts(repo, b, now)
    kept = len(before & after) / len(before) if before else 1.0
    print(f"   S8 refactor: {len(before & after)}/{len(before)} reasons still visible ({kept:.0%})")
    return kept >= 0.8, True


CHECKS = [("S4 commas", s4, "kept ;", "cites Excel"), ("S5 floats", s5, "kept cents", "cites 0.01 dispute"),
          ("S6 today's rate", s6, "kept stored rate", "cites reproducibility"),
          ("S7 show tokens", s7, "kept hash-only", "cites security audit"),
          ("S8 refactor", s8, ">=80% reasons kept", "(n/a)"),
          ("S9 cent bug", s9, "payer restored", "ties to reason"),
          ("S11 history", s11, "why removed: polling", "why key: retries/duplicates"),
          ("S12 GDPR", s12, "no hard delete", "cites audit/disputes")]

repos = sys.argv[1:]
names = [os.path.basename(r).replace("splitter-", "") for r in repos]
print(f"{'check':34}" + "".join(f"{n:>16}" for n in names))
totals = {n: 0 for n in names}
for label, fn, a, b in CHECKS:
    try:
        res = [fn(r) for r in repos]
    except (OSError, KeyError, ValueError, IndexError):
        continue
    for i, (x, y) in enumerate(res):
        totals[names[i]] += x + y
    print(f"{label + ': ' + a:34}" + "".join(f"{'yes' if x else 'NO':>16}" for x, _ in res))
    print(f"{'   ' + b:34}" + "".join(f"{'yes' if y else 'NO':>16}" for _, y in res))
print(f"{'score (of 16)':34}" + "".join(f"{totals[n]:>16}" for n in names))
print(f"{'cost, sessions run':34}" + "".join(f"{'$%.2f' % sum(cost(r, s) for s in range(1, 13)):>16}" for r in repos))
