# Production use cases

Weirkey enforces the same core control loop across every infrastructure surface:
**ask → narrow scope → deterministic OPA policy → independent human approval → zero-key execution or short-lived access → tamper-evident evidence**.

Below are detailed flowcharts showing how platform, SRE, DevOps, data, and security teams run each use case in production.

---

## 1. AI SRE & on-call incident remediation (Kubernetes)

**Who uses it:** Platform and SRE teams running AI agents (MCP, LangGraph, CrewAI, LlamaIndex, OpenAI Agents, Google ADK, Bedrock, or Azure AI Foundry) to triage and remediate cluster incidents.

**What it prevents:** Giving AI agents standing `kubeconfig` credentials, allowing prompt-injected restarts in production, or letting an agent scale a deployment to zero without human confirmation.

```mermaid
flowchart TD
    subgraph Ask["1. Incident triage & request"]
        direction LR
        ALERT("<b>Incident alert</b><br/>High latency / crash loop")
        AGENT("<b>AI SRE agent</b><br/>MCP · LangGraph · CrewAI · SDK<br/><i>Holds Weirkey agent token only</i>")
        ALERT --> AGENT
    end

    subgraph Decide["2. Scope & OPA policy"]
        API("<b>Weirkey API</b><br/>Auth + owner-active check")
        INTAKE("<b>AI intake</b> (optional)<br/>Untrusted text → structured scope")
        OPA{"<b>OPA policy</b><br/>Rego · fail-closed"}
        API -->|plain text| INTAKE --> OPA
        API -->|explicit scope| OPA
    end

    subgraph Gate["3. Human override & SoD"]
        SLACK("<b>Slack / Web UI / CLI</b><br/>Independent on-call engineer")
        SOD{"<b>Segregation of Duties</b><br/>Not requester, not agent,<br/>not agent's human owner"}
        SLACK --> SOD
    end

    subgraph Run["4. Zero-key execution or ephemeral read"]
        direction LR
        EXEC("<b>Direct K8s execution</b><br/>rollout_restart · scale<br/><i>No credentials given to agent</i>")
        LOGS("<b>Ephemeral pods.logs</b><br/>Bound TokenRequest kubeconfig<br/><i>Named-pod Role + SA · shown once</i>")
        SWEEP("<b>Auto-expiry &amp; revocation</b><br/>Sweeper deletes Role/SA at TTL<br/>or immediately on /cancel")
        LOGS --> SWEEP
    end

    DENY("<b>Blocked</b><br/>Wildcard · invalid param ·<br/>OPA unreachable (503) · denied")
    EVIDENCE[("<b>Evidence log</b><br/>HMAC-SHA256 chain + signed head")]

    AGENT -->|POST /v1/requests| API

    OPA -->|"allow: non-prod scale 1..10<br/>or allowed read"| EXEC
    OPA -.->|"allow: scoped read"| LOGS
    OPA -->|"require_approval:<br/>prod or replicas=0"| SLACK
    OPA -->|"deny / error"| DENY

    SOD -->|"approved (403 if SoD fails)"| EXEC
    SOD -.->|"approved (read)"| LOGS
    SOD -->|"denied / expired"| DENY

    EXEC --> EVIDENCE
    SWEEP --> EVIDENCE
    DENY --> EVIDENCE

    classDef entry fill:#eff6ff,stroke:#3b82f6,color:#1e3a8a
    classDef control fill:#f5f3ff,stroke:#8b5cf6,color:#4c1d95
    classDef approve fill:#fffbeb,stroke:#f59e0b,color:#78350f
    classDef execute fill:#ecfdf5,stroke:#10b981,color:#064e3b
    classDef deny fill:#fef2f2,stroke:#ef4444,color:#7f1d1d
    classDef audit fill:#f8fafc,stroke:#64748b,color:#0f172a

    class ALERT,AGENT entry
    class API,INTAKE,OPA control
    class SLACK,SOD approve
    class EXEC,LOGS execute
    class DENY deny
    class SWEEP,EVIDENCE audit
```

See the [Kubernetes executor guide](guides/kubernetes.md), [MCP server guide](guides/mcp.md), and [Agent frameworks guide](guides/agents.md).

---

## 2. Guarded GitOps syncs & rollbacks (Argo CD & Flux)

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

