# Production use cases

Weirkey enforces the same deterministic control loop across every infrastructure surface:
**ask → narrow scope → OPA policy → independent human approval → zero-key execution or short-lived access → tamper-evident evidence**.

Choose a workflow below to see its end-to-end production flowchart, guardrails, and related guides:

| Use case | Primary teams | Target systems | Key guardrail |
|---|---|---|---|
| **[AI SRE & incident remediation](ai-sre.md)** | Platform, SRE | Kubernetes (`rollout_restart`, `scale`, `pods.logs`) | Zero kubeconfig for agents; `replicas=0` & prod require approval |
| **[Guarded GitOps syncs & rollbacks](gitops.md)** | Platform, DevOps | Argo CD, Flux (`HelmRelease`, `Kustomization`) | Explicit app allowlists, revision pinning, opt-in prune, exact-name RBAC |
| **[Plan-verified Terraform applies](terraform.md)** | Cloud, Infra | GitHub Actions, Atlantis, Spacelift, CI | Sealed plan bytes hashed & checked against scope; single-use apply ticket |
| **[CI/CD release gates](ci-cd-gates.md)** | Engineering, Release | GitHub Actions, GitLab, Jenkins, Azure DevOps, Tekton | Segregation of Duties blocks self-approval; auditor-ready release log |
| **[Multi-cloud governance](multi-cloud.md)** | Multi-cloud Platform | AWS ACK, Azure ASO, GCP KCC, Crossplane | One OPA & approval plane across all 3 clouds; zero standing cloud keys |
| **[Self-service developer access](developer-access.md)** | IDP, Developers | Backstage, Web UI, CLI, OIDC (Okta/Entra/Keycloak) | Peer approval in Slack; ephemeral credentials auto-revoked at TTL |
| **[Data & ML pipeline gates](data-ml-pipelines.md)** | Data, ML Engineering | Airflow, Dagster, Prefect, Databricks, Kubeflow | Human checkpoint before prod backfills or model promotions |
| **[Compliance, audit & AI offboarding](compliance-offboarding.md)** | Security, CISO, GRC | Evidence chain, SIEM, Actor/Agent lifecycle | HMAC-SHA256 signed chain; disabling a human locks out owned AI agents |
