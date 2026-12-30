# AI SRE & on-call incident remediation (Kubernetes)

**Who uses it:** Platform and SRE teams running coding agents (Claude Code, Cursor, Codex, Devin), vendor observability AI (Datadog Bits AI, PagerDuty AI), or custom agents on any framework/LLM (MCP, HTTP, SDKs, LangGraph, CrewAI, LlamaIndex, OpenAI Agents, Google ADK, Bedrock, Azure AI Foundry) to triage and remediate cluster incidents.

**What it prevents:** Giving AI agents standing `kubeconfig` credentials, allowing prompt-injected restarts in production, or letting an agent scale a deployment to zero without human confirmation.

```mermaid
flowchart TD
    subgraph Ask["1. Incident triage & request"]
        direction LR
        ALERT("<b>Incident alert</b><br/>High latency / crash loop")
        AGENT("<b>AI SRE or coding agent</b><br/>Datadog AI · Claude Code · Cursor · MCP · SDK<br/><i>Workload OIDC JWT or Weirkey token only</i>")
        ALERT --> AGENT
    end

    subgraph Decide["2. Scope & OPA policy"]
        API("<b>Weirkey API</b><br/>Auth (human-owned or org-owned agent)")
        INTAKE("<b>AI intake</b> (optional)<br/>Untrusted text → structured scope")
        OPA{"<b>OPA policy</b><br/>Rego · fail-closed"}
        API -->|plain text| INTAKE --> OPA
        API -->|explicit scope| OPA
    end

    subgraph Gate["3. Human override & SoD"]
        SLACK("<b>Slack / Web UI / CLI</b><br/>Independent on-call engineer")
        SOD{"<b>Segregation of Duties</b><br/>Not requester, not agent,<br/>not agent's owner (if human-owned)"}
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

## Related guides

- [Kubernetes executor](../guides/kubernetes.md)
- [MCP server](../guides/mcp.md)
- [Agent frameworks](../guides/agents.md)
- [AI intake](../guides/intake.md)
