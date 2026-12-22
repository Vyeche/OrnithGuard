# Changelog

## Unreleased

- README: Ornith's recommended settings now include `top_k=20`, and the thinking limits say which servers they need.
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
