#!/bin/bash
# Splitter benchmark (see PLAN.md): run sessions <first>..<last> in a repo, one fresh `claude -p` each,
# committing after each session. usage: bench/splitter/run.sh <repo dir> <first> <last> [model]
B=$(cd "$(dirname "$0")" && pwd); D=$1; M=${4:-sonnet}; L="$D.logs"; mkdir -p "$L"
if [ ! -d "$D/.git" ]; then
  mkdir -p "$D" && cd "$D" && git init -q && git config user.name bench && git config user.email b@b \
    && git commit -q --allow-empty -m init && why init >/dev/null && git add -A && git commit -qm "why init"
fi
cd "$D" || exit 1
for s in $(seq "$2" "$3"); do
  : > ~/.cache/why/errors.log
  timeout 2700 claude -p "$(cat "$B/prompts/s$s.txt")" --model "$M" --max-turns 100 \
    --allowedTools Read Write Edit Bash --output-format json < /dev/null > "$L/s$s.json" 2> "$L/s$s.err"
  git add -A && git commit -q --allow-empty -m "session $s"
  python3 "$B/check.py" "$D" "$s"
done
