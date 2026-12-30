package weirkey_test

import data.weirkey

# The built-in system kind whose connector defines actions with this prefix.
system_kinds := {"kubernetes": "kubernetes", "terraform": "terraform", "argocd": "argocd", "flux": "flux", "aws": "ack", "azure": "aso", "gcp": "kcc", "crossplane": "crossplane"}

req(action, env, kind) := req_on(system_kinds[split(action, ".")[0]], action, env, kind)

req_on(system_kind, action, env, kind) := {
	"request": {"scope": {"action": action, "resources": ["deployment/payments"], "duration_seconds": 900}},
	"requester": {"kind": kind},
	"system": {"env": env, "kind": system_kind},
}

test_staging_restart_is_allowed if {
	weirkey.decision.outcome == "allow" with input as req("kubernetes.rollout_restart", "staging", "human")
}

test_prod_restart_needs_approval if {
	d := weirkey.decision with input as req("kubernetes.rollout_restart", "prod", "human")
	d.outcome == "require_approval"
	"production changes need human approval" in d.reasons
}

test_prod_label_is_case_insensitive if {
	weirkey.decision.outcome == "require_approval" with input as req("kubernetes.rollout_restart", " Production", "human")
}

test_prod_read_by_human_is_allowed if {
	weirkey.decision.outcome == "allow" with input as req("kubernetes.pods.logs", "prod", "human")
}

test_prod_read_by_agent_needs_approval if {
	weirkey.decision.outcome == "require_approval" with input as req("kubernetes.pods.logs", "prod", "agent")
}

test_delete_needs_approval_outside_prod if {
	d := weirkey.decision with input as req("kubernetes.namespace.delete", "staging", "human")
	"deletes need human approval" in d.reasons
}

test_iam_needs_approval if {
	d := weirkey.decision with input as req("aws.iam.attach_role_policy", "dev", "human")
	"IAM changes need human approval" in d.reasons
}

test_unlisted_write_needs_approval if {
	weirkey.decision.outcome == "require_approval" with input as req("terraform.apply", "dev", "human")
}

test_prod_terraform_plan_needs_approval if {
	d := weirkey.decision with input as req("terraform.plan", "prod", "human")
	d.outcome == "require_approval"
	"production Terraform runs need human approval" in d.reasons
}

test_wildcard_is_denied if {
	pin := json.patch(req("kubernetes.rollout_restart", "staging", "human"), [{"op": "replace", "path": "/request/scope/resources", "value": ["deployment/*"]}])
	weirkey.decision.outcome == "deny" with input as pin
}

test_long_prod_duration_is_denied if {
	pin := json.patch(req("kubernetes.pods.logs", "prod", "human"), [{"op": "replace", "path": "/request/scope/duration_seconds", "value": 7200}])
	weirkey.decision.outcome == "deny" with input as pin
}

test_missing_system_is_denied if {
	pin := json.remove(req("kubernetes.pods.logs", "dev", "human"), ["system"])
	weirkey.decision.outcome == "deny" with input as pin
}

scale(replicas) := {
	"request": {"scope": {"action": "kubernetes.scale", "resources": ["deployment/payments"], "duration_seconds": 900, "params": {"replicas": replicas}}},
	"requester": {"kind": "human"},
	"system": {"env": "staging", "kind": "kubernetes"},
}

test_small_scale_is_allowed if {
	weirkey.decision.outcome == "allow" with input as scale(1)
	weirkey.decision.outcome == "allow" with input as scale(10)
}

test_scale_to_zero_needs_approval_by_default if {
	d := weirkey.decision with input as scale(0)
	d.outcome == "require_approval"
	"scaling outside 1..10 replicas needs human approval" in d.reasons
}

test_scale_to_zero_can_be_allowed_when_configured if {
	weirkey.decision.outcome == "allow" with input as scale(0) with weirkey.min_auto_replicas as 0
}

test_large_scale_needs_approval if {
	d := weirkey.decision with input as scale(11)
	"scaling outside 1..10 replicas needs human approval" in d.reasons
}

test_scale_without_replica_count_needs_approval if {
	d := weirkey.decision with input as req("kubernetes.scale", "staging", "human")
	d.outcome == "require_approval"
}

test_unknown_env_labels_count_as_production if {
	every env in {"prod-eu", "prd", "live", "PROD", ""} {
		weirkey.decision.outcome == "require_approval" with input as req("kubernetes.rollout_restart", env, "human")
	}
}

test_non_production_labels_are_case_insensitive if {
	weirkey.decision.outcome == "allow" with input as req("kubernetes.rollout_restart", " Staging", "human")
}

test_staging_terraform_plan_is_allowed if {
	weirkey.decision.outcome == "allow" with input as req("terraform.plan", "staging", "human")
}

test_terraform_destroy_needs_approval if {
	d := weirkey.decision with input as req("terraform.destroy", "staging", "human")
	"deletes need human approval" in d.reasons
}

test_cloud_apply_needs_approval_outside_prod if {
	d := weirkey.decision with input as req("aws.apply", "staging", "human")
	d.outcome == "require_approval"
	"unlisted write actions need human approval" in d.reasons
}

test_cloud_delete_needs_approval_outside_prod if {
	d := weirkey.decision with input as req("aws.delete", "staging", "human")
	"deletes need human approval" in d.reasons
}

