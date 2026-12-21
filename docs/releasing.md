# Releasing

Pushing a tag `vX.Y.Z` runs `.github/workflows/release.yml`, which publishes:

| What | Where |
|---|---|
| SDK, CLI and MCP server | PyPI `weirkey` |
| Control plane | PyPI `weirkey-server` |
| Container image (amd64, arm64) | `ghcr.io/worked-fine-in-dev/weirkey-server:X.Y.Z` and `:latest` |
| Hashed requirements file for the PyPI install | `weirkey-server-requirements.txt` on the GitHub release |
| Container image mirror (optional) | Docker Hub `$DOCKERHUB_IMAGE:X.Y.Z` and `:latest` |
| Helm chart | `oci://ghcr.io/worked-fine-in-dev/charts/weirkey` (listed on Artifact Hub) |
| TypeScript SDK | npm `weirkey` |
| Backstage plugin | npm `backstage-plugin-weirkey` and `backstage-plugin-weirkey-backend` |
| MCP server listing | MCP Registry `com.weirkey/weirkey` |
| Release notes | GitHub Releases |

Nothing is published unless the tagged commit is on `main`, the tag matches the versions in
`sdk-python/pyproject.toml`, `server/pyproject.toml`, `version`/`appVersion` and the
`artifacthub.io/images` tag in `charts/weirkey/Chart.yaml`, both versions in `server.json`,
`sdk-typescript/package.json`, `backstage-plugin/package.json`,
`backstage-plugin-backend/package.json` and `WEIRKEY_VERSION` in the PyPI install of `README.md`,
and a reviewer approves the run in the `release` environment.

## One-time setup

1. **PyPI trusted publishing** (no API tokens). For `weirkey`, under the project's
   *Publishing* settings, and for `weirkey-server` as a *pending publisher* under your account's
   *Publishing* page, add: owner `Worked-Fine-In-Dev`, repository `weirkey`, workflow
   `release.yml`, environment `release`.
2. **GitHub environment** `release` in the repository settings (*Environments*):
   - *Required reviewers*: the people who may approve a release. Turn on *Prevent self-review*.
   - *Deployment branches and tags*: *Selected branches and tags*, add the tag rule `v*.*.*`.
3. **Tag ruleset** (*Rules → Rulesets → New tag ruleset*): target `v*.*.*`, restrict creation,
   update and deletion to maintainers, so nobody else can push or move a release tag.
4. **GHCR.** Any workflow on any branch can get a `GITHUB_TOKEN` that pushes to this repo's
   packages, so the release pushes with its own token instead:
   - Create a personal access token (classic) with only the `write:packages` scope and an
     expiry date, ideally on a machine account that can write only these two packages. GHCR
     accepts no fine-grained or GitHub App tokens.
   - On the `release` environment add it as the secret `GHCR_TOKEN`, and the token owner's login
     as the variable `GHCR_USERNAME`.
   - For both `weirkey-server` and `charts/weirkey`, in the organization's package settings: set
     the package to public, give the token owner *Write*, and under *Manage Actions access*
     remove this repository. If the package inherits access from the repository, turn that off
     first. Without this step any branch's workflow can still overwrite `:latest`.
5. **Docker Hub mirror (optional).** Create the repository on hub.docker.com and an access token
   with *Read & Write*. On the `release` environment add the variable `DOCKERHUB_IMAGE` (e.g.
   `weirkey/weirkey-server`) and the secrets `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN`. Without
   the variable the mirror is skipped.
6. **Artifact Hub.** Sign in at artifacthub.io, *Control Panel → Add repository*, kind *Helm
   charts*, URL `oci://ghcr.io/worked-fine-in-dev/charts/weirkey`. Optionally add a *Container
   images* repository for `oci://ghcr.io/worked-fine-in-dev/weirkey-server`.
7. **npm trusted publishing** (no tokens). npm only accepts a trusted publisher on a package
   that already exists, so publish a first version of `weirkey`, `backstage-plugin-weirkey` and
   `backstage-plugin-weirkey-backend` by
   hand. Then on each package's *Settings → Trusted Publisher* choose GitHub Actions and add:
   organization `Worked-Fine-In-Dev`, repository `weirkey`, workflow `release.yml`, environment
   `release`. Leave *Allowed actions → npm publish* unchecked, so the workflow can only stage
   versions (`npm stage publish`) and a maintainer approves each one with 2FA. Under *Publishing
   access* choose *Require two-factor authentication and disallow tokens*. Trusted publishing
   also adds npm provenance to each version.
