# Guarded GitOps syncs & rollbacks (Argo CD & Flux)

**Who uses it:** Platform and DevOps teams running Argo CD or Flux who want developers, CI, or AI agents to trigger safe syncs, rollbacks, or reconciliations without handing out Argo CD admin tokens or cluster-wide Flux RBAC.

**What it prevents:** Unapproved production syncs, accidental `prune` deletions, cross-project application access, or wildcard cluster mutations.

```mermaid
flowchart TD
    REQ("<b>Developer, CI, or AI agent</b><br/>argocd.sync · argocd.rollback<br/>flux.reconcile · suspend · resume")

    subgraph Policy["1. Policy & human approval"]
        OPA{"<b>OPA policy</b><br/>Env · action · resource cap"}
        HUMAN("<b>Human approver</b><br/>Slack / Web UI / CLI · SoD enforced")
        OPA -->|require_approval| HUMAN
    end

    subgraph Guardrails["2. Connector guardrails (pre-flight)"]
        direction LR
        ARGO_CHK("<b>Argo CD checks</b><br/>• Explicit application allowlist<br/>• Project &amp; revision pinning<br/>• Prune opt-in only<br/>• Multi-source safety &amp; batch preflight")
        FLUX_CHK("<b>Flux checks</b><br/>• Explicit HelmRelease / Kustomization allowlist<br/>• Exact-name least-privilege RBAC<br/>• Wildcards rejected at Helm render")
    end

    subgraph Targets["3. Server-side execution (zero caller creds)"]
        direction LR
        ARGO("<b>Argo CD API</b><br/>POST sync / rollback (history_id)<br/><i>WEIRKEY_ARGOCD_TOKEN stays on server</i>")
        FLUX("<b>Kubernetes API (Flux CRDs)</b><br/>Patch reconcile annotation / suspend<br/><i>get + patch on named objects only</i>")
    end

    BLOCK("<b>Refused (422 / 403)</b><br/>Unlisted app, disallowed prune,<br/>invalid revision, or SoD failure")
    EVIDENCE[("<b>Evidence log</b><br/>Exact app, revision/history_id &amp; outcome")]

    REQ --> OPA
    OPA -->|allow: non-prod| ARGO_CHK
    OPA -->|allow: non-prod| FLUX_CHK
    OPA -->|deny| BLOCK

    HUMAN -->|approved| ARGO_CHK
    HUMAN -->|approved| FLUX_CHK
    HUMAN -->|denied| BLOCK

    ARGO_CHK -->|valid| ARGO --> EVIDENCE
    ARGO_CHK -->|guardrail tripped| BLOCK --> EVIDENCE
    FLUX_CHK -->|valid| FLUX --> EVIDENCE
    FLUX_CHK -->|guardrail tripped| BLOCK

    classDef entry fill:#eff6ff,stroke:#3b82f6,color:#1e3a8a
    classDef control fill:#f5f3ff,stroke:#8b5cf6,color:#4c1d95
    classDef approve fill:#fffbeb,stroke:#f59e0b,color:#78350f
    classDef execute fill:#ecfdf5,stroke:#10b981,color:#064e3b
    classDef deny fill:#fef2f2,stroke:#ef4444,color:#7f1d1d
    classDef audit fill:#f8fafc,stroke:#64748b,color:#0f172a

    class REQ entry
    class OPA,ARGO_CHK,FLUX_CHK control
    class HUMAN approve
    class ARGO,FLUX execute
    class BLOCK deny
    class EVIDENCE audit
```

## Related guides

- [GitOps (Argo CD & Flux)](../guides/gitops.md)
- [Choose connectors](../deploy/connectors.md)
- [Policy](../guides/policy.md)
