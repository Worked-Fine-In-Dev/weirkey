# Starter policy pack. Weirkey queries data.weirkey.decision with the request as input and expects
# {"outcome": "allow" | "require_approval" | "deny", "reasons": [...], "version": "..."}.
package weirkey

version := "starter-1"

scope := input.request.scope

action := scope.action

parts := split(action, ".")

verb := parts[count(parts) - 1]

# Fail closed: any environment label not known to be non-production is treated as production.
non_production_envs := {"dev", "development", "test", "testing", "qa", "sandbox", "staging", "stage", "local"}

prod if not lower(trim_space(input.system.env)) in non_production_envs

read_only_verbs := {"get", "list", "describe", "logs", "read", "plan"}

read_only if verb in read_only_verbs

# Non-read actions that may run without approval outside production.
low_risk_actions := {"kubernetes.rollout_restart", "kubernetes.scale"}

default max_duration_seconds := 28800

max_duration_seconds := 3600 if prod

deny_reasons contains "request has no target system" if not input.system

deny_reasons contains "wildcard resources are not allowed" if {
	some resource in scope.resources
	contains(resource, "*")
}

deny_reasons contains msg if {
	scope.duration_seconds > max_duration_seconds
	msg := sprintf("duration exceeds %d seconds for this environment", [max_duration_seconds])
}

approval_reasons contains "production changes need human approval" if {
	prod
	not read_only
}

approval_reasons contains "production Terraform runs need human approval" if {
	prod
	startswith(action, "terraform.")
}

approval_reasons contains "agents acting in production need human approval" if {
	prod
	input.requester.kind == "agent"
}

approval_reasons contains "IAM changes need human approval" if "iam" in parts

approval_reasons contains "deletes need human approval" if {
	some prefix in {"delete", "destroy"}
	startswith(verb, prefix)
}

max_auto_replicas := 10

scale_within_limit if {
	is_number(scope.params.replicas)
	scope.params.replicas <= max_auto_replicas
}

approval_reasons contains msg if {
	action == "kubernetes.scale"
	not scale_within_limit
	msg := sprintf("scaling above %d replicas needs human approval", [max_auto_replicas])
}

approval_reasons contains "unlisted write actions need human approval" if {
	not read_only
	not action in low_risk_actions
}

decision := {"outcome": "deny", "reasons": sort(deny_reasons), "version": version} if {
	count(deny_reasons) > 0
} else := {"outcome": "require_approval", "reasons": sort(approval_reasons), "version": version} if {
	count(approval_reasons) > 0
} else := {"outcome": "allow", "reasons": ["low-risk action within policy limits"], "version": version}
