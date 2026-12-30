# Starter policy pack. Weirkey queries data.weirkey.decision with the request as input and expects
# {"outcome": "allow" | "require_approval" | "deny", "reasons": [...], "version": "..."}.
package weirkey

version := "starter-2"

scope := input.request.scope

action := scope.action

parts := split(action, ".")

verb := parts[count(parts) - 1]

# Fail closed: any environment label not known to be non-production is treated as production.
non_production_envs := {"dev", "development", "test", "testing", "qa", "sandbox", "staging", "stage", "local"}

prod if not lower(trim_space(input.system.env)) in non_production_envs

# The requester names the action, so its words prove nothing: only these exact actions, on a
# system of the kind whose connector defines them, count as reads. Everything else is a change.
# List any read action of your own connectors or connectorless system kinds here.
read_only_actions := {
	"kubernetes": {"kubernetes.pods.logs"},
	"terraform": {"terraform.plan"},
}

read_only if action in read_only_actions[input.system.kind]

# Non-read actions that may run without approval outside production, by system kind.
low_risk_actions := {"kubernetes": {"kubernetes.rollout_restart", "kubernetes.scale"}}

low_risk if action in low_risk_actions[input.system.kind]

# System kinds a built-in connector serves.
connector_kinds := {"kubernetes", "terraform", "argocd", "flux", "ack", "aso", "kcc", "crossplane"}

# Optional: tighten read-only access (such as kubernetes.pods.logs) in production.
# Default "allow"; set to "require_approval" or "deny" if prod logs may contain PII/secrets.
default prod_read_outcome := "allow"

# Optional: cap how many resources a single auto-allowed low-risk write (restart/scale)
# may target. 0 disables the cap (default allow); set a positive limit and choose
# max_auto_resources_outcome ("require_approval" or "deny") to enforce it.
default max_auto_resources := 0

default max_auto_resources_outcome := "require_approval"

# Replica bounds for auto-allowed kubernetes.scale outside production.
# Default min is 1 so scaling to 0 requires approval; set min_auto_replicas to 0 to allow it.
default min_auto_replicas := 1

default max_auto_replicas := 10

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

deny_reasons contains "production reads are denied by policy" if {
	prod
	read_only
	prod_read_outcome == "deny"
}

auto_allowable_write if {
	low_risk
	not prod
	action != "kubernetes.scale"
}

auto_allowable_write if {
	low_risk
	not prod
	action == "kubernetes.scale"
	scale_within_limit
}

exceeds_auto_resources if {
	auto_allowable_write
	max_auto_resources > 0
	count(scope.resources) > max_auto_resources
}

deny_reasons contains msg if {
	exceeds_auto_resources
	max_auto_resources_outcome == "deny"
	msg := sprintf("targeting more than %d resources is denied by policy", [max_auto_resources])
}

approval_reasons contains "production changes need human approval" if {
	prod
	not read_only
}

approval_reasons contains "production reads need human approval" if {
	prod
	read_only
	not prod_read_outcome in {"allow", "deny"}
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

scale_within_limit if {
	is_number(scope.params.replicas)
	round(scope.params.replicas) == scope.params.replicas
	scope.params.replicas >= min_auto_replicas
	scope.params.replicas <= max_auto_replicas
}

approval_reasons contains msg if {
	action == "kubernetes.scale"
	not scale_within_limit
	msg := sprintf("scaling outside %d..%d replicas needs human approval", [min_auto_replicas, max_auto_replicas])
}

approval_reasons contains msg if {
	exceeds_auto_resources
	max_auto_resources_outcome != "deny"
	msg := sprintf("targeting more than %d resources needs human approval", [max_auto_resources])
}

approval_reasons contains "unlisted write actions need human approval" if {
	not read_only
	not low_risk
}

approval_reasons contains "actions on systems no built-in connector serves need human approval" if {
	input.system
	not input.system.kind in connector_kinds
	not read_only
}

decision := {"outcome": "deny", "reasons": sort(deny_reasons), "version": version} if {
	count(deny_reasons) > 0
} else := {"outcome": "require_approval", "reasons": sort(approval_reasons), "version": version} if {
	count(approval_reasons) > 0
} else := {"outcome": "allow", "reasons": ["low-risk action within policy limits"], "version": version}
