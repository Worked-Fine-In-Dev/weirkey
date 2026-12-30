# Self-service IDPs & developer access (Backstage, Port, Web UI & CLI)

**Who uses it:** Internal Developer Platform (IDP) teams letting engineers — and AI assistants embedded inside their portal — request temporary production debugging access (such as 15-minute pod logs) or scoped service actions without filing manual Jira/IT tickets.

**What it prevents:** Permanent standing production cluster access, self-approved break-glass sessions, or forgotten credentials that never expire.

```mermaid
flowchart TD
    subgraph Auth["1. Enterprise identity & IDP entry"]
        direction LR
        IDP("<b>OIDC IdP</b><br/>Okta · Entra ID · Keycloak<br/><i>PKCE + asymmetric JWTs only</i>")
        UI("<b>Weirkey Web UI / CLI</b><br/>Bearer token · strict CSP · no cookies")
        BS("<b>Self-service IDP &amp; portal AI</b><br/>Backstage (Ed25519) · Port · Cortex<br/><i>Acts on_behalf_of engineer; approvals stay outside</i>")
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

## Related guides

- [Backstage](../guides/backstage.md)
- [OIDC sign-in](../guides/oidc.md)
- [Web UI](../guides/web-ui.md)
- [Slack approvals](../guides/slack.md)
