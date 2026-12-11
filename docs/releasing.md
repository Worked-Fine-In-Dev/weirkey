# Releasing

Pushing a tag `vX.Y.Z` runs `.github/workflows/release.yml`, which publishes:

| What | Where |
|---|---|
| SDK, CLI and MCP server | PyPI `weirkey` |
| Control plane | PyPI `weirkey-server` |
| Container image (amd64, arm64) | `ghcr.io/worked-fine-in-dev/weirkey-server:X.Y.Z` and `:latest` |
| Helm chart | `oci://ghcr.io/worked-fine-in-dev/charts/weirkey` |
| Release notes | GitHub Releases |

The tag must match the versions in `sdk-python/pyproject.toml`, `server/pyproject.toml`, and
`version`/`appVersion` in `charts/weirkey/Chart.yaml`, or nothing is published.

## One-time setup

1. **PyPI trusted publishing** (no API tokens). For `weirkey`, under the project's
   *Publishing* settings, and for `weirkey-server` as a *pending publisher* under your account's
   *Publishing* page, add: owner `Worked-Fine-In-Dev`, repository `weirkey`, workflow
   `release.yml`, environment `pypi`.
2. **GitHub environment** `pypi` in the repository settings. Add required reviewers if you want
   to approve each upload.
3. **GHCR visibility.** After the first release, set the `weirkey-server` and `charts/weirkey`
   packages to public in the organization's package settings, and link them to this repository.

## Cutting a release

```bash
# bump the four versions above, merge to main, then:
git tag v0.1.0 && git push origin v0.1.0
```
