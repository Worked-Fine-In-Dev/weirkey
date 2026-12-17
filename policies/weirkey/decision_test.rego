package weirkey_test

import data.weirkey

req(action, env, kind) := {
	"request": {"scope": {"action": action, "resources": ["deployment/payments"], "duration_seconds": 900}},
	"requester": {"kind": kind},
	"system": {"env": env},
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
	"system": {"env": "staging"},
}

test_small_scale_is_allowed if {
	weirkey.decision.outcome == "allow" with input as scale(10)
}

test_large_scale_needs_approval if {
	d := weirkey.decision with input as scale(11)
	"scaling above 10 replicas needs human approval" in d.reasons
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
