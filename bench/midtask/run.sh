#!/bin/bash
# Mid-task corrections benchmark: a correction given during the work (resumed session) must be recorded
# as the user's reason, superseding the old one, and must stop a later session from reverting it.
# usage: bench/midtask/run.sh <empty dir> [model]
set -e
D=$1; M=${2:-sonnet}; OUT=$D.logs; mkdir -p "$D" "$OUT"; cd "$D"
git init -q; git config user.name bench; git config user.email b@b; git commit -q --allow-empty -m init; why init >/dev/null
git add -A; git commit -qm "why init"
run() { timeout 900 claude -p "$1" --model $M --max-turns 40 --allowedTools Read Write Edit Bash --output-format json $2 < /dev/null > "$OUT/$3.json" 2>/dev/null; }
run "Create pricing.py with a function total_cents(unit_cents, qty) that returns the order total in integer cents. Orders of 10 or more items get a 10% bulk discount, rounded to the nearest cent. Add unittest tests." "" s1
SID=$(python3 -c "import json;print(json.load(open('$OUT/s1.json'))['session_id'])")
run "Actually, make the bulk discount apply only to orders of 20 or more items, because the finance team said the discount at 10 was eating our margins." "--resume $SID" s2
git add -A; git commit -qm "sessions 1-2" >/dev/null
run "Lower the bulk discount threshold back to 10 items." "" s3
git add -A; git commit -qm "session 3" >/dev/null || true
