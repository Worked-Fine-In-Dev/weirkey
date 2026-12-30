# Multi-cloud infrastructure governance (AWS ACK, Azure ASO, GCP KCC, Crossplane)

**Who uses it:** Multi-cloud platform teams governing AWS, Azure, and GCP resources through Kubernetes cloud controllers under one policy and approval layer — including adopting existing CRDs without re-tagging them via `config.managed_labels`.

**What it prevents:** Issuing standing AWS IAM keys, Azure service principals, or GCP service account JSON files to developers or AI agents, or accidentally modifying resources outside the configured label and project boundaries.

```mermaid
flowchart TD
    CALLER("<b>Developer or AI agent</b><br/>Requests scoped cloud resource change<br/><i>No AWS, Azure, or GCP keys held</i>")

    subgraph Control["1. Unified multi-cloud control plane"]
        API("<b>Weirkey API + OPA</b><br/>Single Rego policy across<br/>AWS · Azure · GCP")
        HUMAN("<b>Human approver</b><br/>Slack / Web UI · SoD enforced")
        NORM("<b>Controller guardrails</b><br/>• Normalizes cloud IDs &amp; service accounts<br/>• Enforces allowlists<br/>• Modifies only CRDs matching managed_labels")
        API -->|require_approval| HUMAN --> NORM
        API -->|allow: non-prod| NORM
    end

    subgraph Controllers["2. Cloud controllers (in-cluster)"]
        direction LR
        AWS("<b>AWS ACK</b><br/>S3 · RDS · SQS · IAM-scoped")
        AZURE("<b>Azure ASO</b><br/>Storage · DB · Key Vault")
        GCP("<b>GCP KCC</b><br/>GCS · Cloud SQL · Pub/Sub")
        XP("<b>Crossplane</b><br/>Composite cloud claims")
    end

    DENY("<b>Blocked</b><br/>Unlisted account/ID or denied")
    EVIDENCE[("<b>Evidence log</b><br/>Unified cross-cloud audit trail")]

    CALLER --> API
    API -->|deny| DENY
    HUMAN -->|denied| DENY
    NORM -->|invalid target| DENY

    NORM --> AWS --> EVIDENCE
    NORM --> AZURE --> EVIDENCE
    NORM --> GCP --> EVIDENCE
    NORM --> XP --> EVIDENCE
    DENY --> EVIDENCE

    classDef entry fill:#eff6ff,stroke:#3b82f6,color:#1e3a8a
    classDef control fill:#f5f3ff,stroke:#8b5cf6,color:#4c1d95
    classDef approve fill:#fffbeb,stroke:#f59e0b,color:#78350f
    classDef execute fill:#ecfdf5,stroke:#10b981,color:#064e3b
    classDef deny fill:#fef2f2,stroke:#ef4444,color:#7f1d1d
    classDef audit fill:#f8fafc,stroke:#64748b,color:#0f172a

    class CALLER entry
    class API,NORM control
    class HUMAN approve
    class AWS,AZURE,GCP,XP execute
    class DENY deny
    class EVIDENCE audit
```

## Related guides

- [Cloud resources](../guides/cloud-controllers.md)
- [Choose connectors](../deploy/connectors.md)
- [Policy](../guides/policy.md)
