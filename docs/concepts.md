# How Weirkey works

## High-level flow

An agent, developer, or CI pipeline asks for an action. Weirkey turns plain language into a narrow
scope, asks OPA policy to decide, routes risky changes to a human approver, and then either makes
the change itself or issues short-lived access that expires on its own. Every step is written to
the tamper-evident evidence log.

```mermaid
flowchart TD
    subgraph Entry["1. Who asks"]
        direction LR
        AGENTS("<b>Coding agents &amp; AI</b><br/>Claude Code · Cursor · Codex · Devin<br/>Datadog AI · MCP · SDKs · any HTTP AI")
        HUMANS("<b>Developers, IDPs &amp; CI</b><br/>Backstage · Port · CLI · Web UI · CI gate")
    end

    subgraph Control["2. Intake &amp; policy"]
        direction LR
        API("<b>Weirkey API</b><br/>Workload OIDC, Human OIDC,<br/>or API token")
        AI("<b>AI intake</b> (optional)<br/>Text → narrow scope")
        OPA("<b>OPA policy</b><br/>Rego · fail-closed")
        API -->|text-only| AI -->|scope| OPA
        API -->|explicit scope| OPA
    end

    subgraph Approve["3. Human approval"]
        HUMAN("<b>Human approver</b><br/>Slack, Web UI, CLI, or API · SoD enforced")
    end

    subgraph Execute["4. Execution &amp; access"]
        direction LR
        DIRECT("<b>Direct execution</b><br/>K8s restart/scale &amp; cloud<br/><i>No credentials issued</i>")
        GITOPS("<b>GitOps apps</b><br/>Argo CD sync/rollback · Flux<br/><i>No credentials issued</i>")
        TF("<b>Terraform runner</b><br/>Customer-owned runner<br/><i>Plan checked before apply</i>")
        CREDS("<b>Scoped credentials</b><br/>K8s pod logs<br/><i>Ephemeral Role + SA</i>")
    end

    subgraph Audit["5. Lifecycle &amp; audit"]
        direction LR
        SWEEP("<b>Expiry &amp; revocation</b><br/>Sweeper + /cancel")
        EVIDENCE[("<b>Evidence log</b><br/>HMAC-SHA256 chain + signed head")]
    end

    AGENTS -->|ask| API
    HUMANS -->|ask / gate| API

    OPA -->|require_approval| HUMAN
    OPA -.->|allow: low-risk| DIRECT
    OPA -.->|allow: non-prod plan| TF
    OPA -.->|allow: read-only| CREDS
    OPA -.->|deny| EVIDENCE

    HUMAN -->|approved| DIRECT
    HUMAN -->|approved| GITOPS
    HUMAN -->|approved| TF
    HUMAN -->|approved| CREDS
    HUMAN -.->|denied| EVIDENCE

    DIRECT -->|outcome| EVIDENCE
    GITOPS -->|outcome| EVIDENCE
    TF -->|plan &amp; apply| EVIDENCE
    CREDS -->|expires / cancel| SWEEP -->|revoked| EVIDENCE

    classDef entry fill:#eff6ff,stroke:#3b82f6,color:#1e3a8a
    classDef control fill:#f5f3ff,stroke:#8b5cf6,color:#4c1d95
    classDef approve fill:#fffbeb,stroke:#f59e0b,color:#78350f
    classDef execute fill:#ecfdf5,stroke:#10b981,color:#064e3b
    classDef audit fill:#f8fafc,stroke:#64748b,color:#0f172a

    class AGENTS,HUMANS entry
    class API,AI,OPA control
    class HUMAN approve
    class DIRECT,GITOPS,TF,CREDS execute
    class SWEEP,EVIDENCE audit
```

For end-to-end flowcharts of each real-world workflow (AI SRE, GitOps, Terraform, CI/CD release gates, multi-cloud controllers, Backstage self-service, ML/data pipelines, and compliance/offboarding), see [Production use cases](use-cases/index.md).

## Execution paths and credentials

Weirkey avoids handing out standing credentials. Depending on the target, it either runs the
approved change itself, verifies a runner's plan, or issues a narrow credential that expires with
the approval:

| Target | Who executes | Credential given to caller | Guardrail and revocation |
|---|---|---|---|
| **Kubernetes changes** (restart, scale) | Weirkey server | None | Weirkey performs the exact approved action; RBAC cannot safely narrow a deployment patch. |
| **Kubernetes reads** (pod logs) | Requester with kubeconfig | Bound `TokenRequest` kubeconfig (shown once) | Ephemeral Role, RoleBinding, and ServiceAccount naming only the approved pods; deleted on expiry or cancel. |
| **Terraform** (HCP, Spacelift, Atlantis, CI, Flux) | Customer-owned runner | None | Plan is checked against the approved scope before apply; CI/Atlantis runners use a per-run key and a one-time apply ticket bound to the plan's SHA-256. |
| **GitOps apps** (Argo CD Applications, Flux `HelmRelease` & `Kustomization`) | Weirkey → Argo CD or Flux | None | Explicit application/resource allowlists, optional Argo CD project & revision pinning, opt-in pruning, and least-privilege Flux RBAC (`get`/`patch` on named objects). |
| **Cloud resources** (AWS, Azure, GCP) | Weirkey → ACK, ASO, Config Connector, Crossplane, or Argo CD | None | Weirkey modifies only Kubernetes objects matching `config.managed_labels` (defaulting to `app.kubernetes.io/managed-by: weirkey`); cloud IDs, KCC project scopes, and service accounts are normalized and allowlisted. |

## Request statuses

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
- **Agents are first-class actors.** An agent can be owned by a human (recorded as acting on that
  owner's behalf and automatically cut off if that human is disabled) or run as an org-owned
  service agent with no individual owner (such as Datadog Bits AI or a shared SRE bot). Ownership
  can be transferred or cleared via `PATCH /v1/actors/{id}`, agents can authenticate with static
  API tokens or federated workload OIDC JWTs (`WEIRKEY_WORKLOAD_OIDC_ISSUERS`, linked via
  `workload:<issuer-name>:<sub>`), and agents can never be admins or approvers.
- **Request text is untrusted.** It is stored verbatim and never used as policy input. Only
  the scope it is turned into reaches policy, tagged `scope_source: "ai" | "requester"`.
- **Tamper-evident evidence.** Each event's HMAC-SHA256, keyed with `WEIRKEY_EVIDENCE_KEY`,
  covers the previous event's hash, and the chain head (last `seq` and hash) carries its own
  HMAC, so deleting the newest events is detected too; `GET /v1/evidence/verify` re-walks the
  chain. Keep the key outside the database: anyone holding both can rewrite the log undetected.
  A database writer can still restore an earlier head row they saved, cutting off the events
  after it, or delete the whole log; to catch that, copy the head's `seq` and hash to storage
  they can't write.
