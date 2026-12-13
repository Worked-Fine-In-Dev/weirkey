# AI intake

A request with `text` but no `scope` goes to the proposer, which picks one registered system
(or only `system_id`, if given) and proposes the narrowest action, resources, and duration.
The proposal is stored as an AI proposal with its own `ai.proposed` evidence event, then goes
through policy like any other scope. If the proposer can't produce a valid scope (unclear text,
unknown system, duration over the cap, model unreachable), the request stays `submitted`, an
`ai.unscoped` event records why, and someone can set the scope with `POST /v1/requests/{id}/scope`.

- **Built-in rules** (default): no LLM; understands restarts, scaling, and logs for a named
  deployment, e.g. "restart the payments deployment in staging" or "show me the logs of the
  payments pods in staging for 2 hours".
- **LLM**: set `WEIRKEY_LLM_URL` to any OpenAI-compatible `/v1` base URL. The prompt marks the
  request text as untrusted, and replies are validated against the system list and scope schema.
