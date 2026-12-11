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
