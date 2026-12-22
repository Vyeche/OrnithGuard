# Changelog

## 0.2.1 (2026-12-22)

- README: all of today's test runs, including one that failed, and what differed between them.
- README and wiki: Ornith's full recommended settings (`top_k=20` was missing), and `presence_penalty` 0 for Strata, which
  otherwise adds a repetition penalty meant for a different model.
- README and wiki: the thinking limits need a server that reads `reasoning_budget_tokens`.
- README: 41% of Ornith's edits were refused by the agent in our runs, mostly over the edit format.
- Wiki: what the guard said, step by step, in three real runs.
- Messages people see now say "OrnithGuard" and "the model server". The notes sent to the model haven't changed.

## 0.2 (2026-12-22)

- Cuts a reply that keeps repeating one long block (257–3000 characters), and ends the run after three cut replies in
  a row.
- Counts a named error (`SomeError: message`) anywhere in a check's output as a failed check, including inside JSON.
- Counts an edit that was refused ("Blocked: … NOT applied") as a refusal, not as an edit.
- Counts running a script with `bun` or `deno` as a check.
- Ends the run after five tool results in a row were withheld by a security tool, since the model is working blind.

## 0.1 (2026-12-22)

- First version.
