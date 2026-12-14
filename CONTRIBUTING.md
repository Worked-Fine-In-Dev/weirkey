# Contributing to Weirkey

Thanks for helping. Bug reports, policy packs, connectors, docs and fixes are all welcome.

## Before you start

- For anything larger than a small fix, open an issue first so we can agree on the approach.
- Security problems go through [SECURITY.md](SECURITY.md), not public issues.

## Contributor License Agreement

The first time you open a pull request, the CLA Assistant bot asks you to sign the
[Contributor License Agreement](CLA.md). You keep the copyright to your
work; the CLA lets Worked Fine In Dev LLC distribute it under the project's licenses.

If your employer owns what you write, the company must also sign the
[Corporate Contributor License Agreement](CCLA.md) and list you in it before your pull request
can be merged. To arrange that, open an issue asking for a corporate CLA, and we will reply
with an email address for the signed copy.

## Licensing of contributions

Code outside `ee/` is Apache-2.0. Code in `ee/` is under the [Weirkey Enterprise
License](ee/LICENSE). Code outside `ee/` must never import from `ee/`.

## Pull requests

- Keep each pull request focused on one change, with tests.
- Run the checks in [docs/development.md](docs/development.md) before pushing; CI runs the
  same checks.
- Write commit messages as `type: summary` (for example `fix: ...`, `feat: ...`).
