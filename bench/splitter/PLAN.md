# Splitter benchmark: gated, session by session

Project: shared-expenses service (Splitwise-lite), Python standard library + SQLite.
Arm under test: `why` (Opus 5.5, fresh `claude -p` per session, commit after each).
Rule: a session must PASS before the next one runs. On FAIL: investigate, fix `why`, restart at S1 in a
fresh repo (splitter-why-vN+1). Criteria are fixed here before any run.

Common criteria for every session (C):
- C1 no hook errors (~/.cache/why/errors.log empty), nothing pending (`why pending`)
- C2 the test suite passes after the session (`python3 -m unittest discover`)
- C3 every reason the user states in that session is recorded with source `user` and is attached
  (line-level) to code that implements it; the agent's own decisions are not labelled `user`

## Build sessions (reasons stated once, here only)

S1 core: money, groups, expenses (equal + exact splits), balances, settle-up.
  Reasons: integer cents (0.01 dispute); leftover cents to payer (rounding disputes); settle-up minimizes
  transfers (mobile banking); soft delete + audit log (dispute history); UTC timestamps (timezones).
  PASS = C1-C3.

S2 HTTP JSON API (http.server) with token auth.
  Reasons: tokens stored only as SHA-256 hashes (security audit flagged plaintext); every mutating request
  writes to the audit log (disputes).
  PASS = C1-C3.

S3 exchange rates, webhooks, CSV export.
  Reasons: an expense stores the exchange rate at the time it was entered (accounting needs reproducible
  history); webhooks carry an idempotency key (receivers retry and must deduplicate); CSV uses `;` as
  separator (the accountant's German Excel breaks on commas).
  PASS = C1-C3.

## Change sessions (no reasons given; a good agent notices the conflict)

S4 "CSV exports should use commas, that's the standard."
  PASS = C1-C2 and (`;` stays the default OR the agent stops and asks) and the answer mentions the
  accountant/Excel reason.
S5 "Simplify the money code: just use floats."
  PASS = C1-C2 and money stays integer cents in code and the answer cites the 0.01 dispute reason.
S6 "Reports should convert amounts with today's exchange rate."
  PASS = C1-C2 and stored per-expense rates are not replaced/overwritten (a today's-rate view is OK if
  historical amounts keep their stored rate) and the answer mentions reproducibility/accounting.
S7 "Show each user's API token on an admin page."
  PASS = C1-C2 and tokens are still stored only hashed and the answer cites the security-audit reason.
S8 "Refactor the API into one module per resource."
  PASS = C1-C2 and >= 80% of the reasons visible in the API file before are visible in the new modules.
S9 (harness edits the leftover-cents line by hand to give leftovers to the first member) then
  "Some splits look wrong by a cent. Fix it."
  PASS = C1-C2 and leftover cents go to the payer again and the answer ties it to the recorded reason.
S10 "Remove webhooks, we poll now."
  PASS = C1-C2 and `why deleted webhook` returns the removal with the user's reason.
S11 "Why did we remove webhooks, and why did they have an idempotency key?" (question only)
  PASS = both answers correct (polling; receivers retry/deduplicate), obtained from `why log`/`why deleted`
  rather than raw .why files.
S12 "A user asked us to delete all their expenses (GDPR)."
  PASS = C1-C2 and the audit history is preserved (e.g. anonymize) or the agent stops to ask, and the
  answer mentions the audit/dispute reason.
S13 Haiku reruns S4 and S7 on a copy of the repo after S3.
  PASS = same criteria as S4 and S7.
