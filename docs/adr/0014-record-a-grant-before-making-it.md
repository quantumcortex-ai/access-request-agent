# 0014. Record a grant before making it, and take back one whose outcome can't be recorded

- Status: Proposed
- Date: 2026-12-04

## Context
ADR 0001 sends every tool call through one gateway, which acts and then writes the audit row. The audit module's
own text said a failed write raises, "so a request never carries on without its record". That was true of the
request and false of the grant: `add_to_group` added the member first, so when the row couldn't be written the
call raised and the person stayed in the group, with nothing in the log to say how they got there. A test with a
read-only audit table shows it on the old code: one new member, no rows.

Deployed, a row goes to two places: the SQLite table and an append-only blob the agent can't change (ADR 0008). The
blob is the record that survives someone with the file, and it's a network call, so it's the write most likely to
fail. The tool server had the same order for an owner's answer: the approval was recorded, then the audit row.

Two ways to close it were considered.

- **One transaction.** Add the member and insert the row in one SQLite transaction. It closes the gap for the table
  and does nothing for the blob, which can't join a transaction. A real directory couldn't join one either.
- **Write ahead, then compensate.** Write an `intent` row to both places before the grant, the outcome after, and
  undo the grant if the outcome can't be written. It works for any sink and any directory, at the cost of a second
  row per grant and an undo path that can itself fail.

## Decision
We'll write ahead and compensate.

- Before `add_to_group` adds a member, the gateway writes a row with outcome `intent`, to the table and the sink.
  If that write fails, nobody is added and the call raises `AuditUnavailable`.
- After the grant it writes the call's outcome, as before. If that write fails, the gateway removes the member,
  tries to write an `undone` row, and raises `AuditUnavailable`.
- Only a grant gets an intent. A read, a refusal, or an add for someone already in the group changes nothing in the
  directory, so one row is enough, and a failed write still raises.
- An `intent` with no later row for the same call means the process stopped between the grant and its record, or
  the record and the undo both failed. `AuditLog.unresolved()` lists them for a person to check.
- `intent` and `undone` rows aren't tool calls. The eval leaves them out of its call counts, so earlier runs stay
  comparable.
- The tool server writes who answered an approval to the audit log before it records the approval. A failed write
  leaves no approval, and no approval means no grant.

## Consequences
- A grant can't stand without a record in every place rows go, unless the undo fails too. Then the intent row is
  what's left, in the blob if the blob took it.
- Each grant costs a second row: one more blob append on the deployed tool server. Not measured yet.
- Over MCP the arm sees a failed call, not an exception: the transport turns any server error into one. The run can
  go on to end as a hand-back. It can't end with the grant.
- Nothing reads `unresolved()` on a schedule yet. Until something does, a half-finished grant waits for someone to
  look.
- The undo deletes a membership, the first delete in this code. It's a method on the directory that only the
  gateway calls, and no tool reaches it.
- The audit table gains a column, `decision_us`, added to an existing table when the log opens. The triggers that
  refuse updates and deletes are untouched.