test_azure_apply_needs_approval_outside_prod if {
	d := weirkey.decision with input as req("azure.apply", "staging", "human")
	d.outcome == "require_approval"
}

test_azure_delete_needs_approval_outside_prod if {
	d := weirkey.decision with input as req("azure.delete", "staging", "human")
	"deletes need human approval" in d.reasons
}

test_gcp_apply_needs_approval_outside_prod if {
	d := weirkey.decision with input as req("gcp.apply", "staging", "human")
	d.outcome == "require_approval"
}

test_gcp_delete_needs_approval_outside_prod if {
	d := weirkey.decision with input as req("gcp.delete", "staging", "human")
	"deletes need human approval" in d.reasons
}

test_crossplane_apply_needs_approval_outside_prod if {
	d := weirkey.decision with input as req("crossplane.apply", "staging", "human")
	d.outcome == "require_approval"
}

test_crossplane_delete_needs_approval_outside_prod if {
	d := weirkey.decision with input as req("crossplane.delete", "staging", "human")
	"deletes need human approval" in d.reasons
}

test_read_words_in_action_names_need_approval_in_prod if {
	every pair in {["github", "deploy.read"], ["github", "github.deploy.get"], ["kubernetes", "kubernetes.deploy.read"]} {
		d := weirkey.decision with input as req_on(pair[0], pair[1], "production", "human")
		d.outcome == "require_approval"
		"production changes need human approval" in d.reasons
	}
}

test_unknown_actions_ending_in_read_words_need_approval if {
	every verb in {"get", "list", "describe", "logs", "read", "plan"} {
		every env in {"production", "staging"} {
			weirkey.decision.outcome == "require_approval" with input as req(concat(".", ["kubernetes", "deploy", verb]), env, "human")
		}
	}
}

test_systems_without_a_connector_need_approval if {
	every action in {"deploy.read", "github.deploy.get", "kubernetes.pods.logs", "kubernetes.rollout_restart"} {
		d := weirkey.decision with input as req_on("github", action, "staging", "human")
		d.outcome == "require_approval"
		"actions on systems no built-in connector serves need human approval" in d.reasons
	}
}

test_system_without_a_kind_needs_approval if {
	pin := json.remove(req("kubernetes.pods.logs", "staging", "human"), ["system/kind"])
	weirkey.decision.outcome == "require_approval" with input as pin
}

test_reads_count_only_on_their_connectors_kind if {
	weirkey.decision.outcome == "require_approval" with input as req_on("terraform", "kubernetes.pods.logs", "production", "human")
	weirkey.decision.outcome == "require_approval" with input as req_on("kubernetes", "terraform.plan", "staging", "human")
}

test_low_risk_writes_count_only_on_kubernetes_systems if {
	weirkey.decision.outcome == "require_approval" with input as req_on("ack", "kubernetes.rollout_restart", "staging", "human")
}

test_argocd_and_flux_need_approval_as_builtin_connectors if {
	every action in {"argocd.sync", "argocd.rollback", "flux.reconcile", "flux.suspend", "flux.resume"} {
		d := weirkey.decision with input as req(action, "staging", "human")
		d.outcome == "require_approval"
		not "actions on systems no built-in connector serves need human approval" in d.reasons
	}
}

test_prod_read_can_optionally_require_approval_or_deny if {
	d_approve := weirkey.decision with input as req("kubernetes.pods.logs", "prod", "human") with weirkey.prod_read_outcome as "require_approval"
	d_approve.outcome == "require_approval"
	"production reads need human approval" in d_approve.reasons

	d_deny := weirkey.decision with input as req("kubernetes.pods.logs", "prod", "human") with weirkey.prod_read_outcome as "deny"
	d_deny.outcome == "deny"
	"production reads are denied by policy" in d_deny.reasons
}

test_auto_resource_cap_is_unlimited_by_default_and_optional if {
	many := json.patch(req("kubernetes.rollout_restart", "staging", "human"), [{
		"op": "replace",
		"path": "/request/scope/resources",
		"value": ["deployment/a", "deployment/b", "deployment/c"],
	}])
	weirkey.decision.outcome == "allow" with input as many

	d_approve := weirkey.decision with input as many with weirkey.max_auto_resources as 2
	d_approve.outcome == "require_approval"
	"targeting more than 2 resources needs human approval" in d_approve.reasons

	d_deny := weirkey.decision with input as many with weirkey.max_auto_resources as 2 with weirkey.max_auto_resources_outcome as "deny"
	d_deny.outcome == "deny"
	"targeting more than 2 resources is denied by policy" in d_deny.reasons

	prod_many := json.patch(many, [{"op": "replace", "path": "/system/env", "value": "prod"}])
	d_prod := weirkey.decision with input as prod_many with weirkey.max_auto_resources as 2 with weirkey.max_auto_resources_outcome as "deny"
	d_prod.outcome == "require_approval"

	big_scale_many := json.patch(scale(15), [{
		"op": "replace",
		"path": "/request/scope/resources",
		"value": ["deployment/a", "deployment/b", "deployment/c"],
	}])
	d_big := weirkey.decision with input as big_scale_many with weirkey.max_auto_resources as 2 with weirkey.max_auto_resources_outcome as "deny"
	d_big.outcome == "require_approval"
}

test_non_integer_replicas_need_approval if {
	weirkey.decision.outcome == "require_approval" with input as scale(1.5)
}
