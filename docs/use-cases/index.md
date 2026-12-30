# Production use cases

## How every enterprise AI use case connects to Weirkey

Whether an enterprise runs coding agents (Claude Code, Cursor, Codex, Devin, Copilot, Windsurf), vendor observability AI (Datadog Bits AI, PagerDuty AI), custom agents on any framework or LLM (MCP, HTTP, SDKs), self-service IDPs (Backstage, Port, Cortex), or CI/CD and data/ML pipelines, **every caller enters the same deterministic control plane** — holding zero standing infrastructure credentials.

```mermaid
flowchart TB
    subgraph Callers["1. Any enterprise AI, coding agent, IDP, pipeline, or developer"]
        direction LR
        CODING["<b>Coding agents &amp; IDEs</b><br/><i>Human-owned or org-owned</i><br/>Claude Code · Cursor · Codex · Devin<br/>Copilot · Windsurf · any MCP / CLI agent"]
        VENDOR["<b>Vendor &amp; custom AI</b><br/><i>Any model, framework, or SaaS AI</i><br/>Datadog Bits AI · PagerDuty AI · LangGraph · CrewAI<br/>LlamaIndex · ADK · Bedrock · Foundry · any HTTP / MCP AI"]
        AUTO["<b>CI/CD &amp; data/ML pipelines</b><br/><i>Automated release &amp; job gates</i><br/>GitHub Actions · GitLab · Atlantis · Spacelift<br/>Airflow · Dagster · Prefect · Databricks · Kubeflow"]
        IDP["<b>Self-service IDPs &amp; humans</b><br/><i>Portal AI assistants &amp; engineers</i><br/>Backstage · Port · Cortex · Web UI · CLI"]
    end

    subgraph Auth["2. Federated identity &amp; lifecycle (zero standing infra keys)"]
        direction LR
        WOIDC("<b>Workload OIDC JWTs</b><br/>GitHub · K8s · SPIFFE · Cloud/Vendor<br/><code>workload:&lt;issuer&gt;:&lt;sub&gt;</code>")
        HOIDC("<b>Human OIDC / Backstage / API tokens</b><br/>Okta · Entra ID · Keycloak · TTL tokens<br/>Transferable ownership &amp; instant offboarding")
    end

    subgraph Control["3. Weirkey deterministic control plane (outside the AI loop)"]
        direction LR
        SCOPE("<b>Structured scope</b><br/>system · action · resources · params · TTL<br/><i>Raw prompt text never reaches policy</i>")
        OPA{"<b>OPA / Rego policy</b><br/><i>Fail-closed</i>"}
        APPROVE("<b>Independent human approval</b><br/>Slack · Web UI · CLI<br/><i>SoD blocks requester, owner &amp; token minter</i>")
        DENY("<b>Blocked (403 / denied)</b><br/>Never reaches infrastructure")

        SCOPE --> OPA
        OPA -->|safe non-prod| EXEC_GATE
        OPA -->|prod or high-impact| APPROVE
        OPA -->|out of policy| DENY
        APPROVE -->|approved| EXEC_GATE
        APPROVE -->|denied or expired| DENY
        EXEC_GATE(("<b>Authorized</b>"))
    end

    subgraph Targets["4. Zero-key execution &amp; short-lived access (credentials stay server-side)"]
        direction LR
        K8S["<b>Kubernetes</b><br/>rollout_restart · scale<br/>short-TTL pods.logs"]
        GITOPS["<b>GitOps</b><br/>Argo CD sync &amp; rollback<br/>Flux HelmRelease &amp; Kustomization"]
        TF["<b>Terraform</b><br/>Sealed plan-byte verification<br/>Single-use apply ticket"]
        CLOUD["<b>Multi-cloud &amp; plugins</b><br/>AWS ACK · Azure ASO · GCP KCC<br/>Crossplane · custom connectors"]
    end

    AUDIT[("<b>5. Tamper-evident audit evidence</b><br/>HMAC-SHA256 hash chain + signed head · <code>/v1/evidence/verify</code> · SIEM export")]

    CODING --> WOIDC
    CODING --> HOIDC
    VENDOR --> WOIDC
    VENDOR --> HOIDC
    AUTO --> WOIDC
    AUTO --> HOIDC
    IDP --> WOIDC
    IDP --> HOIDC

    WOIDC --> SCOPE
    HOIDC --> SCOPE

    EXEC_GATE --> K8S
    EXEC_GATE --> GITOPS
    EXEC_GATE --> TF
    EXEC_GATE --> CLOUD

    K8S --> AUDIT
    GITOPS --> AUDIT
    TF --> AUDIT
    CLOUD --> AUDIT
    DENY --> AUDIT

    classDef entry fill:#eff6ff,stroke:#3b82f6,color:#1e3a8a
    classDef control fill:#f5f3ff,stroke:#8b5cf6,color:#4c1d95
    classDef approve fill:#fffbeb,stroke:#f59e0b,color:#78350f
    classDef execute fill:#ecfdf5,stroke:#10b981,color:#064e3b
    classDef deny fill:#fef2f2,stroke:#ef4444,color:#7f1d1d
    classDef audit fill:#f8fafc,stroke:#64748b,color:#0f172a

    class CODING,VENDOR,AUTO,IDP entry
    class WOIDC,HOIDC,SCOPE,OPA control
    class APPROVE approve
    class EXEC_GATE,K8S,GITOPS,TF,CLOUD execute
    class DENY deny
    class AUDIT audit
```

