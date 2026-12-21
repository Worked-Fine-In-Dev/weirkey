# How Weirkey works

## How a request flows

```
ask (text) ──► scope ──► policy decision ──► approval (if required) ──► approved ──► executed / credentials ──► revoked
   │             │              │                     │                     │             │              │
   └─────────────┴──────────────┴─────────────── evidence log (hash-chained) ┴─────────────┴──────────────┘
```

| Status             | Meaning                                                      |
|--------------------|--------------------------------------------------------------|
| `submitted`        | Text received, no scope yet (AI intake could not scope it)   |
| `scoped`           | Precise scope set: system, action, resources, duration       |
| `pending_approval` | Policy says a human must approve                             |
| `approved`         | Granted until `expires_at`                                   |
| `denied`           | Policy or approver said no                                   |
| `expired`          | Approval window elapsed                                      |
| `cancelled`        | Withdrawn by requester or admin                              |
| `executing`        | Weirkey is making the change, or credentials are live until `expires_at` |
| `completed`        | Change made, or the access window ended and credentials were revoked |
| `failed`           | The target system refused the change or the credentials      |

## Guardrails

What these protect against, and what they don't: [Security model](security.md).

- **AI proposes, policy decides.** AI proposals and policy decisions are stored in separate
  tables and separate evidence events.
- **Segregation of duties.** Only humans an admin made approvers (`is_approver`) or admins can
  approve. The requester, the human an agent acts for, and an agent's owner cannot approve.
  Nor can anyone who created, issued or linked the request's credentials, directly or through an
  admin they set up, or an approver whose own credentials trace back to any of those people
  ([Identities](reference/configuration.md)). Agents cannot approve at all. The same holds
  when access is used: collecting credentials or running the change is refused with a token or
  sign-in issued or linked by an approver of the request or by anyone who controls the
  credential an approver approved with, directly or through an admin they set up.
- **Agents are first-class actors.** Every agent has a human owner and is recorded as acting
  on that owner's behalf.
- **Request text is untrusted.** It is stored verbatim and never used as policy input. Only
  the scope it is turned into reaches policy, tagged `scope_source: "ai" | "requester"`.
- **Tamper-evident evidence.** Each event's HMAC-SHA256, keyed with `WEIRKEY_EVIDENCE_KEY`,
  covers the previous event's hash, and the chain head (last `seq` and hash) carries its own
  HMAC, so deleting the newest events is detected too; `GET /v1/evidence/verify` re-walks the
  chain. Keep the key outside the database: anyone holding both can rewrite the log undetected.
  A database writer can still restore an earlier head row they saved, cutting off the events
  after it, or delete the whole log; to catch that, copy the head's `seq` and hash to storage
  they can't write.
