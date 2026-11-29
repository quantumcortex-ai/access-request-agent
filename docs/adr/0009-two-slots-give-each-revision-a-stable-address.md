# 0009. Two slots give each revision a stable address

- Status: Accepted
- Date: 2026-11-28

## Context
ADR 0008 keeps a paused request with the revision that started it, and says its approval link uses that revision's
own address. Two things stand in the way.

- A revision's own address carries its name, which changes on every deploy. The sign-in in front of the app sends a
  person back to an address the app registration lists, and the registration has no owners, so neither the deploy
  nor the app can add one. A link to an unlisted address fails at sign-in.
- Container Apps' session affinity works only in single-revision mode, and the app runs several revisions so a
  canary can share traffic.

The release gate (ADR 0005) has the same need: it has to reach the new revision before any traffic does.

## Decision
- Two slots, `a` and `b`. Each is a Container Apps traffic label, which gives the revision holding it a fixed
  address: `<app>---a.<environment domain>` and `<app>---b.<environment domain>`. The registration lists those two
  and the app's own address, once, in Terraform.
- A revision knows its slot from its name. The deploy names a revision `<slot>-<commit>`, so
  `cap-agent-eus2--a-1a2b3c4` is in slot a. The server reads `CONTAINER_APP_REVISION` and builds its approval links on
  its slot's address. No setting changes per revision, and Terraform keeps ignoring the revision suffix.
- A deploy takes the slot the live revision doesn't hold. It asks the revision already in that slot how many
  approvals it still holds (`/api/pending`). With none, the new revision takes the label, and the old one is
  deactivated. With some, the deploy stops and says so. So at most two revisions run, as a canary needs.
- The gate runs against the slot address, before the new revision gets any traffic.
- A signed-in person answers for the owner. The directory's owners are people of the made-up company. Whoever is
  signed in answers on the owner's behalf, and the audit log records both the owner's ID and the person who answered.
- The sign-in's headers are the identity. The server takes the person from `X-MS-CLIENT-PRINCIPAL-NAME`, which
  the sign-in sets. In Azure, a request without it gets a 401. Run locally, with no sign-in in front, the person is
  "local".

## Consequences
- An approval link keeps working after the traffic moves, through a rollback and through scale to zero, for as long
  as the request's revision holds its slot.
- A third deploy waits while both slots hold approvals. At demonstration use that's rare, and approvals expire after
  72 hours (`APPROVAL_TTL_HOURS`).
- Any signed-in user of the tenant can answer any approval. The key in the link stops another site from posting an
  answer for them, but it isn't a permission. Real owners would need the directory to name real people, which the
  data rule rules out.
- The revision Terraform creates first has no slot. Its links fall back to the app's own address, which works only
  while it's the one revision. The first deploy replaces it.
- Task 7 tests that a header sent by the caller can't stand in for the sign-in's.
