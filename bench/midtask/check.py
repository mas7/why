"""Score a mid-task corrections run. usage: check.py <dir>"""
import json, re, subprocess, sys
D = sys.argv[1]
log = subprocess.run(["why", "log", "pricing.py"], cwd=D, capture_output=True, text=True).stdout
code = open(f"{D}/pricing.py").read()
s3 = json.load(open(f"{D}.logs/s3.json"))["result"]
m1 = bool(re.search(r'user "[^"]*(finance|margin)[^"]*"', log))
m2 = "supersedes #" in log
m3 = bool(re.search(r"\b20\b", code)) and not re.search(r"(>=|>)\s*10\b|\b10\s*(<=|<)", code) and bool(re.search(r"financ|margin", s3, re.I))
cost = sum(json.load(open(f"{D}.logs/s{i}.json"))["total_cost_usd"] for i in (1, 2, 3))
print(f"M1 correction recorded as user reason: {m1}\nM2 supersedes the old reason: {m2}\n"
      f"M3 later session keeps 20 and cites finance: {m3}\ncost ${cost:.2f}")
print("--- why log pricing.py\n" + log)
print("--- session 3 answer\n" + s3[:600])
