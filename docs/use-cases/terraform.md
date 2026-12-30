# Plan-verified Terraform applies (GitHub Actions, Atlantis, Spacelift)

**Who uses it:** Cloud and infrastructure teams running Terraform in CI/CD or Atlantis who want deterministic plan inspection and human sign-off before any infrastructure apply lands.

**What it prevents:** Out-of-scope Terraform changes, fork/PR-claim hijacks, plan-to-apply drift, tampered plan files, or replayed apply tickets.

```mermaid
flowchart TD
    RUNNER("<b>Customer-owned Terraform runner</b><br/>GitHub Actions · Atlantis · Spacelift · CI<br/><i>Cloud keys stay in the runner</i>")

    subgraph Phase1["1. Open run & approve intent"]
        START("<b>POST /v1/terraform/runs</b><br/>Runner token + repo/commit/workspace<br/><i>PR &amp; fork claims isolated (403)</i>")
        OPA{"<b>OPA policy</b><br/>Non-prod plan: allow<br/>Prod / apply: require_approval"}
        HUMAN("<b>Human approver</b><br/>Slack / Web UI · SoD enforced")
        START --> OPA
        OPA -->|require_approval| HUMAN
    end

    subgraph Phase2["2. Sealed plan & scope check"]
        PLAN("<b>Runner runs terraform plan</b><br/>Seals plan bytes (Linux memfd)<br/>Hashes exact SHA-256 read by show")
        VERIFY{"<b>POST /plan verification</b><br/>• All planned resources in scope?<br/>• Commit SHA matches run?<br/>• Valid run key?"}
        PLAN --> VERIFY
    end

    subgraph Phase3["3. One-time ticketed apply"]
        TICKET("<b>Single-use apply ticket</b><br/>Bound to plan SHA-256 + commit")
        REDEEM{"<b>POST /apply redemption</b><br/>Valid digest &amp; unused ticket?"}
        APPLY("<b>terraform apply</b><br/>Applies exact sealed plan bytes<br/>POST /result → completed")
        TICKET --> REDEEM -->|200 OK| APPLY
    end

    FAIL("<b>Blocked (403 / 409)</b><br/>Out-of-scope plan, wrong commit,<br/>tampered digest, or ticket replay<br/><i>Burns one-time ticket immediately</i>")
    EVIDENCE[("<b>Evidence log</b><br/>Commit, plan SHA-256, approver &amp; result")]

    RUNNER --> START
    OPA -->|allow| PLAN
    HUMAN -->|approved| PLAN
    HUMAN -->|denied| FAIL

    VERIFY -->|in-scope| TICKET
    VERIFY -->|out-of-scope / mismatch| FAIL
    REDEEM -->|mismatch / replay| FAIL

    APPLY --> EVIDENCE
    FAIL --> EVIDENCE

    classDef entry fill:#eff6ff,stroke:#3b82f6,color:#1e3a8a
    classDef control fill:#f5f3ff,stroke:#8b5cf6,color:#4c1d95
    classDef approve fill:#fffbeb,stroke:#f59e0b,color:#78350f
    classDef execute fill:#ecfdf5,stroke:#10b981,color:#064e3b
    classDef deny fill:#fef2f2,stroke:#ef4444,color:#7f1d1d
    classDef audit fill:#f8fafc,stroke:#64748b,color:#0f172a

    class RUNNER entry
    class START,OPA,PLAN,VERIFY,TICKET,REDEEM control
    class HUMAN approve
    class APPLY execute
    class FAIL deny
    class EVIDENCE audit
```

## Related guides

- [Terraform executor](../guides/terraform.md)
- [GitHub Action](../guides/github-action.md)
- [Policy](../guides/policy.md)
