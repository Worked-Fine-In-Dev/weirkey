# SOC 2 & change-control CI/CD release gates (`weirkey gate`)

**Who uses it:** Engineering and release teams enforcing formal production change approval across GitHub Actions, GitLab CI, Azure DevOps, Jenkins, CircleCI, Buildkite, Bitbucket, Harness, TeamCity, Tekton, or Argo Workflows — including pull requests opened by coding agents (Claude Code, Cursor, Codex, Devin).

**What it prevents:** Unreviewed production deploys, developers or agents approving their own pipelines, or missing audit trails during SOC 2 / ISO 27001 audits.

```mermaid
flowchart TD
    CI("<b>CI/CD pipeline (human or coding-agent PR)</b><br/>GitHub Actions · GitLab · Jenkins · Azure DevOps · Tekton<br/><i>Authenticates via Workload OIDC JWT or agent token</i>")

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

## Related guides

- [GitHub Action](../guides/github-action.md)
- [CLI](../guides/cli.md)
- [Slack approvals](../guides/slack.md)
