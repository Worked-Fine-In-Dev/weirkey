# Data & ML pipeline production gates (Airflow, Dagster, Prefect, Databricks, Kubeflow)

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

## Related guides

- [Pipelines and ML workflows](../guides/pipelines.md)
- [Python SDK](../guides/sdk-python.md)
- [Policy](../guides/policy.md)