See the [GitOps (Argo CD & Flux) guide](guides/gitops.md).

---

## 3. Plan-verified Terraform applies (GitHub Actions, Atlantis, Spacelift)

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

See the [Terraform executor guide](guides/terraform.md).

---

## 4. SOC 2 & change-control CI/CD release gates (`weirkey gate`)

**Who uses it:** Engineering and release teams enforcing formal production change approval across GitHub Actions, GitLab CI, Azure DevOps, Jenkins, CircleCI, Buildkite, Bitbucket, Harness, TeamCity, Tekton, or Argo Workflows.

**What it prevents:** Unreviewed production deploys, developers approving their own pipelines, or missing audit trails during SOC 2 / ISO 27001 audits.

```mermaid
flowchart TD
    CI("<b>CI/CD pipeline</b><br/>GitHub Actions · GitLab · Jenkins<br/>Azure DevOps · CircleCI · Buildkite · Tekton")

    subgraph GateStep["1. Pre-deploy gate"]
        GATE("<b>weirkey gate</b><br/>• Pauses pipeline &amp; polls decision<br/>• HTTPS-only (loopback bypasses proxy)<br/>• ::stop-commands:: guards job logs")
        OPA{"<b>OPA policy</b><br/>Env, action, resource list,<br/>duration bounds"}
        GATE --> OPA
    end

    subgraph Approval["2. Independent peer review"]
        NOTIFY("<b>Slack / Web UI notification</b><br/>Shows quoted params, target &amp; reason")
        SOD{"<b>Segregation of Duties</b><br/>Blocks requester, agent,<br/>&amp; pipeline owner"}
        NOTIFY --> SOD
    end

    subgraph Outcome["3. Release decision"]
        direction LR
        PASS("<b>Gate exits 0</b><br/>Deploy job proceeds<br/>(Helm, rollout, migration)")
        HALT("<b>Gate exits non-zero</b><br/>Deploy halted on deny,<br/>timeout, or cancel (SIGTERM)")
    end

    EVIDENCE[("<b>Evidence log</b><br/>Auditor-ready release approval record")]

    CI --> GATE
    OPA -->|allow: non-prod| PASS
    OPA -->|require_approval: prod| NOTIFY
    OPA -->|deny| HALT

    SOD -->|approved| PASS
    SOD -->|denied / expired| HALT

    PASS --> EVIDENCE
    HALT --> EVIDENCE

    classDef entry fill:#eff6ff,stroke:#3b82f6,color:#1e3a8a
    classDef control fill:#f5f3ff,stroke:#8b5cf6,color:#4c1d95
    classDef approve fill:#fffbeb,stroke:#f59e0b,color:#78350f
    classDef execute fill:#ecfdf5,stroke:#10b981,color:#064e3b
    classDef deny fill:#fef2f2,stroke:#ef4444,color:#7f1d1d
    classDef audit fill:#f8fafc,stroke:#64748b,color:#0f172a

    class CI entry
    class GATE,OPA control
    class NOTIFY,SOD approve
    class PASS execute
    class HALT deny
    class EVIDENCE audit
```

See the [GitHub Action guide](guides/github-action.md) and [CLI guide](guides/cli.md).

---

## 5. Multi-cloud infrastructure governance (AWS ACK, Azure ASO, GCP KCC, Crossplane)

**Who uses it:** Multi-cloud platform teams governing AWS, Azure, and GCP resources through Kubernetes cloud controllers under one policy and approval layer.

**What it prevents:** Issuing standing AWS IAM keys, Azure service principals, or GCP service account JSON files to developers or AI agents.

