# How Weirkey compares

Weirkey handles one job: an agent or developer asks to do something to infrastructure, policy
decides, a person approves when needed, and the change happens with nothing broader left
behind. Other tools are better at other jobs, and you can run them alongside Weirkey.

| | Who decides each action | Agent holds standing credentials | Plain-language asks from agents | Evidence of each step |
|---|---|---|---|---|
| Giving the agent a kubeconfig | Nobody | Yes | n/a | Kubernetes audit log only |
| Kubernetes RBAC alone | The RoleBinding, set in advance | Yes | No | Kubernetes audit log only |
| Weirkey | OPA policy, then a person when policy says so | No | Yes | Hash-chained, keyed log of request, decision, approval, change and revocation |

## Giving the agent a kubeconfig

It's the quickest start, and it works until the agent does something it shouldn't. The agent
can do anything the kubeconfig allows, whenever it wants, and a prompt injection in a log line
or issue it reads can steer it. With Weirkey the agent holds only a Weirkey token. It can ask,
but it can't approve, and for restarts and scaling it never touches cluster credentials at all.

## Kubernetes RBAC alone

RBAC decides what an identity may do, set up in advance. It has no notion of "this restart,
now, approved by Lee". To let an agent restart a deployment sometimes, you grant it the right
all the time. Weirkey uses RBAC underneath: for log access it creates a Role for the named pods,
binds it to a fresh ServiceAccount and deletes both when the approval ends.

## HashiCorp Vault

Vault stores secrets and issues short-lived dynamic credentials, including Kubernetes
ServiceAccount tokens. Choose Vault for a secrets store. Weirkey isn't one. Weirkey decides
whether a specific action should happen. It turns the ask into a narrow scope, checks policy,
enforces that requesters, agents and agent owners can't approve their own requests, and, for
restarts and scaling, makes the change itself instead of handing out a credential.

## Teleport and other access proxies

Teleport gives people short-lived, audited access to servers, Kubernetes, and databases.
Its access requests let a person ask for a role and have it approved. Choose an access proxy
for interactive shells, session recording, and broad human access. Weirkey approves one
action rather than a role for a session. It's built around agents as requesters with human
owners, and it can carry out the approved change without granting any session.

## Authorization services and policy engines

OPA, and authorization services built on similar ideas, answer "is this allowed?". Weirkey uses
OPA for exactly that and adds what happens around the decision: turning a plain-language ask
into a scope, human approval, carrying out the change or issuing a narrow credential,
revocation, and the evidence log.

## When not to use Weirkey

- **You need interactive access for people.** Use an access proxy.
- **You need to store secrets.** Use a secrets manager.
- **Your agents must act thousands of times an hour with no person involved.** Weirkey can
  auto-approve through policy, but every action is still one request through it. Narrow,
  standing RBAC may suit that better.

Comparisons describe other products as we understand them. Check their current docs, and
[tell us](https://github.com/Worked-Fine-In-Dev/weirkey/issues) if we've got something wrong.
