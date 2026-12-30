# Security governance, tamper-evident audit & AI offboarding (CISO / compliance)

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

    subgraph Offboard["B. Employee offboarding → instant AI agent cutoff (or safe handoff)"]
        direction TB
        HR("<b>Employee leaves or changes role</b><br/>Admin disables human via PATCH /v1/actors/{human}<br/>(or transfers shared agents first with --owner / --clear-owner)")
        LOCK("<b>Immediate server-side enforcement</b><br/>• Human tokens &amp; OIDC rejected (401)<br/>• Human-owned AI agents immediately locked out (401)<br/>• Org-owned &amp; transferred service agents keep running safely")
        AUDIT2[("<b>Offboarding &amp; transfers recorded</b><br/>Written to HMAC evidence chain")]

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

## Related guides

- [Security model](../security.md)
- [Configuration reference](../reference/configuration.md)
- [API reference](../reference/api.md)