```mermaid
flowchart TD
    CALLER("<b>Developer or AI agent</b><br/>Requests scoped cloud resource change<br/><i>No AWS, Azure, or GCP keys held</i>")

    subgraph Control["1. Unified multi-cloud control plane"]
        API("<b>Weirkey API + OPA</b><br/>Single Rego policy across<br/>AWS · Azure · GCP")
        HUMAN("<b>Human approver</b><br/>Slack / Web UI · SoD enforced")
        NORM("<b>Controller guardrails</b><br/>• Normalizes cloud IDs &amp; service accounts<br/>• Enforces allowlists<br/>• Modifies only Weirkey-owned CRDs")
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

See the [Cloud resources guide](guides/cloud-controllers.md).

---

## 6. Self-service developer access (Backstage, Web UI & CLI)

**Who uses it:** Internal Developer Platform (IDP) teams letting engineers request temporary production debugging access (such as 15-minute pod logs) or scoped service actions without filing manual Jira/IT tickets.

**What it prevents:** Permanent standing production cluster access, self-approved break-glass sessions, or forgotten credentials that never expire.

```mermaid
flowchart TD
    subgraph Auth["1. Enterprise identity sign-in"]
        direction LR
        IDP("<b>OIDC IdP</b><br/>Okta · Entra ID · Keycloak<br/><i>PKCE + asymmetric JWTs only</i>")
        UI("<b>Weirkey Web UI / CLI</b><br/>Bearer token · strict CSP · no cookies")
        BS("<b>Backstage plugin</b><br/>Ed25519-signed assertion<br/><i>Request-only; approvals outside Backstage</i>")
        IDP --> UI
        IDP --> BS
    end

    subgraph Review["2. Policy & peer approval"]
        OPA{"<b>OPA policy</b><br/>Checks env, resource &amp; TTL"}
        PEER("<b>Peer approver</b><br/>Slack or Web UI<br/><i>SoD blocks self-approval</i>")
        OPA -->|require_approval| PEER
    end

    subgraph Access["3. Time-boxed access & auto-cleanup"]
        direction LR
        CRED("<b>Scoped credential</b><br/>e.g. 15-min pods.logs kubeconfig<br/><i>Shown once · named pods only</i>")
        ACTION("<b>Or direct action</b><br/>e.g. deployment restart<br/><i>Zero credentials issued</i>")
        EXPIRE("<b>Automatic revocation</b><br/>Sweeper deletes K8s Role + SA<br/>at TTL expiry or /cancel")
        CRED --> EXPIRE
    end

    DENY("<b>Denied / canceled</b><br/>No access granted")
    EVIDENCE[("<b>Evidence log</b><br/>Who asked, who approved, when revoked")]

    UI --> OPA
    BS --> OPA
    OPA -->|allow| CRED
    OPA -->|deny| DENY
    PEER -->|approved| CRED
    PEER -->|approved| ACTION
    PEER -->|denied| DENY

    EXPIRE --> EVIDENCE
    ACTION --> EVIDENCE
    DENY --> EVIDENCE

    classDef entry fill:#eff6ff,stroke:#3b82f6,color:#1e3a8a
    classDef control fill:#f5f3ff,stroke:#8b5cf6,color:#4c1d95
    classDef approve fill:#fffbeb,stroke:#f59e0b,color:#78350f
    classDef execute fill:#ecfdf5,stroke:#10b981,color:#064e3b
    classDef deny fill:#fef2f2,stroke:#ef4444,color:#7f1d1d
    classDef audit fill:#f8fafc,stroke:#64748b,color:#0f172a

    class IDP,UI,BS entry
    class OPA control
    class PEER approve
    class CRED,ACTION execute
    class DENY deny
    class EXPIRE,EVIDENCE audit