8. **MCP Registry.** The `mcp-registry` job logs in as `weirkey.com`, which grants the
   `com.weirkey/*` namespace. Generate an Ed25519 key pair, publish the public key as a TXT record
   on `weirkey.com`, and store the private key as the
   `MCP_PRIVATE_KEY` secret on the `release` environment:
   ```bash
   openssl genpkey -algorithm Ed25519 -out mcp-key.pem
   # TXT record content for weirkey.com:
   echo "v=MCPv1; k=ed25519; p=$(openssl pkey -in mcp-key.pem -pubout -outform DER | tail -c 32 | base64)"
   openssl pkey -in mcp-key.pem -noout -text | sed -n '/priv:/,/pub:/p' | sed '1d;$d' | tr -d ' :\n' \
     | gh secret set MCP_PRIVATE_KEY --env release -R Worked-Fine-In-Dev/weirkey
   rm mcp-key.pem
   ```
   The registry only accepts the listing if the `weirkey` PyPI description contains
   `<!-- mcp-name: com.weirkey/weirkey -->` (kept at the end of `sdk-python/README.md`).

## Rehearsing on TestPyPI

`.github/workflows/test-release.yml` publishes `main` to [TestPyPI](https://test.pypi.org) as
`X.Y.Z.devN` (N is the run number × 1000 + the re-run attempt) and then installs both packages
from there. It publishes nothing to PyPI, GHCR or GitHub Releases, and needs no tag or version
bump.

One-time setup:

1. On test.pypi.org (a separate account from pypi.org), add a trusted publisher to `weirkey`,
   and a *pending publisher* for `weirkey-server`: owner `Worked-Fine-In-Dev`, repository
   `weirkey`, workflow `test-release.yml`, environment `testpypi`.
2. Create a GitHub environment `testpypi`, and under *Deployment branches and tags* choose
   *Selected branches and tags* and add only `main`. TestPyPI trusts the workflow file name and
   environment, not the branch, so without this rule anyone who can push a branch could publish
   from an edited copy of the workflow. Add required reviewers if you want to approve each run.

Run it from *Actions → test-release → Run workflow* on `main`, or `gh workflow run test-release.yml`.

## Cutting a release

```bash
# bump the versions above (npm version X.Y.Z --no-git-tag-version in each npm package, uv lock,
# WEIRKEY_VERSION in every PyPI install doc, and regenerate server/openapi.json), merge to main, then:
git tag vX.Y.Z && git push origin vX.Y.Z
# then read the check job's "Changes since the last release" summary on the run page (every
# file changed under .github/ and actions/ since the last tag, then their diff; if it says the
# diff is cut, read the rest in its full diff link), approve the run under Actions → release →
# Review deployments, and once the npm job has
# staged both packages, approve them with 2FA under Staged Packages on npmjs.com
# (or npm stage list, then npm stage approve <stage-id>); after the PyPI upload, approve the
# mcp-registry job under Review deployments too
```

`release-page` publishes the tag's GitHub Release as a prerelease, with
`weirkey-server-requirements.txt` attached, before anything waits for approval, so nobody else
can publish one for the tag; `github-release` fills in its notes and marks it latest at the end,
without changing its files. If `release-page` fails because a release already exists for the
tag, find out who created it before approving anything.

`github-release` waits only for the npm job to stage the packages, not for their approval. If
the npm job fails after staging one of them, approve that one before re-running the job, since
npm can't stage a version twice and can't see staged versions.

## Verifying a release

The image carries an SBOM and SLSA provenance, and PyPI uploads carry PyPI attestations. The
`attest` job also adds GitHub-signed provenance to the wheels, the image and
`weirkey-server-requirements.txt`, the hashed file the PyPI install uses (from 0.4.0).
Check that it came from `release.yml` on the version's tag: `--repo` alone also accepts an
attestation from any other workflow or branch in the repository.

```bash
for subject in oci://ghcr.io/worked-fine-in-dev/weirkey-server:0.3.0 weirkey-0.3.0-py3-none-any.whl \
    weirkey-server-requirements.txt; do
  gh attestation verify "$subject" --repo Worked-Fine-In-Dev/weirkey \
    --signer-workflow Worked-Fine-In-Dev/weirkey/.github/workflows/release.yml \
    --source-ref refs/tags/v0.3.0
done
```

Deploy the image by digest (`weirkey-server@sha256:...`), not by tag, so a tag that is moved
later can't change what runs.
The published chart already does: the release sets its `weirkey.dev/image-digest` annotation to
the image it pushed. After a release, set that annotation in `charts/weirkey/Chart.yaml` on `main`
to the same digest.

The MCP Registry listing `com.weirkey/weirkey` can only be published with `MCP_PRIVATE_KEY`, so it
needs the same approval as the other artifacts.
