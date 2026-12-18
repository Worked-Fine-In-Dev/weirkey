# Security policy

Weirkey brokers access to infrastructure, so we treat security reports as our top priority.

## Reporting a vulnerability

Please do not open a public issue. Report it privately through
[GitHub security advisories](https://github.com/Worked-Fine-In-Dev/weirkey/security/advisories/new).

Include the affected version or commit, steps to reproduce, and the impact you expect. We aim
to acknowledge reports within 3 business days and to agree on a disclosure date with you once
a fix is ready.

## Supported versions

Weirkey is pre-1.0. Security fixes go into the latest release only.

## Scope

In scope: the server, SDKs, CLI, starter policies, container image and Helm chart in this
repository. Especially: policy or approval bypasses, segregation-of-duties bypasses, credentials
that outlive or exceed their grant, and evidence log tampering that verification misses.

Out of scope: what the [security model](https://worked-fine-in-dev.github.io/weirkey/security/)
lists under "What Weirkey does not protect against", such as attacks that need control of the
server, its database or `WEIRKEY_EVIDENCE_KEY`, or denial of service. Vulnerabilities in a
dependency belong with that project, unless Weirkey uses it in a way that makes it exploitable.

## How Weirkey handles security

The [security model](https://worked-fine-in-dev.github.io/weirkey/security/) covers what
Weirkey protects against and what it doesn't, how it handles credentials, what the evidence
log guarantees, and a checklist for production.