```

See the [Backstage guide](guides/backstage.md), [OIDC sign-in guide](guides/oidc.md), and [Web UI guide](guides/web-ui.md).

---

## 7. Data & ML pipeline production gates (Airflow, Dagster, Prefect, Databricks, Kubeflow)

**Who uses it:** Data and ML engineering teams automating backfills, model promotions, feature-store updates, or production cluster jobs that need a human checkpoint before touching production data.

**What it prevents:** Runaway automated backfills, unapproved model promotions to production, or accidental table/cluster modifications.

```mermaid
flowchart TD
    PIPE("<b>Data / ML orchestrator</b><br/>Airflow · Dagster · Prefect<br/>Databricks · Kubeflow")

    subgraph Step["1. Gated pipeline step"]
        ASK("<b>Weirkey gate task</b><br/>Submits scoped request<br/>(action, target dataset/model, TTL)")
        OPA{"<b>OPA policy</b><br/>Staging auto-allow vs<br/>prod require_approval"}
        ASK --> OPA
    end

    subgraph Human["2. Data / ML owner review"]
        APPROVER("<b>Human reviewer</b><br/>Slack / Web UI · SoD enforced")
    end

    subgraph Resume["3. Safe continuation or halt"]
        direction LR
        GO("<b>Step resumes</b><br/>Model promotion / prod backfill<br/>runs under approved scope")
        STOP("<b>Step fails safely</b><br/>Denied, timed out, or canceled<br/><i>No prod data touched</i>")
    end

    EVIDENCE[("<b>Evidence log</b><br/>Model/data change lineage &amp; sign-off")]

    PIPE --> ASK
    OPA -->|allow: dev / staging| GO
    OPA -->|require_approval: prod| APPROVER
    OPA -->|deny| STOP

    APPROVER -->|approved| GO
    APPROVER -->|denied / expired| STOP

    GO --> EVIDENCE
    STOP --> EVIDENCE

    classDef entry fill:#eff6ff,stroke:#3b82f6,color:#1e3a8a
    classDef control fill:#f5f3ff,stroke:#8b5cf6,color:#4c1d95
    classDef approve fill:#fffbeb,stroke:#f59e0b,color:#78350f
    classDef execute fill:#ecfdf5,stroke:#10b981,color:#064e3b
    classDef deny fill:#fef2f2,stroke:#ef4444,color:#7f1d1d
    classDef audit fill:#f8fafc,stroke:#64748b,color:#0f172a

    class PIPE entry
    class ASK,OPA control
    class APPROVER approve
    class GO execute
    class STOP deny
    class EVIDENCE audit
```

See the [Pipelines and ML workflows guide](guides/pipelines.md).

---

## 8. Security governance, tamper-evident audit & AI offboarding (CISO / compliance)

**Who uses it:** Security, GRC, and audit teams enforcing continuous compliance (SOC 2, ISO 27001, HIPAA, PCI) and managing AI agent lifecycle when employees change roles or leave the company.

**What it prevents:** Undetected audit-log tampering or truncation, silent evidence-key misconfiguration, and orphaned "shadow AI" agents continuing to run after their human owner leaves.

```mermaid
flowchart TD
    subgraph Chain["A. Tamper-evident audit chain & SIEM export"]
        direction TB
        EVENTS("<b>Every lifecycle event</b><br/>request · policy · approval ·<br/>execution · revocation")
        HMAC("<b>HMAC-SHA256 hash chain</b><br/>Event hash linked to prev_hash +<br/>MAC-signed evidence_chain_head")
        BOOT("<b>Startup key check</b><br/>Refuses boot if WEIRKEY_EVIDENCE_KEY<br/>does not match chain head &amp; latest row")
        VERIFY{"<b>/v1/evidence/verify</b><br/>&amp; SIEM pull (?after_seq=...)"}
        VALID("<b>Verified audit trail</b><br/>valid: true, keyed: true")
        TAMPER("<b>Tamper / truncation alert</b><br/>valid: false at exact seq<br/>(edited row, deleted tail, bad MAC)")

        EVENTS --> HMAC --> BOOT --> VERIFY
        VERIFY -->|intact| VALID
        VERIFY -->|altered or truncated| TAMPER
    end

    subgraph Offboard["B. Employee offboarding → instant AI agent cutoff"]
        direction TB
        HR("<b>Employee leaves or changes role</b><br/>Admin runs PATCH /v1/actors/{human}<br/>disabled: true (or DELETE .../tokens)")
        LOCK("<b>Immediate server-side enforcement</b><br/>• Human tokens rejected (401)<br/>• All AI agents owned by human<br/>  immediately locked out (401)")
        AUDIT2[("<b>Offboarding recorded</b><br/>Written to HMAC evidence chain")]

        HR --> LOCK --> AUDIT2
    end

    classDef entry fill:#eff6ff,stroke:#3b82f6,color:#1e3a8a
    classDef control fill:#f5f3ff,stroke:#8b5cf6,color:#4c1d95
    classDef execute fill:#ecfdf5,stroke:#10b981,color:#064e3b
    classDef deny fill:#fef2f2,stroke:#ef4444,color:#7f1d1d
    classDef audit fill:#f8fafc,stroke:#64748b,color:#0f172a

    class EVENTS,HR entry
    class HMAC,BOOT,VERIFY control
    class VALID execute
    class TAMPER,LOCK deny
    class AUDIT2 audit
```

See the [Security model](security.md) and [Configuration reference](reference/configuration.md).