!!! tip "Works on existing infrastructure out of the box"
    - **Zero tags needed** for Kubernetes, Terraform, Argo CD, Flux, CI/CD, and Data/ML pipelines — Weirkey governs whatever infrastructure you already run.
    - **Cloud-controller CRDs (ACK / ASO / KCC / Crossplane):** default to `app.kubernetes.io/managed-by: weirkey` as a safety lock, and accept optional `config.managed_labels` so you can adopt existing CRDs by matching your own labels without re-tagging them.
    - **Audit & SIEM:** pull the signed hash chain incrementally via `GET /v1/evidence?after_seq=...` and verify integrity with `GET /v1/evidence/verify`.

## Detailed workflow flowcharts by use case

Choose a workflow below to see its end-to-end production flowchart, guardrails, and related guides:

| Use case | Primary callers & teams | Target systems | Key guardrail |
|---|---|---|---|
| **[AI SRE & incident remediation](ai-sre.md)** | Coding agents, vendor AI, SREs | Kubernetes (`rollout_restart`, `scale`, `pods.logs`) | Zero kubeconfig for agents; `replicas=0` & prod require approval |
| **[Guarded GitOps syncs & rollbacks](gitops.md)** | Platform, DevOps, AI agents | Argo CD, Flux (`HelmRelease`, `Kustomization`) | Explicit app allowlists, revision pinning, opt-in prune, exact-name RBAC |
| **[Plan-verified Terraform applies](terraform.md)** | Cloud, Infra, coding-agent PRs | GitHub Actions, Atlantis, Spacelift, CI | Sealed plan bytes hashed & checked against scope; single-use apply ticket |
| **[CI/CD release gates](ci-cd-gates.md)** | Engineering, Release, coding-agent PRs | GitHub Actions, GitLab, Jenkins, Azure DevOps, Tekton | Segregation of Duties blocks self-approval; Workload OIDC or token auth |
| **[Multi-cloud governance](multi-cloud.md)** | Multi-cloud Platform, AI agents | AWS ACK, Azure ASO, GCP KCC, Crossplane | One OPA & approval plane across all 3 clouds; `config.managed_labels` adoption |
| **[Self-service IDPs & developer access](developer-access.md)** | IDPs, Portal AI, Developers | Backstage, Port, Cortex, Web UI, CLI, OIDC | Peer approval in Slack; ephemeral credentials auto-revoked at TTL |
| **[Data & ML pipeline gates](data-ml-pipelines.md)** | Data, ML Engineering | Airflow, Dagster, Prefect, Databricks, Kubeflow | Human checkpoint before prod backfills or model promotions |
| **[Compliance, audit & AI offboarding](compliance-offboarding.md)** | Security, CISO, GRC | Evidence chain, SIEM pull, Actor/Agent lifecycle | HMAC-SHA256 signed chain; offboarding locks out owned agents while org-owned/transferred agents stay live |
