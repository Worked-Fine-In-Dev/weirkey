# Security model

Weirkey decides who may change your infrastructure, so this page says what it protects against,
what it doesn't, how it handles credentials and what its evidence log proves. Report a
vulnerability as [SECURITY.md](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/SECURITY.md)
describes.

## What Weirkey protects against

| Threat | How Weirkey handles it |
|---|---|
| An agent holding standing credentials | Agents hold only a Weirkey token. They get infrastructure access per request, scoped to the approved objects, and only until the approval expires. |
| An agent or person approving their own request | The requester, the human an agent acts for, an agent's owner, and anyone who issued or linked their credentials can't approve it. Agents can't approve anything ([Identities](reference/configuration.md)). |
| Prompt injection in the request text | Request text is untrusted. It never reaches policy: only the scope it's turned into does, and an LLM's reply is checked against the system list and scope schema ([AI intake](guides/intake.md)). |
| An approved action growing after approval | Restarts, scaling, GitOps triggers (Argo CD Applications and Flux `HelmRelease`/`Kustomization` objects), and cloud resources are run by Weirkey itself against explicit allowlists ([GitOps apps](guides/gitops.md)). A Terraform plan with any change outside the approved addresses or action is discarded before apply ([Terraform](guides/terraform.md)). |
| Changing resources Weirkey doesn't own | Cloud-controller systems change only Kubernetes objects matching `config.managed_labels` (defaulting to `app.kubernetes.io/managed-by: weirkey`), so objects outside that label boundary are refused. |
| Policy being skipped when OPA is down | If OPA is unreachable or returns something invalid, the request is rejected (fail closed). Without OPA, every request needs a human ([Policy](guides/policy.md)). |
| Forged Slack approvals | Every Slack callback needs a valid Slack signature less than five minutes old ([Slack](guides/slack.md)). |
| Quiet edits to the audit trail | The evidence log is hash-chained and keyed, so editing, reordering or removing events shows when it's verified ([below](#what-the-evidence-log-guarantees)). |
| Terraform code faking a pipeline's outcome | A Terraform run's key works only for its plan, and only a one-time apply ticket, bound to the run and the digest of the plan file Weirkey checked, starts its apply. A wrong or used ticket is refused, an early one fails the run, and a pull request's plan on Weirkey's Atlantis server is refused ([Terraform](guides/terraform.md#atlantis)). |
| A leaked Weirkey token lasting forever | API tokens expire (90 days by default, at most 365), are stored only as SHA-256 hashes, and are revoked when their actor is disabled. |

## What Weirkey does not protect against

- **A compromised Weirkey server.** Whoever controls the server process, its database and its
  configuration can act as Weirkey: issue credentials, call your runners and controllers, and
  rewrite the database. Run it like any other system with production access.
- **Admins working together.** Segregation of duties stops one person approving their own
  work. It doesn't stop two people who agree to approve each other's requests.
- **Careless approvals.** Approvers see the exact scope and, for cloud resources, the whole
  spec. Weirkey can't make them read it.
- **What your tools do after approval.** Once Weirkey confirms a Terraform apply, the runner
  owns it. ACK, ASO and Config Connector hold the cloud credentials and act on the objects
  Weirkey writes. Weirkey checks that it created the Kubernetes object, not that nobody else
  created the cloud resource behind it, so a resource that takes its cloud name from the
  object can match an existing one.
- **A stolen token while it's valid.** Weirkey tokens and the Kubernetes credentials it issues
  are bearer tokens. Whoever holds one can use it until it expires or is revoked.
- **The bootstrap admin.** It is the root of trust and can act as anyone it set up, so it can't
  approve requests, its own requests can't be approved, and its only credential is `WEIRKEY_BOOTSTRAP_ADMIN_TOKEN`. While that is
  set, Weirkey counts it as having set up everything the admins it created set up, so nothing
  it set up on both the request's and the approver's side can be approved, run or collected.
  Use it only to create the first admins and link them to their OIDC sign-ins, then unset the
  variable: Weirkey then revokes every token the bootstrap token minted, directly or through
  the admins it created, since whoever held it saw them, and unlinks any sign-in it has.
  Admins sign in for new credentials, and approvals work. Tokens the bootstrap token minted,
  directly or through those admins, can't link sign-ins, so a sign-in left after the unset was
  linked by the bootstrap admin itself or through an admin's sign-in, and names that linker.
  Its tokens can't be revoked, nor the admin disabled, through the API: that would leave the
  tokens it minted working. Until they are all revoked, it counts like any other controller. With no OIDC, or no admin linked,
  nobody can sign in; the server warns, and setting the token again recovers.
- **Sock-puppet admins, when enrolled tokens are on.** With
  `WEIRKEY_ALLOW_ENROLLED_TOKENS=true`, whoever enrolls admins decides who they are, and Weirkey
  can't tell two enrolled admins apart from one person holding both tokens
  ([Signing in without OIDC](#signing-in-without-oidc)).
- **Code that shares a runner with Weirkey's step.** Terraform's providers, modules and
  `external` programs run as the step's OS user, and file permissions don't keep anything from
  that user. A runner that also runs untrusted code, such as an Atlantis server that plans pull
  requests, gives that code the runner token, the cloud credentials and what the step keeps
  between plan and apply: the apply ticket only narrows when it can be used. Keep one runner,
  OS user and set of credentials per trust level: never plan untrusted pull requests where
  Weirkey's runs are applied ([Terraform](guides/terraform.md#atlantis)).
- **Denial of service.** Rate limiting and request-size limits belong in front of Weirkey, for
  example at your ingress.

## How credentials are handled

**Credentials Weirkey holds.** Its Kubernetes identity, runner tokens, Argo CD and Git tokens,
the LLM key, Slack secrets and the evidence key come from environment variables or a Kubernetes
Secret. Weirkey doesn't write them to its database or evidence log. Give each one only the
permissions its guide lists. The chart's permission lists are empty by default, and
`WEIRKEY_CONNECTORS` stops connectors you don't use from loading at all
([Choose connectors](deploy/connectors.md)).

**Weirkey API tokens.** Each token belongs to one actor. Weirkey shows it once and stores only
its SHA-256 hash. Tokens expire, `weirkey token rotate` renews them, and disabling an actor
revokes its tokens and its agents' tokens. Relinking or unlinking a Backstage or OIDC sign-in
revokes the tokens minted through it.

**Credentials Weirkey issues.** Only Kubernetes read access, such as pod logs, gets a
credential:

1. On approval, Weirkey creates a Role that names only the approved objects, a RoleBinding, and
   a ServiceAccount in a namespace kept for that purpose.
2. It issues a bound token through the TokenRequest API that expires with the approval, and
   returns it once in a kubeconfig. The kubeconfig is never stored.
3. When the request is cancelled or expires, a background sweeper deletes all three objects.
   Access stops at once, and the token stops authenticating shortly after.

**Changes without credentials.** Restarts, scaling, cloud resources and Terraform hand nothing
to the requester. Weirkey makes the change itself, or asks your runner or controller to, and
records the outcome.

## Signing in without OIDC

OIDC is the way admins sign in, and the only one on by default. For a team whose identity
provider isn't ready yet, `WEIRKEY_ALLOW_ENROLLED_TOKENS=true` lets admins sign in with a token
they make themselves instead:

1. Each first admin runs `weirkey token new` on their own machine and keeps the token. It
   prints the token's SHA-256, and nothing is sent anywhere.
2. They give only the SHA-256 to the holder of the bootstrap token, who runs
   `weirkey actors add ops --admin --token-sha256 <sha256>`.
3. Unset `WEIRKEY_BOOTSTRAP_ADMIN_TOKEN` and restart. Enrolled tokens are kept, since the
   bootstrap token's holder never saw them, and they count as a way to sign in, so the server
   doesn't warn about a lockout.

Enrolled tokens expire like other tokens (`WEIRKEY_DEFAULT_TOKEN_TTL_DAYS`), and
`weirkey token rotate` renews one before it does. Only humans can enroll one, and a hash already
in use is refused.

**Risks, and why it's off by default:**

- **One person can be several admins.** Weirkey can't tell whether two enrolled admins are two
  people. Whoever enrolls them can make two tokens, enroll both, and approve their own
  requests once the bootstrap token is unset: segregation of duties then depends on trusting
  that person, not on Weirkey. With OIDC, your identity provider vouches for each person.
- **No MFA, no offboarding.** An enrolled token is a bearer token on someone's laptop. Nothing
  checks a second factor, and leaving your company doesn't revoke it: disable the actor in
  Weirkey.
- **The SHA-256 must come from its maker.** Take it from the admin over a channel you trust. A
  hash someone else made enrolls their token.

Configure OIDC as soon as you can, link each admin to their sign-in, then turn this off. On the
next start with `WEIRKEY_ALLOW_ENROLLED_TOKENS` unset, Weirkey revokes every enrolled token and
every token minted with one, directly or not, other than through a sign-in, recording
`token.revoked` for each. Turning it on again revives none of them.

## What the evidence log guarantees

Every request, AI proposal, policy decision, approval, change, credential issue and revocation
is an evidence event. Each event's HMAC-SHA256, keyed with `WEIRKEY_EVIDENCE_KEY`, covers the
event and the previous event's hash. The newest event (the chain head) carries its own HMAC.
`weirkey verify` (admin) walks the whole chain.

- **Detected:** editing, inserting, reordering or deleting any event, including the newest
  ones, by anyone without the key.
- **Not detected:** someone with both the key and the database can rewrite the log. Keep the
  key outside the database.
- **Not detected:** a database writer who saved an earlier head row can restore it, cutting
  off the events after it, or can delete the whole log. To catch that, copy the head's `seq`
  and hash regularly to storage they can't write.
- **Without `WEIRKEY_EVIDENCE_KEY`,** the server refuses to start. With
  `WEIRKEY_ALLOW_UNKEYED_EVIDENCE=true` (local trials only), events use an unkeyed SHA-256 that
  anyone can recompute. Once the log has been signed, the server won't start without the key.
  Keep the key stable: changing it makes earlier events fail verification.

## Production checklist

- Set `WEIRKEY_EVIDENCE_KEY`, keep it out of the database, and copy the chain head somewhere
  write-protected.
- Configure OIDC, create the first admins with the bootstrap token, link their sign-ins, then
  unset it and have them sign in: unsetting it revokes every token it minted.
- Leave `WEIRKEY_ALLOW_ENROLLED_TOKENS` unset (off) once OIDC works.
- Set `WEIRKEY_CONNECTORS` to the connectors you use, and grant only the permissions their
  guides list.
- Put production systems in their own Weirkey systems, so policy can treat them differently,
  and run OPA with a policy you've tested (`opa test policies`).
- Make Kubernetes credentials' access namespace one that holds nothing else.
- Serve Weirkey over TLS only.
